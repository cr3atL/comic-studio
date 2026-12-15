"""One-shot ACP v1 client. No project paths, tools or transcripts on the client side."""
import base64
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time

from comicstudio_version import APP_VERSION


_MAX_LINE = 4 * 1024 * 1024
_MAX_TRAFFIC = 32 * 1024 * 1024
_MAX_REPLY = 1024 * 1024


class VisionError(RuntimeError):
    """Safe to display. Never include provider content, prompts or account data."""


class AntigravityError(VisionError):
    pass


def find_agy() -> str | None:
    """Prefer the installed binary. Never launch a shell wrapper or search the project."""
    binary = "agy.exe" if os.name == "nt" else "agy"
    locations = []
    if os.environ.get("LOCALAPPDATA"):
        locations.append(Path(os.environ["LOCALAPPDATA"]) / "agy" / "bin")
    locations.append(Path.home() / ".local" / "bin")
    return find_binary(binary, locations)


def find_binary(binary, locations):
    locations = list(locations)
    locations.extend(Path(item.strip('"')) for item in os.get_exec_path() if item)
    for folder in locations:
        if not folder.is_absolute():
            continue
        try:
            target = (folder / binary).resolve(strict=True)
            if target.parent != Path.cwd().resolve() and target.is_file() and os.access(target, os.X_OK):
                if os.name != "nt" or target.suffix.lower() == ".exe":
                    return str(target)
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def _command(exe):
    return [exe, "acp", "--stdio", "--sandbox", "--disable-telemetry",
            "--include-default-customizations=false", "--log-file", os.devnull]


def _environment():
    # Keep the CLI's local sign-in and standard proxy settings, not unrelated app secrets.
    allowed = {"PATH", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
               "USERNAME", "USER", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA",
               "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "COMSPEC", "PATHEXT",
               "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
               "XDG_CONFIG_HOME", "XDG_DATA_HOME", "LANG", "LC_ALL"}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


def _windows_job(process):
    """Keep any CLI workers scoped to this request; never terminate by process name."""
    if os.name != "nt":
        return None
    import ctypes
    # The shipping V10 Python archive has ctypes but omits ctypes.wintypes.
    handle_type = ctypes.c_void_p
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = handle_type
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        return None
    handle = handle_type(job)
    if not kernel.AssignProcessToJobObject(handle, handle_type(int(process._handle))):
        kernel.CloseHandle(handle)
        return None

    def close():
        kernel.TerminateJobObject(handle, 1)
        kernel.CloseHandle(handle)
    return close


def _parse_reply(text):
    text = text.strip()
    fenced = re.fullmatch(r"\x60{3}(?:json)?\s*(.*?)\s*\x60{3}", text, re.I | re.S)
    if fenced:
        text = fenced.group(1)

    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError
        return obj

    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError
        return number

    try:
        obj = json.loads(text, object_pairs_hook=unique, parse_constant=finite, parse_float=finite)
        if isinstance(obj, dict):
            return obj
    except (ValueError, RecursionError):
        pass
    raise AntigravityError("视觉模型未返回有效的 JSON 对象。")


