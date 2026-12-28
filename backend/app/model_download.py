"""Model pull (SD-015): download one GGUF file from a Hugging Face repository into the model store.

The operator names a repository and, when it holds more than one GGUF file, which one. Mucaro then:

1. asks the Hub which commit the revision points at and what size and sha256 it publishes for the file;
2. downloads that file from that exact commit, over https, following redirects only to Hugging Face hosts;
3. keeps unfinished bytes in ``models/partial/`` so an interrupted download continues where it stopped;
4. accepts the file only if its size and sha256 equal the published values, then parses it as untrusted GGUF;
5. promotes it into the store under a model reference.

Nothing here runs on its own: a pull happens only when the operator asks for one, through ``mucaro pull`` or the
operator-authenticated API. It is not a tool and no agent can start it. No sign-in token is sent, so gated and
private repositories are refused. Standard library only.
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings, settings
from .governance_audit import record_governance_event
from .model_store import (
    FREE_SPACE_MARGIN_BYTES,
    ModelStoreError,
    adopt_download,
    default_name_for,
    format_ref,
    has_blob,
    load_manifest,
    models_dir,
    parse_ref,
    pull_partial_dir,
)
from .permission_engine import PermissionEngineError, PermissionRequest, require
from .utils import file_lock, utc_now
from .web_browsing import WebBrowsingError, _PinnedHTTPHandler, _PinnedHTTPSHandler

PULL_SIDECAR_SCHEMA_VERSION = "mucaro-model-pull-partial/1.0"
MAX_PULL_BYTES_ENV = "MUCARO_AI_MODEL_PULL_MAX_BYTES"
DEFAULT_MAX_PULL_BYTES = 100 * 1024 * 1024 * 1024
MAX_INFO_BYTES = 16 * 1024 * 1024
MAX_REDIRECTS = 5
READ_TIMEOUT_SECONDS = 60
RESUME_ATTEMPTS = 3
RETRY_BASE_SECONDS = 0.5
PROGRESS_SECONDS = 0.5
EVENT_SECONDS = 5.0
USER_AGENT = "mucaro-ai-model-pull/1.0"
DEFAULT_REVISION = "main"

_BLOCK = 1024 * 1024
_REPO_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_REVISION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SELECTOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]{0,255}$")
_COMMIT = re.compile(r"^[a-f0-9]{40}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_SPLIT_FILE = re.compile(r"-\d{5}-of-\d{5}\.gguf$", re.IGNORECASE)
_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")
_PREFIXES = ("https://huggingface.co/", "https://hf.co/", "huggingface.co/", "hf.co/")


class ModelPullError(ModelStoreError):
    """A pull was refused or failed. ``retryable`` marks a dropped connection that a resume may get past."""

    def __init__(self, status: str, detail: str, *, retryable: bool = False):
        super().__init__(status, detail)
        self.retryable = retryable


class PullCancelled(Exception):
    """The operator cancelled the pull. The partial file is kept."""


@dataclass(frozen=True)
class HubEndpoints:
    """Where the Hub is and which hosts a download may be redirected to.

    Production code uses ``HF_ENDPOINTS`` and nothing else: no setting, environment variable, request field or CLI
    option changes it. Tests pass their own value to reach a stand-in server on loopback.
    """

    scheme: str = "https"
    host: str = "huggingface.co"
    port: int | None = None
    redirect_host_suffixes: tuple[str, ...] = (".hf.co",)
    redirect_hosts: tuple[str, ...] = ("huggingface.co",)
    allow_private_hosts: bool = False
    use_system_proxy: bool = True

    @property
    def base(self) -> str:
        return f"{self.scheme}://{self.host}" + (f":{self.port}" if self.port else "")

    def check(self, url: str) -> str:
        """Return ``url`` if a request may be sent to it, else raise ``ERROR_MODEL_PULL_URL_REFUSED``."""
        try:
            parsed = urllib.parse.urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise ModelPullError("ERROR_MODEL_PULL_URL_REFUSED", "the address could not be read") from exc
        host = (parsed.hostname or "").lower()
        if parsed.scheme != self.scheme:
            raise ModelPullError("ERROR_MODEL_PULL_URL_REFUSED", f"only {self.scheme} addresses are used, got {parsed.scheme or 'none'}")
        if parsed.username or parsed.password:
            raise ModelPullError("ERROR_MODEL_PULL_URL_REFUSED", "an address with credentials in it is refused")
        if port != self.port:
            raise ModelPullError("ERROR_MODEL_PULL_URL_REFUSED", f"unexpected port for {host or 'the address'}")
        allowed = host in self.redirect_hosts or any(host.endswith(suffix) and len(host) > len(suffix) for suffix in self.redirect_host_suffixes)
        if not allowed:
            raise ModelPullError("ERROR_MODEL_PULL_URL_REFUSED", f"{host or 'the address'} is not a Hugging Face host")
        return url


HF_ENDPOINTS = HubEndpoints()


@dataclass(frozen=True)
class PullSource:
    repo: str
    selector: str | None
    revision: str

    @property
    def text(self) -> str:
        selector = f":{self.selector}" if self.selector else ""
        revision = "" if self.revision == DEFAULT_REVISION else f"@{self.revision}"
        return f"hf.co/{self.repo}{selector}{revision}"


def parse_source(text: str) -> PullSource:
    """Read ``hf.co/<org>/<repo>[:<file-or-quantization>][@<revision>]``."""
    raw = str(text or "").strip()
    body = next((raw[len(prefix):] for prefix in _PREFIXES if raw.lower().startswith(prefix)), None)
    if body is None:
        raise ModelPullError(
            "ERROR_MODEL_PULL_SOURCE_INVALID",
            "a pull source starts with hf.co/, for example hf.co/<org>/<repo>:Q4_K_M; Hugging Face is the only source",
        )
    body, at, revision = body.partition("@")
    body, colon, selector = body.partition(":")
    parts = body.strip("/").split("/")
    if len(parts) != 2 or not all(_REPO_PART.fullmatch(part) for part in parts):
        raise ModelPullError("ERROR_MODEL_PULL_SOURCE_INVALID", "the repository must be written as <org>/<repo>")
    if at and not _REVISION.fullmatch(revision):
        raise ModelPullError("ERROR_MODEL_PULL_SOURCE_INVALID", "the revision after @ must be a branch, tag or commit id")
    if colon and (not _SELECTOR.fullmatch(selector) or ".." in selector.split("/") or "//" in selector):
        raise ModelPullError("ERROR_MODEL_PULL_SOURCE_INVALID", "the part after : must be a file name or a quantization label")
    return PullSource("/".join(parts), selector if colon else None, revision if at else DEFAULT_REVISION)


def max_pull_bytes() -> int:
    raw = os.getenv(MAX_PULL_BYTES_ENV)
    if not raw:
        return DEFAULT_MAX_PULL_BYTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise ModelPullError("ERROR_MODEL_PULL_LIMIT_INVALID", f"{MAX_PULL_BYTES_ENV} must be a whole number of bytes") from exc
    if value <= 0:
        raise ModelPullError("ERROR_MODEL_PULL_LIMIT_INVALID", f"{MAX_PULL_BYTES_ENV} must be greater than zero")
    return value


# --- network ----------------------------------------------------------------------------------------------------------


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to an allowed host, and remember what the Hub said about the file on the way."""

    max_redirections = MAX_REDIRECTS

    def __init__(self, endpoints: HubEndpoints) -> None:
        self.endpoints = endpoints
        self.linked: dict[str, str] = {}

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def,override]
        self.endpoints.check(newurl)
        for name in ("x-linked-etag", "x-linked-size", "x-repo-commit"):
            value = headers.get(name)
            if value and name not in self.linked:
                self.linked[name] = str(value)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(endpoints: HubEndpoints) -> tuple[urllib.request.OpenerDirector, _CheckedRedirects]:
    redirects = _CheckedRedirects(endpoints)
    handlers: list[Any] = [
        # Private, loopback and link-local addresses are refused when the connection is made (not only when the
        # name is first looked up), unless the endpoints are a test stand-in.
        _PinnedHTTPHandler(endpoints.allow_private_hosts),
        _PinnedHTTPSHandler(endpoints.allow_private_hosts),
        redirects,
    ]
    if not endpoints.use_system_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers), redirects


