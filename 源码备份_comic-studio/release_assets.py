"""Build signed Windows update and first-migration assets. Requires PyCryptodome."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

from comicstudio_version import APP_VERSION
from portable_update import APP, LAUNCHER, PLATFORM, REPO, asset_names, digest, managed, safe_path

ROOT = Path(__file__).resolve().parents[1]
FIRST_RUN = "ComicStudio-first-run.json"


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
    with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED) as archive:
        for name, path in sorted(paths.items()):
            archive.write(safe_path(path), name)
        for name, data in (extra or {}).items():
            archive.writestr(name, data)


def build(directory, output, key, version, notes, source_commit, components=(), *, guide_dir=None):
    if not key.has_private() or key.size_in_bits() < 3072:
        raise ValueError("签名需要 RSA-3072 或更高位数的发布密钥。")
    files = {APP: safe_path(directory / APP)}
    if guide_dir is not None:
        for name in ("index.html", "script-sop.md", "editing-handbook.md"):
            files[f"_internal/writing/{name}"] = safe_path(guide_dir / name)
    for name in components:
        if not managed(name) or name in files:
            raise ValueError(f"无效或重复的官方组件 {name}")
        files[name] = safe_path(directory / name)
    if len({n.lower() for n in files}) != len(files):
        raise ValueError("组件路径有大小写冲突。")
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
        subprocess.run([directory / LAUNCHER, "--verify", temp / FIRST_RUN, temp / (FIRST_RUN + ".sig")], check=True)
        write_zip(temp / pkg, files)
        write_zip(temp / migration, {**files, LAUNCHER: directory / LAUNCHER},
                  {FIRST_RUN: receipt, FIRST_RUN + ".sig": signed})
        raw = encode({"schema": 1, "version": version, "platform": PLATFORM, "repo": REPO,
                      "source_commit": source_commit, "notes": notes,
                      "package": metadata(temp / pkg), "migration": metadata(temp / migration),
                      "files": {n: metadata(p) for n, p in files.items()}})
        (temp / manifest).write_bytes(raw)
        (temp / signature).write_bytes(sign(key, raw))
        verify_bundle(temp, key.public_key(), version, notes, source_commit)
        for name in (pkg, manifest, signature, migration):
            (temp / name).rename(output / name)


def verify_bundle(directory, key, version, notes, commit):
    pkg, manifest, signature, migration = asset_names(version)
    raw = (directory / manifest).read_bytes()
    verify(key, raw, (directory / signature).read_bytes())
    m = json.loads(raw)
    if (m["schema"], m["repo"], m["platform"], m["version"], m["notes"], m["source_commit"]) != (
            1, REPO, PLATFORM, version, notes, commit):
        raise ValueError("发布清单与来源提交、当前版本或更新记录不符。")
    for field, name in (("package", pkg), ("migration", migration)):
        if metadata(directory / name) != m[field]:
            raise ValueError(f"发布附件大小或摘要不符：{name}")
    if APP not in m["files"] or not all(managed(n) for n in m["files"]):
        raise ValueError("程序文件清单无效。")
    for archive, extras in ((pkg, []), (migration, [FIRST_RUN, FIRST_RUN + ".sig", LAUNCHER])):
        with zipfile.ZipFile(directory / archive) as z:
            if sorted(z.namelist()) != sorted([*m["files"], *extras]):
                raise ValueError("附件 ZIP 文件清单不符。")
            for name, info in m["files"].items():
                with z.open(name) as stream:
                    if z.getinfo(name).file_size != info["size"] or hashlib.file_digest(stream, "sha256").hexdigest() != info["sha256"]:
                        raise ValueError(f"程序文件不符：{name}")
            if extras:
                first = z.read(FIRST_RUN)
                verify(key, first, z.read(FIRST_RUN + ".sig"))
                if json.loads(first) != {"version": version, "notes": notes, "repo": REPO, "app_sha256": m["files"][APP]["sha256"]}:
                    raise ValueError("迁移包首次启动说明不符。")


if __name__ == "__main__":
    import getpass
    from Crypto.PublicKey import RSA
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path, help="Directory produced by rebuild_portable.py --public-key")
    parser.add_argument("output", type=Path)
    parser.add_argument("--private-key", required=True, type=Path, help="Signing-only machine PEM file")
    parser.add_argument("--components", type=Path, help="Explicit JSON array of additional managed runtime/catalog paths")
    args = parser.parse_args()
    key_data = args.private_key.read_bytes()
    password = getpass.getpass("发布密钥口令：") if b"ENCRYPTED" in key_data else None
    key = RSA.import_key(key_data, passphrase=password)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, encoding="ascii").strip()
    build(args.program.absolute(), args.output.absolute(), key, APP_VERSION, release_notes(), head,
          json.loads(args.components.read_bytes()) if args.components else (),
          guide_dir=ROOT / "docs" / "writing")
