"""Qt viewport for the workspace's privately owned Chrome rendering targets."""
import base64
from pathlib import Path
import shutil
import tempfile

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QRect, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QImage, QPainter, QPixmap
from PyQt6.QtWidgets import QFileDialog, QWidget

from desktop.chrome_pipe import ChromePipe
from desktop.browser_workspace import WATCH_READING_INPUT


class ChromeSession(QObject):
    message = pyqtSignal(dict)
    popup = pyqtSignal(str)
    status = pyqtSignal(str)

    def __init__(self, profile, parent):
        super().__init__(parent)
        self.views = {}
        self.callbacks = {}
        self.downloads = {}
        self.closed = False
        self.message.connect(self._message, Qt.ConnectionType.QueuedConnection)
        self.pipe = ChromePipe(profile, self.message.emit)
        self.staging = tempfile.TemporaryDirectory(prefix="comic-download-")
        try:
            self.pipe.call("Target.setDiscoverTargets", {"discover": True})
            self.pipe.call("Browser.setDownloadBehavior", {
                "behavior": "allowAndName", "downloadPath": self.staging.name, "eventsEnabled": True})
        except BaseException:
            self.close()
            raise

    def _message(self, msg):
        if self.closed:
            return
        if "id" in msg:
            entry = self.callbacks.pop(msg["id"], None)
            if entry and entry[0] in self.views:
                entry[1](msg.get("result", {}))
            return
        method, p = msg.get("method"), msg.get("params", {})
        if method == "Workspace.disconnected":
            callbacks, self.callbacks = self.callbacks, {}
            self.downloads.clear()
            for session, callback in callbacks.values():
                if session in self.views:
                    callback({})
            for view in list(self.views.values()):
                view.loadFinished.emit(False)
            self.status.emit("Chrome 已退出。返回大厅后可重新打开此分集。")
        elif method == "Target.targetCreated":
            info = p["targetInfo"]
            if info["type"] == "page" and any(v.target == info.get("openerId") for v in self.views.values()):
                self.popup.emit(info["targetId"])
        elif method == "Target.targetInfoChanged":
            info = p["targetInfo"]
            for view in self.views.values():
                if info["targetId"] == view.target:
                    view.set_title(info["title"])
        elif method == "Browser.downloadWillBegin":
            self.downloads[p["guid"]] = Path(p["suggestedFilename"]).name
        elif method == "Browser.downloadProgress" and p["state"] != "inProgress":
            name = self.downloads.get(p["guid"])
            if name and p["state"] == "completed":
                src = Path(self.staging.name) / p["guid"]
                dest, _ = QFileDialog.getSaveFileName(self.parent(), "保存下载文件", name)
                try:
                    if dest:
                        shutil.copyfile(src, dest)
                    src.unlink(missing_ok=True)
                except OSError as exc:
                    self.status.emit(f"下载文件保存失败：{exc}")
            self.downloads.pop(p["guid"], None)
        else:
            view = self.views.get(msg.get("sessionId"))
            if view:
                view.handle(method, p)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.callbacks.clear()
        self.views.clear()
        self.pipe.close()
        self.staging.cleanup()


