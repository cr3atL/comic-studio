"""Build signed Windows update and first-migration assets. Requires PyCryptodome."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import tempfile
import zipfile

from comicstudio_version import APP_VERSION
from portable_update import (APP, LAUNCHER, MAX_MANIFEST, PLATFORM, REPO, asset_names, digest,
                             managed, safe_path, version_key)

ROOT = Path(__file__).resolve().parents[1]
FIRST_RUN = "ComicStudio-first-run.json"
MAX_ASSET = (1 << 31) - 1
MAX_SIGNATURE = 2048  # Existing clients limit the detached signature download.
MAX_UNPACKED = 8 << 30


def release_notes():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sections = re.split(r"(?m)^## ", changelog)
    heading, _, notes = sections[1].partition("\n") if len(sections) > 1 else ("", "", "")
    if heading.strip() != APP_VERSION or not notes.strip():
        raise ValueError(f"请先在 CHANGELOG.md 最上方写入 {APP_VERSION} 的更新记录。")
    return notes.strip()


def encode(document):
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def metadata(path):
    return {"size": path.stat().st_size, "sha256": digest(path)}


def checked_file(path, limit=MAX_ASSET):
    path = safe_path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError(f"发行文件类型或大小异常：{path.name}")
    return path


def publish_files(staging, directory, names):
    """Publish a complete set without replacing a racing writer's files."""
    existing = {p.name.casefold() for p in directory.iterdir()}
    if any(n.casefold() in existing for n in names):
        raise FileExistsError("输出目录已包含同名附件。")
    created = []
    try:
        for name in names:
            src, dst = staging / name, directory / name
            info = src.stat()
            if os.name == "nt":
                src.rename(dst)  # Windows rename refuses to replace an existing target.
            else:
                os.link(src, dst)
            created.append((dst, info))
    except BaseException:
        for path, original in reversed(created):
            if path.exists() and os.path.samestat(path.lstat(), original):
                path.unlink()
        raise


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("签名清单中出现重复字段。")
    return data


def _check_names(names):
    seen = set()
    for name in names:
        if (name.casefold() in seen or any(c in '\\:<>"|?*' or ord(c) < 32 for c in name)
                or any(not part or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                       or re.match(r"(?i)^(?:COM|LPT)0(?:\.|$)", part) for part in name.split("/"))):
            raise ValueError(f"附件 ZIP 路径不安全或重复：{name}")
        seen.add(name.casefold())
    for name in seen:
        parts = name.split("/")
        if any("/".join(parts[:i]) in seen for i in range(1, len(parts))):
            raise ValueError(f"附件 ZIP 中文件和目录重名：{name}")


def check_zip_entries(archive):
    """Apply the Windows extraction constraints to all archives, including full releases."""
    _check_names(archive.namelist())
    entries = sorted(archive.infolist(), key=lambda e: e.header_offset)
    if not entries or entries[0].header_offset != 0:
        raise ValueError("附件 ZIP 为空或起始范围无效。")
    total = 0
    for i, entry in enumerate(entries):
        end = entries[i + 1].header_offset if i + 1 < len(entries) else archive.start_dir
        total += entry.file_size
        # Only UTF-8 names, compression options and a data descriptor are accepted.
        if (entry.orig_filename != entry.filename or entry.flag_bits & ~0x80E
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                or entry.external_attr & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT)
                or entry.file_size > MAX_ASSET or total > MAX_UNPACKED
                or (not entry.compress_size and entry.file_size)
                or (entry.compress_type == zipfile.ZIP_STORED and entry.file_size != entry.compress_size)
                or entry.header_offset + 30 + entry.compress_size > end):
            raise ValueError(f"附件 ZIP 文件属性、范围或大小异常：{entry.filename}")


def sign(key, raw):
    from Crypto.Hash import SHA256
    from Crypto.Signature import pkcs1_15
    return pkcs1_15.new(key).sign(SHA256.new(raw))


def verify(key, raw, signature):
    from Crypto.Hash import SHA256
    from Crypto.Signature import pkcs1_15
    if key.has_private() or key.size_in_bits() < 3072:
        raise ValueError("请使用已固定的发行公钥（RSA-3072 或更高）。")
    pkcs1_15.new(key).verify(SHA256.new(raw), signature)


def write_zip(target, paths, extra=None):
    _check_names([*paths, *(extra or {})])
    with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED) as archive:
        for name, path in sorted(paths.items()):
            archive.write(safe_path(path), name)
        for name, data in (extra or {}).items():
            archive.writestr(name, data)