class _PipeTransport:
    version = "2.0"
    name = "Antigravity"
    error = AntigravityError

    def __init__(self, process, check):
        self.process = process
        self.check = check
        self.request_id = 0
        self.incoming = queue.SimpleQueue()
        self.outgoing = queue.Queue(maxsize=16)
        # Both pipe directions may block, even while sending the first image.
        self.threads = [threading.Thread(target=fn, daemon=True) for fn in (self._read, self._write)]
        for thread in self.threads:
            thread.start()

    def _read(self):
        total = 0
        try:
            for _ in range(20000):
                line = self.process.stdout.readline(_MAX_LINE + 1)
                total += len(line)
                if not line:
                    break
                if len(line) > _MAX_LINE or total > _MAX_TRAFFIC:
                    self.incoming.put(b"")
                    return
                if line.strip():
                    self.incoming.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self.incoming.put(None)

    def _write(self):
        try:
            with self.process.stdin as stream:
                while (data := self.outgoing.get()) is not None:
                    stream.write(data)
                    stream.flush()
        except (OSError, ValueError):
            self.incoming.put(None)

    def send(self, **message):
        data = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, separators=(",", ":"))
        try:
            self.outgoing.put_nowait((data + "\n").encode("utf-8"))
        except queue.Full:
            raise self.error(f"{self.name} 通信阻塞。") from None

    def read_line(self):
        while True:
            self.check()
            try:
                line = self.incoming.get(timeout=0.05)
            except queue.Empty:
                continue
            if line == b"":
                raise self.error(f"{self.name} 返回的数据过大。")
            return line

    def _next(self):
        line = self.read_line()
        if line is None:
            raise self.error(f"{self.name} 连接已断开，请检查 CLI 与登录状态。")
        message = json.loads(line)
        if not isinstance(message, dict) or message.get("jsonrpc", self.version) != "2.0":
            raise self.error(f"{self.name} 协议响应无效。")
        return message

    def close(self):
        try:
            self.outgoing.put_nowait(None)
            self.process.wait(timeout=0.25)
        except (queue.Full, subprocess.TimeoutExpired):
            pass


class _Connection(_PipeTransport):
    version = None  # ACP requires an explicit jsonrpc version.

    def __init__(self, process, check):
        super().__init__(process, check)
        self.session = ""
        self.pending_prompt = False
        self.chunks = []
        self.length = 0

    def _notification(self, event):
        method = event["method"]
        params = event.get("params") or {}
        if "id" in event:
            if method == "session/request_permission":
                # Never select an approval, even if the agent offers no reject option.
                self.send(id=event["id"], result={"outcome": {"outcome": "cancelled"}})
            else:
                self.send(id=event["id"], error={"code": -32601, "message": "Method unavailable"})
            return
        if method != "session/update" or not self.pending_prompt or params.get("sessionId") != self.session:
            return
        update = params.get("update") or {}
        if update.get("sessionUpdate") != "agent_message_chunk":
            return
        content = update.get("content") or {}
        if content.get("type") == "text":
            part = content["text"]
            self.length += len(part.encode("utf-8"))
            if self.length > _MAX_REPLY:
                raise AntigravityError("视觉模型回复过长。")
            self.chunks.append(part)

    def call(self, method, **params):
        self.check()
        self.request_id += 1
        self.pending_prompt = method == "session/prompt"
        self.send(id=self.request_id, method=method, params=params)
        while True:
            event = self._next()
            if "method" in event:
                self._notification(event)
                continue
            if type(event.get("id")) is not int or event["id"] != self.request_id:
                raise AntigravityError("Antigravity 响应与本次请求不匹配。")
            self.pending_prompt = False
            if "error" in event:
                if event["error"].get("code") == -32000:
                    raise AntigravityError("请先在终端运行 agy 并登录。")
                raise AntigravityError("Antigravity 请求失败，请检查模型、登录状态或可用额度。")
            result = event.get("result")
            if not isinstance(result, dict):
                raise AntigravityError("Antigravity 响应不完整。")
            return result

    def close(self):
        if self.pending_prompt:
            try:
                self.send(method="session/cancel", params={"sessionId": self.session})
            except AntigravityError:
                pass
        super().close()


def _configure(conn, session, model):
    options = session.get("configOptions") or []
    mode = next((o.get("currentValue") for o in options if o.get("category") == "mode" or o.get("id") == "mode"),
                (session.get("modes") or {}).get("currentModeId"))
    if mode in ("auto", "accept-edits"):
        conn.call("session/set_mode", sessionId=conn.session, modeId="default")
    if not model:
        return
    # agy models includes the reasoning level in each modelId. Its configOptions
    # model selector lists only families, so prefer the exact session modelId.
    models = session.get("models") or {}
    if any(item.get("modelId") == model for item in models.get("availableModels", [])):
        if models.get("currentModelId") != model:
            conn.call("session/set_model", sessionId=conn.session, modelId=model)
        return
    config = next((o for o in options if o.get("category") == "model" or o.get("id") == "model"), None)
    if config:
        selected = model
        for item in config.get("options", []):
            for option in item.get("options", [item]):
                if model in (option.get("name"), option.get("value")):
                    selected = option["value"]
        if selected != config.get("currentValue"):
            changed = conn.call("session/set_config_option", sessionId=conn.session,
                                configId=config["id"], value=selected)
            if not any(o.get("id") == config["id"] and o.get("currentValue") == selected
                       for o in changed.get("configOptions", [])):
                raise AntigravityError("Antigravity 未确认所选模型。")
    else:
        conn.call("session/set_model", sessionId=conn.session, modelId=model)


