"""The pinned engine source: manifest validation and verified install. No network and no engine is run."""
from __future__ import annotations

import hashlib
import io
import json
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from backend.app import engine_source
from backend.app.config import Settings
from backend.app.engine_source import (
    ENGINE_RECEIPT_NAME,
    EngineSourceError,
    fetch_pinned_file,
    host_target,
    install_engine,
    load_engine_manifest,
    materialize_engine,
    verify_installed_engine,
)

ROOT = Path(__file__).resolve().parents[2]
FILES = {"llama-server": b"#!/bin/sh\necho engine\n", "libengine.so.1.2.3": b"\x7fELF-library", "LICENSE": b"MIT License\n"}
INSTALL = {"llama-server": "llama-server", "libengine.so.1.2.3": "libengine.so.1", "LICENSE": "LICENSE.llama-cpp"}


def _cfg(root: Path, channel: str = "local") -> Settings:
    base = Settings(
        project_root=root,
        data_dir=root / "data",
        input_dir=root / "data" / "input",
        processed_dir=root / "data" / "processed",
        export_dir=root / "data" / "exports",
        index_dir=root / "data" / "indexes",
        sqlite_path=root / "data" / "processed" / "test.sqlite3",
        default_model_provider="mock",
        default_model_name="mock",
    )
    return replace(base, distribution_channel=channel)


def _archive(path: Path, *, files: dict[str, bytes] = FILES, extra: list[tarfile.TarInfo] | None = None) -> Path:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"eng-1/{name}")
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
        for info in extra or []:
            archive.addfile(info)
    return path


def _manifest(tmp_path: Path, archive: Path, **changes: object) -> Path:
    target = {
        "platform": "linux",
        "machine": "x86_64",
        "asset_name": archive.name,
        "url": f"https://github.com/example/engine/releases/download/1/{archive.name}",
        "bytes": archive.stat().st_size,
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "archive_root": "eng-1",
        "archive_policy": {"max_members": 10, "max_regular_bytes": 10_000},
        "members": [
            {"source": name, "install": INSTALL[name], "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "executable": name != "LICENSE"}
            for name, data in FILES.items()
        ],
    }
    target.update(changes)
    manifest = {
        "schema_version": "mucaro-engine-source/1.0",
        "id": "llama-cpp",
        "tool": "llama-server",
        "project": "example/engine",
        "release": "1",
        "license": {"spdx": "MIT", "copyright": "Copyright (c) example", "installed_as": "LICENSE.llama-cpp"},
        "targets": {"linux-x64": target},
    }
    path = tmp_path / "engine.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_repository_manifest_is_valid_and_pins_both_targets() -> None:
    manifest = load_engine_manifest()
    assert set(manifest["targets"]) == {"linux-x64", "macos-arm64"}
    assert manifest["license"]["spdx"] == "MIT"
    for target in manifest["targets"].values():
        assert target["url"].endswith(target["asset_name"])
        assert f"/{manifest['release']}/" in target["url"]
        installs = [member["install"] for member in target["members"]]
        assert "llama-server" in installs and "LICENSE.llama-cpp" in installs
    assert manifest["test_model"]["bytes"] > 1_000_000  # too large to commit; fetched for certification only


def test_no_engine_binary_is_tracked_in_the_repository() -> None:
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/runtime/" in ignore


def test_install_writes_only_pinned_members_under_their_loader_names(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "engine.tar.gz", files={**FILES, "llama-cli": b"not wanted"})
    manifest = load_engine_manifest(_manifest(tmp_path, archive))
    destination = tmp_path / "bin"
    receipt = install_engine(archive, manifest, "linux-x64", destination)
    assert sorted(path.name for path in destination.iterdir()) == sorted([*INSTALL.values(), ENGINE_RECEIPT_NAME])
    assert (destination / "llama-server").stat().st_mode & 0o111
    assert not (destination / "LICENSE.llama-cpp").stat().st_mode & 0o111
    assert receipt["source"]["sha256"] == manifest["targets"]["linux-x64"]["sha256"]
    assert verify_installed_engine(destination, manifest, "linux-x64")["status"] == "ENGINE_INSTALL_VERIFIED"
    (destination / "libengine.so.1").write_bytes(b"tampered")
    with pytest.raises(EngineSourceError) as caught:
        verify_installed_engine(destination, manifest, "linux-x64")
    assert caught.value.status == "ERROR_ENGINE_INSTALL_MISMATCH"


def test_archive_with_wrong_digest_is_refused_before_anything_is_installed(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "engine.tar.gz")
    manifest = load_engine_manifest(_manifest(tmp_path, archive, sha256="0" * 64))
    with pytest.raises(EngineSourceError) as caught:
        install_engine(archive, manifest, "linux-x64", tmp_path / "bin")
    assert caught.value.status == "ERROR_ENGINE_SOURCE_HASH"
    assert not (tmp_path / "bin").exists()


def test_changed_member_is_refused_and_leaves_the_destination_empty(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "engine.tar.gz")
    path = _manifest(tmp_path, archive)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["targets"]["linux-x64"]["members"][1]["sha256"] = "1" * 64
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(EngineSourceError) as caught:
        install_engine(archive, load_engine_manifest(path), "linux-x64", tmp_path / "bin")
    assert caught.value.status == "ERROR_ENGINE_SOURCE_MEMBER"
    assert list((tmp_path / "bin").iterdir()) == []


def test_link_in_place_of_a_pinned_member_is_refused(tmp_path: Path) -> None:
    link = tarfile.TarInfo("eng-1/llama-server")
    link.type = tarfile.SYMTYPE
    link.linkname = "/bin/sh"
    files = {name: data for name, data in FILES.items() if name != "llama-server"}
    archive = _archive(tmp_path / "engine.tar.gz", files=files, extra=[link])
    manifest = load_engine_manifest(_manifest(tmp_path, archive))
    with pytest.raises(EngineSourceError) as caught:
        install_engine(archive, manifest, "linux-x64", tmp_path / "bin")
    assert caught.value.status == "ERROR_ENGINE_SOURCE_MEMBER"


def test_members_outside_the_archive_root_are_never_written(tmp_path: Path) -> None:
    escape = tarfile.TarInfo("eng-1/../../escaped")
    escape.size = 0
    archive = _archive(tmp_path / "engine.tar.gz", extra=[escape])
    manifest = load_engine_manifest(_manifest(tmp_path, archive))
    install_engine(archive, manifest, "linux-x64", tmp_path / "out" / "bin")
    assert not (tmp_path / "escaped").exists() and not (tmp_path / "out" / "escaped").exists()


def test_archive_over_its_policy_is_refused(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "engine.tar.gz", files={**FILES, "padding": b"x" * 20_000})
    manifest = load_engine_manifest(_manifest(tmp_path, archive))
    with pytest.raises(EngineSourceError) as caught:
        install_engine(archive, manifest, "linux-x64", tmp_path / "bin")
    assert caught.value.status == "ERROR_ENGINE_SOURCE_ARCHIVE"


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "http://github.com/example/engine.tar.gz"},
        {"url": "https://downloads.example.com/engine.tar.gz"},
        {"sha256": "ABC"},
        {"bytes": 0},
        {"archive_root": "../eng"},
        {"members": []},
        {"members": [{"source": "llama-server", "install": "../llama-server", "bytes": 1, "sha256": "0" * 64, "executable": True}]},
    ],
)
def test_defective_manifest_is_refused(tmp_path: Path, changes: dict[str, object]) -> None:
    archive = _archive(tmp_path / "engine.tar.gz")
    with pytest.raises(EngineSourceError) as caught:
        load_engine_manifest(_manifest(tmp_path, archive, **changes))
    assert caught.value.status == "ERROR_ENGINE_SOURCE_MANIFEST"