def _http_error(exc: urllib.error.HTTPError, what: str) -> ModelPullError:
    if exc.code in {401, 403}:
        return ModelPullError(
            "ERROR_MODEL_PULL_AUTH_REQUIRED",
            f"{what}: Hugging Face answered {exc.code}. The repository does not exist, is private, or is gated behind "
            "a licence; Mucaro does not send a sign-in token",
        )
    if exc.code == 404:
        return ModelPullError("ERROR_MODEL_PULL_NOT_FOUND", f"{what}: not found on Hugging Face")
    return ModelPullError("ERROR_MODEL_PULL_NETWORK", f"{what}: Hugging Face answered {exc.code}", retryable=exc.code >= 500 or exc.code == 429)


def _network_error(exc: BaseException, what: str) -> ModelPullError:
    if isinstance(exc, ModelPullError):
        return exc
    if isinstance(exc, WebBrowsingError):
        if exc.status == "ERROR_WEB_DNS_FAILED":
            return ModelPullError("ERROR_MODEL_PULL_NETWORK", f"{what}: {exc.detail}", retryable=True)
        return ModelPullError("ERROR_MODEL_PULL_URL_REFUSED", exc.detail)
    if isinstance(exc, urllib.error.HTTPError):
        return _http_error(exc, what)
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (ModelPullError, WebBrowsingError)):
        return _network_error(reason, what)
    return ModelPullError("ERROR_MODEL_PULL_NETWORK", f"{what}: {type(reason).__name__}: {reason}", retryable=True)


