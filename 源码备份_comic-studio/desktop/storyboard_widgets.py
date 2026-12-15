"""Reusable storyboard rows, motion previews and project selector."""
import os
from PyQt6.QtCore import QEvent, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QCursor, QIcon, QKeySequence, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton,
    QSizePolicy, QStyle, QStyleOptionComboBox, QStylePainter, QTextEdit, QVBoxLayout, QWidget,
)

from desktop.ui_icons import make_icon
from engines.smart_director import ASPECT_MAP, load_jianying_templates, panel_motion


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
        from engines.direction_plan import motion_segments
        sections = motion_segments(self.panel, iw, ih, self.panel.get("duration") or 3.5, self.aspect)
        frame = self.thumb.copy()
        painter = QPainter(frame)
        for step,color in ((-1,"#ffae44"),(0,"#00dcb3")):
            if sections:
                plan = sections[step]["motion"]
            props = {k["property_type"]:k["points"] for k in plan["keyframes"]}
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
    request_reframe = pyqtSignal(str)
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
            self.panel.pop("direction_plan", None)
            self.panel.pop("motion_plan", None)
            self._refresh_framing_label()
            self.changed.emit("指定画面主体")

    def _refresh_framing_label(self):
        from engines.direction_plan import needs_replan
        review = self.panel.get("framing_review")
        label = self._kf_label(self.panel.get("keyframe","default"))
        plan = self.panel.get("direction_plan") or {}
        count = len(plan.get("segments") or []) if isinstance(plan, dict) else 0
        role = self.panel.get("shot_role")
        if needs_replan(self.panel):
            label = "需重新编排"
            review = "文案或时间轴已更改"
        elif count > 1:
            label = f"分段切镜 ×{count}"
        if role in ("建议删", "待核", "配画", "空文案") and not count:
            label = role
        self.btn_kf.setText(("待复核 · " if review else "")+label)
        self.btn_kf.setToolTip(review or self.panel.get("shot_note") or "查看首尾帧取景，或点击原图指定主体")

    def _reset_subject(self):
        self.panel.pop("subject_override",None)
        self.panel.pop("direction_plan", None)
        self.panel.pop("motion_plan", None)
        self.panel.pop("jianying_motion",None)
        self.panel["track_subject"]=True
        self._refresh_framing_label()
        self.changed.emit("恢复自动取景")

    def _pick_keyframe(self):
        menu = QMenu(self)
        if os.path.isfile(self.panel.get("image_path") or ""):
            menu.addAction("从原格取景 / 拆镜…", lambda: self.request_reframe.emit(self.panel_id))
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
        self.panel.pop("direction_plan", None)
        self.panel.pop("motion_plan", None)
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
        self._refresh_framing_label()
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
