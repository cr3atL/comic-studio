"""Collect the scope, run analysis off the GUI thread, then let the author review it."""
from pathlib import Path
from threading import Event

from PyQt6.QtCore import QObject, QRunnable, Qt, QThread, QThreadPool, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QGridLayout, QHBoxLayout, QLabel, QListWidget, QMessageBox,
    QProgressBar, QPushButton, QSlider, QSizePolicy, QVBoxLayout,
)

from engines.antigravity_client import VisionError, find_agy
from engines.codex_client import find_codex
from engines.vision_models import list_models
from engines.direction_job import VARIANTS, run_direction
from engines.direction_plan import frame_at, motion_segments, needs_replan, timed_events
from engines.shot_sources import box_pixels
from engines.smart_director import ASPECT_MAP

STYLE = """
QDialog {background:#f6f8fb; color:#162c44;}
QLabel, QCheckBox {color:#203750;}
QLabel#note {color:#53667e;}
QLabel#warning {color:#994917;}
QPushButton, QComboBox, QDoubleSpinBox, QLineEdit {
  padding:4px 10px; min-height:23px; border:1px solid #c4d0de; border-radius:5px;
  background:white; color:#163552;
}
QPushButton:hover {border-color:#467cc4;}
QPushButton:disabled {color:#8495a9;}
QPushButton#primary {background:#235fda; border:1px solid #235fda; color:white; padding:4px 18px;}
QListWidget {background:white; border:1px solid #d8e1eb; border-radius:6px; color:#233952;}
QListWidget::item {padding:10px 6px;}
QListWidget::item:selected {background:#e4efff;color:#123c79;}
QLabel#frame {background:#18202b; border-radius:5px; color:#e2e8f0;}
"""


def label(text="", style=""):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setText(text)
    widget.setObjectName(style)
    widget.setWordWrap(True)
    return widget


def buttons(dialog, action):
    bar = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    primary = bar.button(QDialogButtonBox.StandardButton.Ok)
    primary.setText(action)
    primary.setObjectName("primary")
    bar.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    bar.accepted.connect(dialog.accept)
    bar.rejected.connect(dialog.reject)
    return bar


class _ModelSignals(QObject):
    ready = pyqtSignal(str, int, list, str)


class _ModelQuery(QRunnable):
    def __init__(self, platform, serial):
        super().__init__()
        self.platform = platform
        self.serial = serial
        self.cancelled = Event()
        self.signals = _ModelSignals()

    def run(self):
        try:
            models = list_models(self.platform, self.cancelled.is_set)
            error = ""
        except VisionError as exc:
            models, error = [], str(exc)
        except Exception:
            models, error = [], "无法读取模型列表。"
        if not self.cancelled.is_set():
            self.signals.ready.emit(self.platform, self.serial, models, error)


