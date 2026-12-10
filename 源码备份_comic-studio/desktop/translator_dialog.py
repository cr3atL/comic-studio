from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QPlainTextEdit,
    QDialogButtonBox,
    QFrame,
    QScrollArea,
    QSizePolicy,
    QWidget,
)

from desktop.tool_dialog_theme import ToolCheckBox, ToolComboBox, apply_tool_theme, set_state
from engines.manhwa_translator import (
    ENGINE_PRESETS,
    SOURCE_LANGUAGES,
    default_translator_config,
    ensure_local_ollama_running,
    get_preset_by_id,
    list_local_ollama_models,
    make_korean_test_image,
    translate_manhwa_image,
)


class _TestTranslateWorker(QThread):
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = dict(cfg)

    def run(self):
        try:
            test_img = make_korean_test_image()
            res = translate_manhwa_image(test_img, self.cfg)
            self.finished_ok.emit(res)
        except Exception as e:
            self.failed.emit(str(e))


# Keep presentation copy separate from the saved engine IDs and endpoint defaults.
_PRESET_COPY = {
    "local_fast": ("本地 OCR + Ollama", "安装 Ollama 后，运行 ollama pull {model} 下载默认模型。"),
    "ollama_local": ("Ollama 视觉模型", "由本机模型识别整张图片。请先用 ollama pull 下载视觉模型。"),
    "zhipu_free": ("智谱 GLM-4V-Flash", "在 open.bigmodel.cn 获取 API Key。"),
    "dashscope_qwen": ("阿里云通义千问 Qwen-VL", "在 bailian.console.aliyun.com 获取 API Key。"),
    "siliconflow_qwen": ("硅基流动 Qwen2.5-VL", "在 cloud.siliconflow.cn 获取 API Key。"),
    "doubao_vision": ("火山方舟豆包视觉", "在火山方舟创建推理接入点，将接入点或模型 ID 填入模型栏。"),
    "gemini_native": ("Google Gemini", "在 aistudio.google.com 获取 Gemini API Key。"),
    "custom_openai": ("自定义 OpenAI 兼容接口", "接口须支持通过 /v1/chat/completions 发送图片。"),
}
_LANG_NAMES = {"auto": "自动识别（韩语、日语、英语）", "ko": "韩语", "en": "英语", "ja": "日语"}


