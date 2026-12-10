"""Publish the version recorded in the source and changelog from main."""

import argparse
from pathlib import Path
import re
import subprocess

from comicstudio_version import APP_VERSION


ROOT = Path(__file__).resolve().parents[1]
VERSION_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def version_key(tag):
    if tag == "v1.0":
        return (1, 0, 0)
    match = VERSION_TAG.fullmatch(tag)
    return tuple(map(int, match.groups())) if match else None


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def publish(gh):
    tag = f"v{APP_VERSION}"
    version = version_key(tag)
    if version is None or (tag != "v1.0" and version <= (1, 0, 0)):
        raise SystemExit(f"无效的发布版本 {tag}。首版为 v1.0，后续使用更高的三段式版本号。")

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    sections = re.split(r"(?m)^## ", changelog)
    heading, _, notes = sections[1].partition("\n") if len(sections) > 1 else ("", "", "")
    if heading.strip() != APP_VERSION or not notes.strip():
        raise SystemExit(f"请先在 CHANGELOG.md 最上方写入 {APP_VERSION} 的更新记录。")

    if git("branch", "--show-current") != "main" or git("status", "--porcelain"):
        raise SystemExit("请从工作区干净的 main 分支发布。")
    head = git("rev-parse", "HEAD")
    origin = git("remote", "get-url", "origin")
    repo = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?", origin)
    if not repo:
        raise SystemExit("origin 必须指向 GitHub 仓库。")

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

    subprocess.run(
        [gh, "release", "create", tag, "--repo", repo.group(1), "--verify-tag", "--latest",
         "--title", f"漫创工坊 {APP_VERSION}", "--notes-file", "-"],
        cwd=ROOT, input=notes.strip() + "\n", encoding="utf-8", check=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gh", default="gh", help="Path to the GitHub CLI executable")
    publish(parser.parse_args().gh)