class DirectionOptions(QDialog):
    def __init__(self, board, draft=False):
        super().__init__(board)
        self.setWindowTitle("AI 初稿与选图" if draft else "智能编排")
        self.setStyleSheet(STYLE)
        self.setMinimumWidth(430)
        self.draft = draft
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(16)
        form = QFormLayout()
        form.setSpacing(10)
        layout.addLayout(form)
        self.scope = QComboBox()
        valid = [row for row in board.project["panels"] if Path(row.get("image_path") or "").is_file()]
        self.scope.addItem(f"全部分镜（{len(valid)} 张图）", None)
        current = board.selected_panel_id
        if any(p["id"] == current for p in valid):
            self.scope.addItem("当前分镜", current)
        form.addRow("范围", self.scope)
        self.engine = QComboBox()
        if not draft:
            self.engine.addItem("本地编排", "")
        self.engine.addItem("Antigravity CLI", "agy")
        self.engine.addItem("Codex CLI", "codex")
        form.addRow("平台", self.engine)
        self._platform = ""
        self._choices = {}
        self._selected = {}
        self._query = None
        self._serial = 0
        self.model = QComboBox()
        self.model.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.model.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.reload_models = QPushButton("刷新")
        self.reload_models.setAutoDefault(False)
        self.reload_models.clicked.connect(self._load_models)
        self.model_row = QHBoxLayout()
        self.model_row.addWidget(self.model, 1)
        self.model_row.addWidget(self.reload_models)
        form.addRow("模型", self.model_row)
        self.model_error = label("", "warning")
        self.model_error.setMaximumWidth(345)
        form.addRow("", self.model_error)
        self.aspect = QComboBox()
        self.aspect.addItems(list(ASPECT_MAP))
        saved = board.project.get("smart_direction") or {}
        self.project_aspect = saved.get("aspect", "4:3")
        self.aspect.setCurrentText(self.project_aspect)
        if not draft:
            self.scope.currentIndexChanged.connect(self._set_scope)
        form.addRow("目标画幅", self.aspect)
        self.speed = QDoubleSpinBox()
        self.speed.setRange(.5, 1.8)
        self.speed.setSingleStep(.1)
        self.speed.setValue(saved.get("speed_scale", 1.))
        self.speed.setSuffix(" ×")
        self.density = QComboBox()
        for text, value in (("标准", .10), ("密集", .16), ("舒缓", .05), ("关闭", 0.)):
            self.density.addItem(text, value)
        checks = QGridLayout()
        checks.setSpacing(10)
        self.flags = {}
        if draft:
            fields = [("crop", "按画幅提取重点区域")]
        else:
            self.edit_style = QComboBox()
            for key, name in VARIANTS.items():
                self.edit_style.addItem(name, key)
            previous = saved.get("edit_variant") or ("fusion" if saved.get("boss_style") else "dev")
            self.edit_style.setCurrentIndex(max(0, self.edit_style.findData(previous)))
            form.insertRow(1, "剪辑方案", self.edit_style)
            form.addRow("运镜速度", self.speed)
            form.addRow("快速帧", self.density)
            fields = [("enable_subject", "主体取景"), ("multi", "按字幕分段切镜"),
                      ("enable_fx", "特效"), ("enable_transitions", "转场"),
                      ("enable_sfx", "音效"), ("preserve_manual", "保留手动设置"),
                      ("review", "AI 复核风险镜头")]
        for index, (name, title) in enumerate(fields):
            flag = self.flags[name] = QCheckBox(title)
            flag.setChecked(name != "review")
            checks.addWidget(flag, index//2, index%2)
        layout.addLayout(checks)
        self.privacy = label("", "note")
        self.privacy.setMaximumWidth(440)
        layout.addWidget(self.privacy)
        if draft:
            layout.addWidget(label("仅填空白文案，建议删除的图片仍会保留。", "note"))
        layout.addWidget(buttons(self, "生成初稿" if draft else "开始编排"))
        self.form = form
        self.engine.currentIndexChanged.connect(self._refresh)
        if draft:
            self._refresh()
        else:
            self.edit_style.currentIndexChanged.connect(self._style_changed)
            self._style_changed()

    def _style_changed(self):
        variant = self.edit_style.currentData()
        self.density.setCurrentIndex(0 if variant == "dev" else 2)
        self.flags["multi"].setVisible(variant != "v2")
        self.form.setRowVisible(self.engine, variant != "v2")
        self._refresh()

    def _set_scope(self):
        single = self.scope.currentData() is not None
        if single:
            self.aspect.setCurrentText(self.project_aspect)
        self.aspect.setEnabled(not single)
        self.aspect.setToolTip("当前分镜沿用工程画幅" if single else "")

    def showEvent(self, event):
        super().showEvent(event)
        if self._platform and self._platform not in self._choices:
            self._load_models()

    def hideEvent(self, event):
        self._cancel_query()
        super().hideEvent(event)

    def _cancel_query(self):
        if self._query:
            self._query.cancelled.set()
            self._query = None
        self._serial += 1

    def _model_id(self):
        return self.model.currentData() or ""

    def _fill_models(self, selected):
        self.model.clear()
        self.model.addItem("默认", "")
        for key, name in self._choices.get(self._platform, []):
            self.model.addItem(name, key)
            self.model.setItemData(self.model.count()-1, key, Qt.ItemDataRole.ToolTipRole)
        idx = self.model.findData(selected)
        self.model.setCurrentIndex(max(0, idx))

    def _load_models(self):
        if not self._platform:
            return
        self._cancel_query()
        self.form.setRowVisible(self.model_error, False)
        self.reload_models.setEnabled(False)
        self.reload_models.setText("读取中")
        self._query = _ModelQuery(self._platform, self._serial)
        self._query.signals.ready.connect(self._models_ready)
        QThreadPool.globalInstance().start(self._query)

    def _models_ready(self, platform, serial, models, error):
        if platform != self._platform or serial != self._serial:
            return
        self._query = None
        self.reload_models.setEnabled(True)
        self.reload_models.setText("刷新")
        selected = self._model_id()
        if error:
            self._choices.pop(platform, None)
        else:
            self._choices[platform] = models
        self._fill_models(selected)
        if error or (selected and not self._model_id()):
            self.model_error.setText(error or "所选模型已不在列表中，请重新选择。")
            self.form.setRowVisible(self.model_error, True)

    def _refresh(self):
        self._cancel_query()
        if self._platform:
            self._selected[self._platform] = self._model_id()
        local_only = not self.draft and self.edit_style.currentData() == "v2"
        self._platform = "" if local_only else self.engine.currentData()
        ai = bool(self._platform)
        self._fill_models(self._selected.get(self._platform, ""))
        self.form.setRowVisible(self.model_row, ai)
        self.form.setRowVisible(self.model_error, False)
        self.reload_models.setText("刷新")
        self.reload_models.setEnabled(True)
        self.privacy.setVisible(ai)
        self.privacy.setText(f"{self.engine.currentText()} 可能将所选图片的缩略图、文案和字幕发送至云端，"
                             "并消耗账号额度。")
        if "review" in self.flags:
            self.flags["review"].setVisible(ai)
        if ai and self.isVisible() and self._platform not in self._choices:
            self._load_models()

    def settings(self):
        ai = bool(self._platform)
        flags = {name: flag.isChecked() for name, flag in self.flags.items()}
        flags["review"] = ai and flags.get("review", False)
        return dict(stage="draft" if self.draft else "final", ai=ai, platform=self._platform,
                    model=self._model_id() if ai else "", aspect=self.aspect.currentText(),
                    edit_variant=None if self.draft else self.edit_style.currentData(),
                    boss_style=not self.draft and self.edit_style.currentData() == "fusion",
                    speed_scale=self.speed.value(), fast_frame_density=self.density.currentData(), **flags)

    def accept(self):
        finder = {"agy": find_agy, "codex": find_codex}.get(self._platform)
        if finder and not finder():
            name = self.engine.currentText()
            QMessageBox.warning(self, f"未找到 {name}", f"请安装 {name} 并登录，或选择其他平台。")
            return
        super().accept()


class _Worker(QThread):
    progress = pyqtSignal(str, int, int)

    def __init__(self, args, kwargs, parent):
        super().__init__(parent)
        self.args, self.kwargs = args, kwargs
        self.result = None
        self.error = ""

    def run(self):
        try:
            self.result = run_direction(*self.args, progress=self.progress.emit,
                                        cancelled=self.isInterruptionRequested, **self.kwargs)
        except InterruptedError:
            pass
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


class _Progress(QDialog):
    def __init__(self, board, options, single):
        super().__init__(board)
        self.setStyleSheet(STYLE)
        self.setWindowTitle("分析分镜")
        self.setMinimumWidth(390)
        layout = QVBoxLayout(self)
        self.message = label("准备素材…")
        self.progress = QProgressBar()
        self.cancelled = False
        self.stop = QPushButton("取消")
        self.stop.clicked.connect(self.reject)
        layout.addWidget(self.message)
        layout.addWidget(self.progress)
        layout.addWidget(self.stop, alignment=Qt.AlignmentFlag.AlignRight)
        self.worker = _Worker((board.project, board._proj_dir(board.project["id"]), options),
                              dict(selected_id=single, master=board.master_audio_path,
                                   ffmpeg=board.cfg.get("ffmpeg_exe")), self)
        self.worker.progress.connect(self.show_progress)
        self.worker.finished.connect(self.accept)

    def show_progress(self, text, current, total):
        if self.stop.isEnabled():
            self.message.setText(text)
            self.progress.setMaximum(total)
            self.progress.setValue(current)

    def reject(self):
        self.cancelled = True
        if self.worker.isRunning():
            self.stop.setEnabled(False)
            self.message.setText("正在取消…")
            self.worker.requestInterruption()
        else:
            super().reject()


class DirectionReview(QDialog):
    def __init__(self, board, project, aspect, result=None, draft=False):
        super().__init__(board)
        self.setStyleSheet(STYLE)
        self.setWindowTitle("初稿与选图" if draft else "取景复核")
        self.resize(910, 630)
        self.aspect = aspect
        self.draft = draft
        self.source = QPixmap()
        self.segments = []
        self.cues = []
        self.result = result
        self.row = None
        self.indexed = [(n, p) for n, p in enumerate(project["panels"], 1)
                        if (not result or p["id"] in result.ids) and p.get("image_path")]
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 14)
        outer.setSpacing(12)
        if result and result.warning:
            outer.addWidget(label(result.warning + " 已保留可用方案，其余镜头使用本地编排。", "warning"))
        bar = QHBoxLayout()
        self.filter = QCheckBox("只看待复核")
        self.filter.toggled.connect(self.populate)
        bar.addWidget(self.filter)
        bar.addStretch()
        self.stats = label("", "note")
        bar.addWidget(self.stats)
        outer.addLayout(bar)
        body = QHBoxLayout()
        self.list = QListWidget()
        self.list.setAccessibleName("分镜列表")
        self.list.setMaximumWidth(248)
        self.list.currentRowChanged.connect(self.select)
        body.addWidget(self.list, 1)
        details = QVBoxLayout()
        self.screen = label("", "frame")
        self.screen.setMinimumSize(320, 200)
        self.screen.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.screen.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        details.addWidget(self.screen, 1)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName("分镜播放位置")
        self.slider.valueChanged.connect(self.draw)
        self.slider.setVisible(not draft)
        details.addWidget(self.slider)
        self.caption, self.note, self.timing = label(), label("", "warning"), label("", "note")
        for field in (self.timing, self.caption, self.note):
            field.setMaximumHeight(74)
            details.addWidget(field)
        body.addLayout(details, 3)
        outer.addLayout(body, 1)
        if result:
            outer.addWidget(buttons(self, "应用初稿与选图" if draft else "应用编排"))
        else:
            outer.addWidget(buttons(self, "定位分镜"))
        self.populate()
        if not result:
            index = next((i for i, p in enumerate(self.visible) if p["id"] == board.selected_panel_id), 0)
            self.list.setCurrentRow(index)

    def populate(self):
        self.list.clear()
        self.visible = []
        pending = 0
        for n, panel in self.indexed:
            role = panel.get("shot_role") or ""
            needs = panel.get("framing_review") or role in ("建议删", "待核") or needs_replan(panel)
            pending += int(bool(needs))
            if self.filter.isChecked() and not needs:
                continue
            self.visible.append(panel)
            name = role if self.draft else f"{float(panel.get('duration') or 3.5):g}s"
            if needs and role not in ("建议删", "待核"):
                name += "  待复核"
            elif needs and not self.draft:
                name += "  " + role
            self.list.addItem(f"{n:03d}    {name}")
        self.stats.setText(f"{len(self.indexed)} 镜    ·    待复核 {pending}")
        if self.visible:
            self.list.setCurrentRow(0)
        else:
            self.row = None
            self.slider.setEnabled(False)
            self.screen.setText("没有待复核的镜头")
            for field in (self.caption, self.timing, self.note):
                field.clear()

    def select(self, index):
        if index < 0:
            return
        self.row = p = self.visible[index]
        self.slider.setEnabled(True)
        self.source = QPixmap(p["image_path"])
        self.slider.blockSignals(True)
        duration = float(p.get("duration") or 3.5)
        self.slider.setRange(0, max(1, round(duration*1000)))
        self.slider.setValue(0)
        self.slider.blockSignals(False)
        self.segments = motion_segments(p, self.source.width(), self.source.height(), duration, self.aspect)
        cues = (self.result.cues.get(p["id"]) if self.result else None)
        if cues is None and self.segments:
            cues = p["direction_plan"].get("cues")
        if cues is None and p.get("caption_source_text") == (p.get("text") or "").strip():
            cues = p.get("caption_cues")
        self.cues = [c for c in (cues if isinstance(cues, list) else [])
                     if isinstance(c, dict) and isinstance(c.get("text"), str)
                     and all(type(c.get(k)) in (int, float) for k in ("start", "end"))]
        self.events = [event for kind in ("effect", "sfx") for event in (timed_events(p, duration, kind) or [])]
        note = "文案或时间轴已更改，请重新编排" if needs_replan(p) else ""
        self.note.setText(str(note or p.get("framing_review") or p.get("shot_note") or ""))
        self.note.setVisible(bool(self.note.text()))
        self.draw()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.row:
            self.draw()

    def draw(self):
        if not self.row:
            return
        p = self.row
        t = self.slider.value()/1000
        pix = self.source
        details = []
        if self.segments and not self.draft:
            box = frame_at(self.segments, t, pix.width(), pix.height(), self.aspect)
            x, y, r, b = box_pixels(box, (pix.width(), pix.height()))
            pix = pix.copy(x, y, r-x, b-y)
            details.append(f"{t:.2f}s / {self.slider.maximum()/1000:g}s")
            details.append(f"{len(self.segments)} 段")
            details.extend(f"{e['time']:.2f}s {e['label']}" for e in self.events)
        elif not self.draft:
            details.append("原图 · 暂无匹配的编排")
        if pix.isNull():
            self.screen.setText("图片无法读取")
        else:
            self.screen.setPixmap(pix.scaled(self.screen.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation))
        self.timing.setText("    ·    ".join(details))
        self.timing.setVisible(bool(details))
        text = p.get("text") or ""
        if self.cues and not self.draft:
            text = next((cue["text"] for cue in self.cues if cue["start"] <= t < cue["end"]), "")
        self.caption.setText(text)
        self.caption.setToolTip(p.get("text") or "")