class TranslatorSettingsDialog(QDialog):
    def __init__(self, current_cfg, parent=None):
        super().__init__(parent)
        self.cfg = {**default_translator_config(), **(current_cfg or {})}
        self._test_worker = None
        self.setWindowTitle("翻译设置")
        apply_tool_theme(self, 596, 568)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(12)
        self.scroll = QScrollArea()
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.setWidgetResizable(True)
        body = QWidget()
        body.setObjectName("toolBody")
        content = QVBoxLayout(body)
        content.setContentsMargins(2, 2, 6, 2)
        content.setSpacing(12)
        self.scroll.setWidget(body)
        root.addWidget(self.scroll, 1)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(8)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        content.addLayout(form)

        self.cmb_preset = ToolComboBox()
        for p in ENGINE_PRESETS:
            name, _ = _PRESET_COPY.get(p["id"], (p["name"], p["hint"]))
            self.cmb_preset.addItem(name, p["id"])
        self.cmb_preset.setCurrentIndex(max(0, self.cmb_preset.findData(self.cfg["preset_id"])))
        form.addRow("翻译引擎", self.cmb_preset)
        self.lbl_hint = QLabel()
        self.lbl_hint.setObjectName("muted")
        self.lbl_hint.setWordWrap(True)
        form.addRow("", self.lbl_hint)

        self.edit_url = QLineEdit(self.cfg.get("base_url") or "")
        self.edit_url.setPlaceholderText("填写完整的接口地址")
        form.addRow("接口地址", self.edit_url)

        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        self.edit_key = QLineEdit(self.cfg.get("api_key") or "")
        self.edit_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_key.setAccessibleName("API Key")
        self.btn_eye = QPushButton("显示")
        self.btn_eye.setCheckable(True)
        self.btn_eye.toggled.connect(self._toggle_key)
        key_row.addWidget(self.edit_key, 1)
        key_row.addWidget(self.btn_eye)
        form.addRow("API Key", key_row)

        model_row = QHBoxLayout()
        model_row.setSpacing(6)
        self.cmb_model = ToolComboBox()
        self.cmb_model.setEditable(True)
        self.cmb_model.setAccessibleName("模型")
        self.cmb_model.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.cmb_model.currentTextChanged.connect(self.cmb_model.setToolTip)
        self.btn_detect_ollama = QPushButton("检测本机模型")
        self.btn_detect_ollama.clicked.connect(self._detect_ollama)
        model_row.addWidget(self.cmb_model, 1)
        model_row.addWidget(self.btn_detect_ollama)
        form.addRow("模型", model_row)

        self.cmb_lang = ToolComboBox()
        for code, label in SOURCE_LANGUAGES:
            self.cmb_lang.addItem(_LANG_NAMES.get(code, label), code)
        self.cmb_lang.setCurrentIndex(max(0, self.cmb_lang.findData(self.cfg["source_lang"])))
        form.addRow("原文语言", self.cmb_lang)

        self.chk_auto_scroll = ToolCheckBox("看翻开启时，滚动停止后自动翻译")
        self.chk_auto_scroll.setChecked(bool(self.cfg["auto_translate_on_scroll"]))
        self.chk_hide_on_cap = ToolCheckBox("F2、F3 和整话截图时隐藏译文")
        self.chk_hide_on_cap.setChecked(bool(self.cfg["hide_overlay_on_capture"]))
        form.addRow("采集行为", self.chk_auto_scroll)
        form.addRow("", self.chk_hide_on_cap)

        self.txt_glossary = QPlainTextEdit(self.cfg.get("glossary") or "")
        self.txt_glossary.setFixedHeight(68)
        self.txt_glossary.setTabChangesFocus(True)
        self.txt_glossary.setPlaceholderText("每行一条，格式为 原文=译文\n例如 진우=程肖宇")
        form.addRow("固定词表", self.txt_glossary)

        test_box = QFrame()
        test_box.setObjectName("testPanel")
        t_lay = QVBoxLayout(test_box)
        t_lay.setContentsMargins(10, 8, 10, 8)
        test_row = QHBoxLayout()
        self.btn_test = QPushButton("测试连接")
        self.btn_test.clicked.connect(self._run_live_test)
        test_row.addWidget(self.btn_test)
        note = QLabel("使用韩文双气泡样图测试识别和翻译。")
        note.setObjectName("muted")
        note.setWordWrap(True)
        test_row.addWidget(note, 1)
        t_lay.addLayout(test_row)

        self.lbl_test_out = QPlainTextEdit()
        self.lbl_test_out.setAccessibleName("检测结果")
        self.lbl_test_out.setReadOnly(True)
        self.lbl_test_out.setTabChangesFocus(True)
        self.lbl_test_out.setFixedHeight(82)
        self.lbl_test_out.hide()
        t_lay.addWidget(self.lbl_test_out)
        content.addStretch()
        root.addWidget(test_box)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        save = btns.button(QDialogButtonBox.StandardButton.Ok)
        save.setObjectName("primary")
        save.setText("保存设置")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)
        self._toggle_key(False)
        self._sync_preset_ui(self.cfg.get("model"))
        self.cmb_preset.currentIndexChanged.connect(self._on_preset_changed)
        self.cmb_preset.setFocus()

    def _toggle_key(self, visible):
        self.edit_key.setEchoMode(QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
        self.btn_eye.setText("隐藏" if visible else "显示")
        name = self.btn_eye.text() + " API Key"
        self.btn_eye.setAccessibleName(name)
        self.btn_eye.setToolTip(name)

    def _on_preset_changed(self):
        preset = get_preset_by_id(self.cmb_preset.currentData())
        self.edit_url.setText(preset["base_url"])
        self.lbl_test_out.hide()
        self._sync_preset_ui()

    def _sync_preset_ui(self, current_model=None):
        preset = get_preset_by_id(self.cmb_preset.currentData())
        self.cmb_model.clear()
        self.cmb_model.addItem(preset["model"])
        if preset["id"] in ("local_fast", "ollama_local"):
            for extra in ("qwen3-vl:4b-instruct", "qwen2.5vl:7b", "qwen2.5:7b", "qwen2.5vl:3b"):
                if extra != preset["model"]:
                    self.cmb_model.addItem(extra)
        elif preset["id"] == "dashscope_qwen":
            for extra in ("qwen2.5-vl-72b-instruct", "qwen2.5-vl-7b-instruct", "qwen-vl-plus"):
                self.cmb_model.addItem(extra)
        elif preset["id"] == "zhipu_free":
            for extra in ("glm-4.6v-flash", "glm-4v-plus"):
                self.cmb_model.addItem(extra)
        elif preset["id"] == "siliconflow_qwen":
            for extra in ("Qwen/Qwen2.5-VL-7B-Instruct", "Pro/Qwen/Qwen2.5-VL-7B-Instruct"):
                self.cmb_model.addItem(extra)
        if current_model and self.cmb_model.findText(current_model) == -1:
            self.cmb_model.insertItem(0, current_model)
        self.cmb_model.setCurrentText(current_model or preset["model"])
        _, hint = _PRESET_COPY.get(preset["id"], (preset["name"], preset["hint"]))
        self.lbl_hint.setText(hint.replace("{model}", preset["model"]))
        is_ollama = preset["kind"] in ("ollama", "local_fast")
        self.edit_key.setEnabled(not is_ollama)
        self.btn_eye.setChecked(False)
        self.btn_eye.setEnabled(not is_ollama)
        self.btn_detect_ollama.setVisible(is_ollama)
        if is_ollama:
            self.edit_key.setPlaceholderText("本机模式无需 API Key")
        else:
            self.edit_key.setPlaceholderText("填写服务商的 API Key，保存在本地数据目录")

    def _detect_ollama(self):
        url = self.edit_url.text().strip()
        ensure_local_ollama_running(url)
        ok, models, err = list_local_ollama_models(url)
        if not ok:
            self._show_result("error", f"无法连接 Ollama。请确认服务已启动，并检查接口地址。\n{err}")
            return

        if not models:
            model = get_preset_by_id(self.cmb_preset.currentData())["model"]
            self._show_result("warning", f"Ollama 已连接，尚无可用模型。请运行 ollama pull {model}。")
            return

        self.cmb_model.clear()
        # 优先把含 vl / vision 的视觉模型排在前面
        sorted_models = sorted(models, key=lambda n: (0 if any(k in n.lower() for k in ("vl", "vision", "llava", "minicpm")) else 1, n))
        for m in sorted_models:
            self.cmb_model.addItem(m)
        self.cmb_model.setCurrentIndex(0)
        self._show_result("success", f"检测到 {len(models)} 个本机模型，已选中 {sorted_models[0]}。")

    def build_config(self):
        preset = get_preset_by_id(self.cmb_preset.currentData())
        out = dict(self.cfg)
        out.update(
            {
                "preset_id": preset["id"],
                "kind": preset["kind"],
                "base_url": self.edit_url.text().strip(),
                "model": self.cmb_model.currentText().strip(),
                "api_key": self.edit_key.text().strip(),
                "source_lang": self.cmb_lang.currentData() or "ko",
                "glossary": self.txt_glossary.toPlainText().strip(),
                "auto_translate_on_scroll": self.chk_auto_scroll.isChecked(),
                "hide_overlay_on_capture": self.chk_hide_on_cap.isChecked(),
            }
        )
        return out

    def _run_live_test(self):
        if self._test_worker is not None and self._test_worker.isRunning():
            return
        cfg = self.build_config()
        self.btn_test.setEnabled(False)
        self._show_result("", "正在发送测试图…")
        self._test_worker = _TestTranslateWorker(cfg)
        self._test_worker.finished_ok.connect(self._on_test_ok)
        self._test_worker.failed.connect(self._on_test_fail)
        self._test_worker.start()

    def _show_result(self, state, message):
        set_state(self.lbl_test_out, "state", state)
        self.lbl_test_out.setPlainText(message)
        self.lbl_test_out.show()

    def _on_test_ok(self, res):
        self.btn_test.setEnabled(True)
        bubbles = res.get("bubbles") or []
        sec = res.get("elapsed_sec", 0)
        if not bubbles:
            self._show_result("warning", f"已连接，耗时 {sec} 秒。未识别到气泡，请确认模型支持图片识别。")
            return
        lines = [f"测试通过，耗时 {sec} 秒，已翻译 {len(bubbles)} 个气泡。"]
        for i, b in enumerate(bubbles[:4], 1):
            src = b.get("src") or ""
            zh = b.get("zh") or ""
            lines.append(f"{i}. [{b['left']},{b['top']} → {b['right']},{b['bottom']}] {src} → {zh}")
        self._show_result("success", "\n".join(lines))

    def _on_test_fail(self, err):
        self.btn_test.setEnabled(True)
        self._show_result("error", f"测试失败\n{err}")
