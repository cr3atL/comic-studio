"""Assemble the standalone Windows program from a signed migration and reviewed inputs."""
import argparse
import hashlib
from importlib import metadata
import json
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

from comicstudio_version import APP_VERSION
from official_assets import MANIFEST, checked_bytes, read_manifest
from portable_update import CATALOGS, LAUNCHER, asset_names, safe_path
from release_assets import (FIRST_RUN, ROOT, check_zip_entries, metadata as file_metadata,
                            publish_files, release_notes, verify_bundle)
from engines.tool_packages import FFMPEG_NOTICE, PIPER_DLLS
from runtime_inventory import GUIDES, add_runtime, copy_reviewed, runtime_files, valid_member

TOOL_MANIFEST = Path(__file__).with_name("portable_tools.sha256")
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
    for line in safe_path(manifest).read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if (not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not name.startswith("tools/") or name.casefold() in seen or not valid_member(name)):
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
        copy_reviewed(archive, root / source, member, files[source])


def add_licenses(archive, reviewed):
    remaining = {name for name in reviewed if name.startswith("licenses/")}
    for name in ("PyQt6", "PyQt6-Qt6", "PyQt6-WebEngine", "PyQt6-WebEngine-Qt6",
                 "PyQt6-sip", "Pillow", "opencv-python-headless", "edge-tts", "aiohttp"):
        distribution = metadata.distribution(name)
        for member in distribution.files or ():
            if member.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")):
                target = f"licenses/{name}/{member.as_posix()}"
                if target not in remaining:
                    raise ValueError(f"未审核或重复的依赖许可证：{target}")
                remaining.remove(target)
                copy_reviewed(archive, distribution.locate_file(member), target, reviewed[target])
    if remaining:
        raise ValueError(f"缺少依赖许可证：{min(remaining)}")


def add_base_files(archive, assets, components, runtime_root=ROOT):
    """Use the same inputs and allowlists for the real ZIP and the patch inventory."""
    reviewed = runtime_files()
    add_runtime(archive, runtime_root, components, reviewed)
    for entries in assets["packs"].values():
        for entry in entries:
            # Only untracked model and video binaries may come from a separate build input.
            name = entry["path"]
            source = runtime_root if name.endswith((".mov", ".onnx")) else ROOT
            data = checked_bytes(source, entry)
            if name not in components:
                archive.writestr(name, data)
    add_tools(archive, runtime_root)
    for member in ("assets/jianying_templates.json", "assets/official_assets.json", "CHANGELOG.md"):
        if member not in components:
            archive.write(safe_path(ROOT / member), member)
    add_licenses(archive, reviewed)
    archive.writestr("tools/ffmpeg/SOURCE.txt", FFMPEG_NOTICE)


def check_signed_inputs(files):
    """Signed runtime overlays still need review. The three guides always come from Git."""
    reviewed = runtime_files()
    for name in GUIDES:
        source = safe_path(ROOT / "docs" / "writing" / Path(name).name)
        if files.get(name) != file_metadata(source):
            raise ValueError(f"签名包中的写作指南与本次源码不一致：{name}")
    for name, info in files.items():
        if name.startswith("_internal/") and name not in GUIDES:
            if name not in reviewed or info.get("sha256") != reviewed[name]:
                raise ValueError(f"签名包中的运行库与审核清单不一致：{name}")
        if name in CATALOGS and info != file_metadata(safe_path(ROOT / name)):
            raise ValueError(f"签名包中的素材目录与本次源码不一致：{name}")


def _archived_metadata(archive, name):
    with archive.open(name) as stream:
        return {"size": archive.getinfo(name).file_size,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def verify_program_contents(bundle, migration, update, files):
    """Compare bytes in the three archives, including launcher and signed first-run receipt."""
    check_zip_entries(bundle)
    check_zip_entries(migration)
    full = set(bundle.namelist())
    core = set(migration.namelist())
    if update is not None:
        check_zip_entries(update)
        expected = set(files)
        if (core != expected | {LAUNCHER, FIRST_RUN, FIRST_RUN + ".sig"}
                or set(update.namelist()) != expected):
            raise ValueError("迁移包或增量包文件集合与签名清单不一致。")
    for name in sorted(core):
        actual = _archived_metadata(bundle, name) if name in full else None
        if actual != _archived_metadata(migration, name):
            raise ValueError(f"完整包与迁移包不一致：{name}")
        if update is not None and name in files:
            if actual != files[name] or _archived_metadata(update, name) != files[name]:
                raise ValueError(f"增量包、完整包与签名清单不一致：{name}")
    return core


def build(releases, public_key, commit, output, runtime_root=ROOT):
    from Crypto.PublicKey import RSA

    output = safe_path(output)
    names = asset_names(APP_VERSION)
    verify_bundle(releases, RSA.import_key(public_key.read_bytes()), APP_VERSION, release_notes(), commit)
    signed = json.loads((releases / names[1]).read_bytes())
    check_signed_inputs(signed["files"])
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

            add_base_files(archive, assets, components, runtime_root)
        with zipfile.ZipFile(staged) as archive, zipfile.ZipFile(releases / names[3]) as migration, \
                zipfile.ZipFile(releases / names[0]) as update:
            verify_program_contents(archive, migration, update, signed["files"])
            if archive.testzip():
                raise ValueError("便携包包含损坏文件。")
        publish_files(staged.parent, output.parent, [output.name])


if __name__ == "__main__":
    from build_environment import verify_environment

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_dir", type=Path)
    parser.add_argument("--public-key", type=Path, default=Path(__file__).with_name("release_public_key.pem"))
    parser.add_argument("--commit", required=True, help="Source commit recorded in the signed manifest")
    parser.add_argument("--runtime-root", type=Path, default=ROOT)
    args = parser.parse_args()
    verify_environment()
    build(args.release_dir, args.public_key, args.commit,
          args.release_dir / f"ComicStudio-{APP_VERSION}-windows-x64-portable.zip", args.runtime_root.absolute())
