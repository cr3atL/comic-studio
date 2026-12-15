"""Plan optional reuse of an existing portable installation before creating a tag."""
import json
import os
from pathlib import Path
import subprocess
from urllib import request

from official_assets import MANIFEST
from portable_update import AssetRedirect, GITHUB_REPO, asset_names, version_key
from release_assets import ROOT, metadata
from release_inventory import (BASE_FILE, GUIDES, PATCH_FILES, asset_url, base_assets,
                               check_base, current_groups, inspect_full)


def load_base():
    return json.loads(BASE_FILE.read_bytes())


def check_inputs(runtime_root):
    base = load_base()
    groups = current_groups(runtime_root)
    check_base(base, groups)
    return {"base": base["version"], "components": {k: v["files"] for k, v in groups.items()},
            "reused": links(base)}


def links(base):
    return {name: {**desc, "url": asset_url(base["version"], name)}
            for name, desc in base["assets"].items()}


def plan(directory, version, head, runtime_root, *, full=False, extras=()):
    """Use only after verifying the four signed release assets against HEAD."""
    files = [directory / n for n in asset_names(version)]
    signed = json.loads(files[1].read_bytes())
    components = set(signed["files"])
    # Accept the paths from the legacy README but do not upload redundant copies.
    allowed = {directory / name for name in base_assets(version)[:-1]} | {MANIFEST}
    if any(p.resolve() not in allowed for p in extras):
        raise ValueError("附加文件必须是本版标准完整包、素材包或官方清单。")
    if not full:
        if components != PATCH_FILES:
            raise ValueError("更新文件集合变化，请复核跨版本升级并使用完整发布。")
        for member in GUIDES:
            if signed["files"][member] != metadata(ROOT / "docs" / "writing" / Path(member).name):
                raise ValueError(f"签名包中的写作指南与本次源码不一致：{member}")
        base = load_base()
        if not version_key("v" + base["version"]) or version_key("v" + base["version"]) >= version_key("v" + version):
            raise ValueError("精简发布需要比本版更早的完整包，建立基础包时请使用 --full。")
        check_base(base, current_groups(runtime_root))
        first = asset_url(base["version"], base_assets(base["version"])[0])
        if first not in signed["notes"]:
            raise ValueError(f"请先在 CHANGELOG.md 本版说明中加入首次安装链接并重新签名：{first}")
    else:
        more, base = inspect_full(directory, version, head, current_groups(runtime_root, components))
        files.extend(more)
    upload = {p.name: metadata(p) for p in files}
    report = {"version": version, "commit": head, "mode": "full" if full else "patch",
              "upload": upload, "bytes": sum(v["size"] for v in upload.values()),
              "reused": {} if full else links(base)}
    if full:
        report["next_base"] = base
    else:
        report["base"] = base["version"]
        report["base_commit"] = base["commit"]
    return files, report


def check_remote(gh, report, refs):
    """Check both the immutable reference and public availability, without downloading 1 GB."""
    if not report["reused"]:
        return
    tag = "v" + report["base"]
    ref = "refs/tags/" + tag
    if refs.get(ref + "^{}", refs.get(ref)) != report["base_commit"]:
        raise ValueError("基础版本标签不存在或提交已改变。")
    remote = json.loads(subprocess.check_output(
        [gh, "release", "view", tag, "--repo", GITHUB_REPO, "--json", "tagName,isDraft,isPrerelease,assets"],
        cwd=ROOT, timeout=60, env={**os.environ, "GH_HOST": "github.com"}))
    if remote["tagName"] != tag or remote["isDraft"] or remote["isPrerelease"]:
        raise ValueError("基础版本不是已公开的正式版。")
    by_name = {item["name"]: item for item in remote["assets"]}
    if len(by_name) != len(remote["assets"]):
        raise ValueError("基础版本包含重复附件。")
    opener = request.build_opener(AssetRedirect())
    for name, expected in report["reused"].items():
        item = by_name.get(name, {})
        if (item.get("state") != "uploaded" or item.get("digest") != "sha256:" + expected["sha256"]
                or item.get("size") != expected["size"] or item.get("url") != expected["url"]):
            raise ValueError(f"基础附件已变化或缺失：{name}")
        req = request.Request(expected["url"], headers={"Range": "bytes=0-0", "User-Agent": "ComicStudio-Release"})
        try:
            with opener.open(req, timeout=25) as response:
                valid = ((response.status == 206 and response.headers.get("Content-Range") == f"bytes 0-0/{expected['size']}")
                         or (response.status == 200 and response.headers.get("Content-Length") == str(expected["size"])))
                if not valid or not response.read(1):
                    raise ValueError(f"基础附件大小错误：{name}")
        except OSError:
            raise ValueError(f"无法匿名访问基础附件：{name}") from None
