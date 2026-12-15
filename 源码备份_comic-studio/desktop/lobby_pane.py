"""Project library, episode picker and update entry points for the desktop app."""
import os
from datetime import datetime, timedelta
from pathlib import Path

from PyQt6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QImageReader, QPainter, QPixmap, QPixmapCache
from PyQt6.QtWidgets import (
    QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QMessageBox,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QToolTip, QVBoxLayout, QWidget,
)

from comicstudio_version import APP_VERSION
from config import BASE_DIR, IS_FROZEN, ensure_projects_root, load_settings, save_settings
from desktop.ui_icons import make_icon, make_pixmap
from engines.project_store import (
    archive_projects, create_project, list_projects, project_edit_time, rename_episode,
    rename_series, restore_latest,
)

MINT = "#9BD6BF"
MUTED = "#B1BCBD"
GAP = 20
# Applied to the lobby widget only. The main window and storyboard keep their own theme.
LOBBY_STYLE = """
QWidget#lobbyRoot, QWidget#cardGrid, QWidget#emptyState {background: #1B1E21;}
QFrame#sidebar, QDialog, QWidget#episodeList {background: #212528;}
QFrame#sidebar {border: 0; border-right: 1px solid #384044;}
QWidget {color: #F1F5F2; font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif; font-size: 14px;}
QLabel {background: transparent; border: 0;}
QPlainTextEdit, QTextEdit {background: #1B1E21; color: #F1F5F2; border: 1px solid #424B50;}
QLabel#brandText, QLabel#episodeTitle {font-size: 22px; font-weight: bold;}
QLabel#libraryTitle {font-size: 31px; font-weight: bold;}
QLabel#cardTitle {font-size: 19px; font-weight: bold;}
QLabel#episodeName, QLabel#emptyTitle {font-size: 17px; font-weight: bold;}
QLabel#muted {color: #B1BCBD;}
QLabel#small {color: #B1BCBD; font-size: 12px;}
QFrame#rule {background: #394045; border: 0;}
QPushButton, QLineEdit, QDoubleSpinBox {
    background: #262B2F; border: 1px solid #424B50; color: #F1F5F2; border-radius: 5px; padding: 0 12px;
}
QLineEdit {selection-background-color: #496D62; selection-color: white;}
QPushButton:hover {background: #32393C; border-color: #687675;}
QPushButton:pressed {background: #384541;}
QPushButton[role="primary"] {background: #9BD6BF; border-color: #9BD6BF; color: #14251E; font-weight: bold;}
QPushButton[role="primary"]:hover {background: #AFDFC9;}
QPushButton[role="nav"], QPushButton[role="selected"], QPushButton[role="install"] {
    background: transparent; text-align: left; border: 1px solid transparent; padding: 0 9px; color: #B1BCBD;
}
QPushButton[role="selected"] {background: #30453E; color: #F1F5F2; font-weight: bold;}
QPushButton[role="install"] {background: #9BD6BF; color: #14251E; font-weight: bold;}
QPushButton[role="nav"]:hover, QPushButton[role="icon"]:hover {background: #303739; color: #F1F5F2;}
QPushButton[role="icon"], QPushButton[role="link"] {background: transparent; border: 1px solid transparent; padding: 0;}
QPushButton[role="link"] {color: #9BD6BF; font-size: 12px;}
QPushButton#seriesCard {border: 1px solid #424B50; background: #262B2F; padding: 0;}
QPushButton#seriesCard:hover {background: #2A3034; border-color: #71807E;}
QPushButton:focus, QPushButton#seriesCard:focus, QPushButton[role]:focus, QLineEdit:focus {
    border: 2px solid #9BD6BF;
}
QPushButton[role="primary"]:focus, QPushButton[role="install"]:focus {border: 2px solid #E2FFF1;}
QPushButton:disabled {color: #84908D;}
QPushButton::menu-indicator {image: none; width: 0;}
QMenu {background: #262B2F; color: #F1F5F2; border: 1px solid #576361; padding: 4px;}
QMenu::item {padding: 7px 18px;}
QMenu::item:selected {background: #344D44; color: white;}
QScrollArea {background: transparent; border: 0;}
QScrollArea > QWidget > QWidget {border: 0;}
QScrollBar:vertical {background: transparent; width: 8px; margin: 0;}
QScrollBar::handle:vertical {background: #4A5558; min-height: 28px; border-radius: 4px;}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {height: 0;}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {background: transparent;}
QToolTip {background: #2A3033; color: #F1F5F2; border: 1px solid #65746F; padding: 4px;}
"""


def _require_library(projects_root):
    if not Path(projects_root).is_dir():
        raise FileNotFoundError(f"作品库不可用，请重新连接磁盘。\n{projects_root}")


