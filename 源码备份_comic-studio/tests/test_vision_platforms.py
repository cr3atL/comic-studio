"""Offline protocol and dialog tests. Model identifiers come only from test doubles."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

from PyQt6.QtWidgets import QApplication, QWidget

from desktop.direction_dialog import DirectionOptions
from engines.antigravity_client import VisionError
from engines import codex_client as codex
from engines.vision_analysis import VisionSession
from engines.vision_models import list_models


_SERVER = r'''
import json, os, sys
from pathlib import Path
case = sys.argv[1]
def read(method):
    data = json.loads(sys.stdin.buffer.readline())
    assert data["method"] == method
    return data
def send(**event):
    print(json.dumps(event), flush=True)
def reply(req, **result):
    send(id=req["id"], result=result)
assert "COMICSTUDIO_READ_TOKEN" not in os.environ
assert not list(Path.cwd().iterdir())
reply(read("initialize"), serverInfo={})
read("initialized")
if case != "select":
    req = read("model/list")
    assert not req["params"]["includeHidden"]
    reply(req, data=[dict(model="hidden",hidden=True), dict(model="plain",inputModalities=["text"]),
                     dict(model="photo",displayName="Picture",inputModalities=["image"])], nextCursor="page2")
    req = read("model/list")
    assert req["params"]["cursor"] == "page2"
    reply(req,data=[dict(id="another",displayName="Second",isDefault=True,inputModalities=["image"])])
    if case=="list": sys.exit(0)
req = read("thread/start")
p = req["params"]
assert p["ephemeral"] and p["approvalPolicy"]=="never" and p["sandbox"]=="read-only"
assert Path(p["cwd"])==Path.cwd()
assert p["model"] == ("photo" if case=="select" else "another")
reply(req,thread=dict(id="private",ephemeral=True),model=p["model"])
req = read("turn/start")
assert req["params"]["threadId"]=="private"
text,img = req["params"]["input"]
assert text["text"]=="read"
assert img==dict(type="image",url="data:image/jpeg;base64,/9j/2Q==")
reply(req,turn=dict(id="one",status="inProgress"))
send(id=111,method="item/tool/requestUserInput",params={})
assert json.loads(sys.stdin.buffer.readline())["error"]["code"]==-32601
def message(tid,turn,phase,text):
    send(method="item/completed",params=dict(threadId=tid,turnId=turn,
        item=dict(type="agentMessage",phase=phase,text=text)))
message("private","one","final_answer",'{"ok":true}')
message("other","one","final_answer","wrong session")
message("private","two","final_answer","wrong turn")
message("private","one","commentary","private note")
turn=dict(id="one",status="completed")
if case=="fail":
    turn.update(status="failed",error=dict(message="private error",codexErrorInfo="modelNotFound"))
send(method="turn/completed",params=dict(threadId="private",turn=turn))
'''


class ProtocolTests(unittest.TestCase):
    @contextmanager
    def server(self, case):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder, "double.py")
            script.write_text(_SERVER, encoding="utf-8")
            with patch.object(codex, "find_codex", return_value=sys.executable), \
                 patch.object(codex, "_command", return_value=[sys.executable, "-B", str(script), case]), \
                 patch.dict(os.environ, COMICSTUDIO_READ_TOKEN="private"):
                yield

    def test_discover_cli_pagination_and_filter(self):
        with self.server("list"):
            self.assertEqual(list_models("codex"), [("photo", "Picture"), ("another", "Second")])

    def test_cli_default_and_explicit_id(self):
        for case, model in (("select", "photo"), ("default", "")):
            with self.subTest(case=case), self.server(case):
                result = codex.CodexClient(model, 8).request("read", [b"\xff\xd8\xff\xd9"])
                self.assertEqual(result, {"ok": True})

    def test_failed_turn_does_not_apply_partial_answer_or_leak_details(self):
        with self.server("fail"), self.assertRaisesRegex(codex.CodexError, "刷新") as exc:
            codex.CodexClient(timeout=8).request("read", [b"\xff\xd8\xff\xd9"])
        self.assertNotIn("private", str(exc.exception))

    def test_no_login_or_cancelled(self):
        with patch.object(codex, "find_codex", return_value=None):
            with self.assertRaisesRegex(VisionError, "未找到"):
                list_models("codex")
            with self.assertRaisesRegex(VisionError, "取消"):
                list_models("codex", cancelled=lambda: True)
            with self.assertRaisesRegex(VisionError, "超时"):
                list_models("codex", timeout=0)

    def test_agy_reads_cli_output_only(self):
        from engines import vision_models
        pipe = Mock()
        pipe.read_line.side_effect = [b"header\n", b"test-id\tTest (High)\n", b"other\tNew\n", None]
        pipe.process.wait.return_value = 0
        with patch.object(vision_models, "find_agy", return_value="fake"), \
                patch.object(vision_models, "cli_connection") as call:
            call.return_value.__enter__.return_value = pipe
            self.assertEqual(list_models("agy"), [("test-id", "Test (High)"), ("other", "New")])
            self.assertEqual(call.call_args.args[0], ["fake", "models"])
            pipe.read_line.side_effect = [None]
            with self.assertRaises(VisionError):
                list_models("agy")

    def test_agy_preserves_exact_model_and_effort_id(self):
        from engines.antigravity_client import _configure
        session = dict(configOptions=[dict(category="model", id="model", currentValue="family")],
                       models=dict(currentModelId="family-low",
                                   availableModels=[dict(modelId="family-high"), dict(modelId="family-low")]))
        pipe = Mock(session="one")
        _configure(pipe, session, "")
        _configure(pipe, session, "family-low")
        pipe.call.assert_not_called()
        _configure(pipe, session, "family-high")
        pipe.call.assert_called_once_with("session/set_model", sessionId="one", modelId="family-high")

    def test_cache_isolated_by_platform_and_model(self):
        with tempfile.TemporaryDirectory() as root:
            client = Mock()
            client.request.return_value = {"valid": True}
            for platform, model in [("agy", ""), ("codex", ""), ("codex", "photo"), ("agy", "")]:
                session = VisionSession(client, root, model, platform=platform)
                session.request("test", {}, [], lambda r: r)
            self.assertEqual(client.request.call_count, 3)
            self.assertEqual(session.hits, 1)


class PlatformDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def dialog(self, draft=False):
        board = QWidget()
        self.addCleanup(board.close)
        board.selected_panel_id = "row"
        board.project = {"panels": [{"id": "row", "image_path": __file__}]}
        d = DirectionOptions(board, draft=draft)
        self.addCleanup(d.close)
        return d

    def test_default_stale_results_and_refresh_failure(self):
        d = self.dialog(True)
        self.assertEqual(d.model.currentText(), "默认")
        self.assertFalse(d.model.isEditable())
        self.assertEqual(d.settings()["model"], "")
        previous = d._serial
        d.engine.setCurrentIndex(d.engine.findData("codex"))
        d._models_ready("agy", previous, [("old", "Old")], "")
        self.assertEqual(d.model.count(), 1)
        d._models_ready("codex", d._serial, [("from-cli", "New Name")], "")
        self.assertEqual(d.model.itemText(1), "New Name")
        d.model.setCurrentIndex(1)
        self.assertEqual(d.settings()["model"], "from-cli")
        d.engine.setCurrentIndex(0)
        self.assertEqual(d.settings()["model"], "")
        d.engine.setCurrentIndex(1)
        self.assertEqual(d.settings()["model"], "from-cli")
        d._models_ready("codex", d._serial, [], "读取失败")
        self.assertEqual((d.model.count(), d.model.currentText()), (1, "默认"))
        self.assertEqual(d.settings()["model"], "")

    def test_local_runs_without_cli_and_style_is_independent(self):
        d = self.dialog()
        self.assertFalse(d.settings()["ai"])
        self.assertTrue(d.model.isHidden())
        d.edit_style.setCurrentIndex(d.edit_style.findData("fusion"))
        self.assertTrue(d.settings()["boss_style"])
        self.assertEqual(d.settings()["fast_frame_density"], .05)
        d.engine.setCurrentIndex(d.engine.findData("codex"))
        self.assertFalse(d.model.isHidden())
        self.assertEqual(d.settings()["platform"], "codex")
        self.assertEqual(d.model.currentText(), "默认")
        d.edit_style.setCurrentIndex(0)
        self.assertFalse(d.settings()["boss_style"])
