"""Exercise real rendering and focus traversal on local, network-free test pages."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QPoint, Qt, QUrl
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton, QSplitter

from config import DEFAULT_SETTINGS
from desktop.browser_pane import BrowserPane, ChromeView, QWebEngineView
from desktop.chrome_pipe import installed_chrome
from desktop.storyboard_pane import StoryboardPane
from engines.project_store import create_project


@unittest.skipUnless(sys.platform == "win32" and os.getenv("QT_QPA_PLATFORM", "windows") == "windows",
                     "Run separately with native Windows Qt")
class CapturePositionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([sys.executable])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        cfg = {**DEFAULT_SETTINGS, "data_dir": str(self.root)}
        self.enterContext(patch("desktop.storyboard_pane.load_settings", return_value=cfg))
        book = create_project(self.root / "projects", "测试", "测试")
        self.split = QSplitter()
        self.board = StoryboardPane(self.split)
        self.browser = BrowserPane(self.root / "profile", self.split, data_dir=self.root,
                                   project_id=book["id"], import_batch=self.board.receive_batch_images)
        self.split.insertWidget(0, self.browser)
        self.board.request_snip_on_left.connect(self.browser.start_snip)
        self.browser.screenshot_captured.connect(self.board.receive_screenshot)
        self.split.resize(1650, 800)
        self.split.show()
        self.split.activateWindow()
        self.addCleanup(self.close_window)
        self.button = next(b for b in self.board.row_widgets[book["panels"][0]["id"]].findChildren(QPushButton)
                           if b.text() == "截")

    def close_window(self):
        self.browser.close_workspace()
        self.split.close()
        self.split.deleteLater()
        QTest.qWait(50)

    def wait_until(self, condition):
        for _ in range(250):
            if condition():
                return
            QTest.qWait(20)
        self.fail("Timed out waiting for browser")

    def js(self, expression):
        result = []
        self.view.page().runJavaScript(expression, result.append)
        self.wait_until(lambda: result)
        return result[0]

    def exercise(self, use_qt, nested):
        page = self.root / "reader.html"
        style = "main{height:100vh;overflow:auto}" if nested else ""
        page.write_text('<!doctype html><style>*{margin:0}' + style + '</style>'
                        '<main><div style="height:7000px;background:linear-gradient(red,blue)"></div>'
                        '<button id="last">Next</button></main>', encoding="utf-8")
        self.view = self.browser.add_web_tab(QUrl.fromLocalFile(str(page)).toString(), use_qt=use_qt)
        self.assertIsInstance(self.view, QWebEngineView if use_qt else ChromeView)
        self.wait_until(lambda: self.view._workspace_loaded)
        QTest.qWait(150)
        scroller = "document.querySelector('main')" if nested else "document.scrollingElement"
        self.js(f"window.sc={scroller};sc.scrollTop=2137")
        QTest.qWait(90)
        before = self.js("sc.scrollTop")
        self.assertEqual(before, 2137)
        QTest.mouseClick(self.button, Qt.MouseButton.LeftButton)
        overlay = self.browser.snip_overlay
        self.wait_until(overlay.isVisible)
        start = self.view.mapTo(self.browser.tabs, QPoint(80, 70))
        end = start + QPoint(150, 130)
        QTest.mousePress(overlay, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(overlay, end)
        QTest.mouseRelease(overlay, Qt.MouseButton.LeftButton, pos=end)
        QTest.qWait(400)
        self.assertTrue(self.board.project["panels"][0].get("image_rel"))
        self.assertEqual(self.js("document.activeElement.id"), "")
        self.assertEqual(self.js("sc.scrollTop"), before)

        # Keyboard entry can start with the web renderer itself focused.
        self.view.setFocus()
        self.browser.start_snip()
        self.wait_until(overlay.isVisible)
        QTest.mouseClick(overlay, Qt.MouseButton.RightButton)
        QTest.qWait(120)
        self.assertEqual(self.js("sc.scrollTop"), before)
        self.browser.start_smart_snap()
        snap = self.browser.snap_overlay
        self.wait_until(snap.isVisible)
        QTest.mousePress(snap, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(snap, end)
        QTest.mouseRelease(snap, Qt.MouseButton.LeftButton, pos=end)
        QTest.qWait(150)
        self.assertTrue(self.board.project["panels"][1].get("image_rel"))
        self.assertEqual(self.js("sc.scrollTop"), before)
        self.assertEqual(self.js("document.activeElement.id"), "")
        self.js("sc.scrollTop+=300")
        QTest.qWait(100)
        self.assertEqual(self.js("sc.scrollTop"), before + 300)

    def test_qt_document(self):
        self.exercise(True, False)

    def test_qt_reader(self):
        self.exercise(True, True)

    @unittest.skipUnless(installed_chrome(), "needs Chrome Stable")
    def test_chrome_document(self):
        self.exercise(False, False)

    @unittest.skipUnless(installed_chrome(), "needs Chrome Stable")
    def test_chrome_reader(self):
        self.exercise(False, True)