_NETWORK_ERRORS = (OSError, urllib.error.URLError, http.client.HTTPException, WebBrowsingError)


def _get_json(url: str, endpoints: HubEndpoints, what: str) -> dict[str, Any]:
    opener, _ = _opener(endpoints)
    request = urllib.request.Request(endpoints.check(url), headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with opener.open(request, timeout=READ_TIMEOUT_SECONDS) as response:
            endpoints.check(response.geturl())
            raw = response.read(MAX_INFO_BYTES + 1)
    except _NETWORK_ERRORS as exc:
        raise _network_error(exc, what) from exc
    if len(raw) > MAX_INFO_BYTES:
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", f"{what}: the file list is larger than {MAX_INFO_BYTES} bytes")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", f"{what}: the answer is not JSON") from exc
    if not isinstance(payload, dict):
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", f"{what}: the answer is not an object")
    return payload


# --- choosing the file --------------------------------------------------------------------------------------------------


def _gguf_files(info: dict[str, Any]) -> list[dict[str, Any]]:
    files = []
    for sibling in info.get("siblings") or []:
        name = sibling.get("rfilename") if isinstance(sibling, dict) else None
        if isinstance(name, str) and name.lower().endswith(".gguf"):
            files.append(sibling)
    return sorted(files, key=lambda item: item["rfilename"])


def _listing(files: list[dict[str, Any]]) -> str:
    names = [item["rfilename"] for item in files]
    shown = ", ".join(names[:20])
    return shown + (f", and {len(names) - 20} more" if len(names) > 20 else "")


def choose_file(info: dict[str, Any], selector: str | None) -> dict[str, Any]:
    """Pick exactly one GGUF file from a repository's file list. Never guesses between two."""
    files = _gguf_files(info)
    if not files:
        raise ModelPullError("ERROR_MODEL_PULL_NO_GGUF", "this repository has no .gguf file")
    if selector is None:
        matches = files
    elif selector.lower().endswith(".gguf"):
        matches = [item for item in files if item["rfilename"] == selector]
        if not matches and "/" not in selector:
            matches = [item for item in files if item["rfilename"].rsplit("/", 1)[-1] == selector]
    else:
        label = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(selector)}(?![A-Za-z0-9_])", re.IGNORECASE)
        matches = [item for item in files if label.search(item["rfilename"].rsplit("/", 1)[-1][: -len(".gguf")])]
    if not matches:
        raise ModelPullError("ERROR_MODEL_PULL_FILE_NOT_FOUND", f"nothing matches {selector!r}; GGUF files here: {_listing(files)}")
    whole = [item for item in matches if not _SPLIT_FILE.search(item["rfilename"])]
    if not whole:
        raise ModelPullError(
            "ERROR_MODEL_PULL_SPLIT_UNSUPPORTED",
            f"{matches[0]['rfilename']} is one part of a model split across several files, which Mucaro cannot pull yet",
        )
    if len(whole) > 1:
        hint = "name one after a colon, for example hf.co/<org>/<repo>:<file>.gguf"
        raise ModelPullError("ERROR_MODEL_PULL_AMBIGUOUS", f"more than one file matches; {hint}. Matches: {_listing(whole)}")
    return whole[0]


