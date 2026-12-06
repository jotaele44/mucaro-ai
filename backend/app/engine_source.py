"""Pinned source of the built-in model engine (SD-014): download, verify and install ``llama-server``.

``packaging/engine/llama-cpp.json`` names one upstream release archive per platform, its size and sha256, and the
exact files Mucaro installs from it, each with its own size and sha256. Nothing outside that list is installed and
nothing is run here. This is a build and developer step: a packaged app carries its engine and never downloads one.

The archive is untrusted input. Members are read one at a time by exact name, must be regular files, and are checked
against the pinned digest before they are written, so a path that climbs out of the archive root, a link, or a
changed file is refused rather than extracted.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .config import Settings, settings
from .local_tools import bundled_tools_dir
from .model_engine import EngineError
from .permission_engine import PermissionEngineError, PermissionRequest, require
from .utils import utc_now

ENGINE_SOURCE_SCHEMA_VERSION = "mucaro-engine-source/1.0"
ENGINE_RECEIPT_SCHEMA_VERSION = "mucaro-engine-install/1.0"
ENGINE_RECEIPT_NAME = "engine-provenance.json"
ENGINE_MANIFEST_RELATIVE = Path("packaging") / "engine" / "llama-cpp.json"
ALLOWED_SOURCE_HOSTS = frozenset({"github.com", "huggingface.co"})
MAX_ARCHIVE_BYTES = 100_000_000
MAX_MEMBER_BYTES = 50_000_000
MAX_MODEL_BYTES = 10_000_000

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_BLOCK = 1024 * 1024


class EngineSourceError(EngineError):
    """A pinned engine source could not be loaded, fetched, verified or installed."""


def default_manifest_path(root: Path | None = None) -> Path:
    base = root if root is not None else Path(__file__).resolve().parents[2]
    return base / ENGINE_MANIFEST_RELATIVE


def host_target() -> str | None:
    """The manifest target for this computer, or ``None`` when no pinned engine exists for it."""
    machine = platform.machine().lower()
    if sys.platform.startswith("linux") and machine in {"x86_64", "amd64"}:
        return "linux-x64"
    if sys.platform == "darwin" and machine in {"arm64", "aarch64"}:
        return "macos-arm64"
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def _fail(detail: str) -> EngineSourceError:
    return EngineSourceError("ERROR_ENGINE_SOURCE_MANIFEST", detail)


def _positive_int(value: Any, limit: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= limit:
        raise _fail(f"{label} must be a whole number between 1 and {limit}")
    return value


def _pinned_file(spec: Any, label: str, limit: int) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise _fail(f"{label} must be an object")
    url = urllib.parse.urlparse(str(spec.get("url", "")))
    if url.scheme != "https" or url.hostname not in ALLOWED_SOURCE_HOSTS or url.username or url.port:
        raise _fail(f"{label}.url must be an https address on one of: {', '.join(sorted(ALLOWED_SOURCE_HOSTS))}")
    if not _SHA256_RE.match(str(spec.get("sha256", ""))):
        raise _fail(f"{label}.sha256 must be 64 lowercase hex characters")
    _positive_int(spec.get("bytes"), limit, f"{label}.bytes")
    return spec


def load_engine_manifest(path: Path | None = None) -> dict[str, Any]:
    """Read and validate the pinned engine manifest. Raises ``ERROR_ENGINE_SOURCE_MANIFEST`` on any defect."""
    manifest_path = path if path is not None else default_manifest_path()
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _fail(f"{manifest_path.name}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != ENGINE_SOURCE_SCHEMA_VERSION:
        raise _fail(f"schema_version must be {ENGINE_SOURCE_SCHEMA_VERSION}")
    for key in ("id", "tool", "project", "release"):
        if not isinstance(manifest.get(key), str) or not manifest[key].strip():
            raise _fail(f"{key} must be a non-empty string")
    licence = manifest.get("license")
    if not isinstance(licence, dict) or not all(isinstance(licence.get(key), str) and licence[key] for key in ("spdx", "copyright", "installed_as")):
        raise _fail("license must give spdx, copyright and installed_as")
    targets = manifest.get("targets")
    if not isinstance(targets, dict) or not targets:
        raise _fail("targets must be a non-empty object")
    for name, target in targets.items():
        label = f"targets.{name}"
        _pinned_file(target, label, MAX_ARCHIVE_BYTES)
        root = str(target.get("archive_root", ""))
        if not _NAME_RE.match(root):
            raise _fail(f"{label}.archive_root must be one plain directory name")
        policy = target.get("archive_policy")
        if not isinstance(policy, dict):
            raise _fail(f"{label}.archive_policy must be an object")
        _positive_int(policy.get("max_members"), 10_000, f"{label}.archive_policy.max_members")
        _positive_int(policy.get("max_regular_bytes"), 2_000_000_000, f"{label}.archive_policy.max_regular_bytes")
        members = target.get("members")
        if not isinstance(members, list) or not members:
            raise _fail(f"{label}.members must be a non-empty list")
        installs: set[str] = set()
        for index, member in enumerate(members):
            where = f"{label}.members[{index}]"
            if not isinstance(member, dict):
                raise _fail(f"{where} must be an object")
            for key in ("source", "install"):
                if not _NAME_RE.match(str(member.get(key, ""))):
                    raise _fail(f"{where}.{key} must be one plain file name")
            if not _SHA256_RE.match(str(member.get("sha256", ""))):
                raise _fail(f"{where}.sha256 must be 64 lowercase hex characters")
            _positive_int(member.get("bytes"), MAX_MEMBER_BYTES, f"{where}.bytes")
            if not isinstance(member.get("executable"), bool):
                raise _fail(f"{where}.executable must be true or false")
            if member["install"] in installs or member["install"] == ENGINE_RECEIPT_NAME:
                raise _fail(f"{where}.install is used twice or is reserved: {member['install']}")
            installs.add(member["install"])
        if manifest["tool"] not in installs:
            raise _fail(f"{label}.members does not install {manifest['tool']}")
        if licence["installed_as"] not in installs:
            raise _fail(f"{label}.members does not install the licence text {licence['installed_as']}")
    if "test_model" in manifest:
        _pinned_file(manifest["test_model"], "test_model", MAX_MODEL_BYTES)
        if not _NAME_RE.match(str(manifest["test_model"].get("name", ""))):
            raise _fail("test_model.name must be one plain file name")
    return manifest


def target_spec(manifest: dict[str, Any], target: str | None = None) -> tuple[str, dict[str, Any]]:
    name = target or host_target()
    if name is None or name not in manifest["targets"]:
        known = ", ".join(sorted(manifest["targets"]))
        raise EngineSourceError("ERROR_ENGINE_SOURCE_TARGET", f"no pinned engine for {name or 'this computer'}; pinned targets: {known}")
    return name, manifest["targets"][name]


def verify_pinned_file(path: Path, spec: dict[str, Any]) -> None:
    """Check a downloaded file against its pinned size and sha256."""
    if not path.is_file():
        raise EngineSourceError("ERROR_ENGINE_SOURCE_FILE", f"not a file: {path.name}")
    observed = path.stat().st_size
    if observed != spec["bytes"]:
        raise EngineSourceError("ERROR_ENGINE_SOURCE_SIZE", f"{path.name}: expected {spec['bytes']} bytes, found {observed}")
    digest = _sha256(path)
    if digest != spec["sha256"]:
        raise EngineSourceError("ERROR_ENGINE_SOURCE_HASH", f"{path.name}: expected sha256 {spec['sha256']}, found {digest}")


def fetch_pinned_file(spec: dict[str, Any], destination: Path, *, subject: str, cfg: Settings = settings) -> Path:
    """Download one pinned file and verify it. The download is refused before any byte when not permitted."""
    try:
        require(PermissionRequest("network.public_http", subject=subject, target=spec["url"], origin="operator"), cfg=cfg)
    except PermissionEngineError as exc:
        raise EngineSourceError("ERROR_ENGINE_SOURCE_NOT_PERMITTED", "; ".join(exc.decision.reasons)) from exc
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".partial")
    request = urllib.request.Request(spec["url"], headers={"User-Agent": "mucaro-ai-engine-source/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response, partial.open("wb") as output:
            if urllib.parse.urlparse(response.geturl()).scheme != "https":
                raise EngineSourceError("ERROR_ENGINE_SOURCE_URL", "the download was redirected off https")
            remaining = spec["bytes"]
            while remaining:
                block = response.read(min(_BLOCK, remaining))
                if not block:
                    break
                output.write(block)
                remaining -= len(block)
            if response.read(1):
                raise EngineSourceError("ERROR_ENGINE_SOURCE_SIZE", f"{destination.name}: download is larger than the pinned {spec['bytes']} bytes")
        verify_pinned_file(partial, spec)
        os.replace(partial, destination)
    except EngineSourceError:
        partial.unlink(missing_ok=True)
        raise
    except (OSError, urllib.error.URLError) as exc:
        partial.unlink(missing_ok=True)
        raise EngineSourceError("ERROR_ENGINE_SOURCE_DOWNLOAD", f"{destination.name}: {exc}") from exc
    return destination


def _read_member(archive: tarfile.TarFile, info: tarfile.TarInfo, member: dict[str, Any]) -> bytes:
    if not info.isreg():
        raise EngineSourceError("ERROR_ENGINE_SOURCE_MEMBER", f"{member['source']} is not a regular file in the archive")
    if info.size != member["bytes"]:
        raise EngineSourceError("ERROR_ENGINE_SOURCE_MEMBER", f"{member['source']}: expected {member['bytes']} bytes, found {info.size}")
    handle = archive.extractfile(info)
    data = handle.read(member["bytes"] + 1) if handle is not None else b""
    if len(data) != member["bytes"] or hashlib.sha256(data).hexdigest() != member["sha256"]:
        raise EngineSourceError("ERROR_ENGINE_SOURCE_MEMBER", f"{member['source']} does not match its pinned sha256")
    return data


def install_engine(archive_path: Path, manifest: dict[str, Any], target: str, destination: Path) -> dict[str, Any]:
    """Install the pinned members of a verified archive into ``destination`` and write the provenance receipt.

    Every member is checked before anything is written into ``destination``; a failure leaves it untouched.
    """
    name, spec = target_spec(manifest, target)
    verify_pinned_file(archive_path, spec)
    policy = spec["archive_policy"]
    wanted = {f"{spec['archive_root']}/{member['source']}": member for member in spec["members"]}
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".engine-install-", dir=destination) as staging_name:
        staging = Path(staging_name)
        found: set[str] = set()
        count = 0
        regular_bytes = 0
        try:
            with tarfile.open(archive_path, "r:gz") as archive:
                for info in archive:
                    count += 1
                    regular_bytes += info.size if info.isreg() else 0
                    if count > policy["max_members"] or regular_bytes > policy["max_regular_bytes"]:
                        raise EngineSourceError("ERROR_ENGINE_SOURCE_ARCHIVE", "the archive is larger than its policy allows")
                    member = wanted.get(info.name)
                    if member is None:
                        continue
                    if info.name in found:
                        raise EngineSourceError("ERROR_ENGINE_SOURCE_MEMBER", f"{member['source']} appears twice in the archive")
                    target_file = staging / member["install"]
                    target_file.write_bytes(_read_member(archive, info, member))
                    target_file.chmod(0o755 if member["executable"] else 0o644)
                    found.add(info.name)
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise EngineSourceError("ERROR_ENGINE_SOURCE_ARCHIVE", f"{archive_path.name}: {exc}") from exc
        missing = sorted(wanted[key]["source"] for key in wanted.keys() - found)
        if missing:
            raise EngineSourceError("ERROR_ENGINE_SOURCE_MEMBER", f"missing from the archive: {', '.join(missing)}")
        for member in spec["members"]:
            os.replace(staging / member["install"], destination / member["install"])
    receipt = {
        "schema_version": ENGINE_RECEIPT_SCHEMA_VERSION,
        "engine": manifest["id"],
        "tool": manifest["tool"],
        "project": manifest["project"],
        "release": manifest["release"],
        "license": manifest["license"],
        "target": name,
        "source": {key: spec[key] for key in ("asset_name", "url", "bytes", "sha256")},
        "members": [{key: member[key] for key in ("install", "bytes", "sha256", "executable")} for member in spec["members"]],
        "installed_utc": utc_now(),
    }
    (destination / ENGINE_RECEIPT_NAME).write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


def verify_installed_engine(destination: Path, manifest: dict[str, Any], target: str | None = None) -> dict[str, Any]:
    """Re-hash an installed engine against the manifest. Raises ``ERROR_ENGINE_INSTALL_MISMATCH`` on any difference."""
    name, spec = target_spec(manifest, target)
    problems = []
    for member in spec["members"]:
        path = destination / member["install"]
        if path.is_symlink() or not path.is_file():
            problems.append(f"{member['install']}: missing")
        elif path.stat().st_size != member["bytes"] or _sha256(path) != member["sha256"]:
            problems.append(f"{member['install']}: changed")
        elif member["executable"] and not os.access(path, os.X_OK):
            problems.append(f"{member['install']}: not executable")
    if problems:
        raise EngineSourceError("ERROR_ENGINE_INSTALL_MISMATCH", "; ".join(problems))
    return {
        "status": "ENGINE_INSTALL_VERIFIED",
        "target": name,
        "release": manifest["release"],
        "directory": str(destination),
        "member_count": len(spec["members"]),
        "total_bytes": sum(member["bytes"] for member in spec["members"]),
    }


def materialize_engine(
    *,
    manifest_path: Path | None = None,
    target: str | None = None,
    destination: Path | None = None,
    archive: Path | None = None,
    cfg: Settings = settings,
) -> dict[str, Any]:
    """Fetch (unless ``archive`` is given), verify and install the pinned engine for ``target``."""
    manifest = load_engine_manifest(manifest_path)
    name, spec = target_spec(manifest, target)
    install_dir = destination if destination is not None else bundled_tools_dir()
    if archive is not None:
        install_engine(archive, manifest, name, install_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="mucaro-engine-") as work:
            fetched = fetch_pinned_file(spec, Path(work) / spec["asset_name"], subject="engine_source.fetch_binary", cfg=cfg)
            install_engine(fetched, manifest, name, install_dir)
    return {**verify_installed_engine(install_dir, manifest, name), "status": "ENGINE_INSTALLED", "source_sha256": spec["sha256"]}


def fetch_test_model(destination_dir: Path, *, manifest_path: Path | None = None, cfg: Settings = settings) -> Path:
    """Download the pinned certification model. It is never part of a release."""
    manifest = load_engine_manifest(manifest_path)
    if "test_model" not in manifest:
        raise EngineSourceError("ERROR_ENGINE_SOURCE_MANIFEST", "the manifest pins no test model")
    spec = manifest["test_model"]
    return fetch_pinned_file(spec, destination_dir / spec["name"], subject="engine_source.fetch_test_model", cfg=cfg)
