"""Assemble the standalone Windows program from a signed migration and reviewed inputs."""
import argparse
from importlib import metadata
import json
from pathlib import Path
import shutil
import stat
import tempfile
import zipfile

from comicstudio_version import APP_VERSION
from official_assets import MANIFEST, checked_bytes, read_manifest
from portable_update import LAUNCHER, asset_names, safe_path
from release_assets import FIRST_RUN, ROOT, release_notes, verify_bundle


def add_licenses(archive):
    opencv = next((dist.metadata["Name"] for dist in metadata.distributions()
                   if dist.metadata["Name"].lower() in {"opencv-python", "opencv-python-headless"}), None)
    if opencv is None:
        raise ValueError("构建环境需要与便携运行时匹配的 OpenCV 安装包。")
    for name in ("PyQt6", "PyQt6-Qt6", "PyQt6-WebEngine", "PyQt6-WebEngine-Qt6",
                 "PyQt6-sip", "Pillow", opencv, "edge-tts", "aiohttp"):
        distribution = metadata.distribution(name)
        for member in distribution.files or ():
            if member.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
                archive.write(distribution.locate_file(member), f"licenses/{name}/{member.as_posix()}")


def build(releases, public_key, commit, output):
    from Crypto.PublicKey import RSA

    names = asset_names(APP_VERSION)
    verify_bundle(releases, RSA.import_key(public_key.read_bytes()), APP_VERSION, release_notes(), commit)
    signed = json.loads((releases / names[1]).read_bytes())
    components = set(signed["files"]) | {LAUNCHER, FIRST_RUN, FIRST_RUN + ".sig"}
    assets = read_manifest(MANIFEST)
    if assets["version"] != APP_VERSION:
        raise ValueError("官方素材清单与程序版本不符。")
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / output.name
        with zipfile.ZipFile(staged, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            with zipfile.ZipFile(releases / names[3]) as migration:
                for member in sorted(components):
                    with migration.open(member) as source, archive.open(member, "w") as target:
                        shutil.copyfileobj(source, target)

            # Scope the runtime to the release's frozen interpreter. All other sources
            # below are individually named or checked against the official asset manifest.
            runtime = safe_path(ROOT / "_internal")
            for path in sorted(runtime.rglob("*")):
                if "__pycache__" in path.parts:
                    continue
                safe_path(path)
                member = path.relative_to(ROOT).as_posix()
                if stat.S_ISREG(path.stat().st_mode) and member not in components:
                    archive.write(path, member)
            for entries in assets["packs"].values():
                for entry in entries:
                    data = checked_bytes(ROOT, entry)
                    if entry["path"] not in components:
                        archive.writestr(entry["path"], data)
            for member in ("assets/jianying_templates.json", "assets/official_assets.json",
                           "tools/ffmpeg/ffmpeg.exe", "tools/ffmpeg/ffprobe.exe", "CHANGELOG.md"):
                if member not in components:
                    archive.write(safe_path(ROOT / member), member)
            add_licenses(archive)
            archive.writestr("tools/ffmpeg/SOURCE.txt",
                             "FFmpeg Windows essentials build: https://www.gyan.dev/ffmpeg/builds/\n"
                             "FFmpeg source: https://git.ffmpeg.org/ffmpeg.git\n"
                             "Build scripts: https://github.com/GyanD/codexffmpeg\n"
                             "License: GNU GPL v3 or later (see licenses/PyQt6/ for GPL v3 text).\n")
        with zipfile.ZipFile(staged) as archive:
            members = archive.namelist()
            if len(members) != len(set(name.casefold() for name in members)) or archive.testzip():
                raise ValueError("便携包包含重复路径或损坏文件。")
        staged.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_dir", type=Path)
    parser.add_argument("--public-key", type=Path, default=Path(__file__).with_name("release_public_key.pem"))
    parser.add_argument("--commit", required=True, help="Source commit recorded in the signed manifest")
    args = parser.parse_args()
    build(args.release_dir, args.public_key, args.commit,
          args.release_dir / f"ComicStudio-{APP_VERSION}-windows-x64-portable.zip")