@contextmanager
def cli_connection(command, cwd, check, transport, *, env=None):
    """Bound both pipes and stop just this CLI process tree, including on cancellation."""
    if env is None:
        env = _environment()
    process = subprocess.Popen(
        command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=os.name != "nt",
    )
    job = conn = None
    try:
        job = _windows_job(process)
        conn = transport(process, check)
        yield conn
    finally:
        if conn:
            conn.close()
        if job:
            job()
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
        if conn:
            for thread in conn.threads:
                thread.join(timeout=0.5)
        process.stdout.close()
        process.stdin.close()


class AntigravityClient:
    def __init__(self, model="", timeout=150, cancelled=None):
        self.model = model.strip()
        self.timeout = float(timeout)
        self.cancelled = cancelled

    def request(self, prompt: str, images: list[bytes]) -> dict:
        deadline = time.monotonic() + self.timeout

        def check():
            if self.cancelled and self.cancelled():
                raise AntigravityError("已取消视觉分析。")
            if not math.isfinite(deadline) or time.monotonic() >= deadline:
                raise AntigravityError("Antigravity 视觉分析超时。")

        check()
        validate_request(prompt, images)
        exe = find_agy()
        if not exe:
            raise AntigravityError("未找到 Antigravity CLI，请安装 agy 并登录。")
        try:
            with tempfile.TemporaryDirectory(prefix="comic-vision-", ignore_cleanup_errors=True) as cwd:
                return self._request(exe, cwd, prompt, images, check)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise AntigravityError("无法完成视觉分析，请检查 Antigravity CLI 版本和连接。") from None

    def _request(self, exe, cwd, prompt, images, check):
        with cli_connection(_command(exe), cwd, check, _Connection) as conn:
            init = conn.call("initialize", protocolVersion=1, clientCapabilities={},
                             clientInfo={"name": "comicstudio", "version": APP_VERSION})
            if init.get("protocolVersion") != 1:
                raise AntigravityError("当前 Antigravity CLI 不支持 ACP v1。")
            caps = (init.get("agentCapabilities") or {}).get("promptCapabilities") or {}
            if images and caps.get("image") is not True:
                raise AntigravityError("当前 Antigravity CLI 不支持图片输入。")
            session = conn.call("session/new", cwd=cwd, mcpServers=[])
            conn.session = session["sessionId"]
            if not isinstance(conn.session, str) or not conn.session:
                raise AntigravityError("Antigravity 未创建有效会话。")
            _configure(conn, session, self.model)
            blocks = [{"type": "text", "text": prompt}]
            for image in images:
                check()
                blocks.append({"type": "image", "mimeType": "image/jpeg",
                               "data": base64.b64encode(image).decode("ascii")})
            end = conn.call("session/prompt", sessionId=conn.session, prompt=blocks)
            if end.get("stopReason") != "end_turn":
                raise AntigravityError("视觉模型未完整返回结果。")
            return _parse_reply("".join(conn.chunks))



def validate_request(prompt, images):
    if not isinstance(prompt, str) or not prompt.strip():
        raise AntigravityError("缺少视觉分析指令。")
    if not isinstance(images, list) or any(
            not isinstance(img, bytes) or not img.startswith(b"\xff\xd8") or not img.endswith(b"\xff\xd9")
            for img in images):
        raise AntigravityError("视觉分析只接受 JPEG 缩略图。")
