"""GitHub release transport and preparation for the Windows launcher."""

import contextlib
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import tempfile
import time
from urllib import error, parse, request
import uuid
import zipfile


# Installed launchers pin this identifier in signed manifests and first-run receipts.
REPO = "cr3atL/comic-studio-v10"
GITHUB_REPO = "cr3atL/comic-studio"
OFFICIAL_API = "https://api.github.com/repos/" + GITHUB_REPO
API = OFFICIAL_API
RELEASES_URL = "https://github.com/" + GITHUB_REPO + "/releases"
APP = "ComicStudioApp.exe"
LAUNCHER = "漫创工坊.exe"
STATE = ".comicstudio-update"
PLATFORM = "windows-x64"
CATALOGS = {"assets/commercial_assets.json", "assets/jianying_templates.json"}
CHUNK = 256 * 1024
MAX_MANIFEST = 8 * 1024 * 1024
CHECK_INTERVAL = 3600
MAX_CACHED_AGE = 24 * 3600
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class UpdateError(Exception):
    pass


class SourceUnavailable(UpdateError):
    """Transient failures only. Never use another transport after a verification error."""
    reasons = {"rate": "发布源限流", "network": "更新网络暂时不可用",
               "access": "无法访问发布仓库，请检查读取权限", "metadata": "更新信息暂时不可用"}

    def __init__(self, reason, retry_at=None):
        self.reason = reason
        self.retry_at = retry_at
        retry = "请稍后重试"
        if retry_at:
            wait = max(1, retry_at - int(time.time()))
            when = datetime.fromtimestamp(retry_at).strftime("%m-%d %H:%M:%S")
            retry = f"{wait} 秒后可重试" if wait < 120 else f"{when} 可重试"
        super().__init__(f"{self.reasons[reason]}，{retry}。仍可继续创作。")


def _retry_at(headers):
    now = int(time.time())
    retry = headers.get("Retry-After", "").strip()
    try:
        if retry:
            at = now + int(retry) if retry.isdigit() else int(parsedate_to_datetime(retry).timestamp())
        else:
            at = int(headers.get("X-RateLimit-Reset", ""))
    except (ValueError, TypeError, OSError, OverflowError):
        at = 0
    return min(now + MAX_CACHED_AGE, at) if at > now else now + 60


def version_key(tag):
    if tag == "v1.0":
        return (1, 0, 0)
    match = re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
    return tuple(map(int, match.groups())) if match else None


def asset_names(version):
    prefix = f"ComicStudio-{version}-{PLATFORM}"
    return (prefix + "-update.zip", prefix + ".json", prefix + ".sig", prefix + "-migration.zip")


def normalize_notes(notes):
    return notes.replace("\r\n", "\n").replace("\r", "\n").strip()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def managed(name):
    if not isinstance(name, str) or not name.isascii() or not (
        name == APP or name in CATALOGS or name.startswith("_internal/")
    ):
        return False
    return all(re.fullmatch(r"[A-Za-z0-9_.+() -]+", part) and
               not part.endswith((" ", ".")) and not PureWindowsPath(part).is_reserved()
               for part in name.split("/"))


def safe_path(path):
    """Reject reparse points, including junctions and dangling symlinks."""
    path = Path(path).absolute()
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise UpdateError("更新路径包含链接或目录联接。")
    return path


