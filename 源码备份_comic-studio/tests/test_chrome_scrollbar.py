import sys
import tempfile
import unittest
from pathlib import Path

from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt, QUrl
from PyQt6.QtGui import QMouseEvent, QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from desktop.chrome_pipe import installed_chrome
from desktop.chrome_view import ChromeSession, ChromeView


@unittest.skipUnless(sys.platform == "win32" and installed_chrome(), "Requires Chrome Stable on Windows")
class ScrollbarDragTests(unittest.TestCase):
    def test_drag_in_page_and_nested_scroller_at_two_zoom_levels(self):
        app = QApplication.instance() or QApplication([])
        owner = QWidget()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            page = Path(work) / "chapter.html"
            page.write_text("""<!doctype html><meta charset=utf-8><style>
                *{box-sizing:border-box}body{margin:0;width:2500px;height:4800px}
                #panel{margin:40px;width:300px;height:240px;overflow-y:scroll}
                #panel>div{height:2000px}</style><section id=panel><div>Page</div></section>""",
                            encoding="utf-8")
            browser = ChromeSession(Path(work) / "profile", owner)
            try:
                view = ChromeView(browser)
                view.resize(680, 580)
                view.show()
                view.setUrl(QUrl.fromLocalFile(str(page)))

                def read(expression):
                    result = browser.pipe.call("Runtime.evaluate", {"expression": expression,
                                                "returnByValue": True}, view.session)
                    return result["result"].get("value")

                for _ in range(100):
                    if read("document.getElementById('panel') !== null"):
                        break
                    QTest.qWait(20)
                else:
                    self.fail("Test chapter did not load")

                none, left = Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton

                def mouse(kind, point, button, held):
                    local = QPointF(point) * view.zoomFactor()
                    event = QMouseEvent(kind, local, view.mapToGlobal(local), button, held,
                                        Qt.KeyboardModifier.NoModifier)
                    app.sendEvent(view, event)
                    QTest.qWait(25)

                for zoom in (1.0, 1.25):
                    view.setZoomFactor(zoom)
                    QTest.qWait(100)
                    for axis, prop in (("vertical", "scrollY"), ("horizontal", "scrollX"),
                                       ("nested", "panel.scrollTop")):
                        with self.subTest(zoom=zoom, axis=axis):
                            read("scrollTo(0,0);panel.scrollTop=0")
                            width, height = read("[innerWidth,innerHeight]")
                            start, delta = {
                                "vertical": (QPoint(width - 7, 30), QPoint(0, 140)),
                                "horizontal": (QPoint(35, height - 7), QPoint(160, 0)),
                                "nested": (QPoint(333, 61), QPoint(0, 95)),
                            }[axis]
                            mouse(QEvent.Type.MouseButtonPress, start, left, left)
                            for step in range(1, 6):
                                mouse(QEvent.Type.MouseMove, start + delta * (step / 5), none, left)
                            held_position = read(prop)
                            self.assertGreater(held_position, 100, "thumb did not follow the mouse")
                            mouse(QEvent.Type.MouseButtonRelease, start + delta, left, none)
                            mouse(QEvent.Type.MouseMove, start, none, none)
                            self.assertEqual(read(prop), held_position, "drag continued after release")

                read("scrollTo(0,0)")
                local = QPointF(500, 350)
                wheel = QWheelEvent(local, view.mapToGlobal(local), QPoint(), QPoint(0, -120),
                                    none, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
                app.sendEvent(view, wheel)
                for _ in range(30):
                    QTest.qWait(20)
                    if read("scrollY") > 0:
                        break
                self.assertGreater(read("scrollY"), 0)
            finally:
                browser.close()
                owner.close()
