from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QLabel,
    QLineEdit,
    QComboBox,
    QPushButton,
    QCheckBox,
    QPlainTextEdit,
    QDialogButtonBox,
    QFrame,
    QMessageBox,
)

from engines.manhwa_translator import (
    ENGINE_PRESETS,
    SOURCE_LANGUAGES,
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


class TranslatorSettingsDialog(QDialog):
    """🌐 漫创看翻 · 高精度生肉翻译引擎设置与实时精度自测弹窗"""

    def __init__(self, current_cfg, parent=None):
        super().__init__(parent)
        self.cfg = dict(current_cfg or {})
        self._test_worker = None
        self.setWindowTitle("🌐 漫创看翻 · 高精度韩漫翻译引擎设置")
        self.resize(620, 620)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        banner = QLabel(
            "⚡ 默认启用「本地 C++ PP-OCRv4 气泡秒定位 + 本机 RTX 独显 Ollama 纯文本并发」极速引擎：\n"
            "单屏仅需 0.5~0.9 秒、整话 10~20 秒，0 元离线无限翻；也可随时切回视觉大模型直译或云端接口。"
        )
        banner.setWordWrap(True)
        banner.setStyleSheet(
            "background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0;border-radius:6px;padding:8px 10px;font-size:12px;"
        )
        root.addWidget(banner)

        form = QFormLayout()
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        # 1. 引擎预设选择
        self.cmb_preset = QComboBox()
        for p in ENGINE_PRESETS:
            self.cmb_preset.addItem(p["name"], p["id"])
        pidx = self.cmb_preset.findData(self.cfg.get("preset_id", "zhipu_free"))
        self.cmb_preset.setCurrentIndex(pidx if pidx >= 0 else 0)
        self.cmb_preset.currentIndexChanged.connect(self._on_preset_changed)
        form.addRow("翻译引擎：", self.cmb_preset)

        self.lbl_hint = QLabel("")
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet(
            "background:#f0f9ff;color:#0369a1;border:1px solid #bae6fd;border-radius:4px;padding:6px 8px;font-size:11.5px;"
        )
        form.addRow("", self.lbl_hint)

        # 2. 接口地址
        self.edit_url = QLineEdit(self.cfg.get("base_url") or "")
        self.edit_url.setPlaceholderText("例如：https://open.bigmodel.cn/api/paas/v4/chat/completions")
        form.addRow("接口地址：", self.edit_url)

        # 3. API Key（本机 Ollama 模式无需填写）
        key_row = QHBoxLayout()
        key_row.setSpacing(4)
        self.edit_key = QLineEdit(self.cfg.get("api_key") or "")
        self.edit_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_key.setPlaceholderText("填写对应平台 API Key（仅保存在本地 data 目录，绝不上传）")
        self.btn_eye = QPushButton("👁")
        self.btn_eye.setFixedWidth(34)
        self.btn_eye.setCheckable(True)
        self.btn_eye.toggled.connect(
            lambda on: self.edit_key.setEchoMode(
                QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password
            )
        )
        key_row.addWidget(self.edit_key, 1)
        key_row.addWidget(self.btn_eye)
        form.addRow("API Key：", key_row)

        # 4. 模型名称 + 本机 Ollama 检测按钮
        model_row = QHBoxLayout()
        model_row.setSpacing(4)
        self.cmb_model = QComboBox()
        self.cmb_model.setEditable(True)
        self.cmb_model.setCurrentText(self.cfg.get("model") or "")
        self.btn_detect_ollama = QPushButton("🔍 检测本机 Ollama 模型")
        self.btn_detect_ollama.setStyleSheet(
            "QPushButton{background:#f1f5f9;border:1px solid #cbd5e1;border-radius:4px;padding:4px 8px;font-size:11.5px;}"
            "QPushButton:hover{background:#e0f2fe;border-color:#38bdf8;}"
        )
        self.btn_detect_ollama.clicked.connect(self._detect_ollama)
        model_row.addWidget(self.cmb_model, 1)
        model_row.addWidget(self.btn_detect_ollama)
        form.addRow("视觉模型：", model_row)

        # 5. 漫画源语言
        self.cmb_lang = QComboBox()
        for code, label in SOURCE_LANGUAGES:
            self.cmb_lang.addItem(label, code)
        lidx = self.cmb_lang.findData(self.cfg.get("source_lang", "ko"))
        self.cmb_lang.setCurrentIndex(lidx if lidx >= 0 else 0)
        form.addRow("生肉语言：", self.cmb_lang)

        # 6. 行为开关
        self.chk_auto_scroll = QCheckBox("开启「🌐 看翻」后，滚屏停顿时自动翻译新画面（与看翻插件体验一致）")
        self.chk_auto_scroll.setChecked(bool(self.cfg.get("auto_translate_on_scroll", True)))
        form.addRow("滚屏自动译：", self.chk_auto_scroll)

        self.chk_hide_on_cap = QCheckBox("按 F2 / F3 / 滚屏切整话 截图时自动瞬间隐藏译文，只截干净生肉原图")
        self.chk_hide_on_cap.setChecked(bool(self.cfg.get("hide_overlay_on_capture", True)))
        form.addRow("干净截原图：", self.chk_hide_on_cap)

        # 7. 固定人名与专有名词表
        self.txt_glossary = QPlainTextEdit(self.cfg.get("glossary") or "")
        self.txt_glossary.setFixedHeight(78)
        self.txt_glossary.setPlaceholderText(
            "可选：填写本漫画固定人名/招式词表（每行一条），彻底杜绝前后人名翻偏：\n"
            "진우=程肖宇\n헌터=猎人\n각성자=觉醒者"
        )
        form.addRow("固定人名词表：", self.txt_glossary)

        root.addLayout(form)

        # 8. 一键精度实测区
        test_box = QFrame()
        test_box.setStyleSheet("QFrame{background:#f8fafc;border:1px solid #cbd5e1;border-radius:6px;}")
        t_lay = QVBoxLayout(test_box)
        t_lay.setContentsMargins(10, 8, 10, 8)
        t_lay.setSpacing(6)

        t_top = QHBoxLayout()
        self.btn_test = QPushButton("🧪 一键测试连接与韩漫翻译精度")
        self.btn_test.setStyleSheet(
            "QPushButton{background:#0ea5e9;color:#fff;font-weight:bold;border:none;border-radius:5px;padding:6px 14px;}"
            "QPushButton:hover{background:#0284c7;}"
        )
        self.btn_test.clicked.connect(self._run_live_test)
        t_lbl = QLabel("发送标准双气泡韩漫生肉测试图，立即验证连通性、耗时与翻译准确度")
        t_lbl.setStyleSheet("color:#64748b;font-size:11px;border:none;")
        t_top.addWidget(self.btn_test)
        t_top.addWidget(t_lbl, 1)
        t_lay.addLayout(t_top)

        self.lbl_test_out = QLabel("尚未测试。配置好云端 Key 或本机 Ollama 后，点击上方按钮即可实测。")
        self.lbl_test_out.setWordWrap(True)
        self.lbl_test_out.setStyleSheet("color:#334155;font-size:11.5px;border:none;")
        t_lay.addWidget(self.lbl_test_out)
        root.addWidget(test_box)

        # 底部确认栏
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("💾 保存设置")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        self._sync_preset_ui(initial=True)

    def _on_preset_changed(self):
        preset = get_preset_by_id(self.cmb_preset.currentData())
        self.edit_url.setText(preset["base_url"])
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
        self.cmb_model.setCurrentText(preset["model"])
        self._sync_preset_ui(initial=False)

    def _sync_preset_ui(self, initial=False):
        preset = get_preset_by_id(self.cmb_preset.currentData())
        self.lbl_hint.setText(preset["hint"])
        is_ollama = preset["kind"] in ("ollama", "local_fast")
        self.edit_key.setEnabled(not is_ollama)
        self.btn_detect_ollama.setVisible(is_ollama)
        if is_ollama:
            self.edit_key.setPlaceholderText("本机 Ollama 离线模式无需填写 API Key")
        else:
            self.edit_key.setPlaceholderText("填写对应平台 API Key（仅保存在本地 data 目录，绝不上传）")
        if initial and self.cmb_model.count() == 0:
            cur_m = self.cfg.get("model") or preset["model"]
            self.cmb_model.addItem(cur_m)
            if preset["model"] != cur_m:
                self.cmb_model.addItem(preset["model"])
            self.cmb_model.setCurrentText(cur_m)

    def _detect_ollama(self):
        url = self.edit_url.text().strip()
        ensure_local_ollama_running(url)
        ok, models, err = list_local_ollama_models(url)
        if not ok:
            QMessageBox.information(
                self,
                "未检测到本机 Ollama 服务",
                "本机尚未启动或安装 Ollama（127.0.0.1:11434 无响应）。\n\n"
                "想用你的 RTX 5060 Ti (8GB 显存) 0 元离线高精度翻译韩漫，只需 2 步：\n"
                "1. 打开官网 https://ollama.com 下载安装 Windows 版 Ollama；\n"
                "2. 安装后打开命令提示符执行：ollama run qwen2.5vl:7b\n"
                "等模型下好后，回到这里点「检测本机 Ollama 模型」即可直接选用！\n\n"
                f"（如果暂时不想装 Ollama，可以直接在上方选「智谱清言 GLM-4V-Flash」或「通义千问 Qwen-VL」，填个 Key 立刻开用）\n"
                f"底层状态：{err}",
            )
            return

        if not models:
            QMessageBox.information(
                self,
                "Ollama 已运行但未下载视觉模型",
                "检测到 Ollama 服务正常运行，但还没有安装视觉模型。\n"
                "请在命令行执行：ollama run qwen2.5vl:7b（约 6GB，完美适配 8GB 显存）",
            )
            return

        self.cmb_model.clear()
        # 优先把含 vl / vision 的视觉模型排在前面
        sorted_models = sorted(models, key=lambda n: (0 if any(k in n.lower() for k in ("vl", "vision", "llava", "minicpm")) else 1, n))
        for m in sorted_models:
            self.cmb_model.addItem(m)
        self.cmb_model.setCurrentIndex(0)
        self.lbl_test_out.setText(f"✅ 检测到 {len(models)} 个本机 Ollama 模型，已自动优选：{sorted_models[0]}")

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
        self.lbl_test_out.setStyleSheet("color:#0369a1;font-size:11.5px;border:none;")
        self.lbl_test_out.setText("⏳ 正在向模型发送韩漫测试图（2 个韩文气泡），请稍候...")

        self._test_worker = _TestTranslateWorker(cfg)
        self._test_worker.finished_ok.connect(self._on_test_ok)
        self._test_worker.failed.connect(self._on_test_fail)
        self._test_worker.start()

    def _on_test_ok(self, res):
        self.btn_test.setEnabled(True)
        bubbles = res.get("bubbles") or []
        sec = res.get("elapsed_sec", 0)
        if not bubbles:
            self.lbl_test_out.setStyleSheet("color:#b45309;font-size:11.5px;border:none;")
            self.lbl_test_out.setText(f"⚠️ 连接成功（耗时 {sec}s），但未识别到测试图气泡，建议更换支持视觉定位的模型（如 Qwen-VL / Gemini / GLM-4V）。")
            return
        lines = [f"✅ 测试通过！耗时 {sec}s，识别并翻译 {len(bubbles)} 个韩漫气泡："]
        for i, b in enumerate(bubbles[:4], 1):
            src = b.get("src") or ""
            zh = b.get("zh") or ""
            lines.append(f"  {i}. [{b['left']},{b['top']}→{b['right']},{b['bottom']}] {src}  ➜  {zh}")
        self.lbl_test_out.setStyleSheet("color:#065f46;font-size:11.5px;border:none;")
        self.lbl_test_out.setText("\n".join(lines))

    def _on_test_fail(self, err):
        self.btn_test.setEnabled(True)
        self.lbl_test_out.setStyleSheet("color:#dc2626;font-size:11.5px;border:none;")
        self.lbl_test_out.setText(f"❌ 测试失败：{err}")
