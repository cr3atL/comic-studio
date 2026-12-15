"""Publish the version recorded in the source and changelog from main."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import NamedTuple

from comicstudio_version import APP_VERSION
from portable_update import GITHUB_REPO as REPO, digest, normalize_notes, version_key
from build_environment import checked_head, load_signing_key, verify_environment
from release_assets import metadata, release_notes, verify_bundle
from release_attestation import verify_attestation, write_attestation
from release_download import discard_verified, verify_chunks
from release_plan import check_inputs, check_remote, plan


ROOT = Path(__file__).resolve().parents[1]
PART_SIZE = 32 * 1024 * 1024


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def verify_ranges(gh, path, asset_id, expected_sha, *, identity=None):
    """Read actual range bodies and retain verified chunks if the operation stops."""
    if type(asset_id) is not int or asset_id <= 0 or not re.fullmatch("[a-f0-9]{64}", expected_sha):
        raise SystemExit(f"草稿下载复核失败：{path.name}")

    def fetch(first, end):
        for attempt in range(3):
            try:
                result = subprocess.run(
                    [gh, "api", f"repos/{REPO}/releases/assets/{asset_id}",
                     "-H", "Accept: application/octet-stream", "-H", f"Range: bytes={first}-{end}"],
                    cwd=ROOT, env={**os.environ, "GH_HOST": "github.com"}, capture_output=True, timeout=150, check=True)
                if not result.returncode and len(result.stdout) >= end - first + 1:
                    return result.stdout
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                pass
            if attempt < 2:
                time.sleep(2 ** attempt)
        raise SystemExit(f"分段下载失败：{path.name}，偏移 {first}。重新执行可继续复核。")

    checkpoint = verify_chunks(path, expected_sha, [REPO, asset_id, identity], PART_SIZE, fetch)
    if identity is None:
        discard_verified([checkpoint])
    return checkpoint


class _Snapshot(NamedTuple):
    release: tuple
    assets: dict


def _snapshot(remote, tag, notes, expected, *, draft=True, rest=False):
    """Check a view or REST response and pin the identities of all existing assets."""
    if not isinstance(remote, dict):
        raise SystemExit("未收到完整的发布信息。")
    release_id = remote.get("id" if rest else "databaseId")
    if (type(release_id) is not int or release_id <= 0
            or remote.get("tag_name" if rest else "tagName") != tag
            or remote.get("draft" if rest else "isDraft") is not draft
            or remote.get("prerelease" if rest else "isPrerelease") is not False
            or not isinstance(remote.get("body"), str) or normalize_notes(remote["body"]) != notes
            or not isinstance(remote.get("assets"), list)):
        raise SystemExit("发布状态、标签、更新说明或附件列表不符。")
    assets = {}
    for item in remote["assets"]:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or name not in expected or name in assets:
            raise SystemExit("发布附件集合不符，存在重复或计划外文件。")
        asset_id = item.get("id")
        updated = item.get("updated_at" if rest else "updatedAt")
        valid_id = ((type(asset_id) is int and asset_id > 0)
                    or (not rest and isinstance(asset_id, str) and asset_id))
        if (not valid_id or not isinstance(updated, str) or not updated
                or item.get("state") != "uploaded"
                or type(item.get("size")) is not int or item["size"] != expected[name]["size"]
                or item.get("digest") != "sha256:" + expected[name]["sha256"]):
            raise SystemExit(f"草稿下载复核失败：{name} 的远端状态、大小或摘要不符，未覆盖附件。")
        assets[name] = (asset_id, updated)
    if len({item[0] for item in assets.values()}) != len(assets):
        raise SystemExit("远端附件标识重复。")
    return _Snapshot((release_id, remote.get("target_commitish" if rest else "targetCommitish")), assets)


def verify_downloads(gh, cli, tag, files, expected, downloaded, *, snapshot=None, notes=None):
    large = [p for p in files if expected[p.name]["size"] > PART_SIZE]
    small = [p for p in files if p not in large]
    checkpoints = []
    if large:
        # GraphQL IDs are opaque strings. Range requests require numeric REST IDs.
        releases = json.loads(cli("api", f"repos/{REPO}/releases?per_page=100").stdout)
        matches = [r for r in releases if isinstance(r, dict) and r.get("tag_name") == tag]
        if len(matches) != 1:
            raise SystemExit("无法唯一定位待验证的发布草稿。")
        remote = matches[0]
        body = notes if notes is not None else normalize_notes(remote.get("body") or "")
        release, rest = _snapshot(remote, tag, body, expected, rest=True)
        if set(rest) != set(expected) or (snapshot and (
                release != snapshot.release or any(rest[n][1] != snapshot.assets[n][1] for n in rest))):
            raise SystemExit("草稿或附件在复核前发生变化。")
        for path in large:
            name = path.name
            identity = [tag, release, hashlib.sha256(body.encode()).hexdigest(), rest[name],
                        snapshot.assets[name] if snapshot else None]
            checkpoints.append(verify_ranges(gh, path, rest[name][0], expected[name]["sha256"], identity=identity))
    if small:
        patterns = [arg for path in small for arg in ("--pattern", path.name)]
        for attempt in range(3):
            target = downloaded / str(attempt)
            target.mkdir()
            result = cli("release", "download", tag, "--repo", REPO, *patterns, "--dir", str(target), check=False)
            if not result.returncode:
                break
            if attempt < 2:
                time.sleep(2 ** attempt)
        else:
            raise SystemExit("草稿附件下载失败，未发布。")
        if {p.name for p in target.iterdir()} != {p.name for p in small}:
            raise SystemExit("草稿附件集合不符。")
        for path in small:
            if digest(target / path.name) != expected[path.name]["sha256"]:
                raise SystemExit(f"草稿下载复核失败：{path.name}")
    return checkpoints


def draft_release(gh, tag, notes, files, go_live, *, expected=None, before_publish=None):
    def cli(*args, check=True):
        # Retry reads only. Failed uploads are reconciled against a fresh view;
        # create and promote must never be repeated after a lost response.
        reads = args[0] == "api" or args[:2] == ("release", "view")
        timeout = 1800 if args[:2] == ("release", "upload") else 180
        for attempt in range(3):
            try:
                result = subprocess.run([gh, *args], cwd=ROOT, env={**os.environ, "GH_HOST": "github.com"},
                                        capture_output=True, encoding="utf-8", timeout=timeout, check=False)
            except subprocess.TimeoutExpired:
                result = subprocess.CompletedProcess(args, 1, "", "timeout")
            if not result.returncode or not reads or (result.stderr or "").strip().lower() == "release not found":
                break
            if attempt < 2:
                time.sleep(2 ** attempt)
        if check and result.returncode:
            raise SystemExit("无法确认 GitHub 操作结果，请核对目标草稿后重试。")
        return result

    files = list(files)
    if not files or len({p.name.casefold() for p in files}) != len(files):
        raise SystemExit("发布文件名重复或清单为空。")
    local = {p.name: metadata(p) for p in files}
    if expected is not None and (set(expected) != set(local) or any(
            expected[n].get("sha256") != meta["sha256"] or expected[n].get("size", meta["size"]) != meta["size"]
            for n, meta in local.items())):
        raise SystemExit("本地附件与发布计划不符。")
    fields = "databaseId,tagName,targetCommitish,isDraft,isPrerelease,body,assets"

    def view(*, allow_missing=False):
        result = cli("release", "view", tag, "--repo", REPO, "--json", fields, check=not allow_missing)
        if result.returncode:
            if allow_missing and (result.stderr or "").strip().lower() == "release not found":
                return None
            raise SystemExit("无法确认发布草稿是否存在，已停止创建。")
        return _snapshot(json.loads(result.stdout), tag, notes, local)

    with tempfile.TemporaryDirectory() as work:
        temp = Path(work)
        initial = view(allow_missing=True)
        if go_live and (initial is None or set(initial.assets) != set(local)):
            raise SystemExit("正式发布需要完整草稿，请先完成草稿上传和复核。")
        if initial is None:
            note_path = temp / "release-notes.txt"
            note_path.write_bytes((notes + "\n").encode("utf-8"))
            cli("release", "create", tag, "--repo", REPO, "--verify-tag", "--draft",
                "--title", f"漫创工坊 {APP_VERSION}", "--notes-file", str(note_path))
            initial = view()

        for path in files:
            if path.name in initial.assets:
                continue
            for attempt in range(3):
                if digest(path) != local[path.name]["sha256"]:
                    raise SystemExit(f"上传前本地附件发生变化：{path.name}")
                if view() != initial:
                    raise SystemExit("上传前草稿状态发生变化。")
                result = cli("release", "upload", tag, str(path), "--repo", REPO, check=False)
                current = view()
                if (current.release != initial.release
                        or any(current.assets.get(n) != meta for n, meta in initial.assets.items())
                        or set(current.assets) - set(initial.assets) - {path.name}):
                    raise SystemExit("草稿在上传期间发生变化。")
                if path.name in current.assets:
                    initial = current
                    break
                if not result.returncode or attempt == 2:
                    raise SystemExit(f"未确认上传成功：{path.name}。重新执行只会补传缺失附件。")
                time.sleep(2 ** attempt)

        downloaded = temp / "download"
        downloaded.mkdir()
        checked = verify_downloads(gh, cli, tag, files, local, downloaded, snapshot=initial, notes=notes)
        if go_live and before_publish:
            before_publish()
        for path in files:
            if digest(path) != local[path.name]["sha256"]:
                raise SystemExit(f"复核期间本地附件发生变化：{path.name}")
        if view() != initial:
            raise SystemExit("草稿在复核期间发生变化。")
        if go_live:
            cli("release", "edit", tag, "--repo", REPO, "--draft=false", "--latest", check=False)
            try:
                for attempt in range(3):
                    latest = json.loads(cli("release", "view", "--repo", REPO, "--json", fields).stdout)
                    if isinstance(latest, dict) and latest.get("tagName") == tag:
                        if _snapshot(latest, tag, notes, local, draft=False) != initial:
                            raise SystemExit("正式版与草稿不符。")
                        break
                    if attempt < 2:
                        time.sleep(2 ** attempt)
                else:
                    raise SystemExit("尚未看到目标标签。")
            except (SystemExit, ValueError, OSError):
                raise SystemExit("已请求发布，但未能确认最新正式版与草稿一致，请立即检查 GitHub 发布状态。") from None
        discard_verified(checked)
    print(f"{tag} {'已发布' if go_live else '草稿附件已下载并复核'}")


def remote_refs():
    refs = {}
    for line in git("ls-remote", "origin", "refs/heads/main", "refs/tags/v*").splitlines():
        sha, ref = line.split("\t", 1)
        refs[ref] = sha
    return refs


def _check_refs(refs, head, tag, *, require_tag):
    if refs.get("refs/heads/main") != head:
        raise SystemExit("本地提交与 origin/main 不一致。")
    target = "refs/tags/" + tag
    version = version_key(tag)
    for ref in refs:
        if ref.startswith("refs/tags/") and ref != target:
            other = version_key(ref.removeprefix("refs/tags/"))
            if other is not None and other >= version:
                raise SystemExit(f"{tag} 必须高于已有标签 {ref.removeprefix('refs/tags/')}。")
    if target in refs:
        if refs.get(target + "^{}", refs[target]) != head:
            raise SystemExit(f"远端标签 {tag} 已指向其他提交，请使用新版本号。")
    elif require_tag:
        raise SystemExit(f"远端缺少 {tag}，请先创建并验收发布草稿。")


def _check_origin():
    for args in (("remote", "get-url", "origin"), ("remote", "get-url", "--push", "--all", "origin")):
        repo = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?", git(*args))
        if not repo or repo.group(1).lower() != REPO.lower():
            raise SystemExit(f"发布和推送地址必须指向 {REPO}。")


def publish(gh, directory, public_key, extra_assets, go_live, *, full=False, plan_only=False,
            runtime_root=ROOT, seal_key=None):
    from Crypto.PublicKey import RSA
    if sum((bool(go_live), bool(plan_only), seal_key is not None)) > 1:
        raise ValueError("签名、预览和正式发布不能同时执行。")
    offline = plan_only or seal_key is not None
    tag = f"v{APP_VERSION}"
    version = version_key(tag)
    if version is None or (tag != "v1.0" and version <= (1, 0, 0)):
        raise SystemExit(f"无效的发布版本 {tag}。首版为 v1.0，后续使用更高的三段式版本号。")

    notes = release_notes()

    if not offline and git("branch", "--show-current") != "main":
        raise SystemExit("请从 main 分支发布。")
    head = git("rev-parse", "HEAD") if plan_only else checked_head()
    key = RSA.import_key(public_key.read_bytes())
    if key.has_private() or key.size_in_bits() < 3072:
        raise ValueError("请提供 RSA-3072 或更高位数的发行公钥。")
    if not offline:
        _check_origin()
        if key != RSA.import_key(Path(__file__).with_name("release_public_key.pem").read_bytes()):
            raise SystemExit("签名公钥与仓库固定公钥不一致。")
    verify_bundle(directory, key, APP_VERSION, notes, head)
    files, report = plan(directory, APP_VERSION, head, runtime_root, full=full, extras=extra_assets)
    if seal_key is not None:
        signing_key = load_signing_key(seal_key)
        if signing_key.public_key() != key:
            raise ValueError("清单签名密钥与验证公钥不一致。")
        write_attestation(directory, signing_key, notes, files, report)
    proof = verify_attestation(directory, key, notes, files, report)
    files = [*files, *proof]
    upload = {**report["upload"], **{p.name: metadata(p) for p in proof}}
    # The signature covers the payload set, not its own two transport files.
    preview = {**report, "upload": upload, "bytes": sum(item["size"] for item in upload.values())}
    if len(set(p.name.lower() for p in files)) != len(files) or not all(p.is_file() for p in files):
        raise SystemExit("发布附件路径无效或文件名重复。")

    print(json.dumps(preview, ensure_ascii=False, indent=2), flush=True)
    if offline:
        return
    refs = remote_refs()
    _check_refs(refs, head, tag, require_tag=go_live)
    check_remote(gh, report, refs)

    tag_ref = f"refs/tags/{tag}"
    if tag_ref not in refs:
        if git("tag", "--list", tag):
            if git("rev-parse", f"{tag_ref}^{{commit}}") != head:
                raise SystemExit(f"本地标签 {tag} 已指向其他提交。")
        else:
            git("tag", "-a", tag, "-m", f"漫创工坊 {APP_VERSION}", head)
        git("push", "origin", tag_ref)

    def final_check():
        if (git("branch", "--show-current") != "main" or checked_head() != head or release_notes() != notes):
            raise SystemExit("复核期间本地分支、提交或发布说明发生变化。")
        _check_origin()
        verify_bundle(directory, key, APP_VERSION, notes, head)
        final_files, final_report = plan(directory, APP_VERSION, head, runtime_root, full=full, extras=extra_assets)
        if final_report != report or final_files != files[:-len(proof)]:
            raise SystemExit("复核期间本地发布计划发生变化。")
        verify_attestation(directory, key, notes, final_files, final_report)
        current = remote_refs()
        _check_refs(current, head, tag, require_tag=True)
        check_remote(gh, report, current)

    draft_release(gh, tag, notes, files, go_live, expected=upload, before_publish=final_check)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gh", default="gh", help="Path to the GitHub CLI executable")
    parser.add_argument("--assets", type=Path, help="Directory of signed release_assets.py output")
    parser.add_argument("--public-key", type=Path, default=Path(__file__).with_name("release_public_key.pem"))
    parser.add_argument("--runtime-root", type=Path, default=ROOT, help="Reviewed _internal, tools, MOV and ONNX inputs")
    parser.add_argument("--extra-asset", "--extra", type=Path, action="append", default=[], help="Legacy standard attachment paths")
    parser.add_argument("--full", action="store_true", help="Include all eight payloads and both proof files")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check-inputs", action="store_true", help="Offline base comparison before signing")
    modes.add_argument("--seal", type=Path, metavar="PRIVATE_KEY", help="Offline only: sign the complete inventory")
    modes.add_argument("--plan", action="store_true", help="Print the verified upload list without GitHub access")
    modes.add_argument("--publish", action="store_true", help="Promote the verified draft to latest")
    args = parser.parse_args()
    try:
        if args.check_inputs:
            if args.full:
                parser.error("--check-inputs 只检查是否可以复用基础包。")
            print(json.dumps({"environment": verify_environment(), **check_inputs(args.runtime_root.absolute())},
                             ensure_ascii=False, indent=2))
        elif not args.assets:
            parser.error("请提供 --assets，或使用 --check-inputs 做签名前检查。")
        else:
            publish(args.gh, args.assets.resolve(), args.public_key, args.extra_asset, args.publish,
                    full=args.full, plan_only=args.plan, runtime_root=args.runtime_root.absolute(),
                    seal_key=args.seal)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"发布检查失败：{exc}\n")