def _modified(project):
    stamp = project_edit_time(project)
    try:
        dt = datetime.fromtimestamp(stamp) if stamp else None
    except (OverflowError, OSError, ValueError):
        dt = None
    if dt is None:
        return "时间未知"
    today = datetime.now().date()
    if dt.date() in (today, today - timedelta(days=1)):
        return ("今天 " if dt.date() == today else "昨天 ") + dt.strftime("%H:%M")
    year = f"{dt.year} 年 " if today.year != dt.year else ""
    return f"{year}{dt.month} 月 {dt.day} 日"


def _label(text, style):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setObjectName(style)
    return label


class _ElidedLabel(QLabel):
    def __init__(self, text, style):
        super().__init__()
        self.full_text = text
        self.setObjectName(style)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAccessibleName(text)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)
        self.setToolTip(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self.full_text, Qt.TextElideMode.ElideRight, self.width()))


class _Button(QPushButton):
    def __init__(self, text="", *, icon=None, role=None, action=None):
        super().__init__(text)
        self.setAutoDefault(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedHeight(36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.focus_label = None
        if role:
            self.setProperty("role", role)
        if icon:
            self.setIcon(make_icon(icon, "#14251E" if role == "primary" else MUTED, 18))
            self.setIconSize(QSize(18, 18))
        if action:
            self.clicked.connect(action)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.menu():
                self.showMenu()
            else:
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        label = self.focus_label
        if label and label.text() != label.full_text and event.reason() != Qt.FocusReason.MouseFocusReason:
            QToolTip.showText(label.mapToGlobal(QPoint(0, label.height())), label.full_text, label)

    def focusOutEvent(self, event):
        if self.focus_label:
            QToolTip.hideText()
        super().focusOutEvent(event)


def _icon_button(icon, name):
    button = _Button(icon=icon, role="icon")
    button.setFixedWidth(36)
    button.setAccessibleName(name)
    button.setToolTip(name)
    return button


def _menu(button, actions):
    menu = QMenu(button)
    for text, callback in actions:
        menu.addAction(text, callback)
    button.setMenu(menu)


def _rule():
    line = QFrame()
    line.setObjectName("rule")
    line.setFixedHeight(1)
    return line


def _scroll():
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    return area


def _size_dialog(dialog, width, height):
    bounds = dialog.screen().availableGeometry().size()
    if dialog.parentWidget():
        bounds = bounds.boundedTo(dialog.parentWidget().window().size())
    dialog.resize(min(width, max(260, bounds.width() - 32)), min(height, max(180, bounds.height() - 48)))


def _name_input(parent, title, field, initial=""):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    form = QVBoxLayout(dlg)
    label = _label(field + "（必填）", "muted")
    edit = QLineEdit(initial)
    edit.setFixedHeight(36)
    label.setBuddy(edit)
    edit.setAccessibleName(field)
    form.addWidget(label)
    form.addWidget(edit)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
    ok.setText("确定")
    ok.setDefault(True)
    ok.setEnabled(bool(initial.strip()))
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    for button in buttons.buttons():
        button.setMinimumHeight(32)
    buttons.accepted.connect(dlg.accept)
    buttons.rejected.connect(dlg.reject)
    edit.textChanged.connect(lambda text: ok.setEnabled(bool(text.strip())))
    form.addWidget(buttons)
    _size_dialog(dlg, 400, dlg.sizeHint().height())
    edit.selectAll()
    edit.setFocus()
    result = dlg.exec()
    value = edit.text().strip()
    dlg.deleteLater()
    return value if result == QDialog.DialogCode.Accepted else ""


def _episode_name(parent, series, episodes):
    existing = {ep["name"] for ep in episodes}
    num = len(episodes) + 1
    while f"{series} - 第{num}集" in existing:
        num += 1
    return _name_input(parent, "新增分集", "分集名称", f"{series} - 第{num}集")


def _confirm_archive(parent, title, message):
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(message)
    remove = box.addButton("移入已删除", QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    confirmed = box.clickedButton() is remove
    box.deleteLater()
    return confirmed


class _Cover(QWidget):
    """Read only visible thumbnails, keeping a centered portrait crop."""
    def __init__(self, root, episodes):
        super().__init__()
        self.root = root
        self.episodes = episodes
        self.pixmap = None

    def _load(self):
        for ep in self.episodes:
            for panel in ep.get("panels") or []:
                for key in ("image_rel", "image_path"):
                    value = panel.get(key) if isinstance(panel, dict) else None
                    if not isinstance(value, str) or not value:
                        continue
                    path = Path(self.root) / ep["id"] / value if key == "image_rel" else Path(value)
                    try:
                        stat = path.stat()
                    except (OSError, ValueError):
                        continue
                    cache_key = f"lobby-cover:{path}:{stat.st_mtime_ns}:{stat.st_size}"
                    cached = QPixmapCache.find(cache_key)
                    if cached is not None:
                        return cached
                    reader = QImageReader(str(path))
                    size = reader.size()
                    if size.isEmpty():
                        continue
                    w = min(size.width(), max(1, round(size.height() * 40 / 49)))
                    h = min(size.height(), max(1, round(w * 49 / 40)))
                    reader.setClipRect(QRect((size.width() - w) // 2, (size.height() - h) // 2, w, h))
                    reader.setScaledSize(QSize(512, 627))
                    image = reader.read()
                    if not image.isNull():
                        result = QPixmap.fromImage(image)
                        QPixmapCache.insert(cache_key, result)
                        return result
        return QPixmap()

    def paintEvent(self, event):
        if self.pixmap is None:
            self.pixmap = self._load()
        p = QPainter(self)
        if self.pixmap.isNull():
            p.fillRect(self.rect(), QColor("#3A4548"))
        else:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            p.drawPixmap(self.rect(), self.pixmap)


class _SeriesCardWidget(_Button):
    def __init__(self, series_name, episodes, lobby):
        super().__init__(action=lambda: lobby._on_card_open(series_name))
        self.setObjectName("seriesCard")
        self.series_name = series_name
        self.setAccessibleName(series_name)
        self.setToolTip(series_name)
        self.setAccessibleDescription(f"{len(episodes)} 集，最近编辑 {_modified(episodes[0])}")
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 12)
        root.setSpacing(0)
        self.cover = _Cover(lobby.projects_root, episodes)
        root.addWidget(self.cover)
        info = QVBoxLayout()
        info.setContentsMargins(9, 9, 0, 0)
        info.setSpacing(2)
        title_row = QHBoxLayout()
        self.focus_label = _ElidedLabel(series_name, "cardTitle")
        title_row.addWidget(self.focus_label, 1)
        self.more = _icon_button("more", f"「{series_name}」的更多操作")
        self.more.focus_label = self.focus_label
        _menu(self.more, (
            ("新增分集", lambda: lobby._on_add_episode(series_name)),
            ("重命名", lambda: lobby._on_rename_series(series_name)),
            ("移入已删除", lambda: lobby._on_delete_series(series_name)),
        ))
        title_row.addWidget(self.more)
        info.addLayout(title_row)
        meta = _label(f"{len(episodes)} 集   ·   {_modified(episodes[0])}", "muted")
        info.addWidget(meta)
        root.addLayout(info)
        for widget in (self.cover, self.focus_label, meta):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_card_width(self, width):
        cover_height = round(max(1, width - 12) * 49 / 40)
        self.cover.setFixedHeight(cover_height)
        self.setFixedSize(width, cover_height + 96)


class _EpisodePickerDialog(QDialog):
    def __init__(self, series_name, episodes, projects_root, parent=None, match_id=None):
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("episodeDialog")
        self.setStyleSheet("QDialog#episodeDialog {border: 1px solid #788883; border-radius: 7px;}")
        self.setWindowTitle(series_name)
        self.series_name, self.episodes, self.projects_root = series_name, list(episodes), projects_root
        self._revisions = getattr(parent, "_revisions", None)
        self.chosen_pid = None
        self.changed = False
        root = QVBoxLayout(self)
        root.setContentsMargins(1, 1, 1, 1)
        root.setSpacing(0)
        top = QHBoxLayout()
        top.setContentsMargins(26, 19, 16, 19)
        top.setSpacing(10)
        self.title = _ElidedLabel(series_name, "episodeTitle")
        self.count = _label("", "muted")
        top.addWidget(self.title, 1)
        top.addWidget(self.count)
        top.addStretch()
        add = _Button("新增分集", icon="plus", action=self._create_next_episode)
        add.focus_label = self.title
        top.addWidget(add)
        close = _icon_button("close", "关闭分集列表")
        close.clicked.connect(self.reject)
        top.addWidget(close)
        root.addLayout(top)
        root.addWidget(_rule())
        self.scroll = _scroll()
        root.addWidget(self.scroll, 1)
        self._reveal_timer = QTimer(self)
        self._reveal_timer.setSingleShot(True)
        self._reveal_timer.timeout.connect(self._reveal_focused)
        self._render_list(match_id)
        _size_dialog(self, 660, min(530, 92 + 72 * len(episodes)))

    def showEvent(self, event):
        super().showEvent(event)
        self.title.setMaximumWidth(self.title.fontMetrics().horizontalAdvance(self.series_name) + 2)

    def _render_list(self, focus_id=None):
        previous = self.scroll.takeWidget()
        if previous:
            previous.hide()
            previous.deleteLater()
        host = QWidget()
        host.setObjectName("episodeList")
        layout = QVBoxLayout(host)
        layout.setContentsMargins(22, 2, 18, 10)
        layout.setSpacing(0)
        self.count.setText(f"{len(self.episodes)} 集")
        self.open_buttons = {}
        for ep in self.episodes:
            row = QHBoxLayout()
            row.setSpacing(8)
            row.setContentsMargins(0, 15, 0, 15)
            info = QVBoxLayout()
            info.setSpacing(3)
            label = _ElidedLabel(ep["name"], "episodeName")
            info.addWidget(label)
            info.addWidget(_label("最近编辑  " + _modified(ep), "small"))
            row.addLayout(info, 1)
            edit = _Button("进入编辑", action=lambda _, pid=ep["id"]: self._pick(pid))
            edit.setMinimumWidth(104)
            edit.setAccessibleName(f"进入编辑：{ep['name']}")
            edit.setToolTip(ep["name"])
            edit.focus_label = label
            self.open_buttons[ep["id"]] = edit
            row.addWidget(edit)
            more = _icon_button("more", f"「{ep['name']}」的更多操作")
            more.focus_label = label
            _menu(more, (
                ("重命名", lambda checked=False, e=ep: self._rename(e)),
                ("移入已删除", lambda checked=False, e=ep: self._delete_ep(e)),
            ))
            row.addWidget(more)
            layout.addLayout(row)
            layout.addWidget(_rule())
        layout.addStretch()
        self.scroll.setWidget(host)
        target = self.open_buttons.get(focus_id) or next(iter(self.open_buttons.values()), None)
        if target:
            target.setFocus(Qt.FocusReason.TabFocusReason)
            self._reveal_timer.start(0)

    def _reveal_focused(self):
        target = self.focusWidget()
        if target and self.scroll.isAncestorOf(target):
            self.scroll.ensureWidgetVisible(target, 0, 8)

    def _pick(self, pid):
        self.chosen_pid = pid
        self.accept()

    def _create_next_episode(self):
        name = _episode_name(self, self.series_name, self.episodes)
        if name:
            try:
                _require_library(self.projects_root)
                ep = create_project(self.projects_root, name, self.series_name, require_existing=True)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "无法创建分集", str(exc))
                return
            self.changed = True
            self._pick(ep["id"])

    def _rename(self, ep):
        name = _name_input(self, "重命名分集", "分集名称", ep["name"])
        if not name or name == ep["name"]:
            return
        try:
            updated = rename_episode(self.projects_root, ep["id"], ep["name"], name, revisions=self._revisions)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "重命名失败", str(exc))
            return
        self.changed = True
        self.episodes = sorted((updated if e["id"] == ep["id"] else e for e in self.episodes),
                               key=project_edit_time, reverse=True)
        self._render_list(ep["id"])

    def _delete_ep(self, ep):
        if not _confirm_archive(self, "移除分集", f"将分集「{ep['name']}」移入已删除？可在大厅恢复。"):
            return
        try:
            _require_library(self.projects_root)
            archive_projects(self.projects_root, [ep["id"]], expected_revisions=self._revisions)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "无法移除分集", str(exc))
            return
        self.changed = True
        index = self.episodes.index(ep)
        self.episodes.pop(index)
        if self.episodes:
            self._render_list(self.episodes[min(index, len(self.episodes) - 1)]["id"])
        else:
            self.reject()


class LobbyPane(QWidget):
    open_project_requested = pyqtSignal(str)
    status_message = pyqtSignal(str)
    translator_settings_changed = pyqtSignal()
    check_update_requested = pyqtSignal()
    install_update_requested = pyqtSignal()
    show_release_notes_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cfg = load_settings()
        self.projects_root = ensure_projects_root(self.cfg["data_dir"])
        self._series_map = {}
        self._failures = {}
        self._revisions = {}
        self.cards = {}
        self._visible_names = []
        self._grid_signature = None
        self._can_install = False
        self._backup_dialog = None
        self.setObjectName("lobbyRoot")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet(LOBBY_STYLE)
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.side = QFrame()
        self.side.setObjectName("sidebar")
        self.side.setFixedWidth(206)
        nav = QVBoxLayout(self.side)
        nav.setContentsMargins(12, 28, 12, 30)
        nav.setSpacing(6)
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        brand.setSpacing(9)
        logo = QLabel()
        logo.setPixmap(make_pixmap("brand", MINT, 32))
        brand.addWidget(logo)
        brand.addWidget(_label("漫创工坊", "brandText"), 1)
        nav.addLayout(brand)
        nav.addSpacing(24)
        nav.addWidget(_Button("作品库", icon="library", role="selected", action=self._show_all))
        nav.addWidget(_Button("恢复最近删除", icon="restore", role="nav", action=self._restore_deleted))
        nav.addSpacing(15)
        nav.addWidget(_rule())
        nav.addSpacing(7)
        self.tools_button = _Button("工具", icon="tools", role="nav")
        _menu(self.tools_button, (
            ("音频剪气口", self._standalone_audio_trim),
            ("图像处理", self._standalone_desensitize),
            ("翻译设置", self._open_translator_settings),
            ("剪映草稿目录", self._configure_jianying_dir),
            ("备份与恢复", self._open_backup),
            ("选择作品库", self._choose_library),
            ("组件检查", self._open_tool_health),
            ("文案与改稿指南", self._open_writing_guide),
        ))
        nav.addWidget(self.tools_button)
        nav.addStretch()
        nav.addWidget(_rule())
        nav.addWidget(_Button("打开数据目录", icon="folder", role="nav", action=self._open_data_dir))
        self.update_status = _label("", "small")
        self.update_status.setWordWrap(True)
        self.update_status.hide()
        nav.addWidget(self.update_status)
        self.download_button = _Button("前往正式发布页", role="link", action=self._open_releases)
        self.download_button.setFixedHeight(28)
        self.download_button.hide()
        nav.addWidget(self.download_button)
        self.update_button = _Button("检查更新", icon="refresh", role="nav", action=self._update_clicked)
        nav.addWidget(self.update_button)
        foot = QHBoxLayout()
        foot.setContentsMargins(6, 0, 4, 0)
        self.version_label = _label(f"当前版本  {APP_VERSION}", "small")
        foot.addWidget(self.version_label)
        foot.addStretch()
        self.notes_button = _Button("更新说明", role="link", action=self.show_release_notes_requested.emit)
        self.notes_button.setFixedHeight(28)
        self.notes_button.hide()
        foot.addWidget(self.notes_button)
        nav.addLayout(foot)
        root.addWidget(self.side)

        self.content = QVBoxLayout()
        self.content.setContentsMargins(40, 44, 40, 20)
        self.content.setSpacing(0)
        header = QHBoxLayout()
        header.setSpacing(12)
        header.addWidget(_label("作品库", "libraryTitle"), 1)
        self.failure_button = _Button("", role="link", action=self._show_failures)
        self.failure_button.hide()
        header.addWidget(self.failure_button)
        header.addWidget(_Button("导入交接包", action=self._import_handoff))
        self.new_button = _Button("新建作品", role="primary", icon="plus", action=self.create_new_series_dialog)
        header.addWidget(self.new_button)
        self.content.addLayout(header)
        self.content.addSpacing(34)
        search_row = QHBoxLayout()
        self.edit_search = QLineEdit()
        self.edit_search.setObjectName("lobbySearch")
        self.edit_search.setPlaceholderText("搜索作品或分集")
        self.edit_search.setAccessibleName("搜索作品或分集")
        self.edit_search.setFixedHeight(38)
        self.edit_search.setMaximumWidth(350)
        self.edit_search.setClearButtonEnabled(True)
        self.edit_search.addAction(make_icon("search", MUTED, 18), QLineEdit.ActionPosition.LeadingPosition)
        self.edit_search.textChanged.connect(self._filter_cards)
        search_row.addWidget(self.edit_search, 1)
        search_row.addStretch()
        self.result_count = _label("", "muted")
        search_row.addWidget(self.result_count)
        self.content.addLayout(search_row)
        self.content.addSpacing(30)
        self.pages = QStackedWidget()
        self.scroll = _scroll()
        self.scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.grid_host = QWidget()
        self.grid_host.setObjectName("cardGrid")
        self.grid_lay = QGridLayout(self.grid_host)
        self.grid_lay.setContentsMargins(0, 0, 0, 0)
        self.grid_lay.setSpacing(GAP)
        self.grid_lay.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.scroll.setWidget(self.grid_host)
        self.pages.addWidget(self.scroll)
        empty = QWidget()
        empty.setObjectName("emptyState")
        empty_layout = QVBoxLayout(empty)
        empty_layout.setSpacing(14)
        empty_layout.addStretch()
        self.empty_label = _label("", "emptyTitle")
        empty_layout.addWidget(self.empty_label, alignment=Qt.AlignmentFlag.AlignCenter)
        self.empty_action = _Button(action=self._empty_clicked)
        empty_layout.addWidget(self.empty_action, alignment=Qt.AlignmentFlag.AlignCenter)
        empty_layout.addStretch()
        self.pages.addWidget(empty)
        self.content.addWidget(self.pages, 1)
        root.addLayout(self.content, 1)
        self._reflow = QTimer(self)
        self._reflow.setSingleShot(True)
        self._reflow.timeout.connect(self._layout_cards)
        self.scroll.viewport().installEventFilter(self)
        self.refresh_projects()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = self.width() < 960
        self.side.setFixedWidth(166 if compact else 206)
        margin = 18 if compact else 40
        self.content.setContentsMargins(margin, 18 if compact else 44, margin, 14 if compact else 20)

    def eventFilter(self, obj, event):
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self._reflow.start(0)
        return super().eventFilter(obj, event)

    def _show_all(self):
        self.edit_search.clear()
        self.refresh_projects()
        self.scroll.verticalScrollBar().setValue(0)

    def _open_tool_health(self):
        from desktop.tool_health_dialog import ToolHealthDialog
        from desktop.tool_packages import install_component, rollback_component
        ToolHealthDialog(self, install=install_component, rollback=rollback_component).exec()
        self.cfg = load_settings()

    def _show_failures(self):
        box = QMessageBox(QMessageBox.Icon.Warning, "工程读取失败",
                          f"{len(self._failures)} 个工程无法读取。原文件已保留。", parent=self)
        box.setDetailedText("\n".join(f"{pid}  {reason}" for pid, reason in self._failures.items()))
        box.addButton("刷新", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.buttonRole(box.clickedButton()) == QMessageBox.ButtonRole.AcceptRole:
            self.refresh_projects()

    def refresh_projects(self):
        by_series = {}
        try:
            failures, revisions = {}, {}
            projects = list_projects(self.projects_root, failures=failures, revisions=revisions)
            self._failures, self._revisions = failures, revisions
            self.failure_button.setText(f"{len(failures)} 个工程无法读取")
            self.failure_button.setVisible(bool(failures))
        except (OSError, ValueError) as exc:
            # A removable drive can disconnect after the lobby was opened.
            QMessageBox.warning(self, "作品库不可用", f"请重新连接磁盘后刷新作品库。\n{exc}")
            return
        for ep in projects:
            name = (ep.get("series") or ep["name"]).strip() or "未命名作品"
            by_series.setdefault(name, []).append(ep)
        self._series_map = by_series
        for card in self.cards.values():
            self.grid_lay.removeWidget(card)
            card.hide()
            card.deleteLater()
        self.cards = {name: _SeriesCardWidget(name, eps, self) for name, eps in by_series.items()}
        for card in self.cards.values():
            card.setParent(self.grid_host)
            card.hide()
        self._filter_cards(reset_scroll=False)

    def _filter_cards(self, *args, reset_scroll=True):
        query = self.edit_search.text().strip().casefold()
        self._visible_names = [
            name for name, eps in self._series_map.items()
            if query in name.casefold() or any(query in ep["name"].casefold() for ep in eps)
        ]
        self.result_count.setText(f"共 {len(self._visible_names)} 部作品")
        self.new_button.setVisible(bool(self._series_map) or bool(query))
        found = bool(self._visible_names)
        self.pages.setCurrentIndex(0 if found else 1)
        if not found:
            empty = "暂无可读取的作品" if self._failures else "作品库为空"
            self.empty_label.setText("没有匹配的作品或分集" if query else empty)
            self.empty_action.setText("清除搜索" if query else "新建作品")
            self.empty_action.setProperty("role", "secondary" if query else "primary")
            self.empty_action.style().polish(self.empty_action)
        self._grid_signature = None
        self._layout_cards()
        if reset_scroll:
            self.scroll.verticalScrollBar().setValue(0)

    def _empty_clicked(self):
        if self.edit_search.text().strip():
            self.edit_search.clear()
            self.edit_search.setFocus()
        else:
            self.create_new_series_dialog()

    def _layout_cards(self):
        width = max(1, self.scroll.viewport().width())
        columns = max(1, (width + GAP) // (218 + GAP))
        card_width = min(330, max(1, (width - (columns - 1) * GAP) // columns))
        signature = (columns, card_width)
        if signature == self._grid_signature:
            return
        self._grid_signature = signature
        while self.grid_lay.count():
            self.grid_lay.takeAt(0)
        visible = set(self._visible_names)
        for name, card in self.cards.items():
            if name not in visible:
                card.hide()
        for i, name in enumerate(self._visible_names):
            card = self.cards[name]
            card.set_card_width(card_width)
            self.grid_lay.addWidget(card, i // columns, i % columns)
            card.show()

    def _open_data_dir(self):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(self.cfg["data_dir"])):
            QMessageBox.warning(self, "无法打开数据目录", self.cfg["data_dir"])

    @property
    def backup_running(self):
        return self._backup_dialog is not None and self._backup_dialog.running

    def _open_backup(self):
        from desktop.backup_dialog import BackupDialog
        dialog = self._backup_dialog = BackupDialog(self.cfg["data_dir"], self)
        try:
            dialog.exec()
        finally:
            self._backup_dialog = None
            dialog.deleteLater()

    def _choose_library(self):
        from desktop.data_location import choose_data_location
        choose_data_location(self, self.cfg["data_dir"])

    def show_release_download(self):
        self.download_button.show()

    def _open_releases(self):
        from portable_update import RELEASES_URL
        if not QDesktopServices.openUrl(QUrl(RELEASES_URL)):
            QMessageBox.warning(self, "无法打开正式发布页", RELEASES_URL)

    def _open_writing_guide(self):
        directory = "_internal" if IS_FROZEN else "docs"
        guide = Path(BASE_DIR) / directory / "writing" / "index.html"
        if not guide.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(guide))):
            QMessageBox.warning(self, "无法打开文案指南", str(guide))

    def _update_clicked(self):
        if self._can_install:
            self.install_update_requested.emit()
        else:
            self.check_update_requested.emit()

    def set_update_status(self, text, can_install=False, has_notes=False, *, busy=None):
        """Update sidebar controls. A busy installer can disable duplicate requests."""
        if busy is None:
            busy = text.startswith(("正在", "等待当前任务完成"))
        self._can_install = can_install and not busy
        label = "检查更新"
        if busy:
            label = text
        elif can_install:
            label = text if text.startswith("更新到") else "重试更新"
        self.update_button.setText(label)
        self.update_button.setToolTip(text)
        self.update_button.setAccessibleName(label)
        self.update_button.setProperty("role", "install" if self._can_install else "nav")
        self.update_button.setIcon(make_icon("refresh", "#14251E" if self._can_install else MUTED, 18))
        self.update_button.style().polish(self.update_button)
        self.update_button.setEnabled(not busy)
        self.download_button.hide()
        self.update_status.setToolTip(text)
        self.update_status.setText(text if text != label else "")
        self.update_status.setVisible(bool(self.update_status.text()))
        self.notes_button.setVisible(has_notes)
        self.version_label.setText(f"当前  {APP_VERSION}" if has_notes else f"当前版本  {APP_VERSION}")


    def _create_and_open(self, name, series_name):
        try:
            _require_library(self.projects_root)
            proj = create_project(self.projects_root, name, series_name, require_existing=True)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "无法创建工程", str(exc))
            return
        self.refresh_projects()
        self.open_project_requested.emit(proj["id"])

    def create_new_series_dialog(self):
        name = _name_input(self, "新建作品", "作品名称")
        if name in self._series_map:
            QMessageBox.information(self, "作品已存在", "请使用其他作品名称，或从现有作品的更多菜单新增分集。")
        elif name:
            self._create_and_open(name, name)

    def _on_card_open(self, series_name):
        eps = self._series_map.get(series_name) or []
        if not eps:
            return
        if len(eps) == 1:
            self.open_project_requested.emit(eps[0]["id"])
            return
        query = self.edit_search.text().strip().casefold()
        match = next((e["id"] for e in eps if query and query in e["name"].casefold()), None)
        scroll_position = self.scroll.verticalScrollBar().value()
        dlg = _EpisodePickerDialog(series_name, eps, self.projects_root, self, match)
        res = dlg.exec()
        if dlg.changed:
            self.refresh_projects()
        card = self.cards.get(series_name)
        if card and card.isVisible():
            card.setFocus(Qt.FocusReason.OtherFocusReason)
        self.scroll.verticalScrollBar().setValue(scroll_position)
        pid = dlg.chosen_pid
        dlg.deleteLater()
        if res == QDialog.DialogCode.Accepted and pid:
            self.open_project_requested.emit(pid)

    def _on_add_episode(self, series_name):
        eps = self._series_map.get(series_name) or []
        name = _episode_name(self, series_name, eps)
        if name:
            self._create_and_open(name, series_name)

    def _on_rename_series(self, series_name):
        eps = self._series_map.get(series_name) or []
        if not eps:
            return
        nn = _name_input(self, "重命名作品", "作品名称", series_name)
        if not nn or nn == series_name:
            return
        if nn in self._series_map:
            QMessageBox.information(self, "作品已存在", "请使用其他作品名称。")
            return
        try:
            rename_series(self.projects_root, [ep["id"] for ep in eps], series_name, nn)
        except (ValueError, OSError) as exc:
            self.refresh_projects()
            QMessageBox.warning(self, "重命名失败", str(exc))
            return
        self.refresh_projects()
        self.status_message.emit(f"已将作品重命名为「{nn}」")

    def _on_delete_series(self, series_name):
        eps = self._series_map.get(series_name) or []
        if not eps:
            return
        if not _confirm_archive(self, "移除作品",
                                f"将「{series_name}」共 {len(eps)} 集移入已删除？图片、音频和编辑历史可一起恢复。"):
            return
        try:
            _require_library(self.projects_root)
            archive_projects(self.projects_root, [ep["id"] for ep in eps], expected_revisions=self._revisions)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "无法移除作品", str(exc))
        else:
            self.status_message.emit(f"已移除「{series_name}」，可点击「恢复最近删除」找回")
        self.refresh_projects()

    def _restore_deleted(self):
        try:
            _require_library(self.projects_root)
            count = restore_latest(self.projects_root)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "无法恢复作品", str(exc))
            return
        self._show_all()
        self.status_message.emit(f"已恢复 {count} 集" if count else "暂无可恢复的作品")

    def _import_handoff(self):
        from engines.handoff import import_handoff_zip
        path, _ = QFileDialog.getOpenFileName(self, "导入漫创工坊交接包", "", "ZIP 交接包 (*.zip)")
        if not path:
            return
        try:
            _require_library(self.projects_root)
            proj = import_handoff_zip(path, self.projects_root)
            self.refresh_projects()
            self.open_project_requested.emit(proj["id"])
            self.status_message.emit(f"已导入项目「{proj['name']}」")
        except Exception as e:
            from desktop.handoff_dialog import show_handoff_error
            show_handoff_error(self, "导入失败", e)

    def _standalone_audio_trim(self):
        from engines.audio_trim import trim_audio_breath_pauses
        src, _ = QFileDialog.getOpenFileName(self, "选择需要统一剪气口的配音 WAV 文件", "", "WAV 音频 (*.wav)")
        if not src:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("AI 配音统一气口精剪（0 Token · 5ms 扫描）")
        form = QFormLayout(dlg)
        spn_db = QDoubleSpinBox()
        spn_db.setRange(-60.0, -20.0)
        spn_db.setValue(-38.0)
        spn_db.setSuffix(" dB")
        spn_min = QDoubleSpinBox()
        spn_min.setRange(0.08, 2.0)
        spn_min.setSingleStep(0.01)
        spn_min.setValue(0.14)
        spn_min.setSuffix(" 秒")
        spn_keep = QDoubleSpinBox()
        spn_keep.setRange(0.05, 0.35)
        spn_keep.setSingleStep(0.01)
        spn_keep.setValue(0.13)
        spn_keep.setSuffix(" 秒")
        form.addRow("静音阈值:", spn_db)
        form.addRow("最短修剪停顿:", spn_min)
        form.addRow("统一保留气口:", spn_keep)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        base, _ = os.path.splitext(src)
        out_wav, _ = QFileDialog.getSaveFileName(
            self, "保存处理后的音频", f"{base}_统一气口{spn_keep.value():g}s.wav", "WAV 音频 (*.wav)"
        )
        if not out_wav or Path(out_wav).resolve() == Path(src).resolve():
            return
        try:
            res = trim_audio_breath_pauses(
                src, out_wav, silence_db=spn_db.value(), min_pause_sec=spn_min.value(), keep_gap_sec=spn_keep.value()
            )
            QMessageBox.information(
                self,
                "剪气口完成",
                f"原时长：{res['orig_duration']}s → 剪后：{res['new_duration']}s（去掉 {res['removed_seconds']}s，修剪 {res['trimmed_pauses']} 处）\n"
                f"已输出并完成广播响度均衡：\n{res['output_path']}",
            )
        except Exception as e:
            QMessageBox.critical(self, "处理失败", str(e))

    def _standalone_desensitize(self):
        from engines.desensitize import desensitize_image_file
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择需要去血腥过审的漫画图片（可多选）", "", "图片文件 (*.jpg *.jpeg *.png *.webp)"
        )
        if not files:
            return
        import tempfile
        try:
            out_dir = tempfile.mkdtemp(prefix="处理后的分镜_", dir=os.path.dirname(files[0]))
            mod = 0
            for i, fp in enumerate(files, 1):
                dst = os.path.join(out_dir, f"{i:03d}_{os.path.basename(fp)}")
                res = desensitize_image_file(fp, dst, mode="auto")
                mod += int(res["modified"])
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "图片处理失败", str(exc))
            return
        QMessageBox.information(
            self,
            "去血腥过审完成",
            f"共扫描 {len(files)} 张图片，智能处理了 {mod} 张高风险图（其余安全图原样输出）。\n保存位置：{out_dir}",
        )
        QDesktopServices.openUrl(QUrl.fromLocalFile(out_dir))

    def _open_translator_settings(self):
        from desktop.translator_dialog import TranslatorSettingsDialog
        from engines.manhwa_translator import load_translator_config, save_translator_config
        try:
            _require_library(self.projects_root)
            cur = load_translator_config(self.cfg["data_dir"])
            dlg = TranslatorSettingsDialog(cur, self.window())
            try:
                if dlg.exec() == QDialog.DialogCode.Accepted:
                    _require_library(self.projects_root)
                    save_translator_config(self.cfg["data_dir"], dlg.build_config())
                    self.translator_settings_changed.emit()
                    self.status_message.emit("已保存漫创看翻翻译引擎配置")
            finally:
                dlg.deleteLater()
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "翻译设置不可用", str(exc))

    def _configure_jianying_dir(self):
        cur = self.cfg.get("jianying_drafts_dir") or ""
        new_dir = QFileDialog.getExistingDirectory(self, "选择剪映 PC 草稿目录（JianyingPro Drafts）", cur)
        if new_dir:
            try:
                _require_library(self.projects_root)
                self.cfg = save_settings({"jianying_drafts_dir": new_dir})
            except (ValueError, OSError) as exc:
                QMessageBox.warning(self, "无法保存剪映草稿目录", str(exc))
                return
            self.status_message.emit(f"剪映草稿目录已更新为：{new_dir}")
