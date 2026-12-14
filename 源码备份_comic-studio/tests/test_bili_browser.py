"""Offline routing checks. Run this file separately on Windows to exercise both engines."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QUrl
from PyQt6.QtTest import QTest
from PyQt6.QtWebEngineCore import QWebEnginePage
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication

from desktop.browser_pane import BrowserPane, ChromeView, _is_bili_manga
from desktop.chrome_pipe import installed_chrome


HOME = "https://manga.bilibili.com/"
READER = HOME + "mc25969/290775"


class BiliAddressTests(unittest.TestCase):
    def test_match_only_the_manga_host(self):
        for url in (HOME, QUrl(READER), "https://MANGA.BILIBILI.COM/detail/mc1?from=test"):
            self.assertTrue(_is_bili_manga(url), url)
        for url in (None, "about:blank", "https://www.bilibili.com/", "https://manga.bilibili.com.example.org/",
                    "https://manga.bilibili.com@example.org/", "https://example.org/?next=" + READER,
                    "file://manga.bilibili.com/comic.html"):
            self.assertFalse(_is_bili_manga(url), url)


@unittest.skipUnless(sys.platform == "win32" and installed_chrome()
                     and os.environ.get("QT_QPA_PLATFORM", "windows") == "windows",
                     "Requires Chrome Stable and the native Windows Qt WebEngine platform")
class MixedBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([sys.executable])
        if cls.app.platformName() != "windows":
            raise unittest.SkipTest("Qt WebEngine needs the native window system")

    def setUp(self):
        self.enterContext(patch.dict(os.environ, COMICSTUDIO_BROWSER="chrome"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        # Real widgets/profile and Chrome target lifecycle, no outbound navigation.
        self.qt_load = self.enterContext(patch.object(QWebEngineView, "setUrl"))
        self.pane = BrowserPane(root / "profile", data_dir=root, project_id="chapter",
                                import_batch=lambda images: False)
        self.addCleanup(self.pane.close_workspace)
        self.assertIsNotNone(self.pane.chrome)
        self.tabs = self.pane.tabs

    def test_bookmark_and_reader_popup_share_profile(self):
        first = self.pane.add_web_tab("about:blank")
        self.assertIsInstance(first, ChromeView)
        self.assertIsNone(self.pane.profile)
        self.pane.open_url_in_current_or_new(HOME)
        home = self.tabs.currentWidget()
        self.assertIsInstance(home, QWebEngineView)
        self.qt_load.assert_called_once_with(QUrl(HOME))
        self.pane.open_url_in_current_or_new(HOME + "detail/mc25969")
        self.assertIs(home, self.tabs.currentWidget())
        popup = home.page().createWindow(QWebEnginePage.WebWindowType.WebBrowserTab)
        self.assertIs(popup, self.tabs.currentWidget().page())
        self.assertIs(popup.profile(), home.page().profile())
        self.assertIs(first, self.tabs.widget(0))
        self.pane.open_url_in_current_or_new("about:blank")
        self.assertIsInstance(self.tabs.currentWidget(), ChromeView)

    def test_restore_and_follow_link_in_background_tab(self):
        self.pane.restore_workspace({"tabs": [
            {"url": "about:blank", "zoom": 1.25}, {"url": READER, "zoom": 1.5}], "active": 1})
        self.qt_load.assert_called_once_with(QUrl(READER))
        active = self.tabs.currentWidget()
        self.assertIsInstance(active, QWebEngineView)
        self.assertEqual(active.zoomFactor(), 1.5)
        first = self.tabs.widget(0)
        self.assertIsInstance(first, ChromeView)
        # Finish the real about:blank navigation before simulating the next URL.
        for _ in range(150):
            if first._workspace_loaded:
                break
            QTest.qWait(20)
        self.assertTrue(first._workspace_loaded)
        first._navigated({"id": "test", "url": HOME})
        QTest.qWait(30)
        self.assertEqual(self.tabs.count(), 2)
        self.assertIs(active, self.tabs.currentWidget())
        self.assertIsInstance(self.tabs.widget(0), QWebEngineView)
        self.assertEqual(self.tabs.widget(0).zoomFactor(), 1.25)
        self.qt_load.assert_called_with(QUrl(HOME))

    def test_stale_navigation_cannot_replace_a_changed_or_closed_tab(self):
        view = self.pane.add_web_tab()
        self.pane.add_web_tab()
        view._navigated({"id": "test", "url": READER})
        view._navigated({"id": "test", "url": "about:blank"})
        self.app.processEvents()
        self.assertIs(self.tabs.widget(0), view)
        view._navigated({"id": "test", "url": READER})
        self.pane._close_tab(0)
        self.app.processEvents()
        self.assertEqual(self.tabs.count(), 1)
        self.qt_load.assert_not_called()

    def test_reader_retries_only_index_failure_once_and_ignores_late_results(self):
        view = self.pane.add_web_tab(READER)
        callbacks = []
        with patch.object(view, "url", return_value=QUrl(READER)), \
                patch.object(view, "reload") as reload_page, \
                patch.object(view.page(), "runJavaScript", side_effect=lambda js, done: callbacks.append(done)):
            self.pane._watch_bili_reader(view)
            callbacks.pop()("ready")
            self.pane._watch_bili_reader(view)
            self.pane._chapter_document_left(view)
            callbacks.pop()("index_error")
            reload_page.assert_not_called()
            self.pane._watch_bili_reader(view)
            callbacks.pop()("index_error")
            self.pane._chapter_document_left(view)
            self.pane._watch_bili_reader(view)
            self.assertFalse(callbacks)
            reload_page.assert_called_once_with()
