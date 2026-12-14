"""Publish the version recorded in the source and changelog from main."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

from comicstudio_version import APP_VERSION
from portable_update import GITHUB_REPO as REPO, asset_names, digest, normalize_notes, version_key
from release_assets import release_notes, verify_bundle


ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def draft_release(gh, tag, notes, files, go_live):
    def cli(*args, check=True):
        return subprocess.run([gh, *args], cwd=ROOT, capture_output=True, encoding="utf-8", check=check)

    # List by tag via 'view' first. A failed create is safe, including a race
    # where another publisher has just created the same tag's release.
    view = cli("release", "view", tag, "--repo", REPO, "--json", "isDraft,isPrerelease,body,assets", check=False)
    with tempfile.TemporaryDirectory() as work:
        temp = Path(work)
        if view.returncode:
            note_path = temp / "release-notes.txt"
            note_path.write_bytes((notes + "\n").encode("utf-8"))
            cli("release", "create", tag, "--repo", REPO, "--verify-tag", "--draft",
                "--title", f"漫创工坊 {APP_VERSION}", "--notes-file", str(note_path))
            existing = {}
        else:
            remote = json.loads(view.stdout)
            if not remote["isDraft"] or remote["isPrerelease"] or normalize_notes(remote["body"]) != notes:
                raise SystemExit("该标签已发布，或草稿更新说明与签名清单不符。")
            existing = {a["name"]: a for a in remote["assets"]}
        if set(existing) - {p.name for p in files}:
            raise SystemExit("草稿包含未列入本次发布的附件。")
        for path in files:
            if path.name not in existing:
                cli("release", "upload", tag, str(path), "--repo", REPO)
            elif existing[path.name]["size"] != path.stat().st_size:
                raise SystemExit(f"已有草稿附件大小不符：{path.name}")
        def snapshot():
            value = json.loads(cli("release", "view", tag, "--repo", REPO, "--json", "isDraft,isPrerelease,assets,body").stdout)
            if not value["isDraft"] or value["isPrerelease"] or normalize_notes(value["body"]) != notes:
                raise SystemExit("草稿发布状态或更新说明发生变化。")
            return {item["name"]: (item.get("id"), item.get("updatedAt"), item["size"], item.get("digest"))
                    for item in value["assets"]}
        initial = snapshot()
        if set(initial) != {p.name for p in files}:
            raise SystemExit("草稿附件集合不符。")
        downloaded = temp / "download"
        downloaded.mkdir()
        cli("release", "download", tag, "--repo", REPO, "--dir", str(downloaded))
        if sorted(p.name for p in downloaded.iterdir()) != sorted(p.name for p in files):
            raise SystemExit("草稿附件集合不符。")
        for path in files:
            if digest(downloaded / path.name) != digest(path):
                raise SystemExit(f"草稿下载复核失败：{path.name}")
        if snapshot() != initial:
            raise SystemExit("草稿在验证期间发生变化。")
        if go_live:
            cli("release", "edit", tag, "--repo", REPO, "--draft=false", "--latest")
            for attempt in range(3):
                latest = json.loads(cli("release", "view", "--repo", REPO, "--json", "tagName,isDraft,isPrerelease").stdout)
                if latest["tagName"] == tag and not latest["isDraft"] and not latest["isPrerelease"]:
                    break
                if attempt < 2:
                    time.sleep(1)
            else:
                raise SystemExit("已请求发布，但最新正式 Release 尚未返回目标标签。")
    print(f"{tag} {'已发布' if go_live else '草稿附件已下载并复核'}")


def publish(gh, directory, public_key, extra_assets, go_live):
    from Crypto.PublicKey import RSA
    tag = f"v{APP_VERSION}"
    version = version_key(tag)
    if version is None or (tag != "v1.0" and version <= (1, 0, 0)):
        raise SystemExit(f"无效的发布版本 {tag}。首版为 v1.0，后续使用更高的三段式版本号。")

    notes = release_notes()

    if git("branch", "--show-current") != "main" or git("status", "--porcelain"):
        raise SystemExit("请从工作区干净的 main 分支发布。")
    head = git("rev-parse", "HEAD")
    origin = git("remote", "get-url", "origin")
    repo = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?", origin)
    if not repo or repo.group(1).lower() != REPO.lower():
        raise SystemExit(f"发布必须来自 {REPO}。")
    key = RSA.import_key(public_key.read_bytes())
    verify_bundle(directory, key, APP_VERSION, notes, head)
    files = [(directory / name).resolve() for name in asset_names(APP_VERSION)]
    files.extend(path.resolve(strict=True) for path in extra_assets)
    if len(set(p.name.lower() for p in files)) != len(files) or not all(p.is_file() for p in files):
        raise SystemExit("发布附件路径无效或文件名重复。")

    refs = {}
    for line in git("ls-remote", "origin", "refs/heads/main", "refs/tags/v*").splitlines():
        sha, ref = line.split("\t", 1)
        refs[ref] = sha
    if refs.get("refs/heads/main") != head:
        raise SystemExit("请先将当前提交推送到 origin/main。")

    tag_ref = f"refs/tags/{tag}"
    for ref in refs:
        if ref.startswith("refs/tags/") and ref != tag_ref:
            other = version_key(ref.removeprefix("refs/tags/"))
            if other is not None and other >= version:
                raise SystemExit(f"{tag} 必须高于已有标签 {ref.removeprefix('refs/tags/')}。")

    if tag_ref in refs:
        if refs.get(f"{tag_ref}^{{}}", refs[tag_ref]) != head:
            raise SystemExit(f"远端标签 {tag} 已指向其他提交，请使用新版本号。")
    else:
        if git("tag", "--list", tag):
            if git("rev-parse", f"{tag_ref}^{{commit}}") != head:
                raise SystemExit(f"本地标签 {tag} 已指向其他提交。")
        else:
            git("tag", "-a", tag, "-m", f"漫创工坊 {APP_VERSION}", head)
        git("push", "origin", tag_ref)

    draft_release(gh, tag, notes, files, go_live)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gh", default="gh", help="Path to the GitHub CLI executable")
    parser.add_argument("--assets", type=Path, required=True, help="Directory of verified release_assets.py output")
    parser.add_argument("--public-key", type=Path, required=True)
    parser.add_argument("--extra-asset", "--extra", type=Path, action="append", default=[], help="Additional distribution file to verify")
    parser.add_argument("--publish", action="store_true", help="Promote the verified draft to latest")
    args = parser.parse_args()
    publish(args.gh, args.assets.resolve(), args.public_key, args.extra_asset, args.publish)
