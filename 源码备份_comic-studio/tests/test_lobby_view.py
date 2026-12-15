"""Lobby acceptance with temporary projects. Run in a fresh process per QT_SCALE_FACTOR."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QPoint, QRect, Qt, QTimer
from PyQt6.QtGui import QColor, QFontDatabase, QImage
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication, QDialogButtonBox, QLabel, QLineEdit, QMessageBox, QPushButton, QTextEdit, QToolTip,
)

from config import write_json_atomic
from comicstudio_version import APP_VERSION
from desktop.lobby_pane import LobbyPane
from desktop.update_controller import UpdateController
from engines.project_store import create_project, list_projects
from portable_update import STATE


class LobbyViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        if cls.app.platformName() == "offscreen" and os.name == "nt":
            for font in ("msyh.ttc", "msyhbd.ttc"):
                QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / font))

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="大厅验收-")
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.root = self.data / "projects"
        self.enterContext(patch("desktop.lobby_pane.load_settings", return_value={"data_dir": str(self.data)}))
        self.pane = LobbyPane()
        self.addCleanup(self.close_pane)
        scale = self.pane.devicePixelRatioF()
        self.pane.resize(round(1360 / scale), round(732 / scale))
        self.pane.show()
        QTest.qWait(20)
        self.opened = []
        self.pane.open_project_requested.connect(self.opened.append)

    def close_pane(self):
        self.pane.close()
        self.pane.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def project(self, series, name, stamp, color=None):
        ep = create_project(self.root, name, series)
        ep["updated_at"] = stamp
        if color:
            image = QImage(160, 240, QImage.Format.Format_RGB32)
            image.fill(QColor(color))
            image.save(str(self.root / ep["id"] / "images" / "cover.png"))
            ep["panels"][0]["image_rel"] = "images/cover.png"
        write_json_atomic(self.root / ep["id"] / "project.json", ep)
        return ep["id"]

    def modal(self, open_it, operate):
        """Relay assertions out of Qt's nested event loop."""
        errors = []

        def inside():
            dlg = self.app.activeModalWidget()
            try:
                self.assertIsNotNone(dlg)
                operate(dlg)
            except BaseException as exc:
                errors.append(exc)
            finally:
                if dlg and dlg.isVisible():
                    dlg.reject()

        QTimer.singleShot(30, inside)
        open_it()
        QTest.qWait(10)
        if errors:
            raise errors[0]

    def button(self, host, label):
        return next(b for b in host.findChildren(QPushButton) if b.text() == label and b.isVisible())

    def enter_name(self, dlg, name):
        edit = dlg.findChild(QLineEdit)
        edit.setText(name)
        QTest.keyClick(edit, Qt.Key.Key_Return)

    def tab_to(self, target):
        for _ in range(len(self.pane.findChildren(QPushButton)) + 12):
            if self.pane.focusWidget() is target:
                return
            QTest.keyClick(self.pane.focusWidget() or self.pane, Qt.Key.Key_Tab)
        self.fail(f"Tab did not reach {target.accessibleName() or target.text()}")

    def test_damaged_project_is_diagnosable_and_safe(self):
        pid = self.project("漫画", "第一集", 1)
        path = self.root / pid / "project.json"
        original = path.read_bytes()
        path.write_bytes(b"{")
        self.pane.refresh_projects()
        self.assertTrue(self.pane.failure_button.isVisible())
        self.assertIn(pid, self.pane._failures)
        self.assertNotEqual(self.pane.empty_label.text(), "作品库为空")
        self.assertEqual(path.read_bytes(), b"{")
        path.write_bytes(original)
        self.pane.refresh_projects()
        self.assertTrue(self.pane.failure_button.isHidden())
        self.assertIn("漫画", self.pane.cards)

    def test_stale_lobby_cannot_archive_another_edit(self):
        pid = self.project("漫画", "第一集", 1)
        self.pane.refresh_projects()
        path = self.root / pid / "project.json"
        path.write_bytes(path.read_bytes() + b" ")
        with patch("desktop.lobby_pane._confirm_archive", return_value=True), \
                patch("desktop.lobby_pane.QMessageBox.warning") as warning:
            self.pane._on_delete_series("漫画")
            warning.assert_called_once()
        self.assertTrue(path.is_file())

    def test_component_menu_connects_install_and_rollback(self):
        action = next(a for a in self.pane.tools_button.menu().actions() if a.text() == "组件检查")
        with patch("desktop.tool_health_dialog.ToolHealthDialog") as dialog:
            action.trigger()
            self.assertTrue(callable(dialog.call_args.kwargs["install"]))
            self.assertTrue(callable(dialog.call_args.kwargs["rollback"]))
            dialog.return_value.exec.assert_called_once()

    def test_empty_create_search_and_single_episode(self):
        self.assertEqual(self.pane.empty_action.text(), "新建作品")
        self.assertFalse(self.pane.new_button.isVisible())

        def create(dlg):
            self.assertFalse(dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).isEnabled())
            self.enter_name(dlg, "单集作品")

        self.tab_to(self.pane.empty_action)
        self.modal(lambda: QTest.keyClick(self.pane.empty_action, Qt.Key.Key_Return), create)
        self.assertEqual(len(self.opened), 1)
        pid = self.opened[0]
        self.pane.edit_search.setText("无结果")
        self.assertEqual(self.pane.result_count.text(), "共 0 部作品")
        self.assertEqual(self.pane.empty_action.text(), "清除搜索")
        self.pane.empty_action.setFocus()
        QTest.keyClick(self.pane.empty_action, Qt.Key.Key_Space)
        self.assertEqual(self.pane.edit_search.text(), "")
        self.assertEqual(self.pane.result_count.text(), "共 1 部作品")
        card = self.pane.cards["单集作品"]
        self.tab_to(card)
        QTest.keyClick(card, Qt.Key.Key_Return)
        QTest.mouseClick(card.cover, Qt.MouseButton.LeftButton)
        self.assertEqual(self.opened, [pid, pid, pid])

    def test_portraits_columns_keyboard_and_bottom_actions(self):
        name = "山海绘卷" * 16
        self.project(name, "短篇", 550, "#C29467")
        for i in range(10):
            self.project(f"故事{i}", "分集", 500 - i)
        self.pane.refresh_projects()
        QTest.qWait(20)
        self.assertEqual(list(self.pane.cards)[:2], [name, "故事0"])
        self.assertEqual(self.pane.result_count.text(), "共 11 部作品")
        card = self.pane.cards[name]
        image = card.cover.grab().toImage()
        self.assertEqual(image.pixelColor(image.width() // 2, image.height() // 2).name(), "#c29467")
        absent = self.pane.cards["故事0"].cover.grab().toImage()
        self.assertEqual(absent.pixelColor(8, 8), QColor("#3A4548"))
        self.assertGreater(card.cover.height(), card.cover.width())
        self.assertIn("…", card.focus_label.text())
        self.assertEqual(card.toolTip(), name)
        self.assertEqual(card.accessibleName(), name)
        self.tab_to(card)
        self.assertIs(self.app.focusWidget(), card)
        self.assertEqual(QToolTip.text(), name)
        self.tab_to(card.more)
        self.assertIn(name, card.more.accessibleName())
        entries = []
        def inspect_menu():
            menu = self.app.activePopupWidget()
            if menu:
                entries.extend(a.text() for a in menu.actions())
                QTest.keyClick(menu, Qt.Key.Key_Down)
                QTest.keyClick(menu, Qt.Key.Key_Escape)

        QTimer.singleShot(20, inspect_menu)
        QTest.keyClick(card.more, Qt.Key.Key_Return)
        QTest.qWait(30)
        self.assertEqual(entries, ["新增分集", "重命名", "移入已删除"])
        counts = []
        for w in (1360, 1120, 790, 590):
            self.pane.resize(w, self.pane.height())
            QTest.qWait(30)
            first_y = card.y()
            counts.append(sum(c.y() == first_y for c in self.pane.cards.values()))
            self.assertEqual(self.pane.scroll.horizontalScrollBar().maximum(), 0)
        self.assertEqual(counts, [4, 3, 2, 1])

        self.pane.set_update_status("更新到 1.2.0", True, True)
        self.assertGreaterEqual(self.pane.version_label.width(), self.pane.version_label.sizeHint().width())
        self.pane.scroll.verticalScrollBar().setValue(self.pane.scroll.verticalScrollBar().maximum())
        for target in (self.pane.update_button, self.pane.notes_button, self.button(self.pane, "打开数据目录")):
            self.tab_to(target)
            self.assertTrue(self.pane.rect().contains(QRect(target.mapTo(self.pane, QPoint()), target.size())))
        actions = self.pane.tools_button.menu().actions()
        self.assertEqual([a.text() for a in actions],
                         ["音频剪气口", "图像处理", "翻译设置", "剪映草稿目录", "备份与恢复",
                          "选择作品库", "组件检查", "文案与改稿指南"])
        with patch("desktop.lobby_pane.QDesktopServices.openUrl", return_value=True) as opened:
            actions[-1].trigger()
        guide = Path(opened.call_args.args[0].toLocalFile())
        self.assertEqual(guide.name, "index.html")
        self.assertTrue(guide.is_file())

    def test_match_focus_scroll_and_escape(self):
        # Only one episode in this series matches. Earlier cards keep the result grid scrollable.
        chosen = self.project("海风", "番外：归航", 50)
        for i in range(15):
            self.project("海风", f"第{i}集", 100 + i)
            self.project(f"归航 {i}", "短篇", 200 + i)
        self.pane.refresh_projects()
        self.pane.edit_search.setText("归航")
        QTest.qWait(20)
        card = self.pane.cards["海风"]
        card.setFocus()
        self.pane.scroll.ensureWidgetVisible(card)
        scroll = self.pane.scroll.verticalScrollBar()
        position = scroll.value()
        self.assertGreater(position, 0)

        def inspect(dlg):
            edit = dlg.open_buttons[chosen]
            self.assertIs(dlg.focusWidget(), edit)
            self.assertTrue(dlg.scroll.viewport().rect().contains(
                QRect(edit.mapTo(dlg.scroll.viewport(), QPoint()), edit.size())))
            self.assertEqual(edit.focus_label.full_text, "番外：归航")
            self.assertGreater(dlg.scroll.verticalScrollBar().value(), 0)
            QTest.keyClick(edit, Qt.Key.Key_Escape)

        self.modal(lambda: QTest.keyClick(card, Qt.Key.Key_Return), inspect)
        self.assertEqual(self.opened, [])
        self.assertEqual(self.pane.edit_search.text(), "归航")
        self.assertEqual(scroll.value(), position)
        self.modal(card.click, lambda dlg: QTest.keyClick(dlg.focusWidget(), Qt.Key.Key_Return))
        self.assertEqual(self.opened, [chosen])

    def test_picker_add_skips_existing_default_and_opens_created_id(self):
        for i in (1, 3):
            self.project("连载", f"连载 - 第{i}集", i)
        self.pane.refresh_projects()

        def confirm(form):
            edit = form.findChild(QLineEdit)
            self.assertEqual(edit.text(), "连载 - 第4集")
            QTest.keyClick(edit, Qt.Key.Key_Return)

        def add(dlg):
            button = self.button(dlg, "新增分集")
            self.modal(lambda: QTest.keyClick(button, Qt.Key.Key_Return), confirm)

        self.modal(self.pane.cards["连载"].click, add)
        created, = self.opened
        self.assertEqual(next(ep["name"] for ep in list_projects(self.root) if ep["id"] == created), "连载 - 第4集")

    def test_add_rename_archive_restore_through_menus(self):
        first = self.project("旅途", "自定集名", 1)
        self.pane.refresh_projects()

        def action(index):
            self.pane.cards["旅途"].more.menu().actions()[index].trigger()

        self.modal(lambda: action(0), lambda dlg: self.enter_name(dlg, "灯塔"))
        second = self.opened[-1]
        self.modal(lambda: action(1), lambda dlg: self.enter_name(dlg, "海边旅途"))

        def manage(dlg):
            edit = dlg.open_buttons[second]
            more = next(b for b in dlg.findChildren(QPushButton) if b.accessibleName() == "「灯塔」的更多操作")
            self.assertTrue(edit.isVisible())
            self.modal(more.menu().actions()[0].trigger, lambda form: self.enter_name(form, "新灯塔"))
            more = next(b for b in dlg.findChildren(QPushButton)
                        if b.isVisible() and b.accessibleName() == "「新灯塔」的更多操作")

            def remove(box):
                self.assertIn("新灯塔", box.text())
                self.assertEqual(box.defaultButton().text(), "取消")
                self.button(box, "移入已删除").click()

            self.modal(more.menu().actions()[1].trigger, remove)
            self.assertEqual(list(dlg.open_buttons), [first])
            dlg.reject()

        self.modal(self.pane.cards["海边旅途"].click, manage)
        self.button(self.pane, "恢复最近删除").click()
        docs = list_projects(self.root)
        self.assertEqual({p["id"] for p in docs}, {first, second})
        self.assertEqual({p["name"] for p in docs}, {"新灯塔", "自定集名"})
        snapshots = {p["id"]: (self.root / p["id"] / "project.json").read_bytes() for p in docs}

        def archive_series():
            self.pane.cards["海边旅途"].more.menu().actions()[2].trigger()

        self.modal(archive_series, lambda box: QTest.keyClick(box, Qt.Key.Key_Escape))
        self.assertEqual(len(list_projects(self.root)), 2)

        def confirm(box):
            self.assertIsInstance(box, QMessageBox)
            self.assertIn("海边旅途", box.text())
            self.button(box, "移入已删除").click()

        self.modal(archive_series, confirm)
        self.assertEqual(list_projects(self.root), [])
        self.button(self.pane, "恢复最近删除").click()
        for pid, saved in snapshots.items():
            self.assertEqual((self.root / pid / "project.json").read_bytes(), saved)

    def test_update_actions_notes_and_busy_state(self):
        calls = []
        self.pane.check_update_requested.connect(lambda: calls.append("check"))
        self.pane.install_update_requested.connect(lambda: calls.append("install"))
        self.pane.show_release_notes_requested.connect(lambda: calls.append("notes"))
        self.pane.update_button.click()
        self.pane.set_update_status("更新到 1.2.0", True, True)
        self.pane.update_button.click()
        self.pane.notes_button.click()
        self.assertEqual(calls, ["check", "install", "notes"])
        self.pane.set_update_status("正在校验")
        self.pane.update_button.click()
        self.assertFalse(self.pane.update_button.isEnabled())
        self.assertEqual(len(calls), 3)
        self.pane.set_update_status("已是最新版本")
        self.assertTrue(self.pane.update_button.isEnabled())
        self.assertEqual(self.pane.update_status.text(), "已是最新版本")
        self.assertFalse(self.pane.notes_button.isVisible())
        self.pane.set_update_status("校验失败，请重新下载更新包。", True, True)
        self.assertEqual(self.pane.update_button.text(), "重试更新")
        self.assertIn("校验失败", self.pane.update_status.text())

    def test_installed_receipt_shows_current_notes_and_can_be_reopened(self):
        body = "分集搜索定位\n保留原编辑位置\n<img src='example.png'>"
        state = self.data / STATE
        state.mkdir()
        write_json_atomic(state / "state.json", {"installed": {"id": "example", "version": APP_VERSION, "notes": body}})
        source = Mock()
        source.check.return_value = None, "已是最新版本"
        controller = UpdateController(self.pane, self.pane, lambda: False, Mock(), Mock(), root=self.data, source=source)
        for _ in range(100):
            QTest.qWait(10)
            if controller.notes_box and controller.phase == "idle":
                break
        self.assertTrue(self.pane.notes_button.isVisible())
        self.assertIn("已更新到 " + APP_VERSION, [l.text() for l in controller.notes_box.findChildren(QLabel)])
        self.assertEqual(controller.notes_box.findChild(QTextEdit).toPlainText(), body)
        self.button(controller.notes_box, "关闭").click()
        QTest.qWait(10)
        self.pane.notes_button.click()
        self.assertTrue(controller.notes_box.isVisible())
        self.assertEqual(controller.notes_box.findChild(QTextEdit).toPlainText(), body)
        self.button(controller.notes_box, "关闭").click()
        source.check.assert_called_once_with(APP_VERSION)

    def test_import_action_legacy_project_without_series(self):
        bundle = self.data / "交接包.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("project.json", json.dumps({"name": "旧稿", "panels": [{"text": "台词"}]}))
        with patch("desktop.lobby_pane.QFileDialog.getOpenFileName", return_value=(str(bundle), "")):
            self.button(self.pane, "导入交接包").click()
        doc, = list_projects(self.root)
        self.assertNotIn("series", doc)
        self.assertEqual(doc["panels"][0]["text"], "台词")
        self.pane.cards[doc["name"]].click()
        self.assertEqual(self.opened, [doc["id"], doc["id"]])


if __name__ == "__main__":
    unittest.main()
