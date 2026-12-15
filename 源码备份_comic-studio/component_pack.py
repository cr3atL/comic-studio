"""Build only a changed, reviewed component from a local portable source tree."""
import argparse
from io import BytesIO
import os
from pathlib import Path
import tempfile
import zipfile

from engines.tool_packages import (
    FFMPEG_NOTICE, GROUPS, PIPER_DLLS, component_digest, component_files, copy_checked,
)
from engines.tool_health import read_tool_manifest
from portable_update import safe_path


def build_component(root, group, output, *, previous=None):
    files = component_files(group, read_tool_manifest())
    digest = component_digest(files)
    if previous is not None and component_files(group, read_tool_manifest(previous)) == files:
        return None
    output = safe_path(output)
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"ComicStudio-{group}-{digest[:20]}.zip"
    if target.exists():
        raise FileExistsError(f"组件包已存在：{target.name}")
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        package = Path(tmp) / target.name
        with zipfile.ZipFile(package, "x") as archive:
            for name, sha in sorted(files.items()):
                item = zipfile.ZipInfo(name)
                item.compress_type = zipfile.ZIP_DEFLATED
                if name == "tools/ffmpeg/SOURCE.txt":
                    source = BytesIO(FFMPEG_NOTICE)
                else:
                    source = safe_path(Path(root) / PIPER_DLLS.get(name, name)).open("rb")
                with source, archive.open(item, "w") as destination:
                    copy_checked(source, destination, name, sha)
        # Same-volume hard link provides an atomic create without clobbering another build.
        os.link(package, target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="包含 tools 的已核验便携目录")
    parser.add_argument("output", type=Path)
    parser.add_argument("group", choices=(*GROUPS, "all"))
    parser.add_argument("--previous", type=Path, help="上一版本的 portable_tools.sha256，跳过未变的组件")
    args = parser.parse_args()
    for group in GROUPS if args.group == "all" else [args.group]:
        path = build_component(args.root, group, args.output, previous=args.previous)
        print(path if path else f"{group} 清单未变，跳过")


if __name__ == "__main__":
    main()
