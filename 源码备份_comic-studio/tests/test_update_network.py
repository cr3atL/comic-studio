"""Offline coverage of the updater's cache, public fallback and GUI failure path."""

import io
import json
import os
from pathlib import Path
from email.utils import formatdate
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib import error

import portable_update as u


def metadata(version="1.4.0"):
    return {"tag_name": "v" + version, "body": "更新说明",
            "assets": [{"name": name, "state": "uploaded", "id": index, "size": 3,
                        "browser_download_url": "https://example.org/file?secret=private"}
                       for index, name in enumerate(u.asset_names(version)[:3], 1)]}


def response(data):
    return io.BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())


def limited():
    return error.HTTPError(u.API + "/releases/latest", 429, "Slow down", {"Retry-After": "90"}, None)


class ReleaseNetworkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / u.STATE / "release-cache.json"
        self.now = self.enterContext(patch.object(u.time, "time", return_value=1800000000))
        self.enterContext(patch.object(u.time, "sleep"))
        self.credential = self.enterContext(patch.object(u, "asset_credential", return_value="fake-token"))
        self.opener = Mock()
        self.enterContext(patch.object(u.request, "build_opener", return_value=self.opener))

    def source(self):
        return u.GithubReleaseSource(self.path)

    def check(self, auto=True):
        return self.source().check("1.3.0", auto=auto)

    def test_auto_cache_survives_restart_manual_refreshes_and_version_change_ignores_it(self):
        self.opener.open.side_effect = [response(metadata()), response(metadata("1.5.0")),
                                        response(metadata("1.5.0"))]
        self.assertEqual(self.check()[0].version, "1.4.0")
        self.assertEqual(self.check()[0].version, "1.4.0")
        self.assertEqual(self.opener.open.call_count, 1)
        self.assertNotIn("secret", self.path.read_text(encoding="utf-8"))
        self.assertEqual(self.check(auto=False)[0].version, "1.5.0")
        self.assertIsNone(self.source().check("1.5.0", auto=True)[0])
        self.assertEqual(self.opener.open.call_count, 3)

    def test_backoff_doubles_across_restarts_and_manual_retry_clears_it(self):
        self.opener.open.side_effect = error.URLError("offline")
        with self.assertRaisesRegex(u.SourceUnavailable, "60 秒.*仍可继续创作"):
            self.check()
        self.now.return_value += 59
        with self.assertRaisesRegex(u.SourceUnavailable, "1 秒"):
            self.check()
        self.assertEqual(self.opener.open.call_count, 3)
        self.now.return_value += 1
        with self.assertRaises(u.SourceUnavailable) as blocked:
            self.check()
        self.assertEqual(blocked.exception.retry_at, self.now.return_value + 120)
        self.assertEqual(self.opener.open.call_count, 6)
        self.opener.open.side_effect = [response(metadata("1.3.0"))]
        self.assertEqual(self.check(auto=False)[1], "已是最新版本")
        self.assertEqual(self.check()[1], "已是最新版本")

    def test_server_limit_blocks_manual_retry_until_reset_without_claiming_up_to_date(self):
        self.opener.open.side_effect = [response(metadata("1.3.0")), limited(), response(metadata())]
        self.check()
        self.now.return_value += u.CHECK_INTERVAL
        with self.assertRaisesRegex(u.SourceUnavailable, "90 秒"):
            self.check()
        self.now.return_value += 89
        with self.assertRaisesRegex(u.SourceUnavailable, "限流.*仍可继续创作"):
            self.check(auto=False)
        self.now.return_value += 1
        self.assertIsNotNone(self.check(auto=False)[0])
        self.assertEqual(self.opener.open.call_count, 3)

    def test_retry_headers_and_read_only_cache(self):
        reset = self.now.return_value + 600
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)}
        self.assertEqual(u._retry_at({"Retry-After": formatdate(reset, usegmt=True)}), reset)
        self.assertEqual(u._retry_at({"Retry-After": "untrusted"}), self.now.return_value + 60)
        self.opener.open.side_effect = error.HTTPError(u.API + "/releases/latest", 403, "", headers, None)
        source = self.source()
        with patch("config.write_json_atomic", side_effect=PermissionError):
            for auto in (True, False):
                with self.assertRaises(u.SourceUnavailable) as blocked:
                    source.check("1.3.0", auto=auto)
                self.assertEqual(blocked.exception.retry_at, reset)
        self.credential.assert_not_called()
        self.assertEqual(self.opener.open.call_count, 1)
        self.assertFalse(self.path.exists())

    def test_recent_newer_release_can_use_public_download_when_api_blocked(self):
        self.opener.open.side_effect = [response(metadata()), limited(), response(b"abc"), limited()]
        self.check()
        self.now.return_value += u.CHECK_INTERVAL
        self.assertIn("上次检查", self.check()[1])
        source = self.source()
        release, _ = source.check("1.3.0")
        name = u.asset_names(release.version)[0]
        source.download(release.assets[name], self.root / "download", 3)
        self.assertEqual(self.opener.open.call_args.args[0].full_url,
                         f"https://github.com/cr3atL/comic-studio/releases/download/v1.4.0/{name}")
        self.assertEqual((self.root / "download").read_bytes(), b"abc")
        self.now.return_value += u.MAX_CACHED_AGE
        with self.assertRaisesRegex(u.SourceUnavailable, "限流"):
            self.check()

    def test_direct_download_pinned_anonymous_and_fails_closed_on_oversize(self):
        url = u.API + "/releases/latest"
        self.opener.open.side_effect = [error.HTTPError(url, 404, "private", {}, None), response(metadata()),
                                        limited(), response(b"abc"), response(b"def"), response(b"LONG")]
        source = self.source()
        release, _ = source.check("1.3.0")
        pkg, manifest, sig = u.asset_names(release.version)[:3]
        for name in (manifest, sig):
            source.download(release.assets[name], self.root / name, 3)
        with self.assertRaisesRegex(u.UpdateError, "大小"):
            source.download(release.assets[pkg], self.root / pkg, 3)
        requests = [call.args[0] for call in self.opener.open.call_args_list]
        self.assertEqual(requests[2].get_header("Authorization"), "Bearer fake-token")
        self.assertEqual([req.full_url for req in requests[3:]],
                         [f"{u.RELEASES_URL}/download/v1.4.0/{n}" for n in (manifest, sig, pkg)])
        self.assertTrue(all(req.get_header("Authorization") is None for req in requests[3:]))
        self.assertNotIn("fake-token", self.path.read_text(encoding="utf-8"))

    def test_unchecked_or_replaced_asset_never_uses_public_url(self):
        for api in (u.API, "http://127.0.0.1:2222"):
            with self.subTest(api=api), patch.object(u, "API", api):
                self.opener.open.side_effect = [response(metadata()), limited()]
                source = self.source()
                release, _ = source.check("1.3.0")
                asset = next(iter(release.assets.values()))
                if api.startswith("https:"):
                    asset["name"] = "../mystery.zip"
                with self.assertRaises(u.SourceUnavailable):
                    source.download(asset, self.root / "target", 3)
                self.assertTrue(self.opener.open.call_args.args[0].full_url.startswith(api + "/"))

    def test_corrupt_or_foreign_cache_and_invalid_metadata_cannot_bypass_checks(self):
        self.path.parent.mkdir()
        for raw in ("{", '{"api":"https://example.org"}', "[]"):
            self.path.write_text(raw)
            self.opener.open.side_effect = [response(metadata())]
            self.assertIsNotNone(self.check()[0])
        self.opener.open.side_effect = [response(b"not-json"), response(metadata("1.4.0/illegal"))]
        with self.assertRaisesRegex(u.SourceUnavailable, "更新信息"):
            self.check(auto=False)
        self.assertIsNone(self.check(auto=False)[0])

    def test_public_fallback_still_requires_launcher_signature_and_cleans_stage(self):
        self.opener.open.side_effect = [response(metadata()), limited(), response(b"bad"), response(b"sig")]
        source = self.source()
        release, _ = source.check("1.3.0")
        with patch.object(u.subprocess, "run", return_value=Mock(returncode=1)) as verify:
            with self.assertRaisesRegex(u.UpdateError, "签名不符"):
                u.prepare(self.root, release, source, self.root / "data", Mock())
        self.assertEqual(verify.call_args.args[0][1], "--verify")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


