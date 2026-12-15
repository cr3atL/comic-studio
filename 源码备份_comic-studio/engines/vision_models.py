"""Discover selectable models without submitting any prompts or project data."""
import subprocess
import tempfile
import time

from engines.antigravity_client import VisionError, _PipeTransport, cli_connection, find_agy
from engines.codex_client import codex_session


def _available(pairs):
    result = {}
    for key, name in pairs:
        if not isinstance(key, str) or not key.strip() or len(key) > 200 or not key.isprintable():
            continue
        label = name if isinstance(name, str) and name.strip() and name.isprintable() else key
        result[key.strip()] = label.strip()[:200]
    if not result:
        raise VisionError("未找到支持图片的模型。")
    return list(result.items())


def list_models(platform, cancelled=None, timeout=15):
    if platform == "codex":
        with codex_session(timeout, cancelled) as (pipe, _):
            return _available((key, name) for key, name, _ in pipe.image_models())
    if platform != "agy":
        raise VisionError("请选择 AI 平台。")
    exe = find_agy()
    if not exe:
        raise VisionError("未找到 Antigravity CLI。")
    deadline = time.monotonic() + timeout

    def check():
        if (cancelled and cancelled()) or time.monotonic() >= deadline:
            raise VisionError("读取模型列表已取消或超时。")

    check()
    pairs = []
    try:
        with tempfile.TemporaryDirectory(prefix="comic-models-", ignore_cleanup_errors=True) as cwd:
            with cli_connection([exe, "models"], cwd, check, _PipeTransport) as pipe:
                while (line := pipe.read_line()) is not None:
                    key, sep, name = line.decode("utf-8", "replace").strip().partition("\t")
                    if sep and not any(c.isspace() for c in key):
                        pairs.append((key, name))
                if pipe.process.wait(timeout=1) != 0:
                    raise VisionError("请检查 agy 登录状态。")
    except (OSError, subprocess.SubprocessError):
        raise VisionError("无法读取 Antigravity 模型。") from None
    return _available(pairs)
