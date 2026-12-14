import os
import json
import hashlib
import time
import uuid
import shutil
import tempfile
import zipfile
import zlib
from pathlib import Path
from PIL import Image
from PyQt6 import sip
from PyQt6.QtCore import QEvent, QRectF, Qt, QThread, QTimer, pyqtSignal, QSize
from PyQt6.QtGui import QKeySequence, QPixmap, QAction, QPainter, QPen, QColor, QCursor, QTextCursor, QIcon
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QComboBox,
    QScrollArea,
    QFrame,
    QTextEdit,
    QFileDialog,
    QInputDialog,
    QMessageBox,
    QMenu,
    QApplication,
    QDialog,
    QFormLayout,
    QDoubleSpinBox,
    QCheckBox,
    QDialogButtonBox,
    QProgressBar,
    QToolButton,
    QSizePolicy,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
)

from config import load_settings, write_json_atomic
from diagnostics import LOGGER
from desktop.ai_workers import run_upscale, parse_srt_file
from desktop.eraser_dialog import EraserDialog
from desktop.panel_preview import PanelPreviewDialog
from desktop.ui_icons import make_icon
from engines.jianying import export_jianying_draft, export_jianying_pack, import_jianying_draft
from engines.mp4_exporter import panel_duration, export_mp4_video, export_srt_file, generate_cover_image
from engines.typeset_tts import VOICE_PRESETS, generate_tts_batch
from engines.handoff import export_handoff_zip, import_handoff_zip
from engines.smart_director import ASPECT_MAP, auto_direct_panels, load_jianying_templates, panel_motion
from engines.audio_trim import trim_audio_breath_pauses
from engines.desensitize import desensitize_image_file
from engines.auto_cleaner import clean_comic_panel_file
from engines.local_ocr import LocalComicOCR
from engines.project_store import create_project, list_projects, make_blank_panel
from engines.project_history import CLEANUP_LABEL, HISTORY_KEY, ProjectHistory


def _image_revision(panel):
    stat = os.stat(panel["image_path"])
    return [panel.get("image_rel") or panel["image_path"], stat.st_size, stat.st_mtime_ns]

KEYFRAME_ITEMS = [
    ("default", "点击选择"),
    ("up", "向上匀速"),
    ("down", "向下匀速"),
    ("left", "向左匀速"),
    ("right", "向右匀速"),
    ("zoom_out", "拉远缩小"),
    ("zoom_in", "推进放大"),
    ("fast_drop_y", "快甩 · 竖"),
    ("fast_whip_x", "快甩 · 横"),
    ("fast_slam_zoom", "快砸 · 急缩"),
    ("none", "无运镜"),
]
EFFECT_ITEMS = ["点击选择", "震动+幻影 II", "震动", "幻影 II", "震动屏闪", "波纹色差", "冲刺 III", "灵魂出窍", "模糊", "水波纹", "动感心跳", "无"]
TRANSITION_ITEMS = ["点击选择", "震动 II", "放射", "竖向模糊", "叠化", "推近", "拉远", "泛光", "眨眼", "横向震动", "无"]


def _local_visual_groups(kind):
    groups = {}
    for label, item in load_jianying_templates()["local_visuals"].get(kind, {}).items():
        groups.setdefault(item["category"], []).append(label)
    return groups


def _sfx_choices():
    labels = ["点击选择"]
    groups = {}
    for item in load_jianying_templates()["sfx_catalog"].values():
        if item.get("category"):
            groups.setdefault(item["category"], []).append(item["label"])
        else:
            labels.append(item["label"])
    return labels + ["无"], groups


class _BatchWorker(QThread):
    progress = pyqtSignal(str)
    progress_num = pyqtSignal(int, int)
    row_updated = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, operation, project_id, fn):
        super().__init__()
        self.operation = operation
        self.project_id = project_id
        self.fn = fn

    def run(self):
        started = time.monotonic()
        LOGGER.info("Task started; task=%s project=%s", self.operation, self.project_id)
        try:
            msg = self.fn(self.progress.emit, self.progress_num.emit, self.row_updated.emit)
            LOGGER.info("Task completed; task=%s project=%s elapsed=%.2fs",
                        self.operation, self.project_id, time.monotonic() - started)
            self.finished_ok.emit(msg)
        except Exception as e:
            LOGGER.exception("Task failed; task=%s project=%s", self.operation, self.project_id)
            self.failed.emit(str(e))


class _ScriptTextEdit(QTextEdit):
    """支持 Ctrl+V 粘贴截图到当前行的文案输入框"""

    image_pasted = pyqtSignal(QPixmap)
    focused = pyqtSignal()

    history_actions = ()

    def event(self, event):
        if self.history_actions and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            for action in self.history_actions:
                if QKeySequence(event.keyCombination()) in action.shortcuts():
                    event.accept()
                    if event.type() == QEvent.Type.KeyPress and action.isEnabled():
                        action.trigger()
                    return True
        return super().event(event)

    def contextMenuEvent(self, event):
        menu = self.createStandardContextMenu()
        for action in menu.actions():
            if action.objectName() in ("edit-undo", "edit-redo"):
                menu.removeAction(action)
        first = menu.actions()[0] if menu.actions() else None
        for action in self.history_actions:
            menu.insertAction(first, action)
        menu.exec(event.globalPos())
        menu.deleteLater()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.focused.emit()

    def insertFromMimeData(self, source):
        if source.hasImage():
            img = source.imageData()
            if img is not None:
                pm = QPixmap.fromImage(img) if not isinstance(img, QPixmap) else img
                if not pm.isNull():
                    self.image_pasted.emit(pm)
                    return
        super().insertFromMimeData(source)


_THUMB_CACHE = {}


class _FocusPreview(QLabel):
    def __init__(self, panel, aspect, speed, index):
        super().__init__()
        self.panel = dict(panel)
        self.aspect, self.speed, self.index = aspect, speed, index
        self.source = QPixmap(panel["image_path"])
        self.thumb = self.source.scaled(660, 510, Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation)
        self.setFixedSize(self.thumb.size())
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.refresh()

    def refresh(self):
        if self.source.isNull():
            return
        iw, ih = self.source.width(), self.source.height()
        cw,ch = ASPECT_MAP[self.aspect]
        _,plan = panel_motion(self.panel,iw,ih,self.panel.get("duration") or 3.5,
                              self.aspect,speed=self.speed,index=self.index)
        props = {k["property_type"]:k["points"] for k in plan["keyframes"]}
        frame = self.thumb.copy()
        painter = QPainter(frame)
        for step,color in ((-1,"#ffae44"),(0,"#00dcb3")):
            def value(key, default):
                return props[key][step][1] if key in props else default
            sc=value("KFTypeScaleX",plan["scale"])
            fit=min(cw/iw,ch/ih)*sc
            w,h=cw/(fit*iw),ch/(fit*ih)
            x=(1-w*(1+value("KFTypePositionX",plan["tx"])))/2
            y=(1-h*(1-value("KFTypePositionY",plan["ty"])))/2
            painter.setPen(QPen(QColor(color),2))
            painter.drawRect(QRectF(x*frame.width(),y*frame.height(),w*frame.width(),h*frame.height()))
        painter.end()
        self.setPixmap(frame)

    def mousePressEvent(self, event):
        pt=event.position()
        self.panel.pop("jianying_motion",None)
        self.panel["subject_override"]=[pt.x()/self.width(),pt.y()/self.height()]
        self.refresh()