class ControllerNetworkTests(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6 import sip
        from PyQt6.QtWidgets import QApplication, QWidget
        from desktop.update_controller import UpdateController
        self.app = QApplication.instance() or QApplication([])
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.win, self.lobby = QWidget(), Mock()
        self.addCleanup(sip.delete, self.win)
        self.controller = UpdateController(self.win, self.lobby, lambda: False, Mock(), Mock(), root=self.root)
        self.controller._timer.stop()

    def test_explicit_official_page_action_after_network_failure(self):
        ctrl = self.controller
        with patch.object(ctrl.source.opener, "open", side_effect=limited()) as network:
            for auto in (True, False):
                ctrl.check(auto=auto)
                ctrl._result(*ctrl._events.get(timeout=5))
                self.assertEqual(ctrl.phase, "idle")
                self.assertFalse(self.lobby.set_update_status.call_args.kwargs["can_install"])
                self.assertIn("仍可继续创作", self.lobby.set_update_status.call_args.args[0])
            self.assertEqual(network.call_count, 1)
            self.assertEqual(self.lobby.show_release_download.call_count, 2)

    def test_missing_project_directory_blocks_trial_without_creating_it(self):
        from desktop.update_controller import APP_VERSION
        trial = "a" * 32
        stage = self.root / u.STATE / trial
        stage.mkdir(parents=True)
        data = self.root / "data"
        data.mkdir()
        self.lobby.cfg = {"data_dir": str(data)}
        self.lobby.projects_root = data / "projects"
        (stage.parent / "state.json").write_text(json.dumps({"pending": trial, "dataDir": str(data)}))
        (stage / "manifest.json").write_text(json.dumps({"version": APP_VERSION}))
        self.win.show()
        with patch.dict(os.environ, COMICSTUDIO_UPDATE_TRIAL=trial), \
                patch("desktop.update_controller.QApplication.applicationVersion", return_value=APP_VERSION):
            self.controller._startup()
        self.assertIn("项目目录", self.lobby.set_update_status.call_args.args[0])
        self.assertFalse(self.lobby.projects_root.exists())
        self.assertFalse((stage / "confirmed").exists())
        self.lobby.projects_root.mkdir()
        with patch.dict(os.environ, COMICSTUDIO_UPDATE_TRIAL=trial), \
                patch("desktop.update_controller.QApplication.applicationVersion", return_value=APP_VERSION), \
                patch.object(self.controller, "_await_commit") as commit:
            self.controller._startup()
        commit.assert_called_once_with(trial, 0)
        self.assertEqual((stage / "confirmed").read_text(), APP_VERSION)
