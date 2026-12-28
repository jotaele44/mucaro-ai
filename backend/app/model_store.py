"""Local model store: content-addressed GGUF blobs with named manifests (SD-015).

Layout under the models directory (``<data dir>/models`` unless ``MUCARO_AI_MODELS_DIR`` is set)::

    blobs/sha256-<hex>                        immutable weight files, mode 0600
    partial/                                  files still being copied in
    manifests/<namespace>/<name>/<tag>.json   one manifest per model reference

A blob is named by the SHA-256 of its bytes and is written once. A manifest names a model and lists the blobs it is
made of, so two references can share a blob and removing one reference deletes a blob only when no other manifest
uses it. This module makes no network request and starts no process. Weights enter through ``import_model``, which
copies a local file the operator named from a folder Mucaro has been granted, or through ``adopt_download``, which
names a file that ``model_download`` fetched and checked against its published sha256.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Any

from .config import Settings, settings
from .contracts import APPLICATION_ROOT, ContractViolation, validate_contract
from .gguf_meta import GGUFError, summarize_gguf
from .governance_audit import record_governance_event
from .permission_engine import PermissionEngineError, PermissionRequest, require
from .utils import canonical_sha256, file_lock, read_json, utc_now, write_json

MANIFEST_SCHEMA_VERSION = "mucaro-model-manifest/1.0"
MODELS_DIR_ENV = "MUCARO_AI_MODELS_DIR"
DEFAULT_NAMESPACE = "library"
DEFAULT_TAG = "latest"
LAYER_ROLES = ("weights", "projector", "adapter")
MODEL_CAPABILITIES = ("text.generate", "embedding.generate", "vision.analyze", "tool.call")
FREE_SPACE_MARGIN_BYTES = 256 * 1024 * 1024
_COPY_BLOCK_BYTES = 4 * 1024 * 1024

_COMPONENT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_DIGEST = re.compile(r"^sha256:[a-f0-9]{64}$")


class ModelStoreError(ValueError):
    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def models_dir(cfg: Settings = settings) -> Path:
    override = os.getenv(MODELS_DIR_ENV)
    if not override:
        return cfg.data_dir / "models"
    path = Path(override).expanduser()
    if not path.is_absolute():
        raise ModelStoreError("ERROR_MODEL_STORE_DIR_INVALID", f"{MODELS_DIR_ENV} must be an absolute path")
    return path.resolve()


def _blobs_dir(cfg: Settings) -> Path:
    return models_dir(cfg) / "blobs"


def _partial_dir(cfg: Settings) -> Path:
    return models_dir(cfg) / "partial"


def _manifests_dir(cfg: Settings) -> Path:
    return models_dir(cfg) / "manifests"


def _store_lock(cfg: Settings) -> contextlib.AbstractContextManager[None]:
    return file_lock(models_dir(cfg) / "store")


def _ensure_dirs(cfg: Settings) -> None:
    for path in (_blobs_dir(cfg), _partial_dir(cfg), _manifests_dir(cfg)):
        path.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            path.chmod(0o700)


def parse_ref(ref: str) -> tuple[str, str, str]:
    """Split ``[namespace/]name[:tag]`` into validated, lower-case parts.

    Each part must start with a letter or digit and may then use letters, digits, ``.``, ``_`` and ``-``, so a
    reference can never name a path outside the manifests directory.
    """
    text = str(ref or "").strip().lower()
    if not text:
        raise ModelStoreError("ERROR_MODEL_REF_INVALID", "model reference is empty")
    body, colon, tag = text.partition(":")
    namespace, slash, name = body.rpartition("/")
    if not slash:
        namespace = DEFAULT_NAMESPACE
    if not colon:
        tag = DEFAULT_TAG
    for label, part in (("namespace", namespace), ("name", name), ("tag", tag)):
        if not _COMPONENT.fullmatch(part):
            raise ModelStoreError("ERROR_MODEL_REF_INVALID", f"invalid {label} in model reference: {ref!r}")
    return namespace, name, tag


def format_ref(namespace: str, name: str, tag: str) -> str:
    prefix = "" if namespace == DEFAULT_NAMESPACE else f"{namespace}/"
    return f"{prefix}{name}:{tag}"


def normalize_ref(ref: str) -> str:
    return format_ref(*parse_ref(ref))


def _manifest_path(cfg: Settings, namespace: str, name: str, tag: str) -> Path:
    return _manifests_dir(cfg) / namespace / name / f"{tag}.json"


def _blob_path(cfg: Settings, digest: str) -> Path:
    if not _DIGEST.fullmatch(digest):
        raise ModelStoreError("ERROR_MODEL_DIGEST_INVALID", digest)
    return _blobs_dir(cfg) / digest.replace(":", "-")


def _seal(manifest: dict[str, Any]) -> dict[str, Any]:
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    body["manifest_sha256"] = canonical_sha256(body)
    return body


def _capabilities_for(layers: list[dict[str, Any]], weights_kind: str) -> list[str]:
    capabilities = ["embedding.generate"] if weights_kind == "embedding" else ["text.generate"]
    if weights_kind != "embedding" and any(layer["role"] == "projector" for layer in layers):
        capabilities.append("vision.analyze")
    return capabilities


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        manifest = read_json(path, None)
    except (OSError, ValueError) as exc:
        raise ModelStoreError("ERROR_MODEL_MANIFEST_UNREADABLE", type(exc).__name__) from exc
    if not isinstance(manifest, dict):
        raise ModelStoreError("ERROR_MODEL_MANIFEST_UNREADABLE", "manifest is not an object")
    try:
        validate_contract("model_manifest", manifest, root=APPLICATION_ROOT)
    except ContractViolation as exc:
        raise ModelStoreError("ERROR_MODEL_MANIFEST_INVALID", str(exc)) from exc
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    if canonical_sha256(body) != manifest["manifest_sha256"]:
        raise ModelStoreError("ERROR_MODEL_MANIFEST_TAMPERED", "manifest hash does not match its contents")
    return manifest


def _checked(manifest: dict[str, Any]) -> dict[str, Any]:
    """Seal a manifest and check it against its schema, without writing anything."""
    sealed = _seal(manifest)
    try:
        validate_contract("model_manifest", sealed, root=APPLICATION_ROOT)
    except ContractViolation as exc:
        raise ModelStoreError("ERROR_MODEL_MANIFEST_INVALID", str(exc)) from exc
    return sealed


def _write_manifest(cfg: Settings, manifest: dict[str, Any]) -> dict[str, Any]:
    sealed = _checked(manifest)
    path = _manifest_path(cfg, sealed["namespace"], sealed["model"], sealed["tag"])
    write_json(path, sealed)
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return sealed


def _iter_manifest_paths(cfg: Settings) -> list[Path]:
    root = _manifests_dir(cfg)
    if not root.is_dir():
        return []
    return sorted(path for path in root.glob("*/*/*.json") if path.is_file())


def _referenced_digests(cfg: Settings) -> set[str] | None:
    """Every blob digest a manifest uses, or None if a manifest cannot be read (then nothing may be collected)."""
    digests: set[str] = set()
    for path in _iter_manifest_paths(cfg):
        try:
            manifest = _read_manifest(path)
        except ModelStoreError:
            return None
        digests.update(layer["digest"] for layer in manifest["layers"])
    return digests


def _summary(cfg: Settings, manifest: dict[str, Any]) -> dict[str, Any]:
    missing = [layer["digest"] for layer in manifest["layers"] if not _blob_path(cfg, layer["digest"]).is_file()]
    return {
        "ref": manifest["ref"],
        "created_at": manifest["created_at"],
        "size": sum(int(layer["size"]) for layer in manifest["layers"]),
        "digest": manifest["layers"][0]["digest"],
        "capabilities": manifest["capabilities"],
        "architecture": manifest["gguf"].get("architecture"),
        "context_length": manifest["gguf"].get("context_length"),
        "origin_kind": manifest["origin"]["kind"],
        "complete": not missing,
    }


def list_models(cfg: Settings = settings) -> dict[str, Any]:
    models: list[dict[str, Any]] = []
    unreadable: list[dict[str, str]] = []
    for path in _iter_manifest_paths(cfg):
        try:
            models.append(_summary(cfg, _read_manifest(path)))
        except ModelStoreError as exc:
            relative = path.relative_to(_manifests_dir(cfg)).with_suffix("")
            unreadable.append({"manifest": relative.as_posix(), "status": exc.status})
    return {"status": "MODEL_STORE_OK", "models": models, "unreadable": unreadable}


def load_manifest(ref: str, cfg: Settings = settings) -> dict[str, Any]:
    namespace, name, tag = parse_ref(ref)
    path = _manifest_path(cfg, namespace, name, tag)
    if not path.is_file():
        raise ModelStoreError("ERROR_MODEL_NOT_FOUND", format_ref(namespace, name, tag))
    return _read_manifest(path)


def show_model(ref: str, cfg: Settings = settings) -> dict[str, Any]:
    manifest = load_manifest(ref, cfg)
    return {"status": "MODEL_OK", "model": _summary(cfg, manifest), "manifest": manifest}


def blob_path_for(ref: str, role: str = "weights", cfg: Settings = settings) -> Path:
    """The on-disk file for one layer of a model. For the engine only; never returned to a client."""
    manifest = load_manifest(ref, cfg)
    for layer in manifest["layers"]:
        if layer["role"] == role:
            path = _blob_path(cfg, layer["digest"])
            if not path.is_file():
                raise ModelStoreError("ERROR_MODEL_BLOB_MISSING", layer["digest"])
            return path
    raise ModelStoreError("ERROR_MODEL_LAYER_NOT_FOUND", f"{manifest['ref']} has no {role} layer")


def _copy_into_partial(source: Path, cfg: Settings) -> tuple[Path, str, int]:
    """Copy source into partial/ while hashing it; return the temp path, digest and size."""
    target = _partial_dir(cfg) / f"import-{secrets.token_hex(8)}.part"
    digest = hashlib.sha256()
    size = 0
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as out, source.open("rb") as handle:
            while block := handle.read(_COPY_BLOCK_BYTES):
                digest.update(block)
                out.write(block)
                size += len(block)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            target.unlink()
        raise
    return target, f"sha256:{digest.hexdigest()}", size


def import_model(
    source: str | Path,
    ref: str | None = None,
    cfg: Settings = settings,
    *,
    replace: bool = False,
    capabilities: list[str] | None = None,
    actor: str = "user",
) -> dict[str, Any]:
    """Copy a local GGUF file into the store and name it.

    The file must sit in a folder Mucaro has been granted. It is parsed as untrusted input before any byte is copied,
    copied while being hashed, and only then promoted into ``blobs/`` under the store lock.
    """
    path = Path(source).expanduser().resolve()
    try:
        require(
            PermissionRequest("filesystem.read", subject="model_store.import", target=str(path), origin="operator"),
            cfg=cfg,
        )
    except PermissionEngineError as exc:
        raise ModelStoreError("ERROR_MODEL_IMPORT_NOT_PERMITTED", "; ".join(exc.decision.reasons)) from exc
    if not path.is_file():
        raise ModelStoreError("ERROR_MODEL_IMPORT_NOT_A_FILE", path.name)
    try:
        gguf = summarize_gguf(path)
    except GGUFError as exc:
        raise ModelStoreError(exc.status, exc.detail) from exc
    if gguf["kind"] in {"projector", "adapter"}:
        raise ModelStoreError(
            "ERROR_MODEL_IMPORT_NOT_A_MODEL",
            f"this file is a {gguf['kind']}, not a model; it cannot be imported on its own",
        )
    if capabilities is not None:
        unknown = sorted(set(capabilities) - set(MODEL_CAPABILITIES))
        if unknown or not capabilities:
            raise ModelStoreError("ERROR_MODEL_CAPABILITY_UNKNOWN", ", ".join(unknown) or "no capability given")

    namespace, name, tag = parse_ref(ref or default_name_for(path.name))
    reference = format_ref(namespace, name, tag)
    if not replace and _manifest_path(cfg, namespace, name, tag).exists():
        raise ModelStoreError("ERROR_MODEL_EXISTS", reference)

    _ensure_dirs(cfg)
    size = path.stat().st_size
    free = shutil.disk_usage(models_dir(cfg)).free
    if free < size + FREE_SPACE_MARGIN_BYTES:
        raise ModelStoreError("ERROR_MODEL_STORE_DISK_FULL", f"need {size} bytes, {free} free")

    partial, digest, copied = _copy_into_partial(path, cfg)
    # The source could have changed between the first parse and the copy, so the copy is what gets described.
    manifest, reused, collected = _adopt_partial(
        partial,
        digest,
        copied,
        (namespace, name, tag),
        {"kind": "local_import", "repo": None, "revision": None, "filename": path.name},
        cfg,
        replace=replace,
        capabilities=capabilities,
    )
    record_governance_event(
        "MODEL_IMPORTED",
        actor,
        {"ref": reference, "digest": digest, "size": copied, "origin_kind": "local_import", "blob_reused": reused},
        cfg,
    )
    return {
        "status": "MODEL_IMPORTED",
        "model": _summary(cfg, manifest),
        "blob_reused": reused,
        "blobs_removed": collected,
    }


def _adopt_partial(
    partial: Path,
    digest: str,
    size: int,
    parts: tuple[str, str, str],
    origin: dict[str, Any],
    cfg: Settings,
    *,
    replace: bool,
    capabilities: list[str] | None,
) -> tuple[dict[str, Any], bool, list[str]]:
    """Describe a hashed file in ``partial/``, promote it into ``blobs/`` and write its manifest.

    The caller has already hashed the file: ``digest`` and ``size`` are what it measured. The file is parsed here as
    untrusted GGUF, and it is always gone from ``partial/`` when this returns or raises.
    """
    namespace, name, tag = parts
    reference = format_ref(namespace, name, tag)
    try:
        try:
            gguf = summarize_gguf(partial)
        except GGUFError as exc:
            raise ModelStoreError(exc.status, exc.detail) from exc
        if gguf["kind"] in {"projector", "adapter"}:
            raise ModelStoreError("ERROR_MODEL_IMPORT_NOT_A_MODEL", f"this file is a {gguf['kind']}, not a model")
        layers = [{"role": "weights", "digest": digest, "size": size}]
        # Checked against the schema before anything is promoted, so a manifest that cannot be written never
        # leaves weights in blobs/ with no name.
        sealed = _checked(
            {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "ref": reference,
                "namespace": namespace,
                "model": name,
                "tag": tag,
                "created_at": utc_now(),
                "layers": layers,
                "origin": origin,
                "base": None,
                "gguf": gguf,
                "capabilities": sorted(set(capabilities)) if capabilities else _capabilities_for(layers, gguf["kind"]),
                "parameters": {},
                "system": None,
                "template": None,
            }
        )
        with _store_lock(cfg):
            if not replace and _manifest_path(cfg, namespace, name, tag).exists():
                raise ModelStoreError("ERROR_MODEL_EXISTS", reference)
            blob = _blob_path(cfg, digest)
            reused = blob.is_file()
            if reused:
                partial.unlink()
            else:
                os.replace(partial, blob)
                with contextlib.suppress(OSError):
                    blob.chmod(0o600)
            try:
                manifest = _write_manifest(cfg, sealed)
            except BaseException:
                if not reused:
                    with contextlib.suppress(OSError):
                        blob.unlink()
                raise
            collected = _collect_garbage(cfg) if replace else []
    finally:
        with contextlib.suppress(FileNotFoundError):
            partial.unlink()
    return manifest, reused, collected


def default_name_for(filename: str) -> str:
    """The model name a file gets when the operator gives none: its stem, lower-cased, with unsafe characters dashed."""
    stem = re.sub(r"[^a-z0-9._-]+", "-", Path(filename).stem.lower()).strip("-._") or "model"
    return stem[:80]


def pull_partial_dir(cfg: Settings = settings) -> Path:
    """Where an unfinished download is kept. Created on demand, mode 0700."""
    _ensure_dirs(cfg)
    return _partial_dir(cfg)


def has_blob(digest: str, cfg: Settings = settings) -> bool:
    return _blob_path(cfg, digest).is_file()


def adopt_download(
    partial: Path | None,
    *,
    digest: str,
    size: int,
    ref: str,
    origin: dict[str, Any],
    cfg: Settings = settings,
    replace: bool = False,
) -> dict[str, Any]:
    """Name a downloaded file that the caller has already checked against its published size and sha256.

    ``partial`` is a file in ``partial/``; pass ``None`` when a blob with this digest is already in the store, in
    which case only the manifest is written. The caller records the audit event.
    """
    namespace, name, tag = parse_ref(ref)
    _ensure_dirs(cfg)
    if partial is None:
        blob = _blob_path(cfg, digest)
        if not blob.is_file():
            raise ModelStoreError("ERROR_MODEL_BLOB_MISSING", digest)
        # Hard-link the stored blob into partial/ so the shared path can describe and "promote" it unchanged.
        partial = _partial_dir(cfg) / f"reuse-{secrets.token_hex(8)}.part"
        try:
            os.link(blob, partial)
        except OSError:
            shutil.copyfile(blob, partial)
    manifest, reused, collected = _adopt_partial(
        partial, digest, size, (namespace, name, tag), origin, cfg, replace=replace, capabilities=None
    )
    return {"model": _summary(cfg, manifest), "blob_reused": reused, "blobs_removed": collected}


def copy_model(source: str, destination: str, cfg: Settings = settings, *, actor: str = "user") -> dict[str, Any]:
    """Give an existing model a second name. No weight bytes are copied."""
    namespace, name, tag = parse_ref(destination)
    reference = format_ref(namespace, name, tag)
    _ensure_dirs(cfg)
    with _store_lock(cfg):
        original = load_manifest(source, cfg)
        if _manifest_path(cfg, namespace, name, tag).exists():
            raise ModelStoreError("ERROR_MODEL_EXISTS", reference)
        manifest = _write_manifest(
            cfg,
            {
                **{key: value for key, value in original.items() if key != "manifest_sha256"},
                "ref": reference,
                "namespace": namespace,
                "model": name,
                "tag": tag,
                "created_at": utc_now(),
            },
        )
    record_governance_event(
        "MODEL_COPIED", actor, {"ref": reference, "source_ref": original["ref"], "digest": manifest["layers"][0]["digest"]}, cfg
    )
    return {"status": "MODEL_COPIED", "model": _summary(cfg, manifest)}


def _collect_garbage(cfg: Settings) -> list[str]:
    """Delete blobs no manifest uses. Call with the store lock held."""
    referenced = _referenced_digests(cfg)
    if referenced is None:
        return []
    removed: list[str] = []
    blobs = _blobs_dir(cfg)
    if not blobs.is_dir():
        return removed
    for path in sorted(blobs.iterdir()):
        digest = path.name.replace("-", ":", 1)
        if path.is_file() and _DIGEST.fullmatch(digest) and digest not in referenced:
            path.unlink()
            removed.append(digest)
    return removed


def remove_model(ref: str, cfg: Settings = settings, *, actor: str = "user") -> dict[str, Any]:
    """Delete a model reference, then any blob that no remaining manifest uses."""
    namespace, name, tag = parse_ref(ref)
    reference = format_ref(namespace, name, tag)
    with _store_lock(cfg):
        path = _manifest_path(cfg, namespace, name, tag)
        if not path.is_file():
            raise ModelStoreError("ERROR_MODEL_NOT_FOUND", reference)
        path.unlink()
        for parent in (path.parent, path.parent.parent):
            with contextlib.suppress(OSError):
                parent.rmdir()
        removed = _collect_garbage(cfg)
    record_governance_event("MODEL_REMOVED", actor, {"ref": reference, "blobs_removed": removed}, cfg)
    return {"status": "MODEL_REMOVED", "ref": reference, "blobs_removed": removed}
