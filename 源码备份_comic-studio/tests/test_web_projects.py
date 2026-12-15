"""Flask's in-process client and disposable desktop-compatible projects only."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import config
from engines import project_store as store
from engines.project_history import HISTORY_KEY, ProjectHistory

try:
    import app as web
except ModuleNotFoundError as exc:
    if exc.name != "flask":
        raise
    web = None


@unittest.skipIf(web is None, "legacy web tests need Flask")
class WebProjectTests(unittest.TestCase):
    def setUp(self):
        self.library = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="旧版网页-")))
        self.root = self.library / "projects"
        self.root.mkdir()
        cfg = {**config.DEFAULT_SETTINGS, "data_dir": str(self.library)}
        self.enterContext(patch.object(web, "load_settings", return_value=cfg))
        self.enterContext(patch.object(web, "read_user_settings", return_value={"data_dir": str(self.library)}))
        self.client = web.app.test_client()
        initial = self.client.get("/api/projects").get_json()
        doc = initial["projects"][0]
        self.pid = doc["id"]
        self.path = self.root / self.pid / "project.json"
        self.endpoint = f"/api/projects/{self.pid}"
        self.original_token = initial["revisions"][self.pid]

    def add_panel(self, text="原稿"):
        return self.client.post(self.endpoint + "/panels/blank", json={"text": text}).get_json()

    def add_image(self):
        data = io.BytesIO()
        Image.new("RGB", (15, 20), "red").save(data, "PNG")
        data.seek(0)
        reply = self.client.post(self.endpoint + "/upload", data={"files": (data, "image.png")})
        self.assertEqual(reply.status_code, 200, reply.get_json())
        return reply.get_json()["project"]["panels"][0]

    def test_archiving_the_last_project_keeps_its_media_and_allows_restore(self):
        panel = self.add_image()
        before = self.path.read_bytes()
        media = Path(panel["image_path"])
        pixels = media.read_bytes()
        self.assertEqual(self.client.delete(self.endpoint).status_code, 200)
        self.assertFalse(media.exists())
        self.assertEqual(self.client.get("/api/projects").get_json()["projects"], [])
        self.assertEqual(self.client.post("/api/projects/restore").get_json()["count"], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(media.read_bytes(), pixels)
        self.assertEqual(self.client.post("/api/projects/restore").get_json()["count"], 0)

    def test_list_reports_corrupt_and_missing_documents_without_substitutes(self):
        self.path.write_bytes(b"{broken")
        (self.root / "missing").mkdir()
        with self.assertLogs("comicstudio", "ERROR"):
            data = self.client.get("/api/projects").get_json()
        self.assertEqual(data["projects"], [])
        self.assertEqual(set(data["failures"]), {self.pid, "missing"})
        self.assertEqual(self.client.post(self.endpoint + "/panels/blank", json={}).status_code, 400)
        self.assertEqual(self.path.read_bytes(), b"{broken")
        self.assertEqual(self.client.delete(self.endpoint).status_code, 400)
        self.assertTrue(self.path.exists())

    def test_if_match_stops_stale_website_changes_and_deletes(self):
        original = self.add_panel()
        panel = original["panel"]["id"]
        doc, token = store.load_project(self.root, self.pid)
        doc["panels"][0]["text"] = "桌面编辑"
        store.save_project(self.root, doc, token)
        headers = {"If-Match": '"' + original["revision"] + '"'}
        reply = self.client.patch(self.endpoint + "/panels/" + panel, headers=headers, json={"text": "旧网页"})
        self.assertEqual(reply.status_code, 409)
        self.assertEqual(self.client.delete(self.endpoint, headers=headers).status_code, 409)
        self.assertEqual(json.loads(self.path.read_bytes())["panels"][0]["text"], "桌面编辑")

    def test_web_patch_appends_desktop_undo_without_losing_fields(self):
        original = self.add_panel()
        panel = original["panel"]["id"]
        doc = json.loads(self.path.read_bytes())
        doc["legacy_project"] = {"custom": 11}
        doc["panels"][0]["legacy_panel"] = [1, 2]
        config.write_json_atomic(self.path, doc)
        reply = self.client.patch(self.endpoint + "/panels/" + panel, json={"text": "修改后"})
        self.assertEqual(reply.status_code, 200)
        changed, current = store.load_project(self.root, self.pid)
        self.assertEqual(reply.get_json()["revision"], current)
        self.assertEqual(changed["legacy_project"], doc["legacy_project"])
        self.assertEqual(changed["panels"][0]["legacy_panel"], [1, 2])
        self.assertEqual(set(changed), set(doc))
        self.assertEqual(changed[HISTORY_KEY]["steps"][:-1], doc[HISTORY_KEY]["steps"])
        history = ProjectHistory(changed, changed.pop(HISTORY_KEY))
        previous, _, _, _ = history.target(changed, False)
        self.assertEqual(previous["panels"], doc["panels"])

    def test_first_web_panel_can_be_undone_to_empty_and_redone(self):
        self.add_panel()
        doc, _ = store.load_project(self.root, self.pid)
        history = ProjectHistory(doc, doc.pop(HISTORY_KEY))
        empty, _, history.cursor, _ = history.target(doc, False)
        self.assertEqual(empty["panels"], [])
        restored, _, _, _ = history.target(empty, True)
        self.assertEqual(restored["panels"], doc["panels"])

    def test_derived_image_and_revert_are_both_new_immutable_revisions(self):
        original = self.add_image()
        path = Path(original["image_path"])
        old = path.read_bytes()

        def typeset(source, target, **kwargs):
            self.assertNotEqual(source, target)
            Image.new("RGB", (30, 40), "blue").save(target)

        with patch.object(web, "typeset_comic_text", side_effect=typeset):
            reply = self.client.post("/api/typeset", json={"project_id": self.pid, "panel_id": original["id"],
                                                            "text": "字幕"})
        self.assertEqual(reply.status_code, 200, reply.get_json())
        changed = Path(reply.get_json()["panel"]["image_path"])
        self.assertNotEqual(path, changed)
        self.assertNotEqual(old, changed.read_bytes())
        self.assertEqual(path.read_bytes(), old)
        rendered = changed.read_bytes()
        restored = self.client.post(self.endpoint + "/panels/" + original["id"] + "/revert").get_json()
        third = Path(restored["panel"]["image_path"])
        self.assertNotIn(third, (path, changed))
        self.assertEqual(third.read_bytes(), old)
        self.assertEqual(changed.read_bytes(), rendered)

    def test_edit_during_slow_media_work_cannot_publish_stale_results(self):
        original = self.add_image()
        before = set(self.path.parent.rglob("*"))

        def upscale(source, target, **kwargs):
            Image.new("RGB", (30, 40), "blue").save(target)
            doc, token = store.load_project(self.root, self.pid)
            doc["name"] = "其他进程"
            store.save_project(self.root, doc, token)

        with patch.object(web, "upscale_image", side_effect=upscale):
            reply = self.client.post("/api/upscale", json={"project_id": self.pid})
        self.assertEqual(reply.status_code, 409, reply.get_json())
        self.assertEqual(set(self.path.parent.rglob("*")), before)
        saved = json.loads(self.path.read_bytes())
        self.assertEqual(saved["name"], "其他进程")
        self.assertEqual(saved["panels"][0], original)

    def test_web_tts_never_overwrites_earlier_recording(self):
        self.add_panel()
        paths = []
        for audio in (b"one", b"two"):
            def voice(text, output, **kwargs):
                Path(output).write_bytes(audio)
                return {"audio_path": output, "duration": 1.5}

            with patch.object(web, "generate_tts_audio", side_effect=voice):
                reply = self.client.post("/api/tts", json={"project_id": self.pid})
            self.assertTrue(reply.get_json()["ok"], reply.get_json())
            paths.append(Path(reply.get_json()["project"]["panels"][0]["audio_path"]))
        self.assertNotEqual(*paths)
        self.assertEqual([p.read_bytes() for p in paths], [b"one", b"two"])

    def test_json_save_error_leaves_previous_images_and_project_untouched(self):
        self.add_image()
        before = {f: f.read_bytes() for f in self.path.parent.rglob("*") if f.is_file()}
        with patch.object(store, "write_json_atomic", side_effect=OSError("disk full")):
            picture = io.BytesIO(next(data for path, data in before.items() if path.suffix == ".png"))
            reply = self.client.post(self.endpoint + "/upload", data={"files": (picture, "x.png")})
        self.assertEqual(reply.status_code, 500)
        self.assertEqual({f: f.read_bytes() for f in self.path.parent.rglob("*") if f.is_file()}, before)

    def test_disconnected_library_is_never_created_by_a_request(self):
        self.root.rename(self.library / "gone")
        self.assertGreaterEqual(self.client.get("/api/projects").status_code, 400)
        self.assertGreaterEqual(self.client.post("/api/projects", json={"name": "test"}).status_code, 400)
        self.assertFalse(self.root.exists())

    def test_media_route_cannot_open_another_project_or_metadata(self):
        panel = self.add_image()
        with self.client.get(f"/api/media/{self.pid}/{panel['image_rel']}") as reply:
            self.assertEqual(reply.status_code, 200)
        (self.path.parent / "images" / "private.pem").write_bytes(b"fixture")
        for rel in ("project.json", "images/private.pem", "images/../project.json", "images/../../other/image.png"):
            self.assertEqual(self.client.get(f"/api/media/{self.pid}/{rel}").status_code, 404)

    def test_only_local_same_origin_and_local_legacy_requests_can_read_or_write(self):
        for host, address in [("127.0.0.1:8765", "127.0.0.1"), ("localhost:8765", "127.0.0.1"),
                              ("[::1]:8765", "::1")]:
            url = "http://" + host
            for extra in ({}, {"Origin": url, "Referer": url + "/", "Sec-Fetch-Site": "same-origin"}):
                response = self.client.get("/api/projects", base_url=url, headers=extra,
                                           environ_overrides={"REMOTE_ADDR": address})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Access-Control-Allow-Origin", response.headers)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
        before = self.path.read_bytes()
        for headers in [
            {"Host": "example.invalid"}, {"Host": "localhost.example.invalid"},
            {"Origin": "https://example.invalid"}, {"Origin": "null"}, {"Origin": "http://localhost:8766"},
            {"Origin": "http://127.0.0.1:8765"}, {"Origin": "https://localhost:8765"},
            {"Referer": "http://example.invalid/"}, {"Sec-Fetch-Site": "cross-site"},
        ]:
            with self.subTest(headers=headers):
                base = "http://localhost:8765"
                self.assertEqual(self.client.get("/api/projects", base_url=base, headers=headers).status_code, 403)
                reply = self.client.delete(self.endpoint, base_url=base, headers=headers)
                self.assertEqual(reply.status_code, 403)
                self.assertNotIn("Access-Control-Allow-Origin", reply.headers)
        remote = self.client.get("/api/projects", environ_overrides={"REMOTE_ADDR": "192.0.2.11"})
        self.assertEqual(remote.status_code, 403)
        self.assertEqual(self.path.read_bytes(), before)

    def test_settings_and_status_do_not_echo_private_config(self):
        private = {"api_key": "secret-fixture", "translator": {"token": "secret-fixture"}}
        cfg = {"data_dir": str(self.library), "fonts_dir": "fonts", **private}
        with patch.object(web, "get_tool_status", return_value={"settings": cfg, "components": private, **private}):
            response = self.client.get("/api/status")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b"secret-fixture", response.data)
            self.assertEqual(response.get_json()["settings"]["data_dir"], str(self.library))
        with patch.object(web, "save_settings", return_value=cfg) as save:
            response = self.client.post("/api/settings", json={"fonts_dir": "fonts", **private})
            save.assert_called_once_with({"fonts_dir": "fonts"})
            self.assertNotIn(b"secret-fixture", response.data)
            response = self.client.post("/api/settings", json=private)
            self.assertEqual(response.status_code, 400)
            save.assert_called_once()
