"""A private DevTools connection to one workspace-owned Google Chrome Stable."""
import json
import os
from pathlib import Path
import subprocess
import threading


def installed_chrome():
    for env in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        root = os.environ.get(env)
        if root:
            exe = Path(root) / "Google/Chrome/Application/chrome.exe"
            if exe.is_file():
                return exe
    return None


class ChromePipe:
    def __init__(self, profile, dispatch):
        import msvcrt

        exe = installed_chrome()
        if not exe:
            raise FileNotFoundError("未找到 Google Chrome Stable")
        profile = Path(profile).resolve()
        profile.mkdir(parents=True, exist_ok=True)
        self.dispatch = dispatch
        self._pending = {}
        self._lock = threading.Lock()
        self._seq = 0
        self.closed = False
        child_read, self._write = os.pipe()
        self._read, child_write = os.pipe()
        try:
            for fd in (child_read, child_write):
                os.set_inheritable(fd, True)
            handles = [msvcrt.get_osfhandle(fd) for fd in (child_read, child_write)]
            startup = subprocess.STARTUPINFO()
            startup.lpAttributeList = {"handle_list": handles}
            self.process = subprocess.Popen(
                [str(exe), "--headless=new", "--remote-debugging-pipe",
                 f"--remote-debugging-io-pipes={handles[0]},{handles[1]}",
                 f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                 "--disable-background-networking", "about:blank"],
                startupinfo=startup, close_fds=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW)
        except BaseException:
            os.close(self._read)
            os.close(self._write)
            raise
        finally:
            os.close(child_read)
            os.close(child_write)
        self._reader = threading.Thread(target=self._receive, name="Chrome workspace pipe", daemon=True)
        self._reader.start()
        try:
            self.version = self.call("Browser.getVersion", timeout=8)["product"]
        except BaseException:
            self.close()
            raise

    def _receive(self):
        buffer = bytearray()
        try:
            while True:
                part = os.read(self._read, 65536)
                if not part:
                    break
                packets = part.split(b"\0")
                for tail in packets[:-1]:
                    buffer.extend(tail)
                    msg = json.loads(buffer)
                    buffer.clear()
                    with self._lock:
                        waiting = self._pending.pop(msg.get("id"), None)
                    if waiting:
                        waiting[1].append(msg)
                        waiting[0].set()
                    elif not self.closed:
                        self.dispatch(msg)
                buffer.extend(packets[-1])
        except (ValueError, OSError, RuntimeError):
            pass
        finally:
            os.close(self._read)
            with self._lock:
                waiting, self._pending = self._pending, {}
                self.closed = True
            for event, result in waiting.values():
                result.append({"error": {"message": "Chrome 已关闭"}})
                event.set()
            self.dispatch({"method": "Workspace.disconnected"})

    def send(self, method, params=None, session=None, waiter=None):
        with self._lock:
            if self.closed:
                raise OSError("Chrome 已关闭")
            self._seq += 1
            msg = {"id": self._seq, "method": method, "params": params or {}}
            if session:
                msg["sessionId"] = session
            if waiter:
                self._pending[self._seq] = waiter
            payload = json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\0"
            try:
                os.write(self._write, payload)
            except OSError:
                self._pending.pop(self._seq, None)
                raise
            return self._seq

    def call(self, method, params=None, session=None, timeout=4):
        event, result = threading.Event(), []
        seq = self.send(method, params, session, (event, result))
        if not event.wait(timeout):
            with self._lock:
                self._pending.pop(seq, None)
            raise TimeoutError(f"Chrome 响应超时 ({method})")
        message = result[0]
        if "error" in message:
            raise OSError(message["error"].get("message", method))
        return message.get("result", {})

    def close(self):
        if self._write is None:
            return
        try:
            if not self.closed:
                self.send("Browser.close")
            self.process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            if self.process.poll() is None:
                self.process.terminate()
                self.process.wait(timeout=4)
        finally:
            os.close(self._write)
            self._write = None
            self._reader.join(timeout=1)