def resolve(source: PullSource, endpoints: HubEndpoints = HF_ENDPOINTS) -> dict[str, Any]:
    """Ask the Hub for the commit, file, size and sha256 that ``source`` names. One request, no download."""
    url = f"{endpoints.base}/api/models/{source.repo}/revision/{urllib.parse.quote(source.revision, safe='')}?blobs=true"
    info = _get_json(url, endpoints, f"looking up {source.repo}")
    commit = info.get("sha")
    repo = info.get("id")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", "Hugging Face did not name a commit for this revision")
    if not isinstance(repo, str) or len(repo.split("/")) != 2 or not all(_REPO_PART.fullmatch(part) for part in repo.split("/")):
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", "Hugging Face did not name the repository")
    if info.get("gated") not in (False, None) or info.get("private") is True or info.get("disabled") is True:
        raise ModelPullError(
            "ERROR_MODEL_PULL_AUTH_REQUIRED",
            f"{repo} is gated, private or disabled. Mucaro does not send a sign-in token, so it cannot pull this model",
        )
    chosen = choose_file(info, source.selector)
    filename = chosen["rfilename"]
    if not _SELECTOR.fullmatch(filename) or ".." in filename.split("/"):
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", "the file name Hugging Face returned is not a plain path")
    lfs = chosen.get("lfs") if isinstance(chosen.get("lfs"), dict) else {}
    sha256 = lfs.get("sha256")
    size = lfs.get("size", chosen.get("size"))
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise ModelPullError("ERROR_MODEL_PULL_NO_DIGEST", f"Hugging Face publishes no sha256 for {filename}, so it cannot be verified")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", f"Hugging Face publishes no size for {filename}")
    return {
        "repo": repo,
        "requested_repo": source.repo,
        "revision": commit,
        "requested_revision": source.revision,
        "filename": filename,
        "size": size,
        "sha256": sha256,
        "url": f"{endpoints.base}/{repo}/resolve/{commit}/{urllib.parse.quote(filename, safe='/')}",
    }


# --- the partial file ---------------------------------------------------------------------------------------------------


def _partial_paths(cfg: Settings, sha256: str) -> tuple[Path, Path]:
    folder = pull_partial_dir(cfg)
    return folder / f"pull-{sha256}.part", folder / f"pull-{sha256}.json"


def _read_sidecar(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) and payload.get("schema_version") == PULL_SIDECAR_SCHEMA_VERSION else {}


def _write_sidecar(path: Path, target: dict[str, Any], etag: str | None) -> None:
    payload = {
        "schema_version": PULL_SIDECAR_SCHEMA_VERSION,
        "repo": target["repo"],
        "revision": target["revision"],
        "filename": target["filename"],
        "size": target["size"],
        "sha256": target["sha256"],
        "etag": etag,
        "updated_at": utc_now(),
    }
    temporary = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _discard(*paths: Path) -> None:
    for path in paths:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def list_partials(cfg: Settings = settings) -> list[dict[str, Any]]:
    """Unfinished downloads on disk: what each one is and how far it got."""
    folder = models_dir(cfg) / "partial"
    rows = []
    for part in sorted(folder.glob("pull-*.part")) if folder.is_dir() else []:
        sidecar = _read_sidecar(part.with_suffix(".json"))
        rows.append(
            {
                "repo": sidecar.get("repo"),
                "revision": sidecar.get("revision"),
                "filename": sidecar.get("filename"),
                "sha256": sidecar.get("sha256") or part.stem.removeprefix("pull-"),
                "size": sidecar.get("size"),
                "received_bytes": part.stat().st_size,
            }
        )
    return rows


def discard_partials(cfg: Settings = settings) -> dict[str, Any]:
    """Delete every unfinished download. Refused while a pull is running in this process."""
    if PULLS.active() is not None:
        raise ModelPullError("ERROR_MODEL_PULL_BUSY", "a pull is running; cancel it before discarding partial downloads")
    folder = models_dir(cfg) / "partial"
    removed = 0
    freed = 0
    for path in sorted(folder.glob("pull-*")) if folder.is_dir() else []:
        if path.suffix in {".part", ".json", ".lock"} and path.is_file():
            freed += path.stat().st_size if path.suffix == ".part" else 0
            removed += path.suffix == ".part"
            _discard(path)
    return {"status": "MODEL_PULL_PARTIALS_DISCARDED", "removed": removed, "bytes_freed": freed}


def _hash_existing(path: Path, digest: Any, cancelled: Callable[[], bool]) -> int:
    count = 0
    with path.open("rb") as handle:
        while block := handle.read(_BLOCK):
            if cancelled():
                raise PullCancelled
            digest.update(block)
            count += len(block)
    return count


