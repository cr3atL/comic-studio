"""Build and verify the optional official asset packs using only Python's standard library."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "assets" / "official_assets.json"
LF_TEXT = {"assets/commercial_assets.json", "assets/素材授权说明.md", "assets/ocr_models/来源.md"}


def read_manifest(path):
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", manifest["version"]):
        raise ValueError("Invalid asset version")
    if set(manifest["packs"]) != {"media", "ocr"}:
        raise ValueError("Expected media and OCR packs")
    seen = set()
    for entries in manifest["packs"].values():
        for entry in entries:
            name = entry["path"]
            parts = name.split("/")
            if (len(parts) < 2 or parts[0] != "assets"
                    or any(part in {"", ".", ".."} or PureWindowsPath(part).is_reserved()
                           or part.endswith((" ", ".")) for part in parts)
                    or any(c in name for c in '\\:<>"|?*')
                    or name.casefold() in seen):
                raise ValueError(f"Invalid or duplicate asset path: {name}")
            seen.add(name.casefold())
            if entry["size"] <= 0 or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
                raise ValueError(f"Invalid size or SHA-256: {name}")
    return manifest


def checked_bytes(root, entry):
    path = root
    for part in PurePosixPath(entry["path"]).parts:
        path = path / part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Linked asset path: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    max_size = entry["size"] * (2 if entry["path"] in LF_TEXT else 1)
    if not entry["size"] <= info.st_size <= max_size:
        raise ValueError(f"Size mismatch: {entry['path']}")
    data = path.read_bytes()
    if entry["path"] in LF_TEXT:
        data = data.replace(b"\r\n", b"\n")
    if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError(f"Size or SHA-256 mismatch: {entry['path']}")
    return data


def verify_archive(path, entries, archive_info=None):
    if archive_info is not None:
        with path.open("rb") as stream:
            if (path.stat().st_size != archive_info["size"]
                    or hashlib.file_digest(stream, "sha256").hexdigest() != archive_info["sha256"]):
                raise ValueError(f"Archive size or SHA-256 mismatch: {path}")
    expected = {entry["path"]: entry for entry in entries}
    with zipfile.ZipFile(path) as archive:
        if sorted(archive.namelist()) != sorted(expected):
            raise ValueError(f"Missing, extra or duplicate files: {path}")
        for info in archive.infolist():
            entry = expected[info.filename]
            if (info.file_size != entry["size"] or not stat.S_ISREG(info.external_attr >> 16)
                    or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError(f"Unexpected entry type or size: {info.filename}")
            with archive.open(info) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != entry["sha256"]:
                    raise ValueError(f"SHA-256 mismatch: {info.filename}")


def build_archive(root, target, entries, archive_info=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as temp:
        staging = Path(temp.name)
    try:
        with zipfile.ZipFile(staging, "w") as archive:
            for entry in sorted(entries, key=lambda item: item["path"]):
                # The default ZipInfo timestamp is 1980-01-01. STORED is independent of zlib.
                info = zipfile.ZipInfo(entry["path"])
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                archive.writestr(info, checked_bytes(root, entry))
        verify_archive(staging, entries, archive_info)
        os.replace(staging, target)
    finally:
        staging.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="Check local files against the manifest")
    check.add_argument("--source-only", action="store_true", help="Check only files delivered with the source")
    build = commands.add_parser("build", help="Build deterministic ZIP files from verified inputs")
    verify = commands.add_parser("verify", help="Verify ZIP members without extracting files")
    for command in (check, build, verify):
        command.add_argument("--pack", choices=("media", "ocr"), help="Select one pack (default: both)")
    for command in (build, verify):
        command.add_argument("--output-dir", type=Path, help="Directory containing the ZIP files")
    args = parser.parse_args()
    manifest = read_manifest(MANIFEST)
    version = manifest["version"]
    for pack, entries in manifest["packs"].items():
        if args.pack and args.pack != pack:
            continue
        if args.command == "check":
            if args.source_only:
                entries = [e for e in entries if not e["path"].endswith((".mov", ".onnx"))]
            for entry in entries:
                checked_bytes(ROOT, entry)
            print(f"{pack}: {len(entries)} files OK")
        else:
            directory = args.output_dir or ROOT / "release-assets" / f"v{version}"
            target = directory / f"comicstudio-{pack}-v{version}.zip"
            archive_info = manifest["archives"][pack]
            if args.command == "build":
                build_archive(ROOT, target, entries, archive_info)
            else:
                verify_archive(target, entries, archive_info)
            print(f"{target.name}  {archive_info['size']} bytes  {archive_info['sha256']}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        sys.exit(str(exc))
