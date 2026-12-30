"""维护 WebUI 随包 PIM 摘要。修改外部资源后运行 python -I scripts/pim_manifest.py --update。"""

import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1] / "src"
MANIFEST = "guguwebui/services/pim_bundle.json"
PREFIX = "guguwebui/PIM/"
FILES = ("mcdreforged.plugin.json", "pim_helper/__init__.py", "pim_helper/contract.py",
         "pim_helper/inventory.py", "pim_helper/solver.py", "pim_helper/plans.py",
         "pim_helper/tasks.py", "pim_helper/executor.py", "pim_helper/provenance.py",
         "pim_helper/bindings.py", "pim_helper/state_db.py",
         "pim_helper/service.py", "pim_helper/catalogue.py",
         "pim_helper/repositories.py", "pim_helper/transport.py",
         "pim_helper/github_releases.py", "pim_helper/commands.py",
         "pim_helper/locales.py")
WEBUI_FILES = ("__init__.py", "pim_helper/connections.py", "pim_helper/gateway.py")
RESOURCES = FILES + WEBUI_FILES


def _normalized(data):
    return data.replace(b"\r\n", b"\n")


def check(read, update=False):
    manifest = json.loads(read(MANIFEST))
    hashes = {}
    for name in FILES:
        data = _normalized(read(PREFIX + name))
        hashes[name] = hashlib.sha256(data).hexdigest()
    if update:
        (ROOT / MANIFEST).write_text(json.dumps(hashes, indent=2) + "\n", encoding="utf-8")
    elif hashes != manifest:
        raise SystemExit("PIM resource digest mismatch; verify the changes before updating the manifest")


def check_directory():
    root = ROOT / "guguwebui" / "PIM"
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*")
              if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"}
    expected = set(RESOURCES)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise SystemExit(f"PIM resource whitelist mismatch: missing={missing} extra={extra}")


def _normalize_entry(name):
    while name.startswith("./"):
        name = name[2:]
    return name


def _is_legacy_entry(name):
    parts = [part for part in name.replace("\\", "/").split("/") if part not in ("", ".")]
    return any(part.lower().startswith("pim_legacy") for part in parts)


def check_package(path):
    with ZipFile(path) as archive:
        entries = {}
        for raw in archive.namelist():
            name = _normalize_entry(raw)
            if name in entries:
                raise SystemExit("Duplicate entry in WebUI package")
            entries[name] = raw
        legacy = sorted(name for name in entries if _is_legacy_entry(name))
        if legacy:
            raise SystemExit(
                "Legacy PIM implementation (PIM_legacy) must not be shipped: "
                + ", ".join(legacy[:3]))
        names = [name for name in entries if not name.endswith("/")]
        required = [MANIFEST, *(PREFIX + name for name in RESOURCES),
                    "guguwebui/services/pim_bootstrap.py", "guguwebui/static/index.html"]
        if any(name not in entries for name in required):
            raise SystemExit("Missing or duplicate WebUI/PIM package entry")
        actual = {name[len(PREFIX):] for name in names if name.startswith(PREFIX)}
        expected = set(RESOURCES)
        if actual != expected:
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            raise SystemExit(f"PIM package whitelist mismatch: missing={missing} extra={extra}")
        if any(Path(name).name == "pim_helper.mcdr" for name in names):
            raise SystemExit("Do not ship a second PIM artifact")
        if any("pim_helper" in Path(name).parts and not name.startswith(PREFIX + "pim_helper/")
               for name in names):
            raise SystemExit("PIM resources must stay under guguwebui/PIM/")
        check(lambda name: archive.read(entries[name]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--update", action="store_true")
    mode.add_argument("--check-package", type=Path)
    args = parser.parse_args()
    if args.check_package:
        check_package(args.check_package)
    else:
        check_directory()
        check(lambda name: (ROOT / name).read_bytes(), args.update)
