import numpy as np
from PIL import Image
from PyQt6.QtCore import QEvent, Qt, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap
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
)

from desktop.tool_dialog_theme import ToolCheckBox, ToolComboBox, apply_tool_theme, set_state
from diagnostics import LOGGER
from engines.slicer import SENSITIVITY_PRESETS, slice_long_comic_array


def pil_to_qpixmap(pil_img):
    """零临时文件将 PIL.Image (RGB) 转为 QPixmap。"""
    rgb = pil_img.convert("RGB")
    w, h = rgb.size
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, w, h, w * 3, QImage.Format.Format_RGB888)
    return QPixmap.fromImage(qimg.copy())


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
        pm = pil_to_qpixmap(pil_img)
        if pm.width() > 740:
            pm = pm.scaledToWidth(740, Qt.TransformationMode.SmoothTransformation)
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

    def __init__(self, index, item, checked, parent=None):
        super().__init__(parent)
        self.index = index
        self.checked = checked
        self.setObjectName("panelCard")
        self.setFixedWidth(240)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(4)
        self.chk = ToolCheckBox(f"#{index + 1:02d}")
        self.chk.setChecked(checked)
        self.chk.setAccessibleName(f"选择第 {index + 1} 格")
        self.chk.toggled.connect(self._on_chk_toggled)
        top.addWidget(self.chk)

        dim = QLabel(f"{item['width']}×{item['height']}")
        dim.setObjectName("muted")
        top.addWidget(dim)
        top.addStretch()

        if item.get("tag"):
            tag = QLabel(item["tag"])
            tag.setProperty("state", "warning")
            top.addWidget(tag)
        lay.addLayout(top)

        self.lbl_img = QLabel()
        self.lbl_img.setFixedSize(218, 178)
        self.lbl_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_img.setObjectName("previewImage")
        pm = pil_to_qpixmap(item["image"])
        self.lbl_img.setPixmap(
            pm.scaled(214, 174, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )
        lay.addWidget(self.lbl_img, 0, Qt.AlignmentFlag.AlignHCenter)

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
                 *, initial_panels=None, import_batch=None):
        super().__init__(parent)
        self._import_batch = import_batch
        image = stitched_pil.convert("RGB") if isinstance(stitched_pil, Image.Image) else stitched_pil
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
        selection.addWidget(self.lbl_summary, 1)
        for button in (btn_all, btn_rec, btn_none):
            selection.addWidget(button)
        root.addLayout(selection)

        # 中央缩略图网格
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.grid_wrap = QWidget()
        self.grid_wrap.setObjectName("toolBody")
        self.grid_lay = QGridLayout(self.grid_wrap)
        self.grid_lay.setContentsMargins(10, 10, 10, 10)
        self.grid_lay.setSpacing(10)
        self.grid_lay.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.scroll.setWidget(self.grid_wrap)
        root.addWidget(self.scroll, 1)
        self._columns = 0
        self.scroll.viewport().installEventFilter(self)

        # 底部按钮栏
        bot = QHBoxLayout()
        bot.addStretch()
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
        sens = self.cmb_sens.currentData() or "standard"
        sbs = self.chk_sbs.isChecked()
        self._set_panels(slice_long_comic_array(
            self.stitched_arr,
            sensitivity=sens,
            split_side_by_side=sbs,
            auto_trim_sides=True,
        ))

    def _set_panels(self, panels):
        self.panels = panels
        self.selected_flags = [bool(p.get("recommended", True)) for p in self.panels]
        LOGGER.info("Slice review prepared; panels=%d recommended=%d", len(panels), sum(self.selected_flags))
        self._rebuild_grid()

    def _rebuild_grid(self):
        while self.grid_lay.count():
            it = self.grid_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self.cards = []

        for idx, item in enumerate(self.panels):
            card = _PanelCard(idx, item, self.selected_flags[idx], self.grid_wrap)
            card.toggled.connect(self._on_card_toggled)
            card.merge_prev_requested.connect(self._merge_with_prev)
            card.split_requested.connect(self._split_panel)
            card.preview_requested.connect(self._preview_panel)
            self.cards.append(card)

        self._layout_cards(force=True)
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

    def _merge_with_prev(self, idx):
        if idx <= 0 or idx >= len(self.panels):
            return
        a = self.panels[idx - 1]["image"].convert("RGB")
        b = self.panels[idx]["image"].convert("RGB")
        w = max(a.width, b.width)
        canvas = Image.new("RGB", (w, a.height + b.height), (255, 255, 255))
        canvas.paste(a, ((w - a.width) // 2, 0))
        canvas.paste(b, ((w - b.width) // 2, a.height))
        merged = {
            "image": canvas,
            "width": canvas.width,
            "height": canvas.height,
            "y1": self.panels[idx - 1].get("y1", 0),
            "y2": self.panels[idx].get("y2", 0),
            "recommended": True,
            "tag": "已合并",
        }
        keep = self.selected_flags[idx - 1] or self.selected_flags[idx]
        self.panels[idx - 1] = merged
        self.selected_flags[idx - 1] = keep
        self.panels.pop(idx)
        self.selected_flags.pop(idx)
        self._rebuild_grid()

    def _split_panel(self, idx):
        if idx < 0 or idx >= len(self.panels):
            return
        im = self.panels[idx]["image"].convert("RGB")
        w, h = im.size
        if h < 180:
            return
        arr = np.asarray(im, dtype=np.uint8)
        # 在中间 35%~65% 范围内寻找最安静的横向切分线
        gray = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        row_std = np.std(gray, axis=1)
        row_edge = np.mean(np.abs(np.diff(gray, axis=1)), axis=1)
        score = row_std + 2.0 * row_edge
        lo, hi = int(h * 0.35), int(h * 0.65)
        mid = lo + int(np.argmin(score[lo:hi])) if hi > lo else h // 2

        top_im = Image.fromarray(arr[:mid, :], mode="RGB")
        bot_im = Image.fromarray(arr[mid:, :], mode="RGB")
        flag = self.selected_flags[idx]
        p1 = {"image": top_im, "width": w, "height": top_im.height, "recommended": True, "tag": "拆分上"}
        p2 = {"image": bot_im, "width": w, "height": bot_im.height, "recommended": True, "tag": "拆分下"}
        self.panels[idx : idx + 1] = [p1, p2]
        self.selected_flags[idx : idx + 1] = [flag, flag]
        self._rebuild_grid()

    def _preview_panel(self, idx):
        if 0 <= idx < len(self.panels):
            p = self.panels[idx]
            dlg = _ZoomPreviewDialog(f"第 #{idx + 1:02d} 格预览（{p['width']}×{p['height']}）", p["image"], self)
            dlg.exec()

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
            p["image"] for p, keep in zip(self.panels, self.selected_flags) if keep
        ]
        if self.result_images and (self._import_batch is None or self._import_batch(self.result_images)):
            self.accept()