def asset_credential():
    if API != OFFICIAL_API:
        return ""
    token = os.environ.get("COMICSTUDIO_READ_TOKEN", "").strip()
    if token:
        return token
    gh = shutil.which("gh")
    if gh and Path(gh).resolve().parent not in (Path.cwd().resolve(), Path(__file__).resolve().parent):
        try:
            result = subprocess.run([gh, "auth", "token", "--hostname", "github.com"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, timeout=8, creationflags=NO_WINDOW)
            if not result.returncode:
                return result.stdout.decode("utf-8").strip()
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            pass
    return ""


class AssetRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = parse.urlsplit(newurl)
        host = dest.hostname or ""
        if (dest.scheme != "https" or dest.username or dest.password or dest.port not in (None, 443) or
            not (host == "api.github.com" or host.endswith(".githubusercontent.com") or
                 host == "github-production-release-asset-2e65be.s3.amazonaws.com")):
            raise UpdateError("发布源返回了不受支持的附件地址。")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected:
            redirected.remove_header("Authorization")
        return redirected


@dataclass
class Release:
    version: str
    notes: str
    assets: dict


class GithubReleaseSource:
    def __init__(self, cache_path=None):
        self.opener = request.build_opener(AssetRedirect())
        self.use_member_access = False
        self.cache_path = cache_path
        self._cache = {}
        self._public_urls = {}
        self._public_only = False

    def _fetch(self, url, accept, consume):
        api = url == API or url.startswith(API + "/")
        if not api and url not in self._public_urls.values():
            raise UpdateError("附件地址不属于已检查的正式版本。")
        token = asset_credential() if api and self.use_member_access else ""
        for attempt in range(3):
            req = request.Request(url, headers={"User-Agent": "ComicStudio-Updater", "Accept": accept})
            if token:
                req.add_unredirected_header("Authorization", "Bearer " + token)
            try:
                with self.opener.open(req, timeout=18) as response:
                    return consume(response)
            except error.HTTPError as exc:
                exc.close()
                headers = exc.headers or {}
                if (exc.code == 429 or (exc.code == 403 and headers.get("X-RateLimit-Remaining") == "0")
                        or (exc.code in (403, 503) and headers.get("Retry-After"))):
                    raise SourceUnavailable("rate", _retry_at(headers)) from None
                if (api and exc.geturl() == url and not self.use_member_access
                        and exc.code in (401, 403, 404)):
                    token = asset_credential()
                    if token and attempt < 2:
                        self.use_member_access = True
                        continue
                if exc.code not in (408, 500, 502, 503, 504):
                    raise
            except (error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead):
                pass
            if attempt < 2:
                time.sleep(0.5 * (2 ** attempt))
        raise SourceUnavailable("network")

    def _json(self, suffix):
        def read(stream):
            data = stream.read(MAX_MANIFEST + 1)
            if len(data) > MAX_MANIFEST:
                raise UpdateError("发布源返回的数据过大。")
            return json.loads(data)
        return self._fetch(API + suffix, "application/vnd.github+json", read)

    def _latest(self):
        try:
            try:
                release = self._json("/releases/latest")
            except error.HTTPError as exc:
                if exc.code != 404:
                    raise
                self._json("")  # Private repository access and no stable release both return 404.
                return None
        except error.HTTPError:
            raise SourceUnavailable("access") from None
        except (ValueError, RecursionError):
            raise SourceUnavailable("metadata") from None
        if not isinstance(release, dict):
            raise SourceUnavailable("metadata")
        return release

    def _select(self, current, release):
        if release is None:
            return None, "暂无正式版本"
        tag = release.get("tag_name")
        if not isinstance(tag, str) or len(tag) > 64:
            raise SourceUnavailable("metadata")
        key = version_key(tag)
        if release.get("draft") or release.get("prerelease") or key is None:
            return None, "暂无适用的正式版本"
        if key <= version_key("v" + current):
            return None, "已是最新版本"
        names = asset_names(tag[1:])[:3]
        rows = release.get("assets", [])
        notes = release.get("body") or ""
        if not isinstance(rows, list) or not isinstance(notes, str):
            raise SourceUnavailable("metadata")
        assets = {item["name"]: {k: item[k] for k in ("name", "id", "size", "state")}
                  for item in rows if isinstance(item, dict) and item.get("name") in names
                  and item.get("state") == "uploaded" and type(item.get("id")) is int and item["id"] > 0
                  and type(item.get("size")) is int and item["size"] > 0}
        if len(assets) != len(names):
            return None, "此版本暂无适用更新包"
        # Only the official source may derive anonymous URLs. Ignore every URL in
        # the API response and cache, even when the asset ID itself looks valid.
        if API == OFFICIAL_API:
            self._public_urls = {(a["id"], name, a["size"]): f"{RELEASES_URL}/download/{tag}/{name}"
                                 for name, a in assets.items()}
        return Release(tag[1:], notes, assets), "更新到 " + tag[1:]

    def _read_cache(self, current, now):
        cache = self._cache
        if not cache and self.cache_path is not None:
            try:
                with safe_path(self.cache_path).open("rb") as stream:
                    raw = stream.read(MAX_MANIFEST + 1)
                cache = json.loads(raw) if len(raw) <= MAX_MANIFEST else {}
            except (OSError, UpdateError, ValueError, RecursionError):
                return {}
        if (not isinstance(cache, dict) or cache.get("api") != API or cache.get("current") != current
                or any(type(cache.get(k, 0)) is not int for k in ("checked", "retry", "failures"))
                or not 0 <= cache.get("checked", 0) <= now
                or not 0 <= cache.get("retry", 0) <= now + MAX_CACHED_AGE
                or not 0 <= cache.get("failures", 0) <= 7
                or ("retry" in cache and cache.get("reason") not in tuple(SourceUnavailable.reasons))
                or (cache.get("latest") is not None and not isinstance(cache["latest"], dict))):
            return {}
        self._cache = cache
        return cache

    def _save_cache(self, cache):
        if API == OFFICIAL_API or self.cache_path is not None:
            self._cache = cache
        if self.cache_path is None:
            return
        # This is a disposable hint, separate from the launcher's transaction
        # and receipts. Read-only portable directories can still check normally.
        from config import write_json_atomic
        try:
            path = safe_path(self.cache_path)
            path.parent.mkdir(exist_ok=True)
            write_json_atomic(path, cache)
        except (OSError, UpdateError, UnicodeError, RecursionError):
            pass

    def _backoff(self, cache, exc):
        failures = min(cache.get("failures", 0) + 1, 7)
        if exc.reason not in ("network", "rate"):
            cache = {"api": API, "current": cache["current"]}
        delay = min(60 * 2 ** (failures - 1), CHECK_INTERVAL)
        retry = exc.retry_at or int(time.time()) + delay
        self._save_cache(dict(cache, failures=failures, retry=retry, reason=exc.reason))
        return exc if exc.retry_at else SourceUnavailable(exc.reason, retry)

    def check(self, current, *, auto=False):
        self.use_member_access = self._public_only = False
        self._public_urls.clear()
        now = int(time.time())
        cache = self._read_cache(current, now) or {"api": API, "current": current}
        blocked = now < cache.get("retry", 0) and (auto or cache.get("reason") == "rate")
        age = now - cache.get("checked", 0)
        fresh = auto and "retry" not in cache and age < CHECK_INTERVAL
        if fresh and "latest" in cache:
            try:
                return self._select(current, cache["latest"])
            except SourceUnavailable:
                pass
        if blocked:
            failure = SourceUnavailable(cache["reason"], cache["retry"])
        else:
            try:
                latest = self._latest()
                release, status = self._select(current, latest)
            except SourceUnavailable as exc:
                failure = self._backoff(cache, exc)
            else:
                # Keep only the fields required for a repeat check. In particular,
                # never persist request headers, GitHub redirect URLs or tokens.
                summary = None
                if latest is not None:
                    summary = {"tag_name": latest["tag_name"], "draft": bool(latest.get("draft")),
                               "prerelease": bool(latest.get("prerelease"))}
                if release:
                    summary.update(body=release.notes, assets=list(release.assets.values()))
                self._save_cache(dict(api=API, current=current, checked=int(time.time()), latest=summary))
                return release, status
        # A stale "up to date" response cannot establish the latest version.
        if failure.reason in ("rate", "network") and age < MAX_CACHED_AGE and cache.get("latest"):
            try:
                release, status = self._select(current, cache["latest"])
            except SourceUnavailable:
                raise failure from None
            if release and self._public_urls:
                self._public_only = True
                return release, status + "（上次检查）"
        raise failure

    def download(self, asset, target, limit, progress=lambda *_: None):
        size = asset["size"]
        if type(asset.get("id")) is not int or asset["id"] <= 0 or type(size) is not int or size <= 0:
            raise UpdateError("发布附件信息无效。")
        if size > limit:
            raise UpdateError("发布附件超过预期大小。")
        def copy(stream):
            count = 0
            with target.open("wb") as out:
                while chunk := stream.read(CHUNK):
                    count += len(chunk)
                    if count > size:
                        raise UpdateError("附件大小与发布信息不符。")
                    out.write(chunk)
                    progress(count, size)
            if count != size:
                raise http.client.IncompleteRead(b"", size - count)
        direct = self._public_urls.get((asset["id"], asset.get("name"), size))
        if self._public_only and not direct:
            raise UpdateError("附件不属于已检查的正式版本。")
        if not self._public_only:
            try:
                return self._fetch(f"{API}/releases/assets/{asset['id']}", "application/octet-stream", copy)
            except error.HTTPError:
                raise SourceUnavailable("access") from None
            except SourceUnavailable as exc:
                if not direct or exc.reason not in ("network", "rate"):
                    raise
                self._public_only = True
                if self._cache:
                    self._backoff(self._cache, exc)
        try:
            self._fetch(direct, "application/octet-stream", copy)
        except error.HTTPError:
            raise SourceUnavailable("access") from None


def verify_manifest(root, stage, release):
    result = subprocess.run([safe_path(root / LAUNCHER), "--verify", stage / "manifest.json", stage / "manifest.sig"],
                            creationflags=NO_WINDOW, timeout=20)
    if result.returncode:
        raise UpdateError("更新清单签名不符。")
    m = json.loads((stage / "manifest.json").read_bytes())
    if (m.get("schema") != 1 or m.get("repo") != REPO or m.get("version") != release.version or
            m.get("platform") != PLATFORM or normalize_notes(m.get("notes", "")) != normalize_notes(release.notes)):
        raise UpdateError("更新清单的来源、版本、平台或更新说明不符。")
    files = m["files"]
    if (not isinstance(files, dict) or APP not in files or len(set(n.lower() for n in files)) != len(files)
            or not all(managed(n) and type(v["size"]) is int and v["size"] >= 0 and
                       re.fullmatch("[0-9a-f]{64}", v["sha256"]) for n, v in files.items())):
        raise UpdateError("更新清单包含无效文件。")
    return m


@contextlib.contextmanager
def preparation_lock(root):
    import msvcrt
    state = safe_path(root / STATE)
    state.mkdir(exist_ok=True)
    with safe_path(state / "download.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise UpdateError("另一实例正在更新，请稍后重试。") from None
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def prepare(root, release, source, data_dir, progress):
    state = safe_path(root / STATE)
    data_dir = Path(data_dir).resolve()
    if state.is_relative_to(data_dir) or data_dir.is_relative_to(state):
        raise UpdateError("更新暂存目录与自定义数据目录重叠。")
    stage = state / uuid.uuid4().hex
    stage.mkdir()
    try:
        pkg, manifest, sig = asset_names(release.version)[:3]
        source.download(release.assets[manifest], stage / "manifest.json", MAX_MANIFEST)
        source.download(release.assets[sig], stage / "manifest.sig", 2048)
        m = verify_manifest(root, stage, release)
        size = release.assets[pkg]["size"]
        if m["package"]["size"] != size:
            raise UpdateError("更新包大小与清单不符。")
        required = size + 8 * 1024 * 1024
        for name, info in m["files"].items():
            path = safe_path(root / name)
            if path.is_relative_to(data_dir):
                raise UpdateError("更新文件与自定义数据目录重叠。")
            # Staged source + same-volume atomic replacement + backup.
            required += 2 * info["size"] + (path.stat().st_size if path.exists() else 0)
        if shutil.disk_usage(state).free < required:
            raise UpdateError("磁盘空间不足，无法下载、解包和备份。")
        archive = stage / "package.zip"
        source.download(release.assets[pkg], archive, size, lambda n, t: progress("正在下载更新包", n, t))
        progress("正在校验", 0, 0)
        if archive.stat().st_size != size or digest(archive) != m["package"]["sha256"]:
            raise UpdateError("更新包大小或 SHA-256 不符。")
        with zipfile.ZipFile(archive) as z:
            entries = z.infolist()
            if sorted(e.filename for e in entries) != sorted(m["files"]):
                raise UpdateError("压缩包文件与清单不符。")
            for e in entries:
                info = m["files"][e.filename]
                if (e.file_size != info["size"] or stat.S_ISLNK(e.external_attr >> 16)
                        or e.external_attr & 0x400 or e.is_dir()):
                    raise UpdateError("压缩包文件属性不符。")
                dest = safe_path(stage / "files" / e.filename)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(e) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out, CHUNK)
                if digest(dest) != info["sha256"]:
                    raise UpdateError("解压后文件校验失败。")
        archive.unlink()
        return stage
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def external_launcher(root):
    launcher = safe_path(root / LAUNCHER)
    target_dir = safe_path(Path(tempfile.gettempdir()) / "ComicStudio-Updater" / digest(launcher))
    if target_dir.is_relative_to(root):
        raise UpdateError("请将系统临时目录设在便携目录外。")
    target_dir.mkdir(parents=True, exist_ok=True)
    copy = safe_path(target_dir / "Updater.exe")
    if not copy.exists():
        with tempfile.NamedTemporaryFile(dir=target_dir, delete=False) as out, launcher.open("rb") as src:
            tmp = Path(out.name)
            shutil.copyfileobj(src, out)
        try:
            tmp.rename(copy)
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    if digest(copy) != digest(launcher):
        raise UpdateError("独立更新器校验失败。")
    return copy
