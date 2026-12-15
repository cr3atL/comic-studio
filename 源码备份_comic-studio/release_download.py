"""Restartable verification of bytes read back from the publishing service."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from portable_update import UpdateError, safe_path


def _checkpoint(path):
    # One bounded slot per local input. Changing the remote identity invalidates
    # the entire previous slot rather than leaving a second multi-GB copy.
    key = hashlib.sha256(os.fsencode(path.absolute())).hexdigest()
    try:
        directory = safe_path(Path(tempfile.gettempdir()) / "ComicStudio-release-checks")
        directory.mkdir(mode=0o700, exist_ok=True)
        target = safe_path(directory / (key + ".part"))
        try:
            stream = target.open("r+b")
        except FileNotFoundError:
            stream = target.open("x+b")
    except UpdateError:
        raise SystemExit("发布复核缓存包含链接或目录联接。") from None
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        stream.close()
        raise SystemExit("发布复核缓存不是独立的普通文件。")
    return stream


def verify_chunks(path, expected_sha, identity, part_size, fetch):
    """Rehash cached bytes. Neither a checkpoint length nor a list of hashes is proof."""
    size = path.stat().st_size
    binding = json.dumps([identity, path.name, size, expected_sha, part_size],
                         sort_keys=True, separators=(",", ":")).encode()
    header = b"CSR1" + hashlib.sha256(binding).digest()
    whole = hashlib.sha256()
    with path.open("rb") as source, _checkpoint(path) as cache:
        if cache.read(len(header)) != header:
            cache.seek(0)
            cache.truncate()
            cache.write(header)
        while chunk := source.read(part_size):
            start = source.tell() - len(chunk)
            position = cache.tell()
            # The header pins the release. At each offset keep the checksum and
            # the actual response body. A torn write is a cache miss.
            marker = cache.read(hashlib.sha256().digest_size)
            data = cache.read(len(chunk))
            if data != chunk or hashlib.sha256(data).digest() != marker:
                data = fetch(start, source.tell() - 1)
                if data != chunk:
                    cache.seek(0)
                    cache.truncate()
                    raise SystemExit(f"草稿下载复核失败：{path.name}，偏移 {start}")
                cache.seek(position)
                cache.write(hashlib.sha256(data).digest())
                cache.write(data)
                cache.flush()
                os.fsync(cache.fileno())
            whole.update(data)
        if source.tell() != size or whole.hexdigest() != expected_sha:
            cache.seek(0)
            cache.truncate()
            raise SystemExit(f"草稿下载复核失败：{path.name}")
        return Path(cache.name)


def discard_verified(checkpoints):
    """Only discard the specific slots used by a fully verified operation."""
    for target in checkpoints:
        with contextlib.suppress(OSError, UpdateError):
            safe_path(target).unlink(missing_ok=True)