class _PanelRowWidget(QFrame):
    selected = pyqtSignal(str)
    request_preview = pyqtSignal(str)
    insert_below = pyqtSignal(str)
    delete_row = pyqtSignal(str)
    move_row = pyqtSignal(str, int)
    request_snip = pyqtSignal(str)
    request_erase = pyqtSignal(str)
    request_upscale = pyqtSignal(str)
    request_revert = pyqtSignal(str)
    request_clear_img = pyqtSignal(str)
    paste_image = pyqtSignal(str, QPixmap)
    changed = pyqtSignal(str)
    text_edited = pyqtSignal(str)

    def __init__(self, index, panel, parent=None):
        super().__init__(parent)
        self.panel = panel
        self.panel_id = panel["id"]
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setObjectName("panelRow")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 10, 12, 10)
        lay.setSpacing(10)

        # 1. ID 列（精致圆形序号徽章 + 4 枚克制矢量图标按钮，悬停显色绝不刺眼）
        col_id = QVBoxLayout()
        col_id.setSpacing(4)
        col_id.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        self.lbl_idx = QLabel(f"{index + 1:02d}")
        self.lbl_idx.setFixedSize(26, 22)
        self.lbl_idx.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_idx.setStyleSheet(
            "background:#f1f5f9;color:#475569;font-weight:bold;font-size:11.5px;border-radius:6px;border:none;"
        )
        btn_add = QPushButton()
        btn_up = QPushButton()
        btn_dn = QPushButton()
        btn_del = QPushButton()
        row_icon_specs = (
            (btn_add, "plus", "#059669", "#ecfdf5", "#6ee7b7", "在下方插入新行"),
            (btn_up, "arrow_up", "#0284c7", "#f0f9ff", "#7dd3fc", "上移本行"),
            (btn_dn, "arrow_down", "#0284c7", "#f0f9ff", "#7dd3fc", "下移本行"),
            (btn_del, "trash", "#dc2626", "#fef2f2", "#fca5a5", "删除本行"),
        )
        for b, ico_nm, h_fg, h_bg, h_bd, tip in row_icon_specs:
            b.setIcon(make_icon(ico_nm, "#64748b", 13, 1.85))
            b.setIconSize(QSize(13, 13))
            b.setFixedSize(24, 24)
            b.setToolTip(tip)
            b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            b.setStyleSheet(
                f"QPushButton{{background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px;padding:0px;margin:0px;}}"
                f"QPushButton:hover{{background:{h_bg};border-color:{h_bd};}}"
            )
        btn_del.clicked.connect(lambda: self.delete_row.emit(self.panel_id))
        btn_add.clicked.connect(lambda: self.insert_below.emit(self.panel_id))
        btn_up.clicked.connect(lambda: self.move_row.emit(self.panel_id, -1))
        btn_dn.clicked.connect(lambda: self.move_row.emit(self.panel_id, 1))

        col_id.addWidget(self.lbl_idx)
        col_id.addSpacing(2)
        col_id.addWidget(btn_add)
        col_id.addWidget(btn_up)
        col_id.addWidget(btn_dn)
        col_id.addWidget(btn_del)
        col_id.addStretch()
        id_wrap = QWidget()
        id_wrap.setFixedWidth(34)
        id_wrap.setStyleSheet("background:transparent;")
        id_wrap.setLayout(col_id)
        lay.addWidget(id_wrap)

        # 2. 图片缩略图卡片（深色画布衬托漫画色彩 + 底部柔和快捷操作条）
        img_box = QFrame()
        img_box.setFixedSize(166, 156)
        img_box.setStyleSheet("QFrame{background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;}")
        img_lay = QVBoxLayout(img_box)
        img_lay.setContentsMargins(4, 4, 4, 4)
        img_lay.setSpacing(4)

        self.lbl_thumb = QPushButton()
        self.lbl_thumb.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.lbl_thumb.clicked.connect(self._open_thumbnail)
        self.lbl_thumb.setStyleSheet(
            "QPushButton{background:#eef2f6;color:#475569;font-size:12px;border:1px solid transparent;"
            "border-radius:6px;padding:0;}"
            "QPushButton:focus{border-color:#2563eb;}"
        )
        img_lay.addWidget(self.lbl_thumb, 1)

        tools = QHBoxLayout()
        tools.setSpacing(3)
        t_btns = [
            ("擦", "擦除文字与水印", lambda: self.request_erase.emit(self.panel_id)),
            ("超", "Real-ESRGAN 4x 超分", lambda: self.request_upscale.emit(self.panel_id)),
            ("截", "在左侧重新框选截图", lambda: self.request_snip.emit(self.panel_id)),
            ("原", "还原原始图片", lambda: self.request_revert.emit(self.panel_id)),
            ("删", "清除图片", lambda: self.request_clear_img.emit(self.panel_id)),
        ]
        for txt, tip, cb in t_btns:
            tb = QPushButton(txt)
            tb.setFixedSize(29, 22)
            tb.setToolTip(tip)
            tb.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            hover_bg = "#ef4444" if txt == "删" else "#0ea5e9"
            tb.setStyleSheet(
                f"QPushButton{{background:#ffffff;color:#334155;border:1px solid #cbd5e1;border-radius:5px;"
                f"padding:0px;margin:0px;font-size:11px;font-weight:bold;text-align:center;}}"
                f"QPushButton:hover{{background:{hover_bg};color:#ffffff;border-color:{hover_bg};}}"
            )
            tb.clicked.connect(cb)
            tools.addWidget(tb)
        img_lay.addLayout(tools)
        lay.addWidget(img_box)

        # 3. 智能着色属性胶囊（未设时呈现柔和浅灰，配置后自动高亮语义色标！）
        ctrl_wrap = QWidget()
        ctrl_wrap.setFixedWidth(148)
        ctrl_wrap.setStyleSheet("background:transparent;")
        ctrl_lay = QVBoxLayout(ctrl_wrap)
        ctrl_lay.setContentsMargins(2, 2, 2, 2)
        ctrl_lay.setSpacing(7)

        self.btn_kf = self._make_prop_row(ctrl_lay, "关键帧", self._kf_label(panel.get("keyframe", "default")), self._pick_keyframe)
        self._refresh_framing_label()
        self.btn_fx = self._make_prop_row(ctrl_lay, "特效", panel.get("effect") or "点击选择", self._pick_effect)
        self.btn_tr = self._make_prop_row(ctrl_lay, "转场", panel.get("transition") or "点击选择", self._pick_transition)
        self.btn_sfx = self._make_prop_row(ctrl_lay, "音效", panel.get("sfx") or "点击选择", self._pick_sfx)

        dur_row = QHBoxLayout()
        dur_lbl = QLabel("时长")
        dur_lbl.setStyleSheet("color:#475569;font-size:11.5px;background:transparent;")
        self.lbl_dur = QLabel(f"{panel.get('duration', 3.5):.1f}s")
        self.lbl_dur.setStyleSheet(
            "background:#f1f5f9;color:#334155;font-size:11px;font-weight:bold;border-radius:4px;padding:1px 6px;"
        )
        dur_row.addWidget(dur_lbl)
        dur_row.addStretch()
        dur_row.addWidget(self.lbl_dur)
        ctrl_lay.addLayout(dur_row)
        lay.addWidget(ctrl_wrap)

        # 4. 纸感舒适文案编辑区
        self.txt_script = _ScriptTextEdit()
        self.txt_script.setPlainText(panel.get("text") or "")
        self.txt_script.setPlaceholderText("输入解说文案")
        self.txt_script.setAccessibleName("解说文案")
        self.txt_script.setFixedHeight(156)
        self.txt_script.setStyleSheet(
            "QTextEdit{background:#ffffff;border:1px solid #cbd5e1;border-radius:8px;padding:8px 10px;font-size:13.5px;color:#1e293b;}"
            "QTextEdit:focus{background:#ffffff;border:1.5px solid #0ea5e9;}"
        )
        self.txt_script.focused.connect(lambda: self.selected.emit(self.panel_id))
        self.txt_script.textChanged.connect(self._on_text_changed)
        self.txt_script.image_pasted.connect(lambda pm: self.paste_image.emit(self.panel_id, pm))
        lay.addWidget(self.txt_script, 1)

        self.refresh_prop_styles()
        self.refresh_thumb()
        self.set_selected(False)

    def _make_prop_row(self, parent_lay, label, btn_text, slot):
        row = QHBoxLayout()
        row.setSpacing(6)
        lbl = QLabel(label)
        lbl.setFixedWidth(40)
        lbl.setStyleSheet("color:#64748b;font-size:11.5px;background:transparent;")
        btn = QPushButton(btn_text)
        btn.setFixedHeight(25)
        btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn.clicked.connect(slot)
        row.addWidget(lbl)
        row.addWidget(btn, 1)
        parent_lay.addLayout(row)
        return btn

    def refresh_prop_styles(self):
        """未设置属性保持柔和浅灰，已配置时高亮为对应语义色标，一眼看清全片节奏！"""
        specs = (
            (self.btn_kf, "#ccfbf1", "#0f766e", "#5eead4"),   # 关键帧：清透青
            (self.btn_fx, "#ede9fe", "#6d28d9", "#c4b5fd"),   # 特效：雅致紫
            (self.btn_tr, "#e0f2fe", "#0369a1", "#7dd3fc"),   # 转场：天蓝
            (self.btn_sfx, "#fef3c7", "#b45309", "#fcd34d"),  # 音效：暖琥珀
        )
        for btn, bg, fg, bd in specs:
            txt = (btn.text() or "").strip()
            is_active = bool(txt) and txt not in ("点击选择", "默认运镜", "无")
            if is_active:
                btn.setStyleSheet(
                    f"QPushButton{{background:{bg};color:{fg};border:1px solid {bd};border-radius:6px;"
                    f"font-size:11px;font-weight:bold;padding:0 6px;}}"
                    f"QPushButton:hover{{border-color:{fg};}}"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton{background:#f1f5f9;color:#64748b;border:1px solid #e2e8f0;border-radius:6px;"
                    "font-size:11px;padding:0 6px;}"
                    "QPushButton:hover{background:#e2e8f0;color:#334155;border-color:#cbd5e1;}"
                )

    def _kf_label(self, code):
        for k, v in KEYFRAME_ITEMS:
            if k == code:
                return v
        return "点击选择"

    def _edit_subject(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("分镜取景")
        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("点击人物或动作中心。绿框为首帧，橙框为尾帧。"))
        preview = _FocusPreview(self.panel,self.target_aspect,self.motion_speed,int(self.lbl_idx.text()))
        layout.addWidget(preview, alignment=Qt.AlignmentFlag.AlignHCenter)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)
        if dlg.exec()==QDialog.DialogCode.Accepted and preview.panel.get("subject_override"):
            self.panel["subject_override"]=preview.panel["subject_override"]
            self.panel.pop("jianying_motion",None)
            self.panel.pop("framing_review",None)
            self._refresh_framing_label()
            self.changed.emit("指定画面主体")

    def _refresh_framing_label(self):
        review = self.panel.get("framing_review")
        label = self._kf_label(self.panel.get("keyframe","default"))
        self.btn_kf.setText(("待复核 · " if review else "")+label)
        self.btn_kf.setToolTip(review or "查看首尾帧取景，或点击原图指定主体")

    def _reset_subject(self):
        self.panel.pop("subject_override",None)
        self.panel.pop("jianying_motion",None)
        self.panel["track_subject"]=True
        self._refresh_framing_label()
        self.changed.emit("恢复自动取景")

    def _pick_keyframe(self):
        menu = QMenu(self)
        if os.path.isfile(self.panel.get("image_path") or ""):
            menu.addAction("预览取景 / 指定主体…",self._edit_subject)
            if self.panel.get("subject_override"):
                menu.addAction("恢复自动选取主体",self._reset_subject)
            menu.addSeparator()
        for code, label in KEYFRAME_ITEMS:
            act = QAction("恢复自动编排" if code=="default" else label, self)
            act.triggered.connect(lambda _, c=code, l=label: self._set_kf(c, l))
            menu.addAction(act)
        menu.exec(self.btn_kf.mapToGlobal(self.btn_kf.rect().bottomLeft()))

    def _lock_direction(self, field, selected):
        locks = set(self.panel.get("direction_locks") or [])
        if selected:
            locks.add(field)
        else:
            locks.discard(field)
        self.panel["direction_locks"] = sorted(locks)

    def _set_kf(self, code, label):
        self._lock_direction("keyframe", code != "default")
        self.panel.pop("jianying_motion", None)
        self.panel["keyframe"] = code
        self._refresh_framing_label()
        self.refresh_prop_styles()
        self.changed.emit("设置关键帧")

    def _pick_effect(self):
        self._pick_simple(self.btn_fx, "effect", EFFECT_ITEMS, _local_visual_groups("effect"))

    def _pick_transition(self):
        self._pick_simple(self.btn_tr, "transition", TRANSITION_ITEMS, _local_visual_groups("transition"))

    def _pick_sfx(self):
        labels, groups = _sfx_choices()
        self._pick_simple(self.btn_sfx, "sfx", labels, groups)

    def _pick_simple(self, btn, field, items, groups):
        menu = QMenu(self)

        def add_items(target, labels):
            for label in labels:
                action = target.addAction("恢复自动编排" if label=="点击选择" else label)
                action.triggered.connect(lambda _, choice=label: self._set_simple(btn, field, choice))

        add_items(menu, items[:-1])
        if groups:
            menu.addSeparator()
            for category, labels in groups.items():
                add_items(menu.addMenu(category), labels)
        add_items(menu, items[-1:])
        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _set_simple(self, btn, field, label):
        self._lock_direction(field, label != "点击选择")
        self.panel[field] = label
        if field == "sfx":
            self.panel["sfx_key"] = ""
        btn.setText(label)
        self.refresh_prop_styles()
        self.changed.emit({"effect": "设置特效", "transition": "设置转场", "sfx": "设置音效"}[field])

    def _on_text_changed(self):
        self.panel["text"] = self.txt_script.toPlainText()
        self.text_edited.emit(self.panel_id)

    def _open_thumbnail(self):
        self.selected.emit(self.panel_id)
        if not self.lbl_thumb.icon().isNull():
            self.request_preview.emit(self.panel_id)

    def refresh_thumb(self):
        ip = self.panel.get("image_path")
        thumbnail = QPixmap()
        if ip and os.path.isfile(ip):
            try:
                st = os.stat(ip)
                cache_key = (ip, st.st_mtime_ns, st.st_size)
            except OSError:
                cache_key = None
            thumbnail = _THUMB_CACHE.get(cache_key)
            if thumbnail is None:
                image = QPixmap(ip)
                thumbnail = image.scaled(150, 124, Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation) if not image.isNull() else image
                if cache_key and not thumbnail.isNull():
                    if len(_THUMB_CACHE) > 400:
                        _THUMB_CACHE.clear()
                    _THUMB_CACHE[cache_key] = thumbnail
        has_image = not thumbnail.isNull()
        self.lbl_thumb.setIcon(QIcon(thumbnail) if has_image else QIcon())
        if has_image:
            self.lbl_thumb.setIconSize(thumbnail.size())
        self.lbl_thumb.setText("" if has_image else "待添加画面")
        self.lbl_thumb.setAccessibleName("预览分镜图片" if has_image else "选中未添加画面的分镜")
        self.lbl_thumb.setToolTip("查看分镜大图" if has_image else "F3 吸格 · F2 框选 · Ctrl+V 粘贴")
        self.lbl_thumb.setCursor(Qt.CursorShape.PointingHandCursor if has_image else Qt.CursorShape.ArrowCursor)

    def set_selected(self, is_sel):
        if getattr(self, "_is_sel_state", None) == is_sel:
            return
        self._is_sel_state = is_sel
        if is_sel:
            self.setStyleSheet(
                "QFrame#panelRow{background:#f0f7ff;border:1px solid #2563eb;border-radius:10px;}"
            )
        else:
            self.setStyleSheet(
                "QFrame#panelRow{background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;}"
            )

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        self.selected.emit(self.panel_id)


class _ProjectSelector(QComboBox):
    """A single project heading and selector, with the full title in its popup."""

    def paintEvent(self, event):
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        rect = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                           QStyle.SubControl.SC_ComboBoxEditField, self)
        option.currentText = self.fontMetrics().elidedText(
            option.currentText, Qt.TextElideMode.ElideRight, max(0, rect.width() - 8))
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)


