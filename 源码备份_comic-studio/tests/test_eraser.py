"""Exercise the desktop eraser with a movable, minimal portable installation."""
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageDraw
from PyQt6.QtCore import QPoint
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import config
from desktop.ai_workers import run_inpaint
from desktop.eraser_dialog import EraserDialog


class EraserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="换盘 擦除-")))
        self.settings = self.root / "settings.json"
        self.source = self.root / "分镜 原图.png"
        self.result = self.root / "修补.png"
        self.worker = self.root / config.LAMA_FILES["lama_worker_exe"]
        self.model = self.root / config.LAMA_FILES["lama_model_path"]
        self.enterContext(patch.multiple(config, IS_FROZEN=True, BASE_DIR=str(self.root),
                                        DEFAULT_DATA_DIR=str(self.root / "data"),
                                        SETTINGS_FILE=str(self.settings)))
        self.set_tools("旧位置/worker.exe", "旧位置/missing.pt")
        image = Image.new("RGB", (160, 120), "white")
        ImageDraw.Draw(image).rectangle((75, 55, 85, 65), fill="black")
        image.save(self.source)
        mask = Image.new("L", image.size, 0)
        ImageDraw.Draw(mask).rectangle((70, 50, 90, 70), fill=255)
        buf = io.BytesIO()
        mask.save(buf, format="PNG")
        self.mask = buf.getvalue()

    def set_tools(self, worker, model):
        self.settings.write_text(json.dumps({"lama_worker_exe": worker, "lama_model_path": model,
                                             "data_dir": str(self.root / "data")}), encoding="utf-8")

    @staticmethod
    def install(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".pt":
            with zipfile.ZipFile(path, "w") as model:
                model.writestr("big-lama/constants.pkl", b"test")
                model.writestr("big-lama/data.pkl", b"test")
            return
        if path.name == "lama_worker.exe":
            for name in ("base_library.zip", "python38.dll", "torch/lib/torch_cpu.dll", "cv2/cv2.pyd"):
                file = path.parent / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
        path.write_bytes(b"MZplaceholder")

    def assert_repaired(self, path):
        with Image.open(path) as im:
            self.assertEqual(im.size, (160, 120))
            self.assertGreater(im.getpixel((80, 60))[0], 220)
            self.assertEqual(im.getpixel((10, 10)), (255, 255, 255))

    def test_fast_needs_no_config_process_or_system_temp(self):
        with patch("desktop.ai_workers.load_settings", side_effect=AssertionError), \
             patch("subprocess.run", side_effect=AssertionError), \
             patch("tempfile.mkstemp", side_effect=AssertionError):
            self.assertEqual(run_inpaint(self.source, self.mask, self.result, "fast"), "fast")
        self.assert_repaired(self.result)

    def test_moved_or_partial_install_never_starts_missing_backend(self):
        for has_worker, has_model in ((False, False), (False, True), (True, False)):
            with self.subTest(worker=has_worker, model=has_model):
                self.worker.unlink(missing_ok=True)
                self.model.unlink(missing_ok=True)
                if has_worker:
                    self.install(self.worker)
                if has_model:
                    self.install(self.model)
                self.assertFalse(config.get_tool_status()["lama_ready"])
                self.result.unlink(missing_ok=True)
                with patch("subprocess.run", side_effect=AssertionError), self.assertLogs("comicstudio", "WARNING"):
                    self.assertEqual(run_inpaint(self.source, self.mask, self.result), "fast")
                self.assert_repaired(self.result)
        self.install(self.model)
        self.assertTrue(config.get_tool_status()["lama_ready"])
        self.assertEqual(config.lama_command(config.load_settings()), [str(self.worker)])
        self.assertEqual(config.load_settings()["lama_model_path"], str(self.model))

    def test_relative_settings_use_program_directory_and_bundled_files_win(self):
        worker = self.root / "自定义" / "worker.exe"
        model = self.root / "自定义" / "demo.pt"
        self.install(worker)
        self.install(model)
        self.set_tools("自定义/worker.exe", "自定义/demo.pt")
        cfg = config.load_settings()
        self.assertEqual(config.lama_command(cfg), [str(worker)])
        self.assertEqual(cfg["lama_model_path"], str(model))
        self.install(self.worker)
        self.install(self.model)
        self.assertEqual(config.lama_command(config.load_settings()), [str(self.worker)])

    def test_incomplete_model_or_worker_does_not_launch(self):
        self.install(self.worker)
        self.install(self.model)
        (self.worker.parent / "python38.dll").unlink()
        self.assertFalse(config.get_tool_status()["lama_ready"])
        self.install(self.worker)
        if os.name == "nt":
            self.worker.write_bytes(b"invalid")
            self.assertFalse(config.get_tool_status()["lama_ready"])
            self.install(self.worker)
        self.model.write_bytes(b"partial torchscript")
        self.assertFalse(config.get_tool_status()["lama_ready"])

    def test_non_ascii_model_uses_local_alias_even_across_volumes(self):
        model = self.root / "修补 模型.pt"
        self.install(model)
        self.install(self.worker)
        self.set_tools(str(self.worker), model.name)

        def worker(args, **kwargs):
            self.assertTrue(args[-2].isascii())
            self.assertEqual((Path(kwargs["cwd"]) / args[-2]).read_bytes(), model.read_bytes())
            Image.new("RGB", (160, 120), "white").save(args[3])
            return subprocess.CompletedProcess(args, 0)

        with patch("os.link", side_effect=OSError("different volume")), patch("subprocess.run", side_effect=worker):
            self.assertEqual(run_inpaint(self.source, self.mask, self.result), "lama")
        self.assertTrue(model.exists())
        self.assertFalse(list(self.root.glob("lm-*")))

    def test_worker_failure_timeout_and_invalid_output_retry_from_original(self):
        self.install(self.worker)
        self.install(self.model)
        original = self.source.read_bytes()

        def broken_output(args, **kwargs):
            self.assertEqual(kwargs["cwd"], str(self.model.parent))
            self.assertEqual(args[-2:], ["big-lama.pt", "lama"])
            self.assertEqual(Path(args[2]).read_bytes(), self.mask)
            Path(args[3]).write_bytes(b"bad image")
            return subprocess.CompletedProcess(args, 0)

        for error in (FileNotFoundError("missing DLL"), subprocess.TimeoutExpired("worker", 180),
                      lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "error"),
                      lambda *a, **kw: subprocess.CompletedProcess([], 0, "", ""), broken_output):
            with self.subTest(error=error), patch("subprocess.run", side_effect=error) as run, \
                 self.assertLogs("comicstudio", "WARNING"):
                self.result.unlink(missing_ok=True)
                self.assertEqual(run_inpaint(self.source, self.mask, self.result), "fast")
                run.assert_called_once()
                self.assert_repaired(self.result)
                self.assertEqual(self.source.read_bytes(), original)
                self.assertFalse(list(self.root.glob("lm-*")))

    def test_missing_source_is_reported_before_launch(self):
        self.source.unlink()
        with patch("subprocess.run", side_effect=AssertionError), self.assertRaisesRegex(FileNotFoundError, "分镜 原图"):
            run_inpaint(self.source, self.mask, self.result)
        self.assertFalse(self.result.exists())

    def test_dialog_selects_fast_without_components(self):
        dialog = EraserDialog(str(self.source))
        self.addCleanup(dialog.reject)
        self.assertEqual(dialog.cmb_engine.currentData(), "fast")
        self.assertFalse(dialog.cmb_engine.model().item(0).isEnabled())

    def test_component_disappears_during_edit_undo_and_save(self):
        self.install(self.worker)
        self.install(self.model)
        dialog = EraserDialog(str(self.source))
        self.assertEqual(dialog.cmb_engine.currentData(), "lama")
        self.model.unlink()
        dialog.canvas.strokes = [(28, [QPoint(80, 60)])]
        with patch("subprocess.run", side_effect=AssertionError), self.assertLogs("comicstudio", "WARNING"):
            dialog.btn_run.click()
            self.assertTrue(dialog._thread.wait(5000))
            QTest.qWait(10)
        self.assertFalse(dialog._busy)
        self.assertEqual(dialog.cmb_engine.currentData(), "fast")
        self.assertIn("OpenCV", dialog.lbl_status.text())
        dialog.canvas.history.undo()
        self.assertTrue(dialog.canvas.strokes)
        self.assertEqual(dialog.canvas.image_path, str(self.source))
        dialog.canvas.history.redo()
        dialog.accept()
        self.assertTrue(dialog.applied)
        self.assert_repaired(self.source)
        self.assertFalse(list(self.root.glob(".erase-*")))
