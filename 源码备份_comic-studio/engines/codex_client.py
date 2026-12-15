"""Ephemeral Codex CLI app-server sessions, using only stdio and in-memory images."""
import base64
from contextlib import contextmanager
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time

from comicstudio_version import APP_VERSION
from engines.antigravity_client import (
    VisionError, _environment, _MAX_REPLY, _parse_reply, _PipeTransport,
    cli_connection, find_binary, validate_request,
)


class CodexError(VisionError):
    """Only safe, local diagnostics may be displayed in the storyboard."""


def find_codex():
    paths = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        paths.append(Path(local) / "Programs" / "OpenAI" / "Codex" / "bin")
    paths.append(Path.home() / ".local" / "bin")
    return find_binary("codex.exe" if os.name == "nt" else "codex", paths)


def _command(exe):
    return [exe, "app-server", "--listen", "stdio://",
            "-c", 'approval_policy="never"', "-c", 'sandbox_mode="read-only"',
            "-c", 'web_search="disabled"', "-c", "features.shell_tool=false",
            "-c", "features.apps=false", "-c", "features.multi_agent=false",
            "-c", "mcp_servers={}"]


class _CodexPipe(_PipeTransport):
    name = "Codex"
    error = CodexError

    def _event(self):
        while True:
            event = self._next()
            if "method" in event and "id" in event:
                # No interactive approvals, external tool calls or sign-in flows.
                self.send(id=event["id"], error={"code": -32601, "message": "Unavailable"})
                continue
            return event

    def call(self, method, **params):
        self.check()
        self.request_id += 1
        self.send(method=method, id=self.request_id, params=params)
        while True:
            event = self._event()
            if "method" in event:
                continue
            if type(event.get("id")) is not int or event["id"] != self.request_id:
                raise CodexError("Codex 请求与响应不匹配。")
            if "error" in event or not isinstance(event.get("result"), dict):
                raise CodexError("Codex 请求失败，请检查 CLI 版本、登录状态和所选模型。")
            return event["result"]

    def image_models(self):
        params = {"limit": 100, "includeHidden": False}
        for _ in range(10):
            page = self.call("model/list", **params)
            for item in page["data"]:
                modalities = item.get("inputModalities")
                key = item.get("model") or item.get("id")
                if (not item.get("hidden") and isinstance(key, str) and key.strip()
                        and (modalities is None or "image" in modalities)):
                    yield key, item.get("displayName"), item.get("isDefault") is True
            cursor = page.get("nextCursor")
            if not cursor or cursor == params.get("cursor"):
                break
            params["cursor"] = cursor

    def analyze(self, cwd, model, prompt, images):
        options = dict(cwd=cwd, ephemeral=True, sandbox="read-only", approvalPolicy="never",
                       baseInstructions="只分析所附素材并输出一个 JSON 对象。禁止使用工具、访问文件或联网。")
        if model:
            options["model"] = model
        started = self.call("thread/start", **options)
        thread_id = started["thread"]["id"]
        if not isinstance(thread_id, str) or not thread_id or started["thread"].get("ephemeral") is False:
            raise CodexError("Codex 未创建临时会话。")
        if model and started.get("model", model) != model:
            raise CodexError("Codex 未确认所选模型。")
        blocks = [{"type": "text", "text": prompt, "text_elements": []}]
        for image in images:
            self.check()
            url = "data:image/jpeg;base64," + base64.b64encode(image).decode("ascii")
            blocks.append({"type": "image", "url": url})
        turn = self.call("turn/start", threadId=thread_id, input=blocks)["turn"]
        turn_id = turn["id"]
        if not turn_id or turn.get("status") in ("failed", "interrupted"):
            raise CodexError("Codex 未启动分析，请检查模型与登录状态。")
        reply = ""
        while True:
            event = self._event()
            params = event.get("params") or {}
            if params.get("threadId") != thread_id:
                continue
            if event.get("method") == "item/completed" and params.get("turnId") == turn_id:
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer"):
                    reply = item["text"]
                    if not isinstance(reply, str) or len(reply.encode("utf8")) > _MAX_REPLY:
                        raise CodexError("Codex 回复无效或过长。")
            if event.get("method") == "turn/completed" and params["turn"]["id"] == turn_id:
                error = params["turn"].get("error") or {}
                if error.get("codexErrorInfo") == "modelNotFound":
                    raise CodexError("当前账号无法使用该 Codex 模型，请刷新列表并重新选择。")
                if params["turn"].get("status") != "completed" or not reply:
                    raise CodexError("Codex 分析未完成，请检查登录状态、图片支持和可用额度。")
                return _parse_reply(reply)


@contextmanager
def codex_session(timeout, cancelled=None):
    deadline = time.monotonic() + timeout

    def check():
        if cancelled and cancelled():
            raise CodexError("已取消视觉分析。")
        if not math.isfinite(deadline) or time.monotonic() >= deadline:
            raise CodexError("Codex 请求超时。")

    check()
    exe = find_codex()
    if not exe:
        raise CodexError("未找到 Codex CLI，请安装 codex 并登录。")
    env = _environment()
    if os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.environ["CODEX_HOME"]
    try:
        with tempfile.TemporaryDirectory(prefix="comic-codex-", ignore_cleanup_errors=True) as cwd:
            with cli_connection(_command(exe), cwd, check, _CodexPipe, env=env) as pipe:
                pipe.call("initialize", clientInfo={"name": "comicstudio", "version": APP_VERSION})
                pipe.send(method="initialized", params={})
                yield pipe, cwd
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise CodexError("无法完成 Codex 请求，请检查 CLI 版本和连接。") from None


class CodexClient:
    def __init__(self, model="", timeout=150, cancelled=None):
        self.model = model.strip()
        self.timeout = float(timeout)
        self.cancelled = cancelled

    def request(self, prompt: str, images: list[bytes]) -> dict:
        validate_request(prompt, images)
        with codex_session(self.timeout, self.cancelled) as (pipe, cwd):
            if not self.model:
                # The CLI's config.toml can name a model unavailable to this account.
                # Pin the service default for the entire job, including later batches.
                self.model = next((key for key, _, default in pipe.image_models() if default), "")
            return pipe.analyze(cwd, self.model, prompt, images)