class StoryboardPane(QWidget):
    """右半屏：1:1 高密度分镜文案表 + 音频/字幕导入 + AI 擦字/超分/配音 + 剪映草稿导出"""

    request_snip_on_left = pyqtSignal()
    toggle_left_pane = pyqtSignal()
    return_to_lobby = pyqtSignal()
    project_switch_requested = pyqtSignal(str)
    status_message = pyqtSignal(str)

    def __init__(self, parent=None, *, autoload=True):
        super().__init__(parent)
        self.cfg = load_settings()
        self.projects_root = os.path.join(self.cfg["data_dir"], "projects")
        os.makedirs(self.projects_root, exist_ok=True)

        self.project = None
        self._managed_workspace = not autoload
        self.selected_panel_id = None
        self._prev_selected_id = None
        self.row_widgets = {}
        self.master_audio_path = None
        self._worker = None
        self._project_dirty = False
        self._history = None

        # 600ms 防抖自动保存 + 180ms 防抖字数统计，打字/删改完全零卡顿
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(600)
        self._save_timer.timeout.connect(self.flush_pending_save)

        self._word_count_timer = QTimer(self)
        self._word_count_timer.setSingleShot(True)
        self._word_count_timer.setInterval(180)
        self._word_count_timer.timeout.connect(self._update_word_count)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 6, 0)
        outer.setSpacing(6)

        # 主工作区
        main_col = QVBoxLayout()
        main_col.setContentsMargins(0, 0, 0, 0)
        main_col.setSpacing(0)

        # 工程选择与导出操作
        top_frame = QFrame()
        top_frame.setFixedHeight(46)
        top_frame.setStyleSheet("QFrame{background:#ffffff;border-bottom:1px solid #dbe1e8;}")
        title_bar = QHBoxLayout(top_frame)
        title_bar.setContentsMargins(12, 0, 12, 0)
        title_bar.setSpacing(8)

        btn_back_lobby = QPushButton(" 返回大厅")
        btn_back_lobby.setIcon(make_icon("arrow_left", "#475569", 14, 1.9))
        btn_back_lobby.setIconSize(QSize(14, 14))
        btn_back_lobby.setFixedHeight(30)
        btn_back_lobby.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn_back_lobby.setToolTip("自动保存当前项目并返回创作大厅")
        btn_back_lobby.setStyleSheet(
            "QPushButton{background:#ffffff;color:#334155;font-weight:bold;border:1px solid #cbd5e1;"
            "border-radius:7px;padding:0 11px;font-size:12px;}"
            "QPushButton:hover,QPushButton:focus{background:#eff6ff;border-color:#2563eb;}"
        )
        btn_back_lobby.clicked.connect(self.return_to_lobby.emit)

        self.cmb_projects = _ProjectSelector()
        self.cmb_projects.setFixedHeight(30)
        self.cmb_projects.setMinimumWidth(100)
        self.cmb_projects.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.cmb_projects.setAccessibleName("当前工程")
        self.cmb_projects.setStyleSheet(
            "QComboBox{background:#f8fafc;color:#1e293b;border:1px solid #cbd5e1;border-radius:6px;"
            "padding:0 6px;font-size:14px;font-weight:bold;}"
            "QComboBox:hover,QComboBox:focus{border-color:#2563eb;}"
            "QComboBox QAbstractItemView{background:#ffffff;color:#1e293b;selection-background-color:#dbeafe;selection-color:#1e3a8a;}"
        )
        self.cmb_projects.currentIndexChanged.connect(self._on_project_switched)

        menu_style = (
            "QPushButton{background:#ffffff;color:#334155;border:1px solid #cbd5e1;border-radius:6px;padding:0 10px;font-size:12px;}"
            "QPushButton:hover,QPushButton:focus{background:#f1f5f9;border-color:#2563eb;}"
        )
        btn_project = QPushButton(" 工程")
        btn_project.setIcon(make_icon("folder", "#475569", 13))
        btn_project.setFixedHeight(28)
        btn_project.setStyleSheet(menu_style)
        project_menu = QMenu(btn_project)
        project_menu.addAction("新建工程", self._new_project)
        project_menu.addAction("重命名当前分集", self._rename_project)
        project_menu.addSeparator()
        project_menu.addAction("导入剪映草稿", self._import_jianying_draft_dialog)
        project_menu.addAction("导入交接包", self._import_handoff_package)
        btn_project.setMenu(project_menu)

        btn_exp_pkg = QPushButton(" 交接包")
        btn_exp_pkg.setIcon(make_icon("upload", "#1d4ed8", 12, 1.9))
        btn_exp_pkg.setIconSize(QSize(12, 12))
        btn_exp_pkg.setFixedHeight(28)
        btn_exp_pkg.setToolTip("导出外包剪辑图文交接包 (.zip)")
        btn_exp_pkg.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn_exp_pkg.setStyleSheet(
            "QPushButton{background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;border-radius:6px;padding:0 10px;font-size:12px;font-weight:bold;}"
            "QPushButton:hover,QPushButton:focus{background:#dbeafe;border-color:#2563eb;}"
        )

        btn_exp_jy_top = QPushButton(" 导出剪映")
        btn_exp_jy_top.setIcon(make_icon("film", "#ffffff", 13, 1.9))
        btn_exp_jy_top.setIconSize(QSize(13, 13))
        btn_exp_jy_top.setFixedHeight(28)
        btn_exp_jy_top.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn_exp_jy_top.setStyleSheet(
            "QPushButton{background:#2563eb;"
            "color:#ffffff;font-weight:bold;border:none;border-radius:6px;padding:0 12px;font-size:12px;}"
            "QPushButton:hover,QPushButton:focus{background:#1e40af;}"
        )

        btn_exp_pkg.clicked.connect(self._export_handoff_package)
        btn_exp_jy_top.clicked.connect(self._export_jianying_dialog)

        title_bar.addWidget(btn_back_lobby)
        title_bar.addSpacing(2)
        title_bar.addWidget(self.cmb_projects, 1)
        title_bar.addWidget(btn_project)
        title_bar.addWidget(btn_exp_pkg)
        title_bar.addWidget(btn_exp_jy_top)
        main_col.addWidget(top_frame)

        # 2. 去彩虹化·克制商业级双行操作栏（纯净浅底 + 彩色矢量线稿图标 + 仅高亮核心智能导演按钮）
        tool_wrap = QFrame()
        tool_wrap.setStyleSheet("QFrame{background:#ffffff;border-bottom:1px solid #e2e8f0;}")
        tw_lay = QVBoxLayout(tool_wrap)
        tw_lay.setContentsMargins(12, 8, 12, 8)
        tw_lay.setSpacing(6)

        act_row1 = QHBoxLayout()
        act_row1.setSpacing(6)
        act_row2 = QHBoxLayout()
        act_row2.setSpacing(6)

        btn_dl_img = self._tool_btn("下载图片", "image", "#2563eb")
        btn_dl_txt = self._tool_btn("下载文案", "file_text", "#0d9488")
        btn_clean_all = self._tool_btn("去白边清气泡", "broom", "#0891b2")
        btn_upscale_all = self._tool_btn("一键超分", "sparkles", "#059669")
        btn_smart_kf = self._tool_btn("智能拉帧配效", "zap", "#ea580c", accent=True)
        btn_desens = self._tool_btn("去血腥过审", "shield", "#dc2626")

        btn_imp_audio = self._tool_btn("导入音频", "music", "#d97706")
        btn_trim_audio = self._tool_btn("音频剪气口", "scissors", "#ea580c")
        btn_imp_srt = self._tool_btn("解析字幕", "subtitles", "#0284c7")
        btn_tts = self._tool_btn("AI配音", "mic", "#7c3aed")

        btn_dl_img.clicked.connect(self._download_images_zip)
        btn_dl_txt.clicked.connect(self._download_script_txt)
        btn_clean_all.clicked.connect(self._batch_auto_clean)
        btn_upscale_all.clicked.connect(self._batch_upscale)
        btn_smart_kf.clicked.connect(self._smart_direct_dialog)
        btn_desens.clicked.connect(self._batch_desensitize)
        btn_imp_audio.clicked.connect(self._import_master_audio)
        btn_trim_audio.clicked.connect(self._trim_master_audio_dialog)
        btn_imp_srt.clicked.connect(self._import_srt_subtitles)
        btn_tts.clicked.connect(self._batch_generate_tts)

        cmb_style = (
            "QComboBox{background:#ffffff;color:#334155;border:1px solid #cbd5e1;border-radius:6px;padding:0 6px;font-size:12px;}"
            "QComboBox:hover{border-color:#0ea5e9;background:#ffffff;}"
        )
        self.cmb_batch_kf = QComboBox()
        self.cmb_batch_kf.setFixedHeight(28)
        self.cmb_batch_kf.setStyleSheet(cmb_style)
        self.cmb_batch_kf.addItem("批量关键帧", "")
        for code, lbl in KEYFRAME_ITEMS:
            if code != "default":
                self.cmb_batch_kf.addItem(lbl, code)
        self.cmb_batch_kf.currentIndexChanged.connect(self._apply_batch_kf)

        self.cmb_batch_tr = QComboBox()
        self.cmb_batch_tr.setFixedHeight(28)
        self.cmb_batch_tr.setStyleSheet(cmb_style)
        self.cmb_batch_tr.addItem("批量转场", "")
        local_transitions = [label for group in _local_visual_groups("transition").values() for label in group]
        for lbl in [*TRANSITION_ITEMS[1:-1], *local_transitions, "无"]:
            self.cmb_batch_tr.addItem(lbl, lbl)
        self.cmb_batch_tr.currentIndexChanged.connect(self._apply_batch_tr)
        for combo in (self.cmb_batch_kf, self.cmb_batch_tr):
            combo.ensurePolished()
            combo.setFixedWidth(combo.fontMetrics().horizontalAdvance(combo.itemText(0)) + 46)
            combo.setAccessibleName(combo.itemText(0))

        act_row1.addWidget(btn_dl_img)
        act_row1.addWidget(btn_dl_txt)
        act_row1.addWidget(self._vsep())
        act_row1.addWidget(btn_clean_all)
        act_row1.addWidget(btn_upscale_all)
        act_row1.addWidget(btn_desens)
        act_row1.addWidget(self._vsep())
        act_row1.addWidget(btn_smart_kf)
        act_row1.addStretch()

        act_row2.addWidget(btn_imp_audio)
        act_row2.addWidget(btn_trim_audio)
        act_row2.addWidget(btn_imp_srt)
        act_row2.addWidget(btn_tts)
        act_row2.addWidget(self._vsep())
        act_row2.addWidget(self.cmb_batch_kf)
        act_row2.addWidget(self.cmb_batch_tr)
        act_row2.addStretch()

        tw_lay.addLayout(act_row1)
        tw_lay.addLayout(act_row2)
        main_col.addWidget(tool_wrap)

        # 实时批量任务进度条（超分/配音时自动显示）
        self.prog_wrap = QFrame()
        self.prog_wrap.setStyleSheet("QFrame{background:#ecfdf5;border-bottom:1px solid #a7f3d0;}")
        p_lay = QHBoxLayout(self.prog_wrap)
        p_lay.setContentsMargins(12, 5, 12, 5)
        self.lbl_prog = QLabel("任务准备中...")
        self.lbl_prog.setStyleSheet("color:#065f46;font-size:12px;font-weight:bold;border:none;")
        self.prog_bar = QProgressBar()
        self.prog_bar.setFixedHeight(12)
        self.prog_bar.setStyleSheet(
            "QProgressBar{border:none;background:#d1fae5;border-radius:6px;text-align:center;font-size:9.5px;}"
            "QProgressBar::chunk{background:#10b981;border-radius:6px;}"
        )
        p_lay.addWidget(self.lbl_prog)
        p_lay.addWidget(self.prog_bar, 1)
        self.prog_wrap.hide()
        main_col.addWidget(self.prog_wrap)

        # 3. 精致柔和表头
        header = QFrame()
        header.setStyleSheet("QFrame{background:#f1f5f9;border-bottom:1px solid #e2e8f0;}")
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(20, 6, 20, 6)
        h_lay.setSpacing(10)
        for text, w in (("序号", 34), ("分镜画面", 166), ("运镜 / 特效 / 音效", 148)):
            lb = QLabel(text)
            lb.setFixedWidth(w)
            lb.setStyleSheet("font-weight:bold;color:#64748b;font-size:11.5px;border:none;background:transparent;")
            h_lay.addWidget(lb)
        lb_txt = QLabel("解说文案")
        lb_txt.setToolTip("可用 Ctrl+V 粘贴截图到当前选中行")
        lb_txt.setStyleSheet("font-weight:bold;color:#64748b;font-size:11.5px;border:none;background:transparent;")
        h_lay.addWidget(lb_txt, 1)
        self.undo_action = QAction("撤销", self)
        self.redo_action = QAction("重做", self)
        self.undo_action.setShortcuts([QKeySequence("Ctrl+Z")])
        self.redo_action.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])
        for action, redo in ((self.undo_action, False), (self.redo_action, True)):
            action.triggered.connect(lambda checked=False, forward=redo: self._restore_edit(forward))
            action.setEnabled(False)
            self.addAction(action)
            button = QToolButton(header)
            button.setDefaultAction(action)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            h_lay.addWidget(button)
        main_col.addWidget(header)

        # 4. 卡片流式滚动分镜表主体（浅灰画布衬托白卡片层次感）
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet("QScrollArea{background:#f1f5f9;border:none;}")
        self.list_container = QWidget()
        self.list_container.setObjectName("storyboardList")
        self.list_container.setStyleSheet("QWidget#storyboardList{background:#f1f5f9;}")
        self.list_lay = QVBoxLayout(self.list_container)
        self.list_lay.setContentsMargins(10, 8, 10, 14)
        self.list_lay.setSpacing(8)
        self.list_lay.addStretch()
        self.scroll.setWidget(self.list_container)
        main_col.addWidget(self.scroll, 1)

        # 5. 底部音频与字数状态条
        foot_frame = QFrame()
        foot_frame.setFixedHeight(32)
        foot_frame.setStyleSheet("QFrame{background:#ffffff;border-top:1px solid #e2e8f0;}")
        foot = QHBoxLayout(foot_frame)
        foot.setContentsMargins(14, 0, 14, 0)
        self.lbl_audio_info = QLabel("未导入主音频")
        self.lbl_audio_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.lbl_audio_info.setStyleSheet("color:#64748b;font-size:11.5px;border:none;background:transparent;")
        self.lbl_word_count = QLabel("当前总字数 0")
        self.lbl_word_count.setStyleSheet(
            "background:transparent;color:#475569;border:none;font-size:12px;"
        )
        foot.addWidget(self.lbl_audio_info, 1)
        foot.addWidget(self.lbl_word_count)
        main_col.addWidget(foot_frame)

        outer.addLayout(main_col, 1)

        # 右侧快捷工具
        dock_wrap = QVBoxLayout()
        dock_wrap.setContentsMargins(0, 0, 0, 0)
        dock_wrap.addStretch()
        dock = QFrame()
        dock.setStyleSheet("QFrame{background:#f8fafc;border:1px solid #dbe1e8;border-radius:10px;}")
        side = QVBoxLayout(dock)
        side.setContentsMargins(5, 8, 5, 8)
        side.setSpacing(6)
        side_btns = [
            ("sidebar", "#475569", "折叠/展开左侧漫画浏览器", self.toggle_left_pane.emit, False),
            ("scissors", "#0369a1", "框选截图 (F2)", self.request_snip_on_left.emit, False),
            ("plus", "#047857", "底部新增一行分镜", lambda: self._insert_blank_row(None), False),
            ("shield", "#b91c1c", "一键去血腥过审（抖音防违规）", self._batch_desensitize, False),
            ("sparkles", "#92400e", "批量 Real-ESRGAN 超分", self._batch_upscale, False),
            ("mic", "#6d28d9", "批量 AI 配音（Edge-TTS / 本地 Piper）", self._batch_generate_tts, False),
            ("upload", "#0369a1", "导出 MP4 成片 / SRT 字幕 / 制作封面", self._open_export_extra_menu, False),
            ("film", "#ffffff", "一键导出剪映 PC 草稿", self._export_jianying_dialog, True),
        ]
        for ico_nm, ico_col, tip, cb, is_primary in side_btns:
            b = QPushButton()
            b.setIcon(make_icon(ico_nm, ico_col, 16, 1.85))
            b.setIconSize(QSize(16, 16))
            b.setFixedSize(34, 34)
            b.setToolTip(tip)
            b.setAccessibleName(tip)
            b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            if is_primary:
                b.setStyleSheet(
                    "QPushButton{background:#2563eb;"
                    "border:none;border-radius:7px;padding:0px;margin:0px;}"
                    "QPushButton:hover{background:#0284c7;}"
                )
            else:
                b.setStyleSheet(
                    "QPushButton{background:transparent;border:1px solid transparent;border-radius:7px;padding:0px;margin:0px;}"
                    "QPushButton:hover,QPushButton:focus{background:#eaf1f8;border-color:#94a3b8;}"
                )
            b.clicked.connect(cb)
            side.addWidget(b)
        dock_wrap.addWidget(dock)
        dock_wrap.addStretch()
        outer.addLayout(dock_wrap)

        if autoload:
            self._load_all_projects()

    def _vsep(self):
        sep = QFrame()
        sep.setFixedSize(1, 18)
        sep.setStyleSheet("background:#e2e8f0;border:none;")
        return sep

    def _tool_btn(self, text, icon_name, icon_color, accent=False):
        b = QPushButton(" " + text)
        b.setIcon(make_icon(icon_name, icon_color, 14, 1.85))
        b.setIconSize(QSize(14, 14))
        b.setFixedHeight(28)
        b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        if accent:
            b.setStyleSheet(
                "QPushButton{background:#fff7ed;color:#c2410c;border:1px solid #fdba74;border-radius:6px;"
                "padding:0 11px;font-weight:bold;font-size:12px;}"
                "QPushButton:hover{background:#ffedd5;border-color:#f97316;}"
            )
        else:
            b.setStyleSheet(
                "QPushButton{background:#f8fafc;color:#334155;border:1px solid #e2e8f0;border-radius:6px;"
                "padding:0 7px;font-size:12px;font-weight:500;}"
                "QPushButton:hover{background:#ffffff;color:#0f172a;border-color:#94a3b8;}"
            )
        return b

    # ---------- Project Persistence ----------
    def _proj_dir(self, pid):
        return os.path.join(self.projects_root, pid)

    def _update_history_actions(self):
        for action, redo, label in ((self.undo_action, False, "撤销"), (self.redo_action, True, "重做")):
            index = self._history.cursor if redo else self._history.cursor - 1
            available = 0 <= index < len(self._history.steps)
            action.setEnabled(available)
            name = self._history.steps[index]["label"] if available else ""
            shortcut = action.shortcuts()[0].toString()
            action.setToolTip(f"{label}{name}（{shortcut}）")

    def _write_state(self, project, steps, cursor):
        document = self._project_document(project, steps, cursor)
        write_json_atomic(Path(self._proj_dir(project["id"])) / "project.json", document)
        project["updated_at"] = document["updated_at"]

    @staticmethod
    def _project_document(project, steps, cursor):
        document = {**project, "updated_at": int(time.time())}
        if steps:
            document[HISTORY_KEY] = ProjectHistory.payload(steps, cursor)
        return document

    def pending_exit_document(self):
        """Called while workspace input is suspended. Keep dirty state until both files are saved."""
        self._save_timer.stop()
        if self._project_dirty:
            step = self._history.change(self.project, self.selected_panel_id, "修改工程")
            return self._project_document(self.project, *self._history.appended(step))

    def resume_editing(self):
        if self._project_dirty:
            self._save_timer.start()

    def _save_project(self, label="修改工程"):
        if not self.project:
            return
        history = self._history
        step = history.change(self.project, self.selected_panel_id, label)
        steps, cursor = history.appended(step)
        self._write_state(self.project, steps, cursor)
        history.steps, history.cursor = steps, cursor
        if step:
            history.reset_baseline(self.project, self.selected_panel_id)
        history.typing = None
        self._project_dirty = False
        self._save_timer.stop()
        self._update_history_actions()

    def _schedule_save(self, label=None):
        if label:
            history = self._history
            step = history.change(self.project, self.selected_panel_id, label)
            if step:
                history.steps, history.cursor = history.appended(step)
                history.reset_baseline(self.project, self.selected_panel_id)
            self._update_history_actions()
        self._project_dirty = True
        self._save_timer.start()

    def _restore_edit(self, redo):
        if self.has_running_task() or not self.isEnabled() or not self._history:
            return
        history = self._history
        try:
            result = history.target(self.project, redo)
            if not result:
                return
            project, selected, cursor, step = result
            pdir = self._proj_dir(project["id"])
            for i, panel in enumerate(project["panels"]):
                for media in ("image", "audio"):
                    rel = panel.get(f"{media}_rel")
                    key = f"{media}_path"
                    if rel:
                        local = os.path.normpath(os.path.join(pdir, rel))
                        if local != panel.get(key) and (not panel.get(key) or os.path.isfile(local)):
                            panel = project["panels"][i] = {**panel, key: local}
            self._write_state(project, history.steps, cursor)
        except (OSError, ValueError, KeyError, TypeError, IndexError, zlib.error) as exc:
            QMessageBox.warning(self, "无法恢复编辑", str(exc))
            return
        self.project = project
        self.selected_panel_id = selected
        history.cursor = cursor
        history.reset_baseline(project, selected)
        self._project_dirty = False
        self._save_timer.stop()
        if "text" in step:
            pid = step["text"][0]
            _, panel = self._find_panel(pid)
            row = self.row_widgets[pid]
            row.panel = panel
            editor = row.txt_script
            pos = editor.textCursor().position()
            editor.blockSignals(True)
            try:
                editor.setPlainText(panel["text"])
                caret = editor.textCursor()
                caret.setPosition(min(pos, editor.document().characterCount() - 1))
                editor.setTextCursor(caret)
            finally:
                editor.blockSignals(False)
            self._update_selection_highlight()
            self._update_word_count()
        else:
            self._refresh_project_header(pdir)
            self._rebuild_rows()
        self._scroll_to_panel_soon(self.selected_panel_id)
        self._update_history_actions()
        verb = "重做" if redo else "撤销"
        self.status_message.emit(f"已{verb}：{step['label']}")

    def flush_pending_save(self):
        if self._project_dirty:
            try:
                self._save_project()
            except OSError as exc:
                LOGGER.exception("Project save failed; project=%s", self.project["id"])
                QMessageBox.critical(self, "工程保存失败", str(exc))
                return False
        return True

    def has_running_task(self):
        return self._worker is not None

    def open_project_by_id(self, pid):
        return self._load_all_projects(target_pid=pid)

    def _load_all_projects(self, target_pid=None):
        if self.has_running_task() or not self.flush_pending_save():
            return False
        projects = list_projects(self.projects_root)
        if target_pid and not any(p["id"] == target_pid for p in projects):
            self.status_message.emit("工程已移走或无法读取，请刷新大厅")
            return False
        if not projects:
            projects.append(self._create_project_record("我的漫剧项目"))

        self.cmb_projects.blockSignals(True)
        self.cmb_projects.clear()
        for p in projects:
            self.cmb_projects.addItem(p["name"], p["id"])
        chosen_pid = target_pid or projects[0]["id"]
        idx = self.cmb_projects.findData(chosen_pid)
        if idx >= 0:
            self.cmb_projects.setCurrentIndex(idx)
        self.cmb_projects.blockSignals(False)
        return self._open_project(chosen_pid)

    def _create_project_record(self, name):
        return create_project(self.projects_root, name, name)

    _make_blank_panel = staticmethod(make_blank_panel)

    def _open_project(self, pid):
        if self.has_running_task() or not self.flush_pending_save():
            return False
        pdir = self._proj_dir(pid)
        jp = os.path.join(pdir, "project.json")
        if not os.path.isfile(jp):
            return False
        try:
            with open(jp, "r", encoding="utf-8-sig") as f:
                document = json.load(f)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "打开工程失败", str(exc))
            return False
        self.project = document
        saved_history = self.project.pop(HISTORY_KEY, None)
        if not self.project.get("panels"):
            self.project["panels"] = [self._make_blank_panel()]
            self._project_dirty = True
        # 便携跨设备路径自适应：若项目随软件迁移到其他盘符/电脑，自动按相对路径重定位图片与音频
        rebased = False
        for p in self.project["panels"]:
            img_rel = p.get("image_rel")
            if img_rel:
                cand = os.path.normpath(os.path.join(pdir, img_rel))
                if os.path.isfile(cand) and p.get("image_path") != cand:
                    p["image_path"] = cand
                    rebased = True
            aud_rel = p.get("audio_rel")
            if not aud_rel and p.get("audio_path"):
                legacy_name = os.path.basename(p["audio_path"])
                if os.path.isfile(os.path.join(pdir, "audio", legacy_name)):
                    aud_rel = p["audio_rel"] = f"audio/{legacy_name}"
                    rebased = True
            if aud_rel:
                cand = os.path.normpath(os.path.join(pdir, aud_rel))
                if os.path.isfile(cand) and p.get("audio_path") != cand:
                    p["audio_path"] = cand
                    rebased = True
        self.selected_panel_id = self.project["panels"][0]["id"]
        self._history = ProjectHistory(self.project, saved_history, self.selected_panel_id)
        self._update_history_actions()
        if rebased:
            try:
                self._save_project()
            except OSError:
                LOGGER.exception("Could not persist relocated media; project=%s", pid)
        self._refresh_project_header(pdir)
        self._rebuild_rows(preserve_scroll=False)
        LOGGER.info("Project opened; project=%s rows=%d", pid, len(self.project["panels"]))
        return True

    def _refresh_project_header(self, pdir):
        audio_rel = self.project.get("master_audio_rel")
        audio_path = os.path.join(pdir, audio_rel) if audio_rel else None
        self.master_audio_path = audio_path if audio_path and os.path.isfile(audio_path) else None
        self._refresh_master_audio_label()
        self.cmb_projects.setToolTip(self.project["name"])
        idx = self.cmb_projects.findData(self.project["id"])
        if idx >= 0:
            self.cmb_projects.setItemText(idx, self.project["name"])

    def _on_project_switched(self, idx):
        pid = self.cmb_projects.itemData(idx)
        if pid and (not self.project or self.project["id"] != pid):
            if self.project:
                self.cmb_projects.blockSignals(True)
                self.cmb_projects.setCurrentIndex(self.cmb_projects.findData(self.project["id"]))
                self.cmb_projects.blockSignals(False)
            self._request_project(pid)

    def _request_project(self, pid):
        if self._managed_workspace:
            self.project_switch_requested.emit(pid)
        else:
            self.open_project_by_id(pid)

    def _new_project(self):
        name, ok = QInputDialog.getText(self, "新建漫剧项目", "请输入项目名称（如：长生俱乐部104）：")
        if not ok or not name.strip():
            return
        proj = self._create_project_record(name.strip())
        self._request_project(proj["id"])

    def _rename_project(self):
        if not self.project:
            return
        name, ok = QInputDialog.getText(self, "重命名项目", "新项目名称：", text=self.project["name"])
        if not ok or not name.strip():
            return
        old_name = self.project["name"]
        self.project["name"] = name.strip()
        try:
            self._save_project("重命名工程")
        except OSError as exc:
            self.project["name"] = old_name
            QMessageBox.critical(self, "重命名失败", str(exc))
            return
        self.cmb_projects.setToolTip(self.project["name"])
        idx = self.cmb_projects.currentIndex()
        if idx >= 0:
            self.cmb_projects.setItemText(idx, self.project["name"])

    # ---------- Row Rendering & Interactions ----------
    def _create_row_widget(self, index, p):
        rw = _PanelRowWidget(index, p)
        settings = self.project.get("smart_direction") or {}
        rw.target_aspect = settings.get("aspect","4:3")
        rw.motion_speed = settings.get("speed_scale",1.)
        rw.selected.connect(self._select_row)
        rw.insert_below.connect(self._insert_blank_row)
        rw.delete_row.connect(self._delete_row)
        rw.move_row.connect(self._move_row)
        rw.request_snip.connect(self._snip_for_row)
        rw.request_preview.connect(self._preview_row)
        rw.request_erase.connect(self._erase_row)
        rw.request_upscale.connect(self._upscale_single_row)
        rw.request_revert.connect(self._revert_row)
        rw.request_clear_img.connect(self._clear_row_img)
        rw.paste_image.connect(self._apply_pixmap_to_row)
        rw.txt_script.history_actions = (self.undo_action, self.redo_action)
        rw.txt_script.setUndoRedoEnabled(False)
        rw.text_edited.connect(self._on_text_edited)
        rw.changed.connect(self._on_any_changed)
        return rw

    def _rebuild_rows(self, preserve_scroll=True):
        vbar = self.scroll.verticalScrollBar()
        saved_scroll = vbar.value()
        self.list_container.setUpdatesEnabled(False)
        try:
            while self.list_lay.count() > 1:
                item = self.list_lay.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
            self.row_widgets.clear()
            self._prev_selected_id = None

            for i, p in enumerate(self.project["panels"]):
                rw = self._create_row_widget(i, p)
                self.list_lay.insertWidget(i, rw)
                self.row_widgets[p["id"]] = rw

            if self.selected_panel_id not in self.row_widgets and self.project["panels"]:
                self.selected_panel_id = self.project["panels"][0]["id"]
            self._update_selection_highlight()
            self._update_word_count()
        finally:
            self.list_container.setUpdatesEnabled(True)
        if preserve_scroll:
            def restore_scroll():
                if not sip.isdeleted(vbar):
                    vbar.setValue(saved_scroll)
            QTimer.singleShot(0, restore_scroll)

    def workspace_position(self):
        order = [panel["id"] for panel in self.project["panels"]]
        if not order:
            return {}
        scroll = self.scroll.verticalScrollBar().value()
        top = next((pid for pid in order if self.row_widgets[pid].geometry().bottom() >= scroll), order[-1])
        position = {"selected": self.selected_panel_id, "order": order, "top": top,
                    "offset": scroll - self.row_widgets[top].y()}
        row = self.row_widgets.get(self.selected_panel_id)
        if row:
            cursor = row.txt_script.textCursor()
            position.update(cursor=cursor.position(), anchor=cursor.anchor())
        return position

    def restore_workspace_position(self, state):
        if not isinstance(state, dict) or not self.row_widgets:
            return
        self.list_lay.activate()
        order = state.get("order")
        if not isinstance(order, list):
            order = []

        def nearest(key):
            wanted = state.get(key)
            if isinstance(wanted, str) and wanted in self.row_widgets:
                return wanted
            if wanted in order:
                center = order.index(wanted)
                for distance in range(1, len(order)):
                    for index in (center + distance, center - distance):
                        if 0 <= index < len(order):
                            pid = order[index]
                            if isinstance(pid, str) and pid in self.row_widgets:
                                return pid
            return self.project["panels"][0]["id"]

        selected = nearest("selected")
        self._select_row(selected)
        if selected == state.get("selected") and isinstance(state.get("cursor"), int):
            editor = self.row_widgets[selected].txt_script
            cursor = editor.textCursor()
            last = editor.document().characterCount() - 1
            anchor = state.get("anchor", state["cursor"])
            if isinstance(anchor, int):
                cursor.setPosition(max(0, min(anchor, last)))
                cursor.setPosition(max(0, min(state["cursor"], last)), QTextCursor.MoveMode.KeepAnchor)
                editor.setTextCursor(cursor)
        offset = state.get("offset", 0)
        if isinstance(offset, int):
            bar = self.scroll.verticalScrollBar()
            value = self.row_widgets[nearest("top")].y() + offset
            bar.setValue(max(0, min(value, bar.maximum())))

    def _select_row(self, pid):
        if self.selected_panel_id == pid:
            return
        self.selected_panel_id = pid
        self._history.selected = pid
        self._history.typing = None
        self._update_selection_highlight()

    def _update_selection_highlight(self):
        prev_id = getattr(self, "_prev_selected_id", None)
        if prev_id and prev_id != self.selected_panel_id and prev_id in self.row_widgets:
            self.row_widgets[prev_id].set_selected(False)
        if self.selected_panel_id in self.row_widgets:
            self.row_widgets[self.selected_panel_id].set_selected(True)
        self._prev_selected_id = self.selected_panel_id

    def _renumber_rows(self, start_idx=0):
        panels = self.project["panels"]
        for i in range(max(0, start_idx), len(panels)):
            rw = self.row_widgets.get(panels[i]["id"])
            if rw is not None:
                rw.lbl_idx.setText(f"{i + 1:02d}")

    def _on_any_changed(self, label):
        self._schedule_save(label)

    def _on_text_edited(self, pid):
        self._history.record_text(self.row_widgets[pid].panel, self.selected_panel_id)
        self._update_history_actions()
        self._word_count_timer.start()
        self._schedule_save()

    def _update_word_count(self):
        total = sum(len((p.get("text") or "").replace(" ", "").replace("\n", "")) for p in self.project["panels"])
        self.lbl_word_count.setText(f"当前总字数 {total}")

    def _find_panel(self, pid):
        for i, p in enumerate(self.project["panels"]):
            if p["id"] == pid:
                return i, p
        return -1, None

    def _insert_blank_row(self, after_pid):
        new_p = self._make_blank_panel()
        if after_pid is None:
            ins_idx = len(self.project["panels"])
        else:
            idx, _ = self._find_panel(after_pid)
            ins_idx = idx + 1 if idx >= 0 else len(self.project["panels"])
        self.project["panels"].insert(ins_idx, new_p)

        # 原地增量插入 1 行，绝不重绘整张表（0 卡顿！）
        self.list_container.setUpdatesEnabled(False)
        try:
            rw_new = self._create_row_widget(ins_idx, new_p)
            self.list_lay.insertWidget(ins_idx, rw_new)
            self.row_widgets[new_p["id"]] = rw_new
            self._renumber_rows(ins_idx + 1)
            self.selected_panel_id = new_p["id"]
            self._update_selection_highlight()
        finally:
            self.list_container.setUpdatesEnabled(True)
        self._schedule_save("插入分镜")

    def _delete_row(self, pid):
        panels = self.project["panels"]
        if len(panels) <= 1:
            return
        idx, _ = self._find_panel(pid)
        if idx < 0:
            return
        panels.pop(idx)

        # 原地移除被删的 1 行，其余行纹丝不动（从卡 1~2 秒优化到 < 2ms！）
        self.list_container.setUpdatesEnabled(False)
        try:
            rw = self.row_widgets.pop(pid, None)
            if rw is not None:
                self.list_lay.removeWidget(rw)
                rw.hide()
                rw.deleteLater()
            if self._prev_selected_id == pid:
                self._prev_selected_id = None
            if self.selected_panel_id == pid:
                next_idx = min(idx, len(panels) - 1)
                self.selected_panel_id = panels[next_idx]["id"]
            self._renumber_rows(idx)
            self._update_selection_highlight()
            self._update_word_count()
        finally:
            self.list_container.setUpdatesEnabled(True)
        self._schedule_save("删除分镜")

    def _move_row(self, pid, delta):
        panels = self.project["panels"]
        idx, _ = self._find_panel(pid)
        nxt = idx + delta
        if idx < 0 or nxt < 0 or nxt >= len(panels):
            return
        panels[idx], panels[nxt] = panels[nxt], panels[idx]

        # 原地交换相邻 2 行控件，零重建零卡顿
        rw_a = self.row_widgets.get(panels[idx]["id"])
        rw_b = self.row_widgets.get(panels[nxt]["id"])
        self.list_container.setUpdatesEnabled(False)
        try:
            lo, hi = min(idx, nxt), max(idx, nxt)
            rw_lo = self.row_widgets.get(panels[lo]["id"])
            rw_hi = self.row_widgets.get(panels[hi]["id"])
            if rw_lo is not None and rw_hi is not None:
                self.list_lay.removeWidget(rw_lo)
                self.list_lay.removeWidget(rw_hi)
                self.list_lay.insertWidget(lo, rw_lo)
                self.list_lay.insertWidget(hi, rw_hi)
            if rw_a is not None:
                rw_a.lbl_idx.setText(f"{idx + 1:02d}")
            if rw_b is not None:
                rw_b.lbl_idx.setText(f"{nxt + 1:02d}")
        finally:
            self.list_container.setUpdatesEnabled(True)
        self._schedule_save("移动分镜")

    def _snip_for_row(self, pid):
        self._select_row(pid)
        self.request_snip_on_left.emit()

    def receive_screenshot(self, pixmap):
        """接收来自左侧浏览器框选的截图，存入当前选中行并自动推进到下一行"""
        if self.has_running_task():
            self.status_message.emit("后台任务运行中，请在任务结束后再截图入表")
            return
        if not self.project or pixmap.isNull():
            return
        target_id = self.selected_panel_id
        idx, panel = self._find_panel(target_id)
        if panel is None:
            panel = self._make_blank_panel()
            self.project["panels"].append(panel)
            idx = len(self.project["panels"]) - 1
            target_id = panel["id"]

        self._apply_pixmap_to_row(target_id, pixmap, auto_advance=True)

    def _apply_pixmap_to_row(self, pid, pixmap, auto_advance=False):
        idx, panel = self._find_panel(pid)
        if panel is None:
            return
        pdir = self._proj_dir(self.project["id"])
        img_dir = os.path.join(pdir, "images")
        os.makedirs(img_dir, exist_ok=True)
        out_path = os.path.join(img_dir, f"cap_{uuid.uuid4().hex[:8]}.png")
        if not pixmap.save(out_path, "PNG"):
            LOGGER.error("Screenshot could not be written; project=%s row=%s", self.project["id"], pid)
            QMessageBox.critical(self, "截图保存失败", out_path)
            return

        for key in ("subject_override","framing_review","jianying_motion","motion_plan"):
            panel.pop(key,None)
        panel["image_path"] = out_path
        panel["image_rel"] = os.path.relpath(out_path, pdir).replace("\\", "/")
        panel["width"] = pixmap.width()
        panel["height"] = pixmap.height()
        panel["backup_rel"] = None
        panel.pop("cleanup_revision", None)
        panel["upscaled"] = False
        panel["ver"] = int(time.time() * 1000)

        # 局部原地更新当前行缩略图（绝不重绘整张列表，零闪烁、零滚动条跳动！）
        if pid in self.row_widgets:
            self.row_widgets[pid].refresh_thumb()

        # 自动把选中行推进到下一行（若当前已是最后一行，增量追加一行）
        if auto_advance:
            if idx + 1 < len(self.project["panels"]):
                self.selected_panel_id = self.project["panels"][idx + 1]["id"]
            else:
                nxt = self._make_blank_panel()
                new_idx = len(self.project["panels"])
                self.project["panels"].append(nxt)
                rw_new = self._create_row_widget(new_idx, nxt)
                self.list_lay.insertWidget(new_idx, rw_new)
                self.row_widgets[nxt["id"]] = rw_new
                self.selected_panel_id = nxt["id"]

        self._update_selection_highlight()
        self._scroll_to_panel_soon(self.selected_panel_id)

        self._schedule_save("截图入表")
        self.status_message.emit(f"✅ 截图已存入第 {idx + 1} 行（{pixmap.width()}×{pixmap.height()}）")

    def receive_batch_images(self, pil_images):
        """接收自动滚屏切分筛选后的多张 PIL.Image，批量写入项目目录并按顺序填入右侧分镜表"""
        if not self.project or not pil_images:
            LOGGER.warning("Scroll slices not imported; has_project=%s images=%d", bool(self.project), len(pil_images))
            QMessageBox.information(self, "暂未导入切图", "请先打开右侧项目，并至少选择一张分镜。")
            return False
        if self.has_running_task():
            LOGGER.info("Scroll slice import deferred; project=%s images=%d", self.project["id"], len(pil_images))
            QMessageBox.information(self, "暂未导入切图", "右侧工作台正在处理任务。切图会保留在筛选窗口，任务结束后可以继续导入。")
            return False

        project = self.project
        img_dir = Path(self._proj_dir(project["id"])) / "images"
        previous_selection = self.selected_panel_id
        previous_panels = project["panels"]
        previous_updated_at = project.get("updated_at")
        panels = [dict(panel) for panel in previous_panels]
        sel_idx, _ = self._find_panel(self.selected_panel_id)
        if sel_idx < 0:
            sel_idx = len(panels) - 1
        # 优先填入空图行，已有图片的行保留，切图顺序与筛选窗口一致。
        overwrite_empty_mode = sel_idx >= 0 and not panels[sel_idx].get("image_path")
        cursor = sel_idx if overwrite_empty_mode else (sel_idx + 1)
        first_new_id = None
        created = []
        try:
            img_dir.mkdir(parents=True, exist_ok=True)
            for im in pil_images:
                out_path = img_dir / f"cap_{uuid.uuid4().hex}.png"
                with out_path.open("xb") as output:
                    created.append(out_path)
                    im.convert("RGB").save(output, "PNG")
                w, h = im.size

                if overwrite_empty_mode and cursor < len(panels) and not panels[cursor].get("image_path"):
                    target = panels[cursor]
                else:
                    target = self._make_blank_panel()
                    panels.insert(cursor, target)

                target.update(
                    image_path=str(out_path), image_rel=f"images/{out_path.name}",
                    width=w, height=h, backup_rel=None, upscaled=False,
                    ver=int(time.time() * 1000),
                )
                target.pop("cleanup_revision", None)
                if first_new_id is None:
                    first_new_id = target["id"]
                cursor += 1

            if panels[-1].get("image_path"):
                panels.append(self._make_blank_panel())
            project["panels"] = panels
            self.selected_panel_id = first_new_id
            self._save_project("批量导入切图")
        except (OSError, ValueError) as exc:
            self.selected_panel_id = previous_selection
            project["panels"] = previous_panels
            if previous_updated_at is None:
                project.pop("updated_at", None)
            else:
                project["updated_at"] = previous_updated_at
            LOGGER.exception("Scroll slice import failed; project=%s images=%d", project["id"], len(pil_images))
            for path in created:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    LOGGER.warning("Failed to remove an incomplete slice file; file=%s", path.name, exc_info=True)
            QMessageBox.critical(self, "保存切图失败", f"{exc}\n可在筛选窗口重试。详情见右下角「日志」。")
            return False

        self.selected_panel_id = first_new_id
        self._rebuild_rows()
        self._scroll_to_panel_soon(self.selected_panel_id)
        LOGGER.info("Scroll slices saved to storyboard; project=%s images=%d rows=%d",
                    project["id"], len(pil_images), len(panels))
        self.status_message.emit(f"✅ 已批量导入 {len(pil_images)} 张切分分镜到分镜表（共 {len(panels)} 行）")
        return True

    def _scroll_to_panel_soon(self, panel_id):
        project_id = self.project["id"]

        def scroll_if_open():
            if not sip.isdeleted(self) and self.project and self.project["id"] == project_id:
                row = self.row_widgets.get(panel_id)
                if row is not None:
                    self.scroll.ensureWidgetVisible(row, 0, 40)

        QTimer.singleShot(20, scroll_if_open)

    # ---------- AI Tools per Row ----------
    def _backup_image(self, panel):
        ip = panel.get("image_path")
        if not ip or not os.path.isfile(ip):
            return
        pdir = self._proj_dir(self.project["id"])
        bdir = os.path.join(pdir, "backups")
        os.makedirs(bdir, exist_ok=True)
        existing = panel.get("backup_rel")
        if existing and os.path.isfile(os.path.join(pdir, existing)):
            return
        dst = os.path.join(bdir, f"{panel['id']}_{uuid.uuid4().hex}_orig{os.path.splitext(ip)[1]}")
        if not os.path.isfile(dst):
            shutil.copy2(ip, dst)
            panel["backup_rel"] = os.path.relpath(dst, pdir).replace("\\", "/")

    def _image_version_path(self, suffix):
        folder = Path(self._proj_dir(self.project["id"])) / "images"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"edit_{uuid.uuid4().hex}{suffix}"

    def _panel_with_version(self, panel, path, upscaled):
        updated = dict(panel)
        with Image.open(path) as im:
            width, height = im.size
        self._backup_image(updated)
        pdir = self._proj_dir(self.project["id"])
        updated.update(image_path=str(path), image_rel=path.relative_to(pdir).as_posix(),
                       width=width, height=height, upscaled=upscaled, ver=time.time_ns() // 1000000)
        return updated

    def _apply_image_versions(self, versions, label, *, restore_original=False):
        """Publish the new references and their undo entry in the same project write."""
        original = self.project
        panels = []
        try:
            for panel in original["panels"]:
                version = versions.get(panel["id"])
                if version:
                    path, upscaled = version
                    checked = panel.get("cleanup_revision")
                    inherit = not restore_original and checked and checked == _image_revision(panel)
                    panel = self._panel_with_version(panel, path, upscaled)
                    if inherit:
                        panel["cleanup_revision"] = _image_revision(panel)
                    else:
                        panel.pop("cleanup_revision", None)
                panels.append(panel)
            self.project = {**original, "panels": panels}
            self._save_project(label)
        except (ValueError, OSError) as exc:
            self.project = original
            for path, _ in versions.values():
                path.unlink(missing_ok=True)
            QMessageBox.critical(self, "保存图片修改失败", str(exc))
            return False
        self._rebuild_rows()
        return True

    def _preview_row(self, pid):
        if self.has_running_task():
            return
        ids = [p["id"] for p in self.project["panels"] if os.path.isfile(p.get("image_path") or "")]
        if pid not in ids:
            return
        dialog = PanelPreviewDialog(ids, pid, self._find_panel, self._proj_dir(self.project["id"]),
                                    self._erase_row, self, save_snip=self._save_preview_snip)
        dialog.exec()
        dialog.deleteLater()

    def _save_preview_snip(self, pid, pixmap, *, insert, parent):
        """Commit one crop to the displayed row, independent of browser capture/auto-advance."""
        index, source = self._find_panel(pid)
        if not source or self.has_running_task() or pixmap.isNull():
            QMessageBox.warning(parent, "无法保存截图", "请检查当前分镜和后台任务。")
            return None
        previous, selected = self.project, self.selected_panel_id
        path = None
        try:
            path = self._image_version_path(".png")
            if not pixmap.save(str(path), "PNG"):
                raise OSError("无法写入截图，请检查目录权限和磁盘空间。")
            base = self._make_blank_panel() if insert else source
            row = self._panel_with_version(base, path, False)
            for key in ("subject_override", "subject_fx", "subject_fy", "framing_review",
                        "jianying_motion", "motion_plan", "cleanup_revision"):
                row.pop(key, None)
            panels = previous["panels"].copy()
            if insert:
                index += 1
                panels.insert(index, row)
            else:
                panels[index] = row
            self.project = {**previous, "panels": panels}
            self.selected_panel_id = row["id"]
            self._save_project("截图插入分镜" if insert else "截图替换分镜")
        except (OSError, ValueError) as exc:
            self.project, self.selected_panel_id = previous, selected
            if path is not None:
                path.unlink(missing_ok=True)
            QMessageBox.critical(parent, "截图保存失败", str(exc))
            return None
        if insert:
            widget = self._create_row_widget(index, row)
            self.list_lay.insertWidget(index, widget)
            self.row_widgets[row["id"]] = widget
            self._renumber_rows(index + 1)
        else:
            widget = self.row_widgets[pid]
            widget.panel = row
            widget.refresh_thumb()
            widget._refresh_framing_label()
        self._update_selection_highlight()
        self._scroll_to_panel_soon(row["id"])
        return row["id"]

    def _erase_row(self, pid, *, parent=None):
        parent = parent if parent is not None else self
        _, panel = self._find_panel(pid)
        if not panel or not panel.get("image_path"):
            QMessageBox.information(parent, "提示", "该行还没有截图")
            return False
        src = Path(panel["image_path"])
        if not src.is_file():
            QMessageBox.warning(parent, "找不到分镜图片", f"请检查图片是否已移动，或重新导入图片。\n{src}")
            return False
        path = None
        try:
            path = self._image_version_path(src.suffix)
            # 工作副本不继承导入文件的只读属性。
            shutil.copyfile(src, path)
            dlg = EraserDialog(str(path), parent)
            dlg.exec()
            applied = dlg.applied
            dlg.deleteLater()
            if applied:
                return self._apply_image_versions({pid: (path, panel.get("upscaled", False))}, "擦除图片")
        except OSError as exc:
            QMessageBox.critical(parent, "图片擦除失败", str(exc))
        if path is not None:
            path.unlink(missing_ok=True)
        return False

    def _run_image_edits(self, targets, label, operation, model=None, scale=4):
        versions = {}
        folder = Path(self._proj_dir(self.project["id"])) / "images"

        def task(prog, prog_num, row_upd):
            total = len(targets)
            prog(label)
            prog_num(0, total)
            folder.mkdir(parents=True, exist_ok=True)
            try:
                for i, panel in enumerate(targets, 1):
                    prog(f"{label}（{i}/{total}）")
                    path = folder / f"edit_{uuid.uuid4().hex}.png"
                    versions[panel["id"]] = (path, True if model else panel.get("upscaled", False))
                    if model:
                        run_upscale(panel["image_path"], str(path), model_name=model, scale=scale)
                    else:
                        result = desensitize_image_file(panel["image_path"], str(path))
                        if not result["modified"]:
                            path.unlink(missing_ok=True)
                            versions.pop(panel["id"])
                    prog_num(i, total)
            except Exception:
                for path, _ in versions.values():
                    path.unlink(missing_ok=True)
                raise
            return f"{label}完成，修改 {len(versions)} 张"

        def apply():
            if versions:
                return self._apply_image_versions(versions, label)
        self._run_bg(operation, task, on_done=apply, modifies_project=False)

    def _upscale_single_row(self, pid):
        _, panel = self._find_panel(pid)
        if not panel or not os.path.isfile(panel.get("image_path") or ""):
            QMessageBox.information(self, "提示", "该行还没有截图")
            return
        self._run_image_edits([panel], "图片超分", "image-upscale", "realesrgan-x4plus-anime")

    def _batch_upscale(self):
        all_imgs = [p for p in self.project["panels"] if p.get("image_path") and os.path.isfile(p["image_path"])]
        if not all_imgs:
            QMessageBox.information(self, "提示", "当前项目还没有可超分的图片")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("所有图片一键无损放大（本地 Real-ESRGAN）")
        form = QFormLayout(dlg)

        cmb_model = QComboBox()
        presets = [
            ("动漫专用 4x（推荐·线条最锐利）", ("realesrgan-x4plus-anime", 4)),
            ("动漫极速 2x（速度最快·体积适中）", ("realesr-animevideov3", 2)),
            ("动漫极速 3x（均衡清晰）", ("realesr-animevideov3", 3)),
            ("通用写实 4x（适合厚涂/真人风）", ("realesrgan-x4plus", 4)),
        ]
        for label, data in presets:
            cmb_model.addItem(label, data)

        chk_skip = QCheckBox("跳过已经超分过的图片（防止重复放大）")
        chk_skip.setChecked(True)

        form.addRow("超分模型与倍率:", cmb_model)
        form.addRow("", chk_skip)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("开始一键超分")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        model_name, scale = cmb_model.currentData()
        if chk_skip.isChecked():
            targets = [p for p in all_imgs if not p.get("upscaled")]
        else:
            targets = all_imgs

        if not targets:
            QMessageBox.information(self, "提示", "当前所有图片都已超分过了！如需重新放大，请取消勾选「跳过已超分」。")
            return
        self._run_image_edits(targets, "批量超分", "batch-upscale", model_name, scale)

    def _batch_desensitize(self):
        targets = [p for p in self.project["panels"] if os.path.isfile(p.get("image_path") or "")]
        if not targets:
            QMessageBox.information(self, "提示", "当前工程还没有可处理的分镜图")
            return
        self._run_image_edits(targets, "批量处理血色", "image-desensitize")

    def _batch_auto_clean(self):
        if self.has_running_task() or not self.project:
            return
        images = [(i, p) for i, p in enumerate(self.project["panels"])
                  if os.path.isfile(p.get("image_path") or "")]
        if not images:
            QMessageBox.information(self, "提示", "当前项目还没有可处理的分镜图片")
            return

        targets, recovered = [], {}
        try:
            legacy = self._history.legacy_cleanup_versions(self._proj_dir(self.project["id"])) if any(
                "cleanup_revision" not in p for _, p in images) else {}
            for i, panel in images:
                revision = _image_revision(panel)
                if panel.get("cleanup_revision") == revision:
                    continue
                if ("cleanup_revision" not in panel and revision[0] in legacy
                        and revision[2] // 1_000_000 <= legacy[revision[0]]):
                    recovered[i] = {**panel, "cleanup_revision": revision}
                else:
                    targets.append((i, revision))
        except (OSError, ValueError, KeyError, TypeError, zlib.error) as exc:
            QMessageBox.warning(self, "读取分镜清理记录失败", str(exc))
            return

        skipped = len(images) - len(targets)
        if not targets:
            if recovered:
                self._run_auto_clean(targets, recovered, skipped)
            else:
                self.status_message.emit(f"全部 {skipped} 张分镜图均已检查，无需重复清理")
            return

        skip_text = f"已跳过 {skipped} 张已检查的分镜图。\n" if skipped else ""
        ans = QMessageBox.question(
            self,
            "去白边清气泡",
            f"清理 {len(targets)} 张待处理的分镜图？\n{skip_text}\n"
            "会清空白底气泡里的文字，裁去纯白画框边缘及底部被白带隔开的独立小字。\n"
            "原图会保留，可用撤销或点「原」恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._run_auto_clean(targets, recovered, skipped)

    def _run_auto_clean(self, targets, recovered, skipped):
        # The worker owns each candidate until its atomic project write succeeds.
        # All checkpoints use the pre-batch history baseline, yielding one undo step.
        project = self.project
        history = self._history
        selected = self.selected_panel_id
        saved_history = None
        failures = []

        def checkpoint(updates):
            nonlocal project, saved_history
            panels = project["panels"].copy()
            for index, updated in updates.items():
                panels[index] = updated
            candidate = {**project, "panels": panels}
            steps, cursor = history.appended(history.change(candidate, selected, CLEANUP_LABEL))
            self._write_state(candidate, steps, cursor)
            project, saved_history = candidate, (steps, cursor)

        def task(prog, prog_num, row_upd):
            if recovered:
                checkpoint(recovered)
            if not targets:
                return f"全部 {skipped} 张分镜图均已检查，无需重复清理"
            ocr = LocalComicOCR()
            total = len(targets)
            bubbles = trimmed = 0
            prog_num(0, total)
            for n, (index, revision) in enumerate(targets, 1):
                panel = project["panels"][index]
                prog(f"{CLEANUP_LABEL}（{n}/{total}）")
                path = self._image_version_path(".png")
                try:
                    result = clean_comic_panel_file(panel["image_path"], output_path=str(path),
                                                    ocr=ocr, write_unchanged=False)
                    if _image_revision(panel) != revision:
                        raise ValueError("处理期间源图片已更改")
                    if result["changed"]:
                        updated = self._panel_with_version(panel, path, panel.get("upscaled", False))
                        updated["cleanup_revision"] = _image_revision(updated)
                    else:
                        updated = {**panel, "cleanup_revision": revision}
                except Exception as exc:
                    path.unlink(missing_ok=True)
                    LOGGER.exception("Panel cleanup failed; project=%s row=%s", project["id"], panel["id"])
                    failures.append(f"第 {index + 1} 行：{exc}")
                else:
                    try:
                        checkpoint({index: updated})
                    except Exception:
                        path.unlink(missing_ok=True)
                        raise
                    bubbles += result["bubbles_cleared"]
                    trimmed += int(result["trimmed"])
                prog_num(n, total)
            msg = f"已检查 {total - len(failures)} 张，清空 {bubbles} 处气泡，{trimmed} 张裁去白边"
            if skipped:
                msg += f"，跳过 {skipped} 张"
            if failures:
                msg += f"，失败 {len(failures)} 张"
            return msg

        def adopt_checkpoints():
            if saved_history is not None:
                self.project = project
                history.steps, history.cursor = saved_history
                history.reset_baseline(project, selected)
                self._update_history_actions()
                self._rebuild_rows()

        def finish():
            adopt_checkpoints()
            if failures:
                QMessageBox.warning(self, "部分分镜清理失败",
                                    f"{failures[0]}\n共 {len(failures)} 张失败，可再次点击清理重试。")

        self._run_bg("image-cleanup", task, on_done=finish, on_failed=adopt_checkpoints,
                     modifies_project=False)

    def _revert_row(self, pid):
        _, panel = self._find_panel(pid)
        if not panel or not panel.get("backup_rel"):
            QMessageBox.information(self, "提示", "该行没有原始备份可还原")
            return
        bp = os.path.join(self._proj_dir(self.project["id"]), panel["backup_rel"])
        if os.path.isfile(bp):
            path = self._image_version_path(Path(bp).suffix)
            try:
                shutil.copy2(bp, path)
                if self._apply_image_versions({pid: (path, False)}, "还原原图", restore_original=True):
                    self.status_message.emit("已还原为原始截图")
            except OSError as exc:
                path.unlink(missing_ok=True)
                QMessageBox.critical(self, "还原原图失败", str(exc))

    def _clear_row_img(self, pid):
        _, panel = self._find_panel(pid)
        if not panel:
            return
        try:
            self._backup_image(panel)
        except OSError as exc:
            QMessageBox.critical(self, "无法备份图片", str(exc))
            return
        for key in ("subject_override","framing_review","jianying_motion","motion_plan"):
            panel.pop(key,None)
        panel["image_path"] = None
        panel["image_rel"] = None
        panel.pop("cleanup_revision", None)
        panel["width"] = panel["height"] = 0
        if pid in self.row_widgets:
            self.row_widgets[pid].refresh_thumb()
        self._schedule_save("清空图片")

    # ---------- Batch Actions, Audio/SRT & Export ----------
    def _apply_batch_kf(self, idx):
        code = self.cmb_batch_kf.itemData(idx)
        if not code:
            return
        for p in self.project["panels"]:
            p["keyframe"] = code
            p.pop("jianying_motion", None)
            rw = self.row_widgets.get(p["id"])
            if rw is not None:
                rw._refresh_framing_label()
                rw.refresh_prop_styles()
        self._schedule_save("批量设置关键帧")
        self.cmb_batch_kf.setCurrentIndex(0)
        self.status_message.emit("已批量设置全表关键帧")

    def _apply_batch_tr(self, idx):
        val = self.cmb_batch_tr.itemData(idx)
        if not val:
            return
        for p in self.project["panels"]:
            p["transition"] = val
            rw = self.row_widgets.get(p["id"])
            if rw is not None:
                rw.btn_tr.setText(val)
                rw.refresh_prop_styles()
        self._schedule_save("批量设置转场")
        self.cmb_batch_tr.setCurrentIndex(0)
        self.status_message.emit("已批量设置全表转场")

    def _import_master_audio(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择配音/音频文件", "", "音频文件 (*.wav *.mp3 *.m4a *.aac)")
        if not path:
            return
        pdir = self._proj_dir(self.project["id"])
        rel = f"audio/master_{uuid.uuid4().hex[:8]}{os.path.splitext(path)[1]}"
        dest = os.path.join(pdir, rel)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(path, dest)
            self._set_master_audio(dest, os.path.basename(path))
            LOGGER.info("Master audio imported; project=%s", self.project["id"])
        except OSError as exc:
            LOGGER.exception("Master audio import failed")
            QMessageBox.critical(self, "主音频导入失败", str(exc))

    def _set_master_audio(self, path, display_name):
        pdir = self._proj_dir(self.project["id"])
        original = self.project
        self.project = {**original, "master_audio_rel": Path(os.path.relpath(path, pdir)).as_posix(),
                        "master_audio_name": display_name}
        try:
            self._save_project("更换主音频")
        except OSError:
            self.project = original
            raise
        self.master_audio_path = path
        self._refresh_master_audio_label()

    def _refresh_master_audio_label(self):
        if self.master_audio_path:
            name = self.project.get("master_audio_name") or os.path.basename(self.master_audio_path)
            self.lbl_audio_info.setText(f"主音频：{name}")
            self.lbl_audio_info.setToolTip(name)
        else:
            self.lbl_audio_info.setText("未导入主音频")
            self.lbl_audio_info.setToolTip("")

    def _trim_master_audio_dialog(self):
        src = self.master_audio_path
        if not src or not os.path.isfile(src) or not src.lower().endswith(".wav"):
            src, _ = QFileDialog.getOpenFileName(self, "选择需要自动剪气口的 AI 配音 WAV 文件", "", "WAV 音频 (*.wav)")
            if not src:
                return

        dlg = QDialog(self)
        dlg.setWindowTitle("✂ AI 克隆配音自动剪气口（0 Token · 毫秒级）")
        form = QFormLayout(dlg)

        spn_db = QDoubleSpinBox()
        spn_db.setRange(-60.0, -20.0)
        spn_db.setValue(-38.0)
        spn_db.setSuffix(" dB (越小越保守)")

        spn_min = QDoubleSpinBox()
        spn_min.setRange(0.15, 2.0)
        spn_min.setSingleStep(0.02)
        spn_min.setValue(0.30)
        spn_min.setSuffix(" 秒 (只剪掉真正拖沓的长停顿)")

        spn_keep = QDoubleSpinBox()
        spn_keep.setRange(0.05, 0.35)
        spn_keep.setSingleStep(0.01)
        spn_keep.setValue(0.13)
        spn_keep.setSuffix(" 秒 (自然呼吸感气口，不急不密)")

        form.addRow("静音判定阈值:", spn_db)
        form.addRow("触发裁剪的最短停顿:", spn_min)
        form.addRow("裁剪后保留的统一气口:", spn_keep)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("一键自动剪气口")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        out_dir = os.path.join(self._proj_dir(self.project["id"]), "audio")
        os.makedirs(out_dir, exist_ok=True)
        base = os.path.splitext(os.path.basename(src))[0]
        out_wav = os.path.join(out_dir, f"{base}_已剪气口_{uuid.uuid4().hex[:6]}.wav")

        try:
            res = trim_audio_breath_pauses(
                src,
                out_wav,
                silence_db=spn_db.value(),
                min_pause_sec=spn_min.value(),
                keep_gap_sec=spn_keep.value(),
            )
            self._set_master_audio(res["output_path"], f"{base}_已剪气口.wav")
            self.lbl_audio_info.setText(
                f"✂ 已剪气口：{os.path.basename(out_wav)}（减掉 {res['removed_seconds']}s 空白，共修剪 {res['trimmed_pauses']} 处停顿）"
            )
            QMessageBox.information(
                self,
                "自动剪气口完成",
                f"原时长：{res['orig_duration']} 秒\n"
                f"剪后时长：{res['new_duration']} 秒\n"
                f"共自动修剪：{res['trimmed_pauses']} 处停顿，去掉 {res['removed_seconds']} 秒多余气口！\n\n"
                f"已自动设为当前项目主音频：\n{res['output_path']}\n\n"
                f"建议接下来直接把这份已剪气口的音频导入剪映识别字幕（或生成 SRT 后点「解析字幕」），画面和声音就会 100% 严丝合缝！",
            )
            self.status_message.emit(f"✂ 音频剪气口完成：共去掉 {res['removed_seconds']} 秒空白停顿")
        except Exception as e:
            LOGGER.exception("Audio silence trimming failed")
            QMessageBox.critical(self, "剪气口失败", str(e))

    def _import_srt_subtitles(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 SRT 字幕文件（自动拆分分镜行与时长）", "", "字幕文件 (*.srt *.txt)")
        if not path:
            return
        try:
            timed = path.lower().endswith(".srt")
            if timed:
                items = parse_srt_file(path)
            else:
                with open(path, "r", encoding="utf-8-sig") as f:
                    items = [{"text": ln.strip(), "duration": 3.5} for ln in f if ln.strip()]
            if not items:
                QMessageBox.warning(self, "提示", "未能解析出字幕或文案")
                return

            panels = [dict(p) for p in self.project["panels"]]
            has_content = any(p.get("image_path") or p.get("backup_rel") or
                              p.get("audio_path") or (p.get("text") or "").strip() for p in panels)
            match, append, replace = "按行匹配（保留图片和配音）", "追加到工程末尾", "替换全部分镜"
            timeline = "按字幕时间匹配到已有分镜（保留画面和时长）"
            choices = [match, append, replace]
            if timed and any(p.get("image_path") for p in panels):
                choices.insert(0, timeline)
            mode = replace
            if has_content:
                mode, ok = QInputDialog.getItem(self, "导入字幕或文案", "导入方式",
                                                choices, 0, False)
                if not ok:
                    return
                if mode == replace and QMessageBox.question(
                    self, "替换全部分镜",
                    "将替换现有分镜。替换前的工程会保存到项目 backups 目录。继续吗？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                ) != QMessageBox.StandardButton.Yes:
                    return

            imported = []
            previous_end = 0.0
            for item in items:
                panel = self._make_blank_panel(item["text"], item["duration"])
                if timed:
                    panel["duration_source"] = "subtitle"
                    panel["gap_before"] = round(max(0.0, item["start"] - previous_end), 3)
                    previous_end = item["end"]
                imported.append(panel)

            if has_content and mode in (replace, match, timeline):
                backup = os.path.join(self._proj_dir(self.project["id"]), "backups")
                os.makedirs(backup, exist_ok=True)
                write_json_atomic(os.path.join(backup, f"project_before_import_{uuid.uuid4().hex[:8]}.json"),
                                  self.project)
            if mode == timeline:
                cursor = 0.
                matched = set()
                changes = []
                ordered = sorted(enumerate(items), key=lambda pair: pair[1]["start"])
                first = 0
                for panel in panels:
                    if not panel.get("image_path"):
                        continue
                    start = cursor + max(0.,float(panel.get("gap_before") or 0))
                    cursor = start + panel_duration(panel,self.project.get("default_duration",3.5))
                    cues = []
                    while first < len(ordered) and ordered[first][1]["end"] <= start:
                        first += 1
                    pos = first
                    while pos < len(ordered):
                        i, item = ordered[pos]
                        if item["start"] >= cursor:
                            break
                        pos += 1
                        begin,end = max(start,item["start"]),min(cursor,item["end"])
                        if end-begin < .0005:
                            continue
                        cues.append(dict(text=item["text"],start=round(begin-start,6),end=round(end-start,6)))
                        matched.add(i)
                    if cues:
                        changes.append((panel,cues))
                if not changes:
                    QMessageBox.information(self,"按时间匹配","字幕时间均未落入现有画面。")
                    return
                for panel,cues in changes:
                    script = "\n".join(c["text"] for c in cues)
                    panel.update(text=script,caption_source_text=script,caption_cues=cues)
                message = f"已按时间匹配 {len(matched)} 条字幕到 {len(changes)} 镜"
                if len(matched) < len(items):
                    message += f"；另有 {len(items)-len(matched)} 条位于画面以外"
            elif mode == match:
                for i, panel in enumerate(imported):
                    if i >= len(panels):
                        panels.append(panel)
                        continue
                    panels[i]["text"] = panel["text"]
                    if timed:
                        for key in ("duration", "duration_source", "gap_before"):
                            panels[i][key] = panel[key]
            elif mode == append:
                panels.extend(imported)
            else:
                panels = imported

            original = self.project
            old_selection = self.selected_panel_id
            self.project = {**original, "panels": panels}
            sel = len(panels) - len(imported) if mode == append else 0
            self.selected_panel_id = panels[sel]["id"]
            try:
                self._save_project("导入字幕或文案")
            except OSError:
                self.project = original
                self.selected_panel_id = old_selection
                raise
            self._rebuild_rows()
            LOGGER.info("Text imported; project=%s subtitle=%s mode=%s rows=%d",
                        self.project["id"], timed, mode, len(imported))
            self.status_message.emit(message if mode == timeline else f"✅ 已导入 {len(imported)} 行字幕或文案")
        except (OSError, ValueError) as exc:
            LOGGER.exception("Text import failed")
            QMessageBox.critical(self, "导入失败", str(exc))

    def _batch_generate_tts(self):
        targets = [p for p in self.project["panels"] if (p.get("text") or "").strip()]
        if not targets:
            QMessageBox.information(self, "提示", "请先在右侧填写至少一条解说文案")
            return
        labels = [v["label"] for v in VOICE_PRESETS]
        chosen, ok = QInputDialog.getItem(
            self, "批量配音", "选择音色（Edge 在线并发，Piper 本机离线）", labels, 0, False,
        )
        if not ok:
            return
        voice_id = VOICE_PRESETS[labels.index(chosen)]["id"]
        project = self.project
        audio_dir = Path(self._proj_dir(project["id"])) / "audio"
        rate = "+10%"
        offline = voice_id.startswith("piper:")
        suffix = ".wav" if offline else ".mp3"
        jobs = []
        panel_keys = []
        for panel in targets:
            script = panel["text"].strip()
            key = hashlib.sha256(f"{voice_id}\n{rate}\n{script}".encode("utf-8")).hexdigest()
            if (panel.get("tts_key") == key and os.path.isfile(panel.get("audio_path") or "")
                    and panel.get("audio_duration", 0) > 0):
                continue
            jobs.append((script, audio_dir / f"{panel['id']}_{uuid.uuid4().hex[:8]}{suffix}"))
            panel_keys.append((panel["id"], key))
        reused = len(targets) - len(jobs)
        updated = {}

        def task(prog, prog_num, row_upd):
            total = len(targets)
            done = reused
            prog_num(done, total)
            prog(f"🎙 {'Piper 本地配音' if offline else 'Edge 在线配音'}（{done}/{total}）")
            audio_dir.mkdir(parents=True, exist_ok=True)

            def clip_finished(index, result):
                nonlocal done
                if result:
                    panel_id, key = panel_keys[index]
                    updated[panel_id] = (key, result)
                done += 1
                prog_num(done, total)
                prog(f"🎙 配音进度 {done}/{total}")

            LOGGER.info("Voice synthesis started; engine=%s voice=%s new=%d reused=%d",
                        "piper" if offline else "edge", voice_id, len(jobs), reused)
            generate_tts_batch(
                jobs, voice_id, rate, piper_exe=self.cfg.get("piper_exe"),
                piper_model=self.cfg.get("piper_model"), on_result=clip_finished,
            )
            failed = len(jobs) - len(updated)
            LOGGER.info("Voice synthesis finished; generated=%d reused=%d failed=%d", len(updated), reused, failed)
            if failed and not updated and not reused:
                raise RuntimeError("本次未能生成配音。请查看日志，或切换到可用的配音引擎后重试。")
            return f"🎙 配音已应用，新增 {len(updated)} 条，复用 {reused} 条，失败 {failed} 条。"

        def apply_audio():
            if not updated:
                return
            panels = [dict(panel) for panel in project["panels"]]
            for panel in panels:
                match = updated.get(panel["id"])
                if not match:
                    continue
                key, result = match
                path = Path(result["audio_path"])
                panel.update(audio_path=str(path), audio_rel=f"audio/{path.name}",
                             audio_duration=result["audio_duration"], tts_key=key,
                             caption_source_text=panel["text"].strip(), caption_cues=result.get("caption_cues", []))
                if panel.get("duration_source") == "subtitle":
                    panel["duration"] = max(float(panel["duration"]), result["audio_duration"])
                else:
                    panel["duration"] = result["duration"]
                    panel["duration_source"] = "voice"
            self.project = {**project, "panels": panels}
            try:
                self._save_project("批量生成配音")
            except OSError as exc:
                self.project = project
                LOGGER.exception("Voice results could not be saved; project=%s", project["id"])
                self.status_message.emit("配音已生成，分镜未保存")
                QMessageBox.critical(self, "保存配音失败", str(exc))
                return False
            self._rebuild_rows()
            LOGGER.info("Voice clips applied to storyboard; project=%s count=%d", project["id"], len(updated))

        self._run_bg("tts", task, on_done=apply_audio, modifies_project=False)

    def _export_handoff_package(self):
        if not self.project:
            return
        self._save_project()
        default_name = f"{self.project['name']}_外包交接包.zip"
        path, _ = QFileDialog.getSaveFileName(self, "导出外包剪辑交接包", default_name, "ZIP 压缩包 (*.zip)")
        if not path:
            return
        try:
            res = export_handoff_zip(
                self.project, path, master_audio_path=self.master_audio_path,
                project_dir=self._proj_dir(self.project["id"]),
            )
            LOGGER.info("Handoff exported; project=%s rows=%d", self.project["id"], res["panel_count"])
            QMessageBox.information(
                self,
                "导出成功",
                f"外包交接包已生成！\n\n"
                f"文件位置：{res['zip_path']}\n"
                f"包含：{res['panel_count']} 个分镜 · {res['image_count']} 张高清图 · {res['total_words']} 字文案\n\n"
                f"直接把该压缩包发给外包剪辑师：\n"
                f"1. 他解压后双击「分镜图文对照表.html」即可浏览器直接看每张图配哪几句文案（带一键复制、点击放大、勾选已剪进度）\n"
                f"2. 如果他也安装了漫创工坊，点「导入交接包」可直接还原整套工程并一键导出剪映！",
            )
            self.status_message.emit(f"📤 外包交接包已导出：{os.path.basename(path)}")
        except Exception as e:
            LOGGER.exception("Handoff export failed")
            QMessageBox.critical(self, "导出失败", str(e))

    def _import_handoff_package(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入漫创工坊交接包", "", "ZIP 交接包 (*.zip)")
        if not path:
            return
        try:
            proj = import_handoff_zip(path, self.projects_root)
            self._request_project(proj["id"])
            self.status_message.emit(f"📥 已成功导入项目：{proj['name']}（共 {len(proj['panels'])} 个分镜）")
        except Exception as e:
            LOGGER.exception("Handoff import failed")
            QMessageBox.critical(self, "导入失败", str(e))

    def _download_script_txt(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出全部文案", f"{self.project['name']}_文案.txt", "文本文件 (*.txt)")
        if not path:
            return
        lines = [(p.get("text") or "").strip() for p in self.project["panels"] if (p.get("text") or "").strip()]
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        self.status_message.emit(f"✅ 文案已保存到：{path}")

    def _download_images_zip(self):
        path, _ = QFileDialog.getSaveFileName(self, "打包下载全部分镜图", f"{self.project['name']}_图片.zip", "ZIP 压缩包 (*.zip)")
        if not path:
            return
        count = 0
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, p in enumerate(self.project["panels"]):
                ip = p.get("image_path")
                if ip and os.path.isfile(ip):
                    ext = os.path.splitext(ip)[1] or ".png"
                    zf.write(ip, f"{i+1:03d}{ext}")
                    count += 1
        self.status_message.emit(f"✅ 已打包 {count} 张分镜图到：{path}")

    def _smart_direct_dialog(self):
        valid = [p for p in self.project["panels"] if p.get("image_path") and os.path.isfile(p["image_path"])]
        if not valid:
            QMessageBox.information(self, "提示", "请先至少截取或导入 1 张分镜图片")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("智能编排分镜")
        form = QFormLayout(dlg)

        cmb_aspect = QComboBox()
        for a, l in (
            ("4:3", "4:3 标准漫剧 (1440×1080 · 推荐)"),
            ("9:16", "9:16 竖屏 (1080×1920)"),
            ("16:9", "16:9 横屏 (1920×1080)"),
            ("3:4", "3:4 图文 (1080×1440)"),
        ):
            cmb_aspect.addItem(l, a)

        spn_speed = QDoubleSpinBox()
        spn_speed.setRange(0.5, 1.8)
        spn_speed.setSingleStep(0.1)
        spn_speed.setValue(1.0)
        spn_speed.setSuffix("x (1.0x=你的黄金匀速)")

        cmb_fast = QComboBox()
        for v, l in (
            (0.10, "标准节奏（约每 10~12 镜插入 1 个 3点快速帧）"),
            (0.16, "高燃密集（约每 6~8 镜插入 1 个 3点快速帧）"),
            (0.05, "舒缓少量（约每 20 镜插入 1 个 3点快速帧）"),
            (0.0, "关闭快速帧（全部 2 点纯匀速）"),
        ):
            cmb_fast.addItem(l, v)

        chk_subj = QCheckBox("按画幅为人物和动作取景，标出需要复核的镜头")
        chk_subj.setChecked(True)
        chk_fx = QCheckBox("在情绪爆点自动匹配剪映真实特效（震动/幻影II/屏闪/色差）")
        chk_fx.setChecked(True)
        chk_tr = QCheckBox("自动匹配剪映真实转场（震动II/放射/竖向模糊/推近）")
        chk_tr.setChecked(True)
        chk_sfx = QCheckBox("按文案情绪自动匹配本机真实音效（唰/咚/挥刀/爆炸/系统音等）")
        chk_sfx.setChecked(True)

        form.addRow("目标画幅:", cmb_aspect)
        form.addRow("基础匀速倍率:", spn_speed)
        form.addRow("3点快速帧密度:", cmb_fast)
        form.addRow("", chk_subj)
        form.addRow("", chk_fx)
        form.addRow("", chk_tr)
        form.addRow("", chk_sfx)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("一键智能编排")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        options = {
            "aspect": cmb_aspect.currentData(),
            "speed_scale": spn_speed.value(),
            "fast_frame_density": cmb_fast.currentData(),
            "enable_subject": chk_subj.isChecked(),
            "enable_fx": chk_fx.isChecked(),
            "enable_transitions": chk_tr.isChecked(),
            "enable_sfx": chk_sfx.isChecked(),
        }
        project = self.project
        planned_panels = [dict(panel) for panel in project["panels"]]

        def task(prog, prog_num, row_upd):
            prog("⚡ 正在分析图片主体与文案节奏，自动生成匀速/快速关键帧...")
            prog_num(0, len(valid))
            stats = auto_direct_panels(planned_panels, progress_cb=lambda n: prog_num(n,len(valid)), **options)
            prog_num(len(valid), len(valid))
            return (
                f"⚡ 智能编排已应用到 {stats['total']} 镜："
                f"上下匀速 {stats['up_down']} · 左右匀速 {stats['left_right']} · 推拉 {stats['zoom']} · "
                f"待复核 {len(stats['review'])} 镜（见行内关键帧） · 快速帧 {stats['fast_frames']} · 特效 {stats['effects']} · 转场 {stats['transitions']} · 音效 {stats['sfx']}"
            )

        def apply_plan():
            self.project = {**project, "panels": planned_panels, "smart_direction": options}
            try:
                self._save_project("智能编排分镜")
            except OSError as exc:
                self.project = project
                LOGGER.exception("Smart direction could not be applied; project=%s", project["id"])
                self.status_message.emit("智能编排结果未保存")
                QMessageBox.critical(self, "保存智能编排失败", str(exc))
                return False
            self._rebuild_rows()
            LOGGER.info("Smart direction applied; project=%s panels=%d aspect=%s speed=%s",
                        project["id"], len(valid), options["aspect"], options["speed_scale"])
            return True

        self._run_bg("smart-direction", task, on_done=apply_plan, modifies_project=False)

    def _export_jianying_dialog(self):
        valid_panels = [p for p in self.project["panels"] if p.get("image_path") and os.path.isfile(p["image_path"])]
        if not valid_panels:
            QMessageBox.information(self, "提示", "请先至少截取或粘贴 1 张分镜图片再导出剪映草稿")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("一键导出剪映 PC 草稿")
        form = QFormLayout(dlg)

        cmb_aspect = QComboBox()
        for a, l in (
            ("4:3", "4:3 标准漫剧 (1440×1080 · 推荐)"),
            ("9:16", "9:16 竖屏 (1080×1920)"),
            ("16:9", "16:9 横屏 (1920×1080)"),
            ("3:4", "3:4 图文 (1080×1440)"),
        ):
            cmb_aspect.addItem(l, a)
        smart_options = self.project.get("smart_direction") or {}
        last_aspect = smart_options.get("aspect", "4:3")
        idx_a = cmb_aspect.findData(last_aspect)
        if idx_a >= 0:
            cmb_aspect.setCurrentIndex(idx_a)

        cmb_motion = QComboBox()
        for m, l in (
            ("auto_smart", "按图长宽比自动匀速（长图上下·宽图左右·防黑边）"),
            ("alternate_y", "一上一下交替匀速"),
            ("zoom_out", "匀速缓拉"),
            ("zoom_in", "匀速推进"),
            ("none", "静止无运镜"),
        ):
            cmb_motion.addItem(l, m)
        spn_dur = QDoubleSpinBox()
        spn_dur.setRange(1.0, 30.0)
        spn_dur.setValue(self.project.get("default_duration", 3.5))
        chk_sub = QCheckBox("按句生成可单独编辑的配音字幕")
        chk_sub.setChecked(True)
        chk_pack = QCheckBox("导出剪映可导入的 .jypack 草稿包")
        chk_pack.setChecked(True)

        cmb_bgm = QComboBox()
        cmb_bgm.addItem("内置漫剧 BGM：This Far (抖音热门·自动循环)", "this_far.m4a")
        cmb_bgm.addItem("内置热血 BGM：伏黑甚尔进行曲 (自动循环)", "toji_march.m4a")
        cmb_bgm.addItem("不添加背景音乐 BGM", "")

        form.addRow("画幅比例:", cmb_aspect)
        form.addRow("未指定行的默认运镜:", cmb_motion)
        form.addRow("无配音分镜默认时长(秒):", spn_dur)
        form.addRow("背景音乐 BGM:", cmb_bgm)
        form.addRow("", chk_sub)
        form.addRow("", chk_pack)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        try:
            from config import ASSETS_DIR
            cfg = load_settings()
            sel_bgm = cmb_bgm.currentData()
            use_bgm = None
            if sel_bgm:
                cand_bgm = os.path.join(ASSETS_DIR, "bgm", sel_bgm)
                if os.path.isfile(cand_bgm):
                    use_bgm = cand_bgm
            options = dict(
                project_name=self.project["name"],
                panels=valid_panels,
                aspect=cmb_aspect.currentData(),
                motion_mode=cmb_motion.currentData(),
                default_duration=spn_dur.value(),
                include_subtitles=chk_sub.isChecked(),
                bgm_path=use_bgm,
                bgm_volume=0.08,
                master_voice_path=self.master_audio_path,
                ffprobe_exe=cfg.get("ffprobe_exe"),
                speed_scale=smart_options.get("speed_scale", 1.0),
            )
            if chk_pack.isChecked():
                safe_name = "".join(c for c in self.project["name"] if c not in r'\/:*?"<>|').strip()
                export_dir = os.path.join(cfg["data_dir"], "剪映草稿")
                os.makedirs(export_dir, exist_ok=True)
                suggested = os.path.join(export_dir, f"{safe_name or '漫创工坊草稿'}.jypack")
                path, _ = QFileDialog.getSaveFileName(self, "保存剪映草稿包", suggested,
                                                      "剪映草稿包 (*.jypack)")
                if not path:
                    return
                if not path.lower().endswith(".jypack"):
                    path += ".jypack"
                res = export_jianying_pack(path, **options)
                delivery = f"草稿包路径：{res['package_path']}\n双击草稿包，或在剪映首页选择「导入剪映草稿」。"
            else:
                res = export_jianying_draft(drafts_root_dir=cfg["jianying_drafts_dir"], **options)
                delivery = f"草稿文件夹：{res['draft_dir']}"
            QMessageBox.information(
                self,
                "导出成功",
                f"剪映草稿已生成！\n\n"
                f"草稿名称：{res['draft_name']}\n"
                f"{delivery}\n\n"
                f"分镜：{res['panel_count']} 张 · 分镜配音：{res['audio_count']} 条 · 特效：{res['effect_count']} 个\n"
                f"转场：{res['transition_count']} 个 · 音效：{res['sfx_count']} 个\n"
                f"总时长：{res['total_duration']} 秒",
            )
            self.status_message.emit(f"🎬 剪映草稿已导出：{res['draft_name']}")
        except Exception as e:
            LOGGER.exception("Jianying draft export failed")
            QMessageBox.critical(self, "导出失败", str(e))

    def _import_jianying_draft_dialog(self):
        cfg = load_settings()
        start_dir = cfg.get("jianying_drafts_dir") or self.projects_root
        package, directory = "剪映草稿包 (.jypack，支持加密包)", "剪映草稿文件夹"
        mode, ok = QInputDialog.getItem(self, "导入剪映草稿", "选择来源", [package, directory], 0, False)
        if not ok:
            return
        if mode == package:
            folder, _ = QFileDialog.getOpenFileName(self, "选择剪映草稿包", "",
                                                    "剪映草稿包 (*.jypack)")
        else:
            folder = QFileDialog.getExistingDirectory(self, "选择含时间线的剪映草稿文件夹", start_dir)
        if not folder:
            return
        try:
            pid = "proj_" + uuid.uuid4().hex[:8]
            pdir = Path(self._proj_dir(pid))
            with tempfile.TemporaryDirectory(prefix=".jianying-", dir=self.projects_root) as temp:
                stage = Path(temp) / "project"
                (stage / "backups").mkdir(parents=True)
                res = import_jianying_draft(folder, stage)
                for panel in res["panels"]:
                    for media in ("image", "audio"):
                        rel = panel.get(f"{media}_rel")
                        panel[f"{media}_path"] = str(pdir / rel) if rel else None
                    panel.pop("orig_image_path", None)
                proj = {
                    "id": pid,
                    "name": res["name"],
                    "created_at": int(time.time()),
                    "updated_at": int(time.time()),
                    "panels": res["panels"] or [self._make_blank_panel()],
                    "master_audio_rel": res["master_audio_rel"],
                    "master_audio_name": res["master_audio_name"],
                }
                recovered_pack = res.get("recovered_pack_rel")
                if recovered_pack:
                    proj["jianying_recovered_pack_rel"] = recovered_pack
                write_json_atomic(stage / "project.json", proj)
                stage.rename(pdir)
            recovery_message = (
                f"\n多轨时间线已保存在恢复包，可导回剪映：\n{pdir / recovered_pack}"
                if recovered_pack else ""
            )
            LOGGER.info("Jianying project saved; project_id=%s panels=%d recovered_package=%s",
                        pid, res["imported_count"], bool(recovered_pack))
            QMessageBox.information(
                self,
                "导入剪映草稿成功",
                f"已从 {res['timeline_file']} 导入项目「{res['name']}」！\n"
                f"共导入 {res['imported_count']} 个分镜，未定位素材 {res['missing_count']} 个。\n"
                f"可定位的图片与音频已复制到项目目录。{recovery_message}",
            )
            self.status_message.emit(f"📂 已导入剪映草稿：{res['name']} ({res['imported_count']} 镜)")
            self._request_project(pid)
        except Exception as e:
            LOGGER.exception("Jianying draft import failed")
            QMessageBox.critical(self, "导入剪映草稿失败",
                                 f"{e}\n\n详情见右下角「日志」中的 comicstudio.log。")

    def _open_export_extra_menu(self):
        menu = QMenu(self)
        act_mp4 = QAction("🎬 直接渲染 MP4 成片（纯本地 FFmpeg）", self)
        act_srt = QAction("📝 导出 SRT 字幕文件", self)
        act_cov = QAction("🖼 一键生成封面图", self)
        act_mp4.triggered.connect(self._export_mp4_dialog)
        act_srt.triggered.connect(self._export_srt_dialog)
        act_cov.triggered.connect(self._generate_cover_dialog)
        menu.addAction(act_mp4)
        menu.addAction(act_srt)
        menu.addAction(act_cov)
        menu.exec(self.cursor().pos())

    def _export_srt_dialog(self):
        if not self.project or not self.project.get("panels"):
            QMessageBox.information(self, "提示", "当前项目没有可导出的分镜")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 SRT 字幕", f"{self.project['name']}.srt", "SRT 字幕 (*.srt)"
        )
        if not path:
            return
        try:
            res = export_srt_file(self.project["panels"], path, master_voice_path=self.master_audio_path,
                                  default_duration=self.project.get("default_duration", 3.5))
            self.status_message.emit(f"📝 已导出 {res['count']} 条字幕（总时长 {res['total_duration']}s）：{path}")
        except Exception as e:
            LOGGER.exception("SRT export failed")
            QMessageBox.critical(self, "导出 SRT 失败", str(e))

    def _generate_cover_dialog(self):
        if not self.project:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("🖼 一键生成封面图")
        form = QFormLayout(dlg)

        txt_title = QTextEdit()
        txt_title.setPlainText(self.project["name"])
        txt_title.setFixedHeight(64)

        cmb_aspect = QComboBox()
        for a, l in (("4:3", "4:3 漫剧 (1440×1080)"), ("9:16", "9:16 竖屏 (720×1280)"), ("16:9", "16:9 横屏 (1280×720)"), ("3:4", "3:4 图文 (1080×1440)")):
            cmb_aspect.addItem(l, a)

        cmb_pos = QComboBox()
        for p, l in (("middle", "居中"), ("bottom", "底部"), ("top", "顶部")):
            cmb_pos.addItem(l, p)

        spn_size = QDoubleSpinBox()
        spn_size.setRange(24, 160)
        spn_size.setDecimals(0)
        spn_size.setValue(76)

        chk_use_cur = QCheckBox("使用当前选中分镜图作为背景（不勾选则用深蓝纯色底）")
        chk_use_cur.setChecked(True)

        form.addRow("封面标题:", txt_title)
        form.addRow("画幅比例:", cmb_aspect)
        form.addRow("文字位置:", cmb_pos)
        form.addRow("字体大小:", spn_size)
        form.addRow("", chk_use_cur)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        out_path, _ = QFileDialog.getSaveFileName(
            self, "保存封面图", f"{self.project['name']}_封面.png", "PNG 图片 (*.png)"
        )
        if not out_path:
            return

        bg_img = None
        if chk_use_cur.isChecked():
            _, cur_p = self._find_panel(self.selected_panel_id)
            if cur_p and cur_p.get("image_path") and os.path.isfile(cur_p["image_path"]):
                bg_img = cur_p["image_path"]
            else:
                for p in self.project["panels"]:
                    if p.get("image_path") and os.path.isfile(p["image_path"]):
                        bg_img = p["image_path"]
                        break

        try:
            cfg = load_settings()
            generate_cover_image(
                output_path=out_path,
                text=txt_title.toPlainText().strip() or self.project["name"],
                bg_image_path=bg_img,
                aspect=cmb_aspect.currentData(),
                position=cmb_pos.currentData(),
                font_size=int(spn_size.value()),
                fonts_dir=cfg.get("fonts_dir"),
            )
            self.status_message.emit(f"🖼 封面已生成：{out_path}")
            QMessageBox.information(self, "生成成功", f"封面图已保存到：\n{out_path}")
        except Exception as e:
            LOGGER.exception("Cover generation failed")
            QMessageBox.critical(self, "生成封面失败", str(e))

    def _export_mp4_dialog(self):
        valid_panels = [
            p for p in self.project["panels"]
            if any(os.path.isfile(p.get(key) or "") for key in ("image_path", "audio_path"))
            or (p.get("text") or "").strip()
        ]
        if not valid_panels:
            QMessageBox.information(self, "提示", "请先添加至少 1 个分镜图片或文案再导出 MP4")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("🎬 本地离线渲染 MP4 成片")
        form = QFormLayout(dlg)

        cmb_aspect = QComboBox()
        for a, l in (
            ("4:3", "4:3 标准漫剧 (1440×1080 · 推荐)"),
            ("9:16", "9:16 竖屏 (720×1280)"),
            ("16:9", "16:9 横屏 (1280×720)"),
            ("3:4", "3:4 图文 (1080×1440)"),
        ):
            cmb_aspect.addItem(l, a)
        spn_dur = QDoubleSpinBox()
        spn_dur.setRange(1.0, 30.0)
        spn_dur.setValue(self.project.get("default_duration", 3.5))

        chk_sub = QCheckBox("烧录底部描边硬字幕")
        chk_sub.setChecked(True)

        cmb_bgm = QComboBox()
        cmb_bgm.addItem("内置漫剧 BGM：This Far (自动循环)", "this_far.m4a")
        cmb_bgm.addItem("内置热血 BGM：伏黑甚尔进行曲 (自动循环)", "toji_march.m4a")
        cmb_bgm.addItem("不添加背景音乐 BGM", "")

        form.addRow("输出画幅:", cmb_aspect)
        form.addRow("无配音分镜默认时长(秒):", spn_dur)
        form.addRow("背景音乐 BGM:", cmb_bgm)
        form.addRow("", chk_sub)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("开始渲染 MP4")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        out_mp4, _ = QFileDialog.getSaveFileName(
            self, "导出 MP4 成片", f"{self.project['name']}.mp4", "MP4 视频 (*.mp4)"
        )
        if not out_mp4:
            return

        from config import ASSETS_DIR
        cfg = load_settings()
        sel_bgm = cmb_bgm.currentData()
        use_bgm = os.path.join(ASSETS_DIR, "bgm", sel_bgm) if sel_bgm else None
        if use_bgm and not os.path.isfile(use_bgm):
            use_bgm = None

        aspect = cmb_aspect.currentData()
        def_dur = spn_dur.value()
        self.project["default_duration"] = def_dur
        self._schedule_save("修改默认分镜时长")
        inc_sub = chk_sub.isChecked()
        master_v = self.master_audio_path

        def task(prog, prog_num, row_upd):
            res = export_mp4_video(
                panels=valid_panels,
                output_mp4=out_mp4,
                aspect=aspect,
                default_duration=def_dur,
                include_subtitles=inc_sub,
                bgm_path=use_bgm,
                bgm_volume=0.10,
                master_voice_path=master_v,
                speed_scale=(self.project.get("smart_direction") or {}).get("speed_scale",1.),
                ffmpeg_exe=cfg.get("ffmpeg_exe"),
                fonts_dir=cfg.get("fonts_dir"),
                progress_cb=lambda cur, tot, msg: (prog_num(cur, tot), prog(msg)),
            )
            return f"🎬 MP4 成片渲染完成（{res['panel_count']} 镜 · {res['total_duration']}s · {res['resolution']}）：{res['mp4_path']}"

        self._run_bg("mp4-export", task, modifies_project=False)

    def _run_bg(self, operation, fn, on_done=None, modifies_project=True, *, on_failed=None):
        if self.has_running_task():
            QMessageBox.information(self, "提示", "已有后台任务正在运行，请稍候完成")
            return
        if not self.flush_pending_save():
            return
        if modifies_project:
            self._project_dirty = True
        self.setEnabled(False)
        self.prog_wrap.show()
        self.prog_bar.setRange(0, 100)
        self.prog_bar.setValue(0)

        def _on_prog_num(cur, total):
            self.prog_bar.setMaximum(max(1, total))
            self.prog_bar.setValue(cur)

        def _on_row_upd(pid):
            if pid in self.row_widgets:
                self.row_widgets[pid].refresh_thumb()

        def _on_finish(msg):
            self.prog_wrap.hide()
            if modifies_project and not self.flush_pending_save():
                return
            if on_done and on_done() is False:
                return
            self.status_message.emit(msg)

        def _on_fail(err):
            self.prog_wrap.hide()
            if on_failed:
                on_failed()
            if modifies_project:
                self.flush_pending_save()
            QMessageBox.critical(self, "执行失败", err)

        def _on_progress(message):
            LOGGER.debug("Task progress; task=%s message=%s", operation, message)
            self.lbl_prog.setText(message)
            self.status_message.emit(message)

        self._worker = _BatchWorker(operation, self.project["id"], fn)
        self._worker.progress.connect(_on_progress)
        self._worker.progress_num.connect(_on_prog_num)
        self._worker.row_updated.connect(_on_row_upd)
        self._worker.finished_ok.connect(_on_finish)
        self._worker.failed.connect(_on_fail)
        def release_worker():
            worker = self._worker
            self._worker = None
            worker.deleteLater()
            self.setEnabled(True)
        self._worker.finished.connect(release_worker)
        self._worker.start()
