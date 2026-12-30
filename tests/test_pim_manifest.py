"""随包 PIM 资源白名单、摘要与发布包校验（目录模式与压缩包模式一致）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPT = ROOT / "scripts" / "pim_manifest.py"
PREFIX = "guguwebui/PIM/"
MANIFEST = "guguwebui/services/pim_bundle.json"


def _run(*args, cwd):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPT), *args],
        cwd=cwd, capture_output=True, encoding="utf-8", timeout=30,
    )


def _resources():
    manifest = json.loads((SRC / MANIFEST).read_text(encoding="utf8"))
    names = set(manifest) | {"__init__.py", "pim_helper/connections.py", "pim_helper/gateway.py"}
    return names


def _package_files():
    files = {}
    for name in _resources():
        files[PREFIX + name] = (SRC / "guguwebui" / "PIM" / name).read_bytes()
    files[MANIFEST] = (SRC / MANIFEST).read_bytes()
    files["guguwebui/services/pim_bootstrap.py"] = (
        SRC / "guguwebui" / "services" / "pim_bootstrap.py").read_bytes()
    files["guguwebui/static/index.html"] = b"<!doctype html><title>webui</title>"
    return files


def _write_package(path, files):
    with ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def test_directory_resources_match_manifest_and_whitelist(tmp_path):
    result = _run(cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    manifest = json.loads((SRC / MANIFEST).read_text(encoding="utf8"))
    assert "pim_helper/legacy.py" not in manifest
    assert "pim_helper/repositories.py" in manifest
    for name in manifest:
        assert (SRC / "guguwebui" / "PIM" / name).is_file()
    assert not list((SRC / "guguwebui" / "PIM").rglob("*.mcdr"))


def test_package_mode_accepts_whitelisted_bundle(tmp_path):
    package = _write_package(tmp_path / "webui.mcdr", _package_files())
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_package_mode_accepts_dot_prefixed_entries(tmp_path):
    files = {"./" + name: data for name, data in _package_files().items()}
    package = _write_package(tmp_path / "dot.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_package_mode_rejects_dot_prefixed_duplicate(tmp_path):
    files = _package_files()
    files["./" + MANIFEST] = files[MANIFEST]
    package = _write_package(tmp_path / "dup.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0
    assert "Duplicate entry" in result.stdout + result.stderr


@pytest.mark.parametrize("legacy", [
    "guguwebui/PIM_legacy/__init__.py",
    "guguwebui/PIM_legacy/pim_helper/installer.py",
    "guguwebui/PIM_legacy/",
    "guguwebui/PIM_legacy.py",
    "guguwebui/pim_legacy/__init__.py",
    "./guguwebui/PIM_legacy/__init__.py",
    "guguwebui/PIM/PIM_legacy/pim_helper/__init__.py",
])
def test_package_mode_rejects_legacy_implementation(tmp_path, legacy):
    files = _package_files()
    files[legacy] = b"" if legacy.endswith("/") else b"legacy"
    package = _write_package(tmp_path / "legacy.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert "legacy" in output.lower()
    assert "must not be shipped" in output


@pytest.mark.parametrize("extra", [
    "guguwebui/PIM/pim_helper/credentials.json",
    "guguwebui/PIM/pim_helper/cache/state.json",
    "guguwebui/PIM/tests/test_leak.py",
    "guguwebui/PIM/frontend/src/App.tsx",
    "guguwebui/PIM/user_db.sqlite3",
    "guguwebui/PIM/pim_helper/config.json",
])
def test_package_mode_rejects_extra_pim_resources(tmp_path, extra):
    files = _package_files()
    files[extra] = b"not allowed"
    package = _write_package(tmp_path / "bad.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0
    assert "whitelist mismatch" in result.stdout + result.stderr


def test_package_mode_rejects_second_pim_artifact(tmp_path):
    files = _package_files()
    files["build/pim_helper.mcdr"] = b"PK\x03\x04"
    package = _write_package(tmp_path / "bad.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0
    assert "second PIM artifact" in result.stdout + result.stderr

    files = _package_files()
    files["pim_helper/__init__.py"] = b"# stray copy"
    package = _write_package(tmp_path / "stray.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0
    assert "guguwebui/PIM/" in result.stdout + result.stderr


def test_package_mode_rejects_missing_or_tampered_resources(tmp_path):
    files = _package_files()
    del files["guguwebui/PIM/pim_helper/repositories.py"]
    package = _write_package(tmp_path / "missing.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0

    files = _package_files()
    files["guguwebui/PIM/pim_helper/service.py"] += b"\n# tampered\n"
    package = _write_package(tmp_path / "tampered.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0
    assert "digest mismatch" in result.stdout + result.stderr

    files = _package_files()
    del files["guguwebui/static/index.html"]
    package = _write_package(tmp_path / "no-static.mcdr", files)
    result = _run("--check-package", str(package), cwd=tmp_path)
    assert result.returncode != 0
