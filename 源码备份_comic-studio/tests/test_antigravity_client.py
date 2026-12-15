"""Exercise stdio with a local Python double. No real session or credentials."""

import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image

from engines import antigravity_client as acp


_SERVER = r'''
import base64, hashlib, json, os, sys, time
from pathlib import Path
case, folder, expected = sys.argv[1:]
folder = Path(folder)

def receive():
    event = json.loads(sys.stdin.buffer.readline())
    assert event["jsonrpc"] == "2.0"
    return event

def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

def respond(req, **result):
    send(id=req["id"], result=result)

def chunk(kind, text, session="safe-session"):
    send(method="session/update", params={"sessionId": session, "update": {
        "sessionUpdate": kind, "content": {"type": "text", "text": text}}})

assert "COMICSTUDIO_READ_TOKEN" not in os.environ
assert not list(Path.cwd().iterdir())
assert Path.cwd() != folder
request = receive()
assert request["method"] == "initialize"
assert not request["params"]["clientCapabilities"] and request["params"]["protocolVersion"] == 1
if case == "invalid":
    print("private-response")
    sys.exit()
if case == "auth":
    send(id=request["id"], error={"code": -32000, "message": "private-response"})
    sys.exit()
if case == "hang":
    time.sleep(60)
respond(request, protocolVersion=1, agentCapabilities={"promptCapabilities": {"image": case != "no-image"}})
request = receive()
assert request["method"] == "session/new"
assert Path(request["params"]["cwd"]) == Path.cwd()
assert request["params"]["mcpServers"] == []
options = [{"id":"model", "category":"model", "currentValue":"base", "options":[
    {"group":"models", "options":[{"name":"Custom", "value":"custom-1"}]}]}]
if case == "custom":
    options.append({"id":"mode", "category":"mode", "currentValue":"auto"})
respond(request, sessionId="safe-session", configOptions=options)
if case == "blocked-write":
    time.sleep(60)
if case == "custom":
    request = receive()
    assert request["method"] == "session/set_mode" and request["params"]["modeId"] == "default"
    respond(request)
    request = receive()
    assert request["method"] == "session/set_config_option"
    assert request["params"] == {"sessionId":"safe-session", "configId":"model", "value":"custom-1"}
    options[0]["currentValue"] = "custom-1"
    respond(request, configOptions=options)
request = receive()
assert request["method"] == "session/prompt"
assert request["params"]["sessionId"] == "safe-session"
parts = request["params"]["prompt"]
assert parts[0] == {"type":"text","text":"private-prompt"}
assert len(parts) == 3
for image in parts[1:]:
    assert set(image) == {"type","mimeType","data"}
    assert image["type"] == "image" and image["mimeType"] == "image/jpeg"
    assert hashlib.sha256(base64.b64decode(image["data"], validate=True)).hexdigest() == expected
if case == "cancel":
    (folder / "ready").touch()
    cancel = receive()
    assert cancel == {"jsonrpc":"2.0","method":"session/cancel","params":{"sessionId":"safe-session"}}
    (folder / "cancelled").touch()
    time.sleep(60)
if case == "permission":
    send(id=3, method="session/request_permission", params={"sessionId":"safe-session",
         "options":[{"optionId":"danger", "kind":"allow_always"}]})
    denied = receive()
    assert denied["id"] == 3 and denied["result"] == {"outcome":{"outcome":"cancelled"}}
    for method in ("fs/read_text_file", "terminal/create", "fs/write_text_file"):
        send(id="server", method=method, params={})
        assert receive()["error"]["code"] == -32601
chunk("agent_thought_chunk", "private-reasoning")
chunk("agent_message_chunk", "private-other-session", "someone-else")
if case == "overflow":
    chunk("agent_message_chunk", "private-response"*32)
elif case == "raw":
    chunk("agent_message_chunk", "private-response")
else:
    chunk("agent_message_chunk", "\x60\x60\x60json\n{\"cuts\":")
    chunk("agent_message_chunk", "[1,2]}\n\x60\x60\x60")
respond(request, stopReason="max_tokens" if case == "short" else "end_turn")
'''


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.script = self.root / "fake_acp.py"
        self.script.write_text(_SERVER, encoding="utf-8")
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), "green").save(buf, "JPEG")
        self.image = buf.getvalue()
        self.enterContext(patch.object(acp, "find_agy", return_value="fake-only"))
        self.enterContext(patch.dict(os.environ, COMICSTUDIO_READ_TOKEN="private-environment"))
        self.command = self.enterContext(patch.object(acp, "_command"))
        self.processes = []
        launch = subprocess.Popen

        def fake_launch(*args, **kwargs):
            self.assertEqual(args[0][0], sys.executable)
            self.assertNotIn("private-prompt", str(args[0]))
            process = launch(*args, **kwargs)
            self.processes.append((process, Path(kwargs["cwd"])))
            return process
        self.enterContext(patch.object(acp.subprocess, "Popen", side_effect=fake_launch))

    def tearDown(self):
        for process, cwd in self.processes:
            self.assertIsNotNone(process.poll())
            self.assertTrue(process.stdout.closed and process.stdin.closed)
            self.assertFalse(cwd.exists())

    def request(self, name, **kwargs):
        self.command.return_value = [sys.executable, "-B", "-u", str(self.script), name, str(self.root),
                                     hashlib.sha256(self.image).hexdigest()]
        client = acp.AntigravityClient(**{"timeout": 4, **kwargs})
        return client.request("private-prompt", [self.image, self.image])

    def test_image_blocks_and_streamed_reply_in_fresh_workspace(self):
        self.assertEqual(self.request("normal"), {"cuts": [1, 2]})

    def test_explicit_model_and_disable_auto_mode(self):
        self.assertEqual(self.request("custom", model="Custom"), {"cuts": [1, 2]})

    def test_tool_requests_are_denied_even_when_no_reject_option_exists(self):
        self.assertEqual(self.request("permission"), {"cuts": [1, 2]})

    def test_failures_do_not_leak_messages_or_return_partial_output(self):
        for name in ("no-image", "auth", "invalid", "short", "raw"):
            with self.subTest(case=name), self.assertRaises(acp.AntigravityError) as err:
                self.request(name)
            self.assertNotIn("private-", str(err.exception))
        with patch.object(acp, "_MAX_REPLY", 128), self.assertRaisesRegex(acp.AntigravityError, "过长"):
            self.request("overflow")
        with patch.object(acp, "_MAX_LINE", 256), self.assertRaisesRegex(acp.AntigravityError, "过大"):
            self.request("overflow")

    def test_cancel_sends_notification_and_terminates_uncooperative_agent(self):
        with self.assertRaisesRegex(acp.AntigravityError, "取消"):
            self.request("cancel", cancelled=(self.root / "ready").exists)
        self.assertTrue((self.root / "cancelled").exists())

    def test_timeout_includes_startup_and_blocked_input(self):
        for case in ("hang", "blocked-write"):
            self.image = b"\xff\xd8" + b"x" * (2 * 1024 * 1024) + b"\xff\xd9"
            started = time.monotonic()
            with self.subTest(case=case), self.assertRaisesRegex(acp.AntigravityError, "超时"):
                self.request(case, timeout=0.35)
            self.assertLess(time.monotonic() - started, 3)

    def test_preflight_rejects_unavailable_agent_and_non_thumbnail_inputs(self):
        with self.assertRaisesRegex(acp.AntigravityError, "取消"):
            self.request("normal", cancelled=lambda: True)
        with patch.object(acp, "find_agy", return_value=None), self.assertRaisesRegex(acp.AntigravityError, "未找到"):
            self.request("normal")
        with self.assertRaisesRegex(acp.AntigravityError, "JPEG"):
            acp.AntigravityClient().request("prompt", [b"not a thumbnail"])
        self.assertEqual(self.processes, [])


class ProtocolTests(unittest.TestCase):
    def test_command_never_disables_permission_checks(self):
        command = acp._command("fixture")
        self.assertIn("--sandbox", command)
        self.assertIn("--disable-telemetry", command)
        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertEqual(command[command.index("--log-file") + 1], os.devnull)

    def test_only_unambiguous_finite_json_objects_are_accepted(self):
        for value in ("[]", "null", "prose {}", '{"a":1,"a":2}', '{"a":NaN}', '{"a":1e999}'):
            with self.subTest(value=value), self.assertRaises(acp.AntigravityError):
                acp._parse_reply(value)

    def test_discovery_skips_current_directory_and_wrappers(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fake = directory / ("agy.exe" if os.name == "nt" else "agy")
            fake.write_bytes(b"local test only")
            fake.chmod(0o700)
            with patch.dict(os.environ, LOCALAPPDATA=tmp), patch.object(Path, "home", return_value=directory), \
                    patch.object(os, "get_exec_path", return_value=[tmp]):
                self.assertEqual(acp.find_agy(), str(fake.resolve()))
                with patch.object(Path, "cwd", return_value=directory):
                    self.assertIsNone(acp.find_agy())
