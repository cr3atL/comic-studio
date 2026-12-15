import numpy as np
from PIL import Image
from PyQt6.QtCore import QEvent, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QWidget,
    QGridLayout,
    QFrame,
    QMessageBox,
)

from desktop.shot_editor import ShotEditorDialog, thumbnail
from desktop.tool_dialog_theme import ToolCheckBox, ToolComboBox, apply_tool_theme, set_state
from diagnostics import LOGGER
from engines.slicer import SENSITIVITY_PRESETS, slice_long_comic_array
from engines.shot_candidates import ASPECTS, FULL, analyze_shot, frame_suggestions, normalized, pixel_box, work_image


class _ZoomPreviewDialog(QDialog):
    def __init__(self, title, pil_img, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        apply_tool_theme(self, 780, 760)
        lay = QVBoxLayout(self)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setObjectName("imageArea")
        sc.viewport().setObjectName("imageViewport")
        lbl = QLabel()
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pm = thumbnail(pil_img, min(740, pil_img.width), min(8192, pil_img.height))
        lbl.setObjectName("previewImage")
        lbl.setPixmap(pm)
        sc.setWidget(lbl)
        lay.addWidget(sc)
        btn = QPushButton("关闭预览")
        btn.clicked.connect(self.accept)
        lay.addWidget(btn)


class _PanelCard(QFrame):
    toggled = pyqtSignal(int, bool)
    merge_prev_requested = pyqtSignal(int)
    split_requested = pyqtSignal(int)
    preview_requested = pyqtSignal(int)
    edit_requested = pyqtSignal(int)

    def __init__(self, index, item, checked, parent=None):
        super().__init__(parent)
        self.index = index
        self.checked = checked
        self.setObjectName("panelCard")
        self.setFixedWidth(236)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(4)
        self.chk = ToolCheckBox(item["number_label"])
        self.chk.setChecked(checked)
        self.chk.setAccessibleName(f"选择第 {index + 1} 格")
        self.chk.toggled.connect(self._on_chk_toggled)
        top.addWidget(self.chk)

        dim = QLabel(f"{item['width']}×{item['height']}")
        dim.setObjectName("muted")
        top.addWidget(dim)
        top.addStretch()

        analysis = item["analysis"]
        tag_text = item.get("tag") or ("已取景" if item["manual"] else "长格" if analysis["long"] else "")
        if tag_text:
            tag = QLabel()
            tag.setText(tag.fontMetrics().elidedText(tag_text, Qt.TextElideMode.ElideRight, 70))
            tag.setToolTip(tag_text)
            tag.setProperty("state", "warning")
            top.addWidget(tag)
        lay.addLayout(top)

        self.lbl_img = QLabel()
        self.lbl_img.setFixedSize(218, 178)
        self.lbl_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_img.setObjectName("previewImage")
        if "_thumb" not in item:
            item["_thumb"] = thumbnail(item["image"], 214, 174, item["crop"])
        self.lbl_img.setPixmap(item["_thumb"])
        lay.addWidget(self.lbl_img, 0, Qt.AlignmentFlag.AlignHCenter)

        framing = QHBoxLayout()
        subjects = sum(r["kind"] == "subject" and r["confidence"] >= .63 for r in analysis["regions"])
        hints = list(analysis["warnings"])
        if subjects and "疑似连续动作" not in hints:
            hints.insert(0, "多主体" if subjects > 1 else "单主体")
        hint = QLabel()
        hint.setObjectName("muted")
        hint.setToolTip(" · ".join(hints))
        hint.setText(hint.fontMetrics().elidedText(hint.toolTip(), Qt.TextElideMode.ElideRight, 106))
        framing.addWidget(hint, 1)
        self.edit = QPushButton("取景 / 拆镜")
        self.edit.setAccessibleName(f"{item['number_label']} 取景与拆镜")
        self.edit.clicked.connect(lambda: self.edit_requested.emit(self.index))
        framing.addWidget(self.edit)
        lay.addLayout(framing)

        acts = QHBoxLayout()
        acts.setSpacing(4)
        btn_merge = QPushButton("并入上格")
        btn_merge.setEnabled(index > 0)
        btn_merge.clicked.connect(lambda: self.merge_prev_requested.emit(self.index))

        btn_split = QPushButton("对拆")
        btn_split.setEnabled(item["height"] >= 220)
        btn_split.clicked.connect(lambda: self.split_requested.emit(self.index))

        btn_zoom = QPushButton("预览")
        btn_zoom.setAccessibleName(f"预览第 {index + 1} 格")
        btn_zoom.clicked.connect(lambda: self.preview_requested.emit(self.index))

        acts.addWidget(btn_merge, 1)
        acts.addWidget(btn_split)
        acts.addWidget(btn_zoom)
        lay.addLayout(acts)

        self._update_style()

    def _on_chk_toggled(self, val):
        self.checked = bool(val)
        self._update_style()
        self.toggled.emit(self.index, self.checked)

    def set_checked_silent(self, val):
        self.chk.blockSignals(True)
        self.chk.setChecked(bool(val))
        self.chk.blockSignals(False)
        self.checked = bool(val)
        self._update_style()

    def _update_style(self):
        set_state(self, "chosen", self.checked)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.chk.setChecked(not self.chk.isChecked())
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            # 恢复双击前的勾选状态并打开放大预览
            self.chk.setChecked(not self.chk.isChecked())
            self.preview_requested.emit(self.index)
        super().mouseDoubleClickEvent(event)


class SliceReviewDialog(QDialog):
    """
    自动滚屏拼长图后的「快速缩略图筛选窗」：
    - 支持免重滚实时切换切分精细度（宽松 / 标准 / 精细）
    - 支持一键勾选/剔除废格、合并相邻两格、对拆超长格、双击看大图
    - 确认后直接返回选中 PIL.Image 列表供一键导入分镜表
    """

    def __init__(self, stitched_pil, initial_sensitivity="standard", chapter_title="", parent=None,
                 *, initial_panels=None, import_batch=None, initial_aspect="4:3", auto_trim_sides=True):
        super().__init__(parent)
        self._import_batch = import_batch
        self._auto_trim_sides = auto_trim_sides
        self._undo = []
        image = (stitched_pil.convert("RGB") if isinstance(stitched_pil, Image.Image)
                 and stitched_pil.mode != "RGB" else stitched_pil)
        self.stitched_arr = np.asarray(image, dtype=np.uint8)
        self.panels = []
        self.selected_flags = []
        self.cards = []
        self.result_images = []

        sh, sw = self.stitched_arr.shape[:2]
        title_suffix = f" — {chapter_title}" if chapter_title else ""
        self.setWindowTitle(f"切格筛选{title_suffix}（{sw}×{sh}）")
        apply_tool_theme(self, 1040, 760)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # 顶部控制栏
        top = QHBoxLayout()
        top.setSpacing(8)

        lbl_sens = QLabel("切分精细度")
        self.cmb_sens = ToolComboBox()
        lbl_sens.setBuddy(self.cmb_sens)
        for key in ("loose", "standard", "fine"):
            label = SENSITIVITY_PRESETS[key]["label"]
            self.cmb_sens.addItem(label.partition("（")[0], key)
            self.cmb_sens.setItemData(self.cmb_sens.count() - 1, label, Qt.ItemDataRole.ToolTipRole)
        idx = self.cmb_sens.findData(initial_sensitivity)
        self.cmb_sens.setCurrentIndex(idx if idx >= 0 else 1)

        self.chk_sbs = ToolCheckBox("拆左右双格")
        self.chk_sbs.setChecked(True)
        self.chk_sbs.setToolTip("如果一排里有左右并排两格漫画，自动拆成两张")

        btn_reslice = QPushButton("重新切分")
        btn_reslice.clicked.connect(self._run_slice)

        btn_all = QPushButton("全选")
        btn_rec = QPushButton("仅选推荐格")
        btn_none = QPushButton("全不选")
        btn_all.clicked.connect(lambda: self._batch_select("all"))
        btn_rec.clicked.connect(lambda: self._batch_select("rec"))
        btn_none.clicked.connect(lambda: self._batch_select("none"))

        top.addWidget(lbl_sens)
        top.addWidget(self.cmb_sens)
        top.addWidget(self.chk_sbs)
        top.addWidget(btn_reslice)
        top.addStretch()
        root.addLayout(top)

        selection = QHBoxLayout()
        self.lbl_summary = QLabel()
        self.lbl_summary.setWordWrap(True)
        self.lbl_summary.setObjectName("muted")
        self.aspect = ToolComboBox()
        self.aspect.addItems(ASPECTS)
        self.aspect.setAccessibleName("目标画幅")
        self.aspect.setCurrentText(initial_aspect)
        self.aspect.currentTextChanged.connect(self._change_aspect)
        selection.addWidget(QLabel("目标画幅"))
        selection.addWidget(self.aspect)
        selection.addStretch()
        for button in (btn_all, btn_rec, btn_none):
            selection.addWidget(button)
        root.addLayout(selection)

        # 中央缩略图网格
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.grid_wrap = QWidget()
        self.grid_wrap.setObjectName("toolBody")
        self.grid_lay = QGridLayout(self.grid_wrap)
        self.grid_lay.setContentsMargins(8, 8, 8, 8)
        self.grid_lay.setSpacing(8)
        self.grid_lay.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.scroll.setWidget(self.grid_wrap)
        root.addWidget(self.scroll, 1)
        self._columns = 0
        self.scroll.viewport().installEventFilter(self)

        # 底部按钮栏
        bot = QHBoxLayout()
        bot.addWidget(self.lbl_summary, 1)
        self.btn_undo = QPushButton("撤销")
        self.btn_undo.setShortcut("Ctrl+Z")
        self.btn_undo.setToolTip("撤销上一次取景、合并或对拆（Ctrl+Z）")
        self.btn_undo.clicked.connect(self._undo_edit)
        bot.addWidget(self.btn_undo)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)

        self.btn_import = QPushButton()
        self.btn_import.setObjectName("primary")
        self.btn_import.clicked.connect(self._confirm_import)

        bot.addWidget(btn_cancel)
        bot.addWidget(self.btn_import)
        root.addLayout(bot)

        if initial_panels is None:
            self._run_slice()
        else:
            self._set_panels(initial_panels)

    def _run_slice(self):
        if self._undo and QMessageBox.question(
            self, "重新切分", "重新切分会清除本次取景和手动拆合。继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        sens = self.cmb_sens.currentData() or "standard"
        sbs = self.chk_sbs.isChecked()
        self._set_panels(slice_long_comic_array(
            self.stitched_arr,
            sensitivity=sens,
            split_side_by_side=sbs,
            auto_trim_sides=self._auto_trim_sides,
        ))

    def _set_panels(self, panels):
        self._undo.clear()
        self.panels = [dict(p, number=i, crop=FULL, manual=False) for i, p in enumerate(panels, 1)]
        self.selected_flags = [bool(p.get("recommended", True)) for p in self.panels]
        LOGGER.info("Slice review prepared; panels=%d recommended=%d", len(panels), sum(self.selected_flags))
        self._change_aspect()

    def _change_aspect(self):
        cache = {}
        aspect = self.aspect.currentText()
        for item in self.panels:
            key = id(item["image"])
            if key not in cache:
                known = item.get("analysis")
                cache[key] = (frame_suggestions(item["image"], aspect, known["regions"], known["warnings"])
                              if known else analyze_shot(item["image"], aspect))
            item["analysis"] = cache[key]
        self._rebuild_grid()

    def _rebuild_grid(self):
        while self.grid_lay.count():
            it = self.grid_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self.cards = []

        counts = {}
        for idx, item in enumerate(self.panels):
            number = item["number"]
            counts[number] = counts.get(number, 0) + 1
            suffix = f".{counts[number]}" if counts[number] > 1 else ""
            item["number_label"] = f"#{number:02d}{suffix}"
            card = _PanelCard(idx, item, self.selected_flags[idx], self.grid_wrap)
            card.toggled.connect(self._on_card_toggled)
            card.merge_prev_requested.connect(self._merge_with_prev)
            card.split_requested.connect(self._split_panel)
            card.preview_requested.connect(self._preview_panel)
            card.edit_requested.connect(self._edit_panel)
            self.cards.append(card)

        self._layout_cards(force=True)
        self.btn_undo.setEnabled(bool(self._undo))
        self._refresh_counts()

    def eventFilter(self, obj, event):
        if obj is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self._layout_cards()
        return super().eventFilter(obj, event)

    def _layout_cards(self, force=False):
        if not self.cards:
            return
        margins = self.grid_lay.contentsMargins()
        gap = self.grid_lay.horizontalSpacing()
        available = self.scroll.viewport().width() - margins.left() - margins.right()
        cols = min(4, max(1, (available + gap) // (self.cards[0].width() + gap)))
        if cols != self._columns or force:
            self._columns = cols
            for i, card in enumerate(self.cards):
                self.grid_lay.addWidget(card, i // cols, i % cols)

    def _on_card_toggled(self, idx, val):
        if 0 <= idx < len(self.selected_flags):
            self.selected_flags[idx] = val
            self._refresh_counts()

    def _batch_select(self, mode):
        for i, p in enumerate(self.panels):
            if mode == "all":
                val = True
            elif mode == "none":
                val = False
            else:
                val = bool(p.get("recommended", True))
            self.selected_flags[i] = val
            if i < len(self.cards):
                self.cards[i].set_checked_silent(val)
        self._refresh_counts()

    def _replace(self, idx, count, panels, flags):
        # Snapshots reference shared immutable source pixels, not per-edit image copies.
        self._undo.append((self.panels[:], self.selected_flags[:]))
        self._undo = self._undo[-8:]
        self.panels[idx:idx+count] = panels
        self.selected_flags[idx:idx+count] = flags
        self._rebuild_grid()

    def _undo_edit(self):
        if self._undo:
            self.panels, self.selected_flags = self._undo.pop()
            self._change_aspect()

    @staticmethod
    def _frame(item, crop, tag="", manual=True):
        left, top, right, bottom = pixel_box(crop, item["image"].size)
        result = dict(item, crop=tuple(crop), width=right-left, height=bottom-top, tag=tag, manual=manual)
        result.pop("_thumb", None)
        return result

    @staticmethod
    def _visible(item):
        image = item["image"]
        return image if item["crop"] == FULL else image.crop(pixel_box(item["crop"], image.size))

    def _edit_panel(self, idx):
        item = self.panels[idx]
        dialog = ShotEditorDialog(item, self.aspect.currentText(), self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.crops == [item["crop"]]:
                return
            edited = [self._frame(item, box, manual=box != FULL) for box in dialog.crops]
            self._replace(idx, 1, edited, [self.selected_flags[idx]] * len(edited))
        finally:
            dialog.deleteLater()

    def _merge_with_prev(self, idx):
        if not 0 < idx < len(self.panels):
            return
        first, second = self.panels[idx-1:idx+1]
        if first["image"] is second["image"]:
            # Merge shots of the same drawing in original coordinates, without duplicating overlap.
            l, t, r, b = zip(first["crop"], second["crop"])
            union = (min(l), min(t), max(r), max(b))
            merged = self._frame(first, union, "已合并", manual=union != FULL)
        else:
            a, b = self._visible(first), self._visible(second)
            w = max(a.width, b.width)
            canvas = Image.new("RGB", (w, a.height+b.height), "white")
            canvas.paste(a, ((w-a.width)//2, 0))
            canvas.paste(b, ((w-b.width)//2, a.height))
            merged = dict(image=canvas, width=w, height=canvas.height, crop=FULL, manual=True,
                          number=first["number"], recommended=True, tag="已合并",
                          analysis=analyze_shot(canvas, self.aspect.currentText()))
        self._replace(idx-1, 2, [merged], [any(self.selected_flags[idx-1:idx+1])])

    def _split_panel(self, idx):
        if not 0 <= idx < len(self.panels):
            return
        panel = self.panels[idx]
        image = panel["image"]
        l, t, r, b = pixel_box(panel["crop"], image.size)
        h = b - t
        if h < 180:
            return
        # Only inspect the middle band, bounded even for a continuous tall panel.
        lo, hi = t + round(.35*h), t + round(.65*h)
        sample = image.resize((min(256, r-l), min(768, hi-lo)), Image.Resampling.BOX, box=(l, lo, r, hi))
        gray = np.asarray(sample.convert("L"), dtype=np.float32)
        score = gray.std(axis=1)
        if gray.shape[1] > 1:
            score += 2 * np.abs(np.diff(gray, axis=1)).mean(axis=1)
        score += np.abs(np.linspace(-.01, .01, len(score)))
        mid = lo + round((int(score.argmin()) + .5) * (hi-lo) / len(score))
        top = self._frame(panel, normalized((l, t, r, mid), image.size), "拆分上")
        bottom = self._frame(panel, normalized((l, mid, r, b), image.size), "拆分下")
        self._replace(idx, 1, [top, bottom], [self.selected_flags[idx]] * 2)

    def _preview_panel(self, idx):
        if 0 <= idx < len(self.panels):
            p = self.panels[idx]
            dlg = _ZoomPreviewDialog(f"原格 {p['number_label']} 预览（{p['width']}×{p['height']}）",
                                     self._visible(p), self)
            dlg.exec()
            dlg.deleteLater()

    def _refresh_counts(self):
        total = len(self.panels)
        sel = sum(1 for f in self.selected_flags if f)
        filtered = sum(1 for p in self.panels if not p.get("recommended", True))
        summary = f"已选 {sel} / {total} 格"
        if filtered:
            summary += f"（疑似空白或碎条 {filtered} 格）"
        self.lbl_summary.setText(summary)
        self.btn_import.setText(f"导入 {sel} 格到分镜")
        self.btn_import.setEnabled(sel > 0)

    def _confirm_import(self):
        self.result_images = [
            work_image(p["image"], p["number"], p["analysis"], p["crop"], manual=p["manual"])
            for p, keep in zip(self.panels, self.selected_flags) if keep
        ]
        if self.result_images and (self._import_batch is None or self._import_batch(self.result_images)):
            self.accept()
