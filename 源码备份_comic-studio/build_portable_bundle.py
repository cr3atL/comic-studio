"""Assemble the standalone Windows program from a signed migration and reviewed inputs."""
import argparse
import hashlib
from importlib import metadata
import json
from pathlib import Path
import re
import shutil
import stat
import tempfile
import zipfile

from comicstudio_version import APP_VERSION
from official_assets import MANIFEST, checked_bytes, read_manifest
from portable_update import LAUNCHER, asset_names, safe_path
from release_assets import FIRST_RUN, ROOT, release_notes, verify_bundle

TOOL_MANIFEST = Path(__file__).with_name("portable_tools.sha256")
PIPER_DLLS = {
    f"tools/piper/{dll}": f"tools/lama_worker/{dll}"
    for dll in ("msvcp140.dll", "VCRUNTIME140.dll", "vcruntime140_1.dll")
}
REQUIRED_TOOLS = {
    *PIPER_DLLS.values(),
    "tools/lama_worker/lama_worker.exe", "tools/lama_worker/torch/lib/torch_cpu.dll",
    "tools/lama_worker/python38.dll", "tools/lama_worker/base_library.zip",
    "tools/lama_worker/cv2/cv2.pyd", "tools/lama_model/big-lama.pt",
    "tools/realesrgan/realesrgan-ncnn-vulkan.exe", "tools/realesrgan/models/realesrgan-x4plus-anime.bin",
    "tools/piper/piper.exe", "tools/piper/models/zh_CN-huayan-medium.onnx",
    "tools/piper/models/zh_CN-huayan-medium.onnx.json", "tools/piper/espeak-ng-data/phontab",
    "tools/fonts/zh-hans.ttf", "tools/ffmpeg/ffmpeg.exe", "tools/ffmpeg/ffprobe.exe",
}


def tool_files(manifest):
    # 只允许已核对过的运行文件，不能把整个 tools/ 连同用户模型和缓存一起打包。
    files = {}
    seen = {name.casefold() for name in PIPER_DLLS}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if (not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not name.startswith("tools/") or name.casefold() in seen
                or any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in name.split("/"))
                or any(c in name for c in '\\:<>"|?*')):
            raise ValueError(f"无效或重复的工具清单项：{name}")
        seen.add(name.casefold())
        files[name] = digest
    missing = REQUIRED_TOOLS.difference(files)
    if missing:
        raise ValueError("便携包缺少必备组件：" + "、".join(sorted(missing)))
    return files


def add_tools(archive, root, manifest=TOOL_MANIFEST):
    files = tool_files(manifest)
    # Piper 子进程在自己的目录查找 VC 运行库，复用已核验的 LaMa 依赖。
    for member in (*files, *PIPER_DLLS):
        source = PIPER_DLLS.get(member, member)
        path = safe_path(root / source)
        actual = hashlib.sha256()
        with path.open("rb") as src, archive.open(member, "w") as dest:
            while chunk := src.read(1024 * 1024):
                actual.update(chunk)
                dest.write(chunk)
        if actual.hexdigest() != files[source]:
            raise ValueError(f"便携组件 SHA-256 不匹配：{source}")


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
            add_tools(archive, ROOT)
            for member in ("assets/jianying_templates.json", "assets/official_assets.json", "CHANGELOG.md"):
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