def build(directory, output, key, version, notes, source_commit, components=(), *, guide_dir=None):
    if not key.has_private() or key.size_in_bits() < 3072 or key.size_in_bytes() > MAX_SIGNATURE:
        raise ValueError("签名需要 RSA-3072 或更高位数的发布密钥。")
    if not version_key("v" + version):
        raise ValueError("版本号无效。")
    output = safe_path(output)
    launcher = checked_file(directory / LAUNCHER)
    files = {APP: checked_file(directory / APP)}
    if guide_dir is not None:
        for name in ("index.html", "script-sop.md", "editing-handbook.md"):
            files[f"_internal/writing/{name}"] = safe_path(guide_dir / name)
    for name in components:
        if not managed(name) or name in files:
            raise ValueError(f"无效或重复的官方组件 {name}")
        files[name] = safe_path(directory / name)
    _check_names(files)
    output.mkdir(parents=True, exist_ok=True)
    pkg, manifest, signature, migration = asset_names(version)
    if any((output / name).exists() for name in (pkg, manifest, signature, migration)):
        raise FileExistsError("输出目录已包含同版本附件。")
    with tempfile.TemporaryDirectory(dir=output) as scratch:
        temp = Path(scratch)
        receipt = encode({"repo": REPO, "version": version, "notes": notes, "app_sha256": digest(files[APP])})
        signed = sign(key, receipt)
        # Reject a build whose pinned launcher key differs from the signing key.
        (temp / FIRST_RUN).write_bytes(receipt)
        (temp / (FIRST_RUN + ".sig")).write_bytes(signed)
        subprocess.run([launcher, "--verify", temp / FIRST_RUN, temp / (FIRST_RUN + ".sig")], check=True)
        write_zip(temp / pkg, files)
        write_zip(temp / migration, {**files, LAUNCHER: launcher},
                  {FIRST_RUN: receipt, FIRST_RUN + ".sig": signed})
        raw = encode({"schema": 1, "version": version, "platform": PLATFORM, "repo": REPO,
                      "source_commit": source_commit, "notes": notes,
                      "package": metadata(temp / pkg), "migration": metadata(temp / migration),
                      "files": {n: metadata(p) for n, p in files.items()}})
        (temp / manifest).write_bytes(raw)
        (temp / signature).write_bytes(sign(key, raw))
        verify_bundle(temp, key.public_key(), version, notes, source_commit)
        publish_files(temp, output, (pkg, manifest, signature, migration))


def verify_bundle(directory, key, version, notes, commit):
    if not version_key("v" + version):
        raise ValueError("版本号无效。")
    pkg, manifest, signature, migration = asset_names(version)
    raw = checked_file(directory / manifest, MAX_MANIFEST).read_bytes()
    verify(key, raw, checked_file(directory / signature, MAX_SIGNATURE).read_bytes())
    m = json.loads(raw, object_pairs_hook=_unique_fields)
    expected = dict(schema=1, repo=REPO, platform=PLATFORM, version=version, notes=notes, source_commit=commit)
    if (not isinstance(m, dict) or set(m) != expected.keys() | {"package", "migration", "files"}
            or type(m["schema"]) is not int or any(m[k] != v for k, v in expected.items())):
        raise ValueError("发布清单与来源提交、当前版本或更新记录不符。")
    for field, name in (("package", pkg), ("migration", migration)):
        if (not isinstance(m[field], dict) or type(m[field].get("size")) is not int
                or metadata(checked_file(directory / name)) != m[field]):
            raise ValueError(f"发布附件大小或摘要不符：{name}")
    files = m["files"]
    if not isinstance(files, dict) or APP not in files or not all(managed(n) for n in files):
        raise ValueError("程序文件清单无效。")
    _check_names(files)
    for name, info in files.items():
        if (not isinstance(info, dict) or set(info) != {"size", "sha256"} or type(info["size"]) is not int
                or not (1 if name == APP else 0) <= info["size"] <= MAX_ASSET
                or not isinstance(info["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", info["sha256"])):
            raise ValueError(f"程序文件大小或摘要无效：{name}")
    for archive, extras in ((pkg, []), (migration, [FIRST_RUN, FIRST_RUN + ".sig", LAUNCHER])):
        with zipfile.ZipFile(directory / archive) as z:
            check_zip_entries(z)
            if set(z.namelist()) != files.keys() | set(extras):
                raise ValueError("附件 ZIP 文件清单不符。")
            for name, info in files.items():
                with z.open(name) as stream:
                    if z.getinfo(name).file_size != info["size"] or hashlib.file_digest(stream, "sha256").hexdigest() != info["sha256"]:
                        raise ValueError(f"程序文件不符：{name}")
            if extras:
                if (not 0 < z.getinfo(FIRST_RUN).file_size <= MAX_MANIFEST
                        or z.getinfo(FIRST_RUN + ".sig").file_size != key.size_in_bytes()
                        or not z.getinfo(LAUNCHER).file_size):
                    raise ValueError("迁移包首次启动说明、签名或启动器大小异常。")
                # The manifest binds the complete ZIP. Read the launcher too, to check
                # local header, compressed range, and CRC without executing it.
                with z.open(LAUNCHER) as stream:
                    hashlib.file_digest(stream, "sha256")
                first = z.read(FIRST_RUN)
                verify(key, first, z.read(FIRST_RUN + ".sig"))
                if json.loads(first, object_pairs_hook=_unique_fields) != {
                        "version": version, "notes": notes, "repo": REPO, "app_sha256": files[APP]["sha256"]}:
                    raise ValueError("迁移包首次启动说明不符。")


if __name__ == "__main__":
    from build_environment import checked_head, load_signing_key, verify_program_record
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path, help="Directory produced by rebuild_portable.py --public-key")
    parser.add_argument("output", type=Path)
    parser.add_argument("--private-key", required=True, type=Path, help="Signing-only machine PEM file")
    parser.add_argument("--components", type=Path, help="Explicit JSON array of additional managed runtime/catalog paths")
    args = parser.parse_args()
    head = checked_head()
    key = load_signing_key(args.private_key)
    verify_program_record(args.program, head, key.public_key())
    components = json.loads(args.components.read_bytes()) if args.components else []
    if not isinstance(components, list):
        parser.error("--components 必须是 JSON 路径数组。")
    build(args.program.absolute(), args.output.absolute(), key, APP_VERSION, release_notes(), head,
          components, guide_dir=ROOT / "docs" / "writing")
