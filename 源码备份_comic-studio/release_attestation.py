"""Detached release inventory. Legacy launchers continue to consume only their four files."""
import hashlib
from pathlib import Path
import re
import tempfile
import zipfile

from official_assets import MANIFEST
from portable_update import GITHUB_REPO, PLATFORM, REPO, asset_names, safe_path, version_key
from release_assets import (MAX_ASSET, MAX_SIGNATURE, check_zip_entries, checked_file, encode,
                            metadata, publish_files, sign, verify)
from release_inventory import asset_url, base_assets


def attestation_names(version):
    if not version_key("v" + version):
        raise ValueError("发布版本号无效。")
    name = f"ComicStudio-{version}-{PLATFORM}-release.json"
    return name, name + ".sig"


def _pair(directory, version, *, writing):
    names = attestation_names(version)
    paths = [safe_path(directory / name) for name in names]
    present = [path.exists() for path in paths]
    if any(present) and not all(present):
        raise ValueError(f"全附件清单与签名必须成对存在，缺少 {names[present.index(False)]}。")
    if writing and all(present):
        raise FileExistsError("已有全附件清单与签名，禁止覆盖。")
    if not writing and not all(present):
        raise FileNotFoundError("缺少全附件清单与签名，请先在签名机完成离线签名。")
    return paths


def _commit(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value)


def _document(directory, notes, files, report):
    """Recompute every local digest. Never sign paths, URLs or sizes supplied unchecked."""
    version, mode = report["version"], report["mode"]
    if mode not in ("patch", "full") or not _commit(report.get("commit")):
        raise ValueError("无效的发布模式或提交号。")
    expected = set(asset_names(version))
    catalog = base_assets(version)[-1]
    if mode == "full":
        expected.update(base_assets(version))
    paths = [safe_path(p) for p in files]
    if ({p.name for p in paths} != expected or len(paths) != len(expected)
            or set(report["upload"]) != expected):
        raise ValueError("本次发布的附件有重复、遗漏或多余文件。")

    # A release directory may also contain old baselines and preflight reports.
    allowed = (expected - {catalog}) | set(attestation_names(version))
    current = re.compile(r"(?<!\d)" + re.escape(version) + r"(?!\d)")
    for item in directory.iterdir():
        if item.name not in allowed and (item.name.casefold() == catalog.casefold() or (
                item.name.casefold().startswith("comicstudio-") and current.search(item.name))):
            raise ValueError(f"发布目录含未列明的同版附件：{item.name}")

    upload = {}
    for path in paths:
        name = path.name
        source = MANIFEST if name == catalog else directory / name
        if path != source.absolute():
            raise ValueError(f"附件来源目录不符：{name}")
        actual = metadata(checked_file(path))
        if encode(report["upload"][name]) != encode(actual):
            raise ValueError(f"附件已变化，请重新预检：{name}")
        if name.endswith(".zip"):
            with zipfile.ZipFile(path) as archive:
                check_zip_entries(archive)
        upload[name] = {**actual, "url": asset_url(version, name)}
    if type(report["bytes"]) is not int or sum(v["size"] for v in upload.values()) != report["bytes"]:
        raise ValueError("发布计划总字节数不符。")

    document = {
        "schema": 1, "kind": "comicstudio-release", "repo": GITHUB_REPO, "client_repo": REPO,
        "platform": PLATFORM, "version": version, "commit": report["commit"], "mode": mode,
        "notes_sha256": hashlib.sha256(notes.encode("utf-8")).hexdigest(),
        "upload": upload, "reused": {},
    }
    reused = report["reused"]
    if not isinstance(reused, dict):
        raise ValueError("复用附件清单格式错误。")
    if mode == "full":
        if reused or "base" in report or "base_commit" in report:
            raise ValueError("完整发布不能复用旧附件。")
        if "next_base" in report:
            document["next_base_sha256"] = hashlib.sha256(encode(report["next_base"])).hexdigest()
    else:
        base = report.get("base")
        if (not isinstance(base, str) or not version_key("v" + base)
                or version_key("v" + base) >= version_key("v" + version)
                or not _commit(report.get("base_commit")) or set(reused) != set(base_assets(base))):
            raise ValueError("复用的基础版本、提交号或附件集合无效。")
        document.update(base=base, base_commit=report["base_commit"])
        for name, item in reused.items():
            if (not isinstance(item, dict) or set(item) != {"size", "sha256", "url"}
                    or type(item["size"]) is not int or not 0 < item["size"] <= MAX_ASSET
                    or not isinstance(item["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"])
                    or item["url"] != asset_url(base, name)):
                raise ValueError(f"复用附件的大小、摘要或来源无效：{name}")
            document["reused"][name] = item
    return encode(document)


def write_attestation(directory, key, notes, files, report):
    """Only for the explicit signing step, after verify_bundle() and plan()."""
    if not key.has_private() or key.size_in_bits() < 3072 or key.size_in_bytes() > MAX_SIGNATURE:
        raise ValueError("请使用发行签名私钥。")
    directory = safe_path(directory)
    paths = _pair(directory, report["version"], writing=True)
    payload = _document(directory, notes, files, report)
    names = [p.name for p in paths]
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        stage = Path(temp)
        (stage / names[0]).write_bytes(payload)
        (stage / names[1]).write_bytes(sign(key, payload))
        verify(key.public_key(), (stage / names[0]).read_bytes(), (stage / names[1]).read_bytes())
        publish_files(stage, directory, names)
    return paths


def verify_attestation(directory, key, notes, files, report):
    """Public-key-only verification. Neither missing nor stale sidecars are regenerated."""
    directory = safe_path(directory)
    paths = _pair(directory, report["version"], writing=False)
    payload = checked_file(paths[0], 64 * 1024).read_bytes()
    verify(key, payload, checked_file(paths[1], MAX_SIGNATURE).read_bytes())
    if payload != _document(directory, notes, files, report):
        raise ValueError("全附件签名清单与本次发布计划不符。")
    return paths