class ChromeView(QWidget):
    urlChanged = pyqtSignal(QUrl)
    titleChanged = pyqtSignal(str)
    loadStarted = pyqtSignal()
    loadFinished = pyqtSignal(bool)
    loadProgress = pyqtSignal(int)

    def __init__(self, browser, target=None, *, blocked_hosts=()):
        super().__init__()
        self.browser = browser
        self.target = target or browser.pipe.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        self.session = browser.pipe.call("Target.attachToTarget", {
            "targetId": self.target, "flatten": True})["sessionId"]
        browser.views[self.session] = self
        self._url = QUrl("about:blank")
        self._title = ""
        self._zoom = 1.
        self._frame = QImage()
        self._casting = False
        self._failed = False
        self._press_count = 1
        self._main_frame = None
        self._main_loader = None
        self._blocked_hosts = blocked_hosts
        self._load_complete = False
        self._load_probe = QTimer(self)
        self._load_probe.setInterval(350)
        self._load_probe.timeout.connect(self._check_document)
        self._ime_rect = QRect(0, 0, 1, 18)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
        self.setMouseTracking(True)
        browser.pipe.call("Page.enable", session=self.session)
        if blocked_hosts:
            self.send("Fetch.enable", {"patterns": [{"urlPattern": "*://*" + host + "*"} for host in blocked_hosts]})
        browser.pipe.call("Page.addScriptToEvaluateOnNewDocument", {"source": WATCH_READING_INPUT}, self.session)
        self._initial_frame(browser.pipe.call("Page.getFrameTree", session=self.session))
        self._metrics()

    def _initial_frame(self, result):
        if "frameTree" in result:
            self._navigated(result["frameTree"]["frame"])

    def send(self, method, params=None, callback=None):
        if self.browser.closed or self.session not in self.browser.views:
            return
        try:
            seq = self.browser.pipe.send(method, params, self.session)
        except OSError:
            if callback:
                QTimer.singleShot(0, lambda: callback({}) if not sip.isdeleted(self) else None)
            return
        if callback:
            self.browser.callbacks[seq] = (self.session, callback)

    def _navigated(self, frame):
        if frame.get("parentId"):
            return
        self._main_frame = frame["id"]
        self._main_loader = frame.get("loaderId")
        self._load_complete = False
        self._failed = bool(frame.get("unreachableUrl"))
        self._url = QUrl(frame.get("unreachableUrl") or frame["url"])
        self.urlChanged.emit(self._url)

    def _check_document(self):
        if self._load_complete:
            return
        def checked(state):
            if self._load_complete or not isinstance(state, list) or len(state) != 3 or state[0] != "complete":
                return
            if not self._failed and QUrl(state[1]) != self._url:
                return
            self._load_complete = True
            self._load_probe.stop()
            self.set_title(state[2])
            self.loadFinished.emit(not self._failed)
        self.runJavaScript("[document.readyState,location.href,document.title]", checked)

    def handle(self, method, p):
        if method == "Fetch.requestPaused":
            host = QUrl(p["request"]["url"]).host().lower()
            if any(ad in host for ad in self._blocked_hosts):
                self.send("Fetch.failRequest", {"requestId": p["requestId"], "errorReason": "BlockedByClient"})
            else:
                self.send("Fetch.continueRequest", {"requestId": p["requestId"]})
        elif method == "Page.screencastFrame":
            self.send("Page.screencastFrameAck", {"sessionId": p["sessionId"]})
            self._frame = QImage.fromData(base64.b64decode(p["data"]))
            self.update()
        elif method == "Page.frameNavigated":
            self._navigated(p["frame"])
        elif method == "Page.navigatedWithinDocument" and p["frameId"] == self._main_frame:
            self._url = QUrl(p["url"])
            self.urlChanged.emit(self._url)
        elif method == "Page.frameStartedLoading" and p["frameId"] == self._main_frame:
            self._load_complete = False
            self._load_probe.start()
            self.loadStarted.emit()
        elif method == "Page.loadEventFired" or (method == "Page.frameStoppedLoading" and p["frameId"] == self._main_frame):
            self._check_document()

    def set_title(self, title):
        if isinstance(title, str) and title != self._title:
            self._title = title
            self.titleChanged.emit(title)

    def title(self):
        return self._title

    def chapter_resource_context(self):
        return self.browser.pipe, self.session, self._main_frame, self._main_loader

    def url(self):
        return self._url

    def setUrl(self, url):
        self._url = QUrl(url)
        self._load_complete = False
        self._load_probe.start()
        self.urlChanged.emit(self._url)
        self.send("Page.navigate", {"url": bytes(url.toEncoded()).decode("ascii")})

    def reload(self):
        self.send("Page.reload")

    def _history(self, step):
        def navigate(history):
            idx = history.get("currentIndex", 0) + step
            entries = history.get("entries", [])
            if 0 <= idx < len(entries):
                self.send("Page.navigateToHistoryEntry", {"entryId": entries[idx]["id"]})
        self.send("Page.getNavigationHistory", callback=navigate)

    def back(self):
        self._history(-1)

    def forward(self):
        self._history(1)

    def page(self):
        return self

    def runJavaScript(self, script, callback=None):
        def received(response):
            callback(response.get("result", {}).get("value"))
        self.send("Runtime.evaluate", {"expression": script, "returnByValue": True},
                  received if callback else None)

    def zoomFactor(self):
        return self._zoom

    def setZoomFactor(self, zoom):
        self._zoom = zoom
        self._metrics()

    def _metrics(self):
        self.send("Emulation.setDeviceMetricsOverride", {
            "width": max(1, round(self.width() / self._zoom)),
            "height": max(1, round(self.height() / self._zoom)),
            "deviceScaleFactor": self.devicePixelRatioF() * self._zoom, "mobile": False})

    def resizeEvent(self, event):
        self._metrics()
        super().resizeEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, "session"):
            self._metrics()
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            backwards = event.key() == Qt.Key.Key_Backtab or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            self._tab_focus(backwards)
            event.accept()
            return True
        return super().event(event)

    def _tab_focus(self, backwards):
        # Let Qt traverse beyond the browser when the HTML tab order ends.
        script = """(()=>{
          const nodes=[...document.querySelectorAll('a[href],button,input,textarea,select,[tabindex],[contenteditable]')]
            .filter(el=>!el.disabled && el.tabIndex>=0 && el.getClientRects().length);
          return [nodes.indexOf(document.activeElement),nodes.length];
        })()"""
        def move(result):
            index, count = result if isinstance(result, list) and len(result) == 2 else (-1, 0)
            if not count or (backwards and index == 0) or (not backwards and index == count-1):
                self.focusNextPrevChild(not backwards)
                return
            params = {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9, "modifiers": 8 if backwards else 0}
            self.send("Input.dispatchKeyEvent", dict(params, type="rawKeyDown"))
            self.send("Input.dispatchKeyEvent", dict(params, type="keyUp"))
        self.runJavaScript(script, move)

    def showEvent(self, event):
        self._metrics()
        self.send("Page.bringToFront")
        self.send("Page.startScreencast", {"format": "jpeg", "quality": 85})
        self._casting = True
        super().showEvent(event)

    def hideEvent(self, event):
        if self._casting:
            self.send("Page.stopScreencast")
            self._casting = False
        super().hideEvent(event)

    def grab(self):
        try:
            data = self.browser.pipe.call("Page.captureScreenshot", {
                "format": "png", "captureBeyondViewport": False}, self.session)
            pix = QPixmap()
            pix.loadFromData(base64.b64decode(data["data"]))
            pix.setDevicePixelRatio(self.devicePixelRatioF())
            return pix
        except (OSError, KeyError):
            self.browser.status.emit("Chrome 暂时无法采集当前画面")
            return QPixmap()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.white)
        if not self._frame.isNull():
            painter.drawImage(self.rect(), self._frame)

    def _mouse(self, event, kind):
        buttons = {Qt.MouseButton.LeftButton: "left", Qt.MouseButton.RightButton: "right",
                   Qt.MouseButton.MiddleButton: "middle"}
        held = event.buttons()
        button = event.button()
        if kind == "mouseMoved":
            # Qt moves report NoButton; Chrome's scrollbar drag also needs the held button name.
            button = next((key for key in buttons if held & key), Qt.MouseButton.NoButton)
        pos = event.position() / self._zoom
        self.send("Input.dispatchMouseEvent", {"type": kind, "x": pos.x(), "y": pos.y(),
                  "button": buttons.get(button, "none"), "buttons": held.value & 7,
                  "clickCount": self._press_count if kind != "mouseMoved" else 0,
                  "modifiers": self._modifiers(event)})
        event.accept()

    def mousePressEvent(self, event):
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._ime_rect.moveTopLeft(event.position().toPoint())
        self._press_count = 1
        self._mouse(event, "mousePressed")

    def mouseDoubleClickEvent(self, event):
        self._press_count = 2
        self._mouse(event, "mousePressed")

    def mouseMoveEvent(self, event):
        self._mouse(event, "mouseMoved")

    def mouseReleaseEvent(self, event):
        self._mouse(event, "mouseReleased")

    def wheelEvent(self, event):
        delta = event.pixelDelta()
        if delta.isNull():
            # Qt's Windows reader advances 20 logical pixels per configured line.
            lines = QGuiApplication.styleHints().wheelScrollLines()
            delta = event.angleDelta() * (20 * lines / 120)
        pos = event.position() / self._zoom
        self.send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": pos.x(), "y": pos.y(),
                  "deltaX": -delta.x() / self._zoom, "deltaY": -delta.y() / self._zoom,
                  "modifiers": self._modifiers(event)})
        event.accept()

    @staticmethod
    def _modifiers(event):
        mods = Qt.KeyboardModifier
        return sum(bit for flag, bit in ((mods.AltModifier, 1), (mods.ControlModifier, 2),
                   (mods.MetaModifier, 4), (mods.ShiftModifier, 8)) if event.modifiers() & flag)

    def _key(self, event, pressed):
        key = event.key()
        mods = self._modifiers(event)
        if pressed and mods == 2 and key == Qt.Key.Key_V:
            self.send("Input.insertText", {"text": QGuiApplication.clipboard().text()})
        else:
            names = {Qt.Key.Key_Left: "ArrowLeft", Qt.Key.Key_Right: "ArrowRight",
                     Qt.Key.Key_Up: "ArrowUp", Qt.Key.Key_Down: "ArrowDown", Qt.Key.Key_Return: "Enter",
                     Qt.Key.Key_Enter: "Enter", Qt.Key.Key_Backspace: "Backspace", Qt.Key.Key_Tab: "Tab",
                     Qt.Key.Key_Escape: "Escape", Qt.Key.Key_Delete: "Delete", Qt.Key.Key_PageUp: "PageUp",
                     Qt.Key.Key_PageDown: "PageDown", Qt.Key.Key_Home: "Home", Qt.Key.Key_End: "End"}
            text = event.text() if pressed and not mods & 7 else ""
            self.send("Input.dispatchKeyEvent", {
                "type": ("keyDown" if text else "rawKeyDown") if pressed else "keyUp",
                "key": names.get(key, event.text()), "text": text, "modifiers": mods,
                "windowsVirtualKeyCode": event.nativeVirtualKey() or (key if 0 < key < 256 else 0),
                "autoRepeat": event.isAutoRepeat()})
        event.accept()

    def keyPressEvent(self, event):
        self._key(event, True)

    def keyReleaseEvent(self, event):
        self._key(event, False)

    def inputMethodEvent(self, event):
        if event.commitString():
            self.send("Input.insertText", {"text": event.commitString()})
        preedit = event.preeditString()
        if preedit or not event.commitString():
            length = len(preedit.encode("utf-16-le")) // 2
            self.send("Input.imeSetComposition", {
                "text": preedit, "selectionStart": length, "selectionEnd": length})
        event.accept()

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            return self._ime_rect
        return super().inputMethodQuery(query)

    def dispose(self):
        if self.browser.views.pop(self.session, None) and not self.browser.pipe.closed:
            try:
                self.browser.pipe.send("Target.closeTarget", {"targetId": self.target})
            except OSError:
                pass
        self.browser.callbacks = {i: entry for i, entry in self.browser.callbacks.items()
                                  if entry[0] != self.session}