def start_direction(board, *, draft=False):
    if not board.project or board.has_running_task() or not board.flush_pending_save():
        return
    if not any(Path(p.get("image_path") or "").is_file() for p in board.project["panels"]):
        QMessageBox.information(board, "暂无素材", "请先截取或导入分镜图片。")
        return
    dlg = DirectionOptions(board, draft)
    if not dlg.exec():
        dlg.deleteLater()
        return
    settings = dlg.settings()
    scope = dlg.scope.currentData()
    dlg.deleteLater()
    progress = _Progress(board, settings, scope)
    board._worker = worker = progress.worker
    try:
        worker.start()
        progress.exec()
        worker.wait()
    finally:
        board._worker = None
        progress.deleteLater()
    if progress.cancelled:
        if worker.result:
            worker.result.discard()
        return
    if worker.error:
        QMessageBox.warning(board, "分镜分析未完成", worker.error)
        return
    result = worker.result
    if not result:
        return
    original = board.project
    saved = False
    try:
        preview = DirectionReview(board, result.project, settings["aspect"], result, draft)
        accepted = preview.exec()
        preview.deleteLater()
        if not accepted:
            return
        board.project = result.project
        board._save_project("AI 初稿与选图" if draft else "智能编排分镜")
        saved = True
        board._rebuild_rows()
        board.status_message.emit(f"已应用 {len(result.ids)} 镜，可撤销本次修改")
    except (OSError, ValueError) as exc:
        QMessageBox.critical(board, "保存编排失败", str(exc))
    finally:
        if not saved:
            board.project = original
            result.discard()