def _download(
    target: dict[str, Any],
    part: Path,
    sidecar: Path,
    endpoints: HubEndpoints,
    progress: Callable[[str, dict[str, Any]], None],
    cancelled: Callable[[], bool],
) -> int:
    """Bring ``part`` up to the published size, continuing from what is already there. Returns the resume offset.

    The sha256 is computed over every byte of the file, including bytes kept from an earlier attempt, and compared
    with the published value before this returns. A file that fails the comparison is deleted.
    """
    size = target["size"]
    expected = target["sha256"]
    known = _read_sidecar(sidecar)
    if part.exists() and (known.get("sha256") != expected or known.get("size") != size or part.stat().st_size > size):
        _discard(part, sidecar)
        known = {}
    first_offset: int | None = None
    attempt = 0
    while True:
        # Hashed afresh on every attempt, over the bytes already on disk and then over each block as it arrives.
        hasher = [hashlib.sha256()]
        offset = _hash_existing(part, hasher[0], cancelled) if part.exists() else 0
        if first_offset is None:
            first_offset = offset
            if offset:
                progress("resumed", {"received_bytes": offset, "total_bytes": size})
        try:
            if offset < size:
                etag = _read_sidecar(sidecar).get("etag")
                _fetch_rest(target, part, sidecar, offset, etag if isinstance(etag, str) else None, hasher, endpoints, progress, cancelled)
            received = part.stat().st_size if part.exists() else 0
            if received != size:
                raise ModelPullError("ERROR_MODEL_PULL_NETWORK", f"the connection closed after {received} of {size} bytes", retryable=True)
            break
        except ModelPullError as exc:
            attempt += 1
            if not exc.retryable or attempt > RESUME_ATTEMPTS:
                raise
            progress("retrying", {"attempt": attempt, "reason": exc.status, "received_bytes": part.stat().st_size if part.exists() else 0})
            deadline = time.monotonic() + RETRY_BASE_SECONDS * (2 ** (attempt - 1))
            while time.monotonic() < deadline:
                if cancelled():
                    raise PullCancelled from None
                time.sleep(0.05)
    progress("verifying", {"received_bytes": size, "total_bytes": size})
    observed = hasher[0].hexdigest()
    if observed != expected:
        _discard(part, sidecar)
        raise ModelPullError(
            "ERROR_MODEL_PULL_DIGEST_MISMATCH",
            f"the downloaded file's sha256 is {observed}, Hugging Face publishes {expected}; the download was deleted",
        )
    return first_offset