def test_unknown_target_is_refused(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "engine.tar.gz")
    with pytest.raises(EngineSourceError) as caught:
        materialize_engine(manifest_path=_manifest(tmp_path, archive), target="windows-x64", destination=tmp_path / "bin", archive=archive)
    assert caught.value.status == "ERROR_ENGINE_SOURCE_TARGET"
    assert host_target() in {None, "linux-x64", "macos-arm64"}


def test_materialize_from_a_local_archive_needs_no_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no download expected")

    monkeypatch.setattr(engine_source.urllib.request, "urlopen", refuse)
    archive = _archive(tmp_path / "engine.tar.gz")
    result = materialize_engine(manifest_path=_manifest(tmp_path, archive), target="linux-x64", destination=tmp_path / "bin", archive=archive)
    assert result["status"] == "ENGINE_INSTALLED" and result["member_count"] == 3


class _Response(io.BytesIO):
    def geturl(self) -> str:
        return "https://objects.example.com/engine.tar.gz"


def test_download_is_verified_and_an_oversized_or_wrong_body_is_discarded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = b"pinned-bytes"
    spec = {"url": "https://github.com/example/file", "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(engine_source.urllib.request, "urlopen", lambda *_a, **_k: _Response(body))
    assert fetch_pinned_file(spec, tmp_path / "ok" / "file", subject="test", cfg=cfg).read_bytes() == body
    for served, status in ((body + b"!", "ERROR_ENGINE_SOURCE_SIZE"), (b"other-bytes!", "ERROR_ENGINE_SOURCE_HASH"), (b"short", "ERROR_ENGINE_SOURCE_SIZE")):
        monkeypatch.setattr(engine_source.urllib.request, "urlopen", lambda *_a, _served=served, **_k: _Response(_served))
        with pytest.raises(EngineSourceError) as caught:
            fetch_pinned_file(spec, tmp_path / "bad" / "file", subject="test", cfg=cfg)
        assert caught.value.status == status
        assert list((tmp_path / "bad").iterdir()) == []


def test_download_is_refused_before_any_request_when_permission_is_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no download expected")

    monkeypatch.setattr(engine_source.urllib.request, "urlopen", refuse)
    spec = {"url": "https://github.com/example/file", "bytes": 1, "sha256": "0" * 64}
    with pytest.raises(EngineSourceError) as caught:
        fetch_pinned_file(spec, tmp_path / "file", subject=" ", cfg=_cfg(tmp_path))
    assert caught.value.status == "ERROR_ENGINE_SOURCE_NOT_PERMITTED"