def _fetch_rest(
    target: dict[str, Any],
    part: Path,
    sidecar: Path,
    offset: int,
    etag: str | None,
    hasher: list[Any],
    endpoints: HubEndpoints,
    progress: Callable[[str, dict[str, Any]], None],
    cancelled: Callable[[], bool],
) -> None:
    """One request for the bytes from ``offset`` on, appended to ``part`` and fed to ``hasher[0]``."""
    size = target["size"]
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
        if etag and not etag.startswith("W/"):
            headers["If-Range"] = etag
    opener, redirects = _opener(endpoints)
    request = urllib.request.Request(endpoints.check(target["url"]), headers=headers)
    try:
        with opener.open(request, timeout=READ_TIMEOUT_SECONDS) as response:
            endpoints.check(response.geturl())
            _check_linked(redirects.linked, target)
            if offset and response.status == 206:
                match = _CONTENT_RANGE.fullmatch(str(response.headers.get("Content-Range", "")).strip())
                if not match or int(match.group(1)) != offset or (match.group(3) != "*" and int(match.group(3)) != size):
                    # A range that does not start where the file on disk ends, or that belongs to a file of another
                    # size, cannot be appended. Start over rather than splice.
                    _discard(part, sidecar)
                    raise ModelPullError("ERROR_MODEL_PULL_NETWORK", "the server answered with a different byte range; starting over", retryable=True)
            elif response.status == 200:
                if offset:
                    # The file changed on the server, or it ignored the range: what is on disk cannot be continued.
                    progress("restarted", {"discarded_bytes": offset})
                    offset = 0
                    hasher[0] = hashlib.sha256()
            else:
                raise ModelPullError("ERROR_MODEL_PULL_NETWORK", f"unexpected answer {response.status} to the download request", retryable=True)
            served_etag = response.headers.get("ETag")
            _write_sidecar(sidecar, target, str(served_etag) if served_etag else None)
            flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if offset else os.O_TRUNC)
            with os.fdopen(os.open(part, flags, 0o600), "ab" if offset else "wb") as output:
                check_marker = offset == 0
                head = b""
                received = reported = offset
                reported_at = time.monotonic()
                step = max(size // 200, _BLOCK)
                while received < size:
                    if cancelled():
                        raise PullCancelled
                    # read1 returns what has arrived instead of waiting for a full block, so a slow connection
                    # still reports progress and still notices a cancel.
                    block = response.read1(min(_BLOCK, size - received))
                    if not block:
                        break
                    if check_marker and len(head) < 4:
                        head += block[: 4 - len(head)]
                        if len(head) == 4 and head != b"GGUF":
                            raise ModelPullError("ERROR_MODEL_PULL_NOT_GGUF", "the file does not start with the GGUF marker; the download was deleted")
                    output.write(block)
                    hasher[0].update(block)
                    received += len(block)
                    if received - reported >= step or received == size or time.monotonic() - reported_at >= PROGRESS_SECONDS:
                        reported, reported_at = received, time.monotonic()
                        progress("progress", {"received_bytes": received, "total_bytes": size})
                output.flush()
                os.fsync(output.fileno())
                if received == size and response.read(1):
                    raise ModelPullError("ERROR_MODEL_PULL_SIZE_MISMATCH", f"the server sent more than the published {size} bytes; the download was deleted")
    except PullCancelled:
        raise
    except ModelPullError as exc:
        if exc.status in {"ERROR_MODEL_PULL_NOT_GGUF", "ERROR_MODEL_PULL_SIZE_MISMATCH"}:
            _discard(part, sidecar)
        raise
    except _NETWORK_ERRORS as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code == 416:
            _discard(part, sidecar)
            raise ModelPullError("ERROR_MODEL_PULL_NETWORK", "the server refused the byte range; starting over", retryable=True) from exc
        raise _network_error(exc, f"downloading {target['filename']}") from exc


def _check_linked(linked: dict[str, str], target: dict[str, Any]) -> None:
    """Compare what the download redirect said about the file with what the file list said."""
    etag = linked.get("x-linked-etag", "").strip('"')
    if _SHA256.fullmatch(etag) and etag != target["sha256"]:
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", "the download address names a different sha256 than the file list")
    declared = linked.get("x-linked-size", "")
    if declared.isdigit() and int(declared) != target["size"]:
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", "the download address names a different size than the file list")
    commit = linked.get("x-repo-commit", "")
    if _COMMIT.fullmatch(commit) and commit != target["revision"]:
        raise ModelPullError("ERROR_MODEL_PULL_HUB_RESPONSE", "the download address names a different commit than the one asked for")


# --- the pull -----------------------------------------------------------------------------------------------------------


def _ignore(_kind: str, _data: dict[str, Any]) -> None:
    return None


def pull_model(
    source: str,
    cfg: Settings = settings,
    *,
    name: str | None = None,
    replace: bool = False,
    actor: str = "user",
    endpoints: HubEndpoints = HF_ENDPOINTS,
    progress: Callable[[str, dict[str, Any]], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Download, verify and name one model. Blocks until done; raises ``ModelPullError`` or ``PullCancelled``."""
    report = progress or _ignore
    is_cancelled = cancelled or (lambda: False)
    parsed = parse_source(source)
    if name is not None:
        parse_ref(name)
    limit = max_pull_bytes()
    try:
        require(
            PermissionRequest("network.public_http", subject="model_download.pull", target=f"{endpoints.base}/{parsed.repo}", origin="operator"),
            cfg=cfg,
        )
    except PermissionEngineError as exc:
        raise ModelPullError("ERROR_MODEL_PULL_NOT_PERMITTED", "; ".join(exc.decision.reasons)) from exc

    target = resolve(parsed, endpoints)
    namespace, model, tag = parse_ref(name or default_name_for(target["filename"].rsplit("/", 1)[-1]))
    reference = format_ref(namespace, model, tag)
    if not replace:
        try:
            load_manifest(reference, cfg)
        except ModelStoreError as exc:
            if exc.status != "ERROR_MODEL_NOT_FOUND":
                raise
        else:
            raise ModelPullError("ERROR_MODEL_EXISTS", f"{reference} is already in the store; replace it or give another name")
    if target["size"] > limit:
        raise ModelPullError("ERROR_MODEL_PULL_TOO_LARGE", f"{target['filename']} is {target['size']} bytes; the limit is {limit} ({MAX_PULL_BYTES_ENV})")
    report("resolved", {key: target[key] for key in ("repo", "revision", "filename", "size", "sha256")} | {"ref": reference})

    digest = f"sha256:{target['sha256']}"
    audit = {"ref": reference, "repo": target["repo"], "revision": target["revision"], "filename": target["filename"], "digest": digest, "size": target["size"]}
    part, sidecar = _partial_paths(cfg, target["sha256"])
    resumed_from = 0
    try:
        # One download of a given file at a time, across the app and the command line.
        with file_lock(part):
            already = has_blob(digest, cfg)
            if not already:
                have = part.stat().st_size if part.exists() else 0
                free = shutil.disk_usage(models_dir(cfg)).free
                if free < target["size"] - min(have, target["size"]) + FREE_SPACE_MARGIN_BYTES:
                    raise ModelPullError("ERROR_MODEL_STORE_DISK_FULL", f"need {target['size'] - have} more bytes plus a safety margin, {free} free")
                record_governance_event("MODEL_PULL_STARTED", actor, audit | {"resume_bytes": have}, cfg)
                resumed_from = _download(target, part, sidecar, endpoints, report, is_cancelled)
            else:
                report("verifying", {"received_bytes": target["size"], "total_bytes": target["size"]})
            origin = {
                "kind": "huggingface", "repo": target["repo"], "revision": target["revision"],
                "filename": target["filename"].rsplit("/", 1)[-1], "path": target["filename"],
            }
            adopted = adopt_download(None if already else part, digest=digest, size=target["size"], ref=reference, origin=origin, cfg=cfg, replace=replace)
            # The file is in the store now, so anyone who was waiting on this lock finds it there and downloads
            # nothing: the lock file has no further use.
            _discard(sidecar, part.with_name(part.name + ".lock"))
    except (PullCancelled, KeyboardInterrupt) as exc:
        record_governance_event("MODEL_PULL_FAILED", actor, audit | {"reason": "CANCELLED" if isinstance(exc, PullCancelled) else "INTERRUPTED"}, cfg)
        raise
    except ModelStoreError as exc:
        record_governance_event("MODEL_PULL_FAILED", actor, audit | {"reason": exc.status}, cfg)
        if not isinstance(exc, ModelPullError):
            # The store refused the finished file (not GGUF after all, a projector, a name taken meanwhile).
            _discard(sidecar)
        raise
    record_governance_event("MODEL_PULLED", actor, audit | {"blob_reused": adopted["blob_reused"], "resumed_bytes": resumed_from}, cfg)
    return {
        "status": "MODEL_PULLED",
        "model": adopted["model"],
        "source": {key: target[key] for key in ("repo", "revision", "filename", "size", "sha256")},
        "resumed_bytes": resumed_from,
        "blob_reused": adopted["blob_reused"],
        "blobs_removed": adopted["blobs_removed"],
    }


# --- pull jobs for the API ----------------------------------------------------------------------------------------------

TERMINAL_STATES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
_KEPT_JOBS = 20
_STATE_FOR_EVENT = {"resolved": "DOWNLOADING", "resumed": "DOWNLOADING", "progress": "DOWNLOADING", "verifying": "VERIFYING"}


class PullManager:
    """Runs one pull at a time in a worker thread and keeps its progress for the API. In memory only."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel: dict[str, threading.Event] = {}

    def active(self) -> dict[str, Any] | None:
        with self._changed:
            return next((self._public(job) for job in self._jobs.values() if job["state"] not in TERMINAL_STATES), None)

    @staticmethod
    def _public(job: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in job.items() if key != "events"} | {"last_seq": len(job["events"])}

    def _event(self, job: dict[str, Any], kind: str, data: dict[str, Any]) -> None:
        with self._changed:
            job["events"].append({"seq": len(job["events"]) + 1, "type": kind, "at": utc_now(), "data": data})
            job["updated_at"] = utc_now()
            self._changed.notify_all()

    def start(
        self,
        source: str,
        cfg: Settings = settings,
        *,
        name: str | None = None,
        replace: bool = False,
        actor: str = "api",
        endpoints: HubEndpoints = HF_ENDPOINTS,
    ) -> dict[str, Any]:
        parsed = parse_source(source)
        if name is not None:
            parse_ref(name)
        with self._changed:
            if any(job["state"] not in TERMINAL_STATES for job in self._jobs.values()):
                raise ModelPullError("ERROR_MODEL_PULL_BUSY", "another pull is running; wait for it or cancel it")
            job_id = f"pull-{secrets.token_hex(6)}"
            now = utc_now()
            job: dict[str, Any] = {
                "id": job_id, "source": parsed.text, "name": name, "state": "RESOLVING", "repo": parsed.repo, "revision": None,
                "filename": None, "ref": None, "total_bytes": None, "received_bytes": 0, "resumed_bytes": 0, "error": None,
                "model": None, "created_at": now, "updated_at": now, "events": [],
            }
            self._jobs[job_id] = job
            self._cancel[job_id] = threading.Event()
            for old in [key for key, value in self._jobs.items() if value["state"] in TERMINAL_STATES][:-_KEPT_JOBS]:
                del self._jobs[old]
                self._cancel.pop(old, None)
        thread = threading.Thread(
            target=self._run, args=(job, parsed.text, cfg, name, replace, actor, endpoints), name=f"mucaro-{job_id}", daemon=True
        )
        thread.start()
        return self._public(job)

    def _run(self, job: dict[str, Any], source: str, cfg: Settings, name: str | None, replace: bool, actor: str, endpoints: HubEndpoints) -> None:
        cancel = self._cancel[job["id"]]

        last_event = {"bytes": 0, "at": time.monotonic()}

        def progress(kind: str, data: dict[str, Any]) -> None:
            with self._changed:
                if kind == "resolved":
                    job.update(repo=data["repo"], revision=data["revision"], filename=data["filename"], ref=data["ref"], total_bytes=data["size"])
                if kind == "resumed":
                    job["resumed_bytes"] = data["received_bytes"]
                if "received_bytes" in data:
                    job["received_bytes"] = data["received_bytes"]
                job["state"] = _STATE_FOR_EVENT.get(kind, job["state"])
            if kind == "progress":
                # The job always carries the latest byte count; the event list gets at most one entry per half
                # percent or per few seconds, so a download of many hours stays small in memory.
                total = data.get("total_bytes") or 1
                done = data["received_bytes"] >= total
                if not done and data["received_bytes"] - last_event["bytes"] < total / 200 and time.monotonic() - last_event["at"] < EVENT_SECONDS:
                    return
                last_event.update(bytes=data["received_bytes"], at=time.monotonic())
            self._event(job, kind, data)

        try:
            result = pull_model(source, cfg, name=name, replace=replace, actor=actor, endpoints=endpoints, progress=progress, cancelled=cancel.is_set)
        except PullCancelled:
            with self._changed:
                job["state"] = "CANCELLED"
            self._event(job, "cancelled", {"received_bytes": job["received_bytes"], "partial_kept": True})
        except ModelStoreError as exc:
            with self._changed:
                job["state"] = "FAILED"
                job["error"] = {"status": exc.status, "detail": exc.detail}
            self._event(job, "failed", dict(job["error"]))
        except Exception as exc:  # noqa: BLE001 - a worker thread must always leave its job in a terminal state
            with self._changed:
                job["state"] = "FAILED"
                job["error"] = {"status": "ERROR_MODEL_PULL_INTERNAL", "detail": type(exc).__name__}
            self._event(job, "failed", dict(job["error"]))
        else:
            with self._changed:
                job["state"] = "COMPLETED"
                job["model"] = result["model"]
                job["received_bytes"] = result["source"]["size"]
            self._event(job, "completed", {"ref": result["model"]["ref"], "digest": result["model"]["digest"], "blob_reused": result["blob_reused"]})

    def get(self, job_id: str) -> dict[str, Any]:
        with self._changed:
            job = self._jobs.get(job_id)
            if job is None:
                raise ModelPullError("ERROR_MODEL_PULL_JOB_NOT_FOUND", job_id)
            return self._public(job)

    def list(self) -> list[dict[str, Any]]:
        with self._changed:
            return [self._public(job) for job in reversed(self._jobs.values())]

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._changed:
            job = self._jobs.get(job_id)
            if job is None:
                raise ModelPullError("ERROR_MODEL_PULL_JOB_NOT_FOUND", job_id)
            if job["state"] not in TERMINAL_STATES:
                self._cancel[job_id].set()
            return self._public(job)

    def events(self, job_id: str, after_seq: int = 0) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        with self._changed:
            job = self._jobs.get(job_id)
            if job is None:
                raise ModelPullError("ERROR_MODEL_PULL_JOB_NOT_FOUND", job_id)
            return self._public(job), list(job["events"][max(after_seq, 0):])

    def wait(self, job_id: str, timeout: float = 60.0) -> dict[str, Any]:
        """Block until the job is finished or ``timeout`` passes. For tests and the command line."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while self._jobs[job_id]["state"] not in TERMINAL_STATES and time.monotonic() < deadline:
                self._changed.wait(timeout=0.1)
            return self._public(self._jobs[job_id])

    def stream(self, job_id: str, after_seq: int = 0, *, heartbeat_seconds: float = 10.0, max_seconds: float = 6 * 3600.0) -> Iterator[str]:
        """Server-sent events: replays from ``after_seq``, then follows until the pull is finished."""
        last = max(after_seq, 0)
        started = last_beat = time.monotonic()
        while True:
            job, events = self.events(job_id, last)
            for event in events:
                last = event["seq"]
                yield f"id: {event['seq']}\nevent: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if job["state"] in TERMINAL_STATES and not events:
                yield f"event: end\ndata: {json.dumps({'id': job_id, 'state': job['state'], 'last_seq': last})}\n\n"
                return
            now = time.monotonic()
            if now - started > max_seconds:
                yield f"event: timeout\ndata: {json.dumps({'id': job_id, 'last_seq': last})}\n\n"
                return
            if now - last_beat > heartbeat_seconds:
                last_beat = now
                yield ": keep-alive\n\n"
            if not events:
                with self._changed:
                    self._changed.wait(timeout=0.25)


PULLS = PullManager()
