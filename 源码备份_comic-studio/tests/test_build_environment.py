"""Offline build and promotion gates. No Git writes, credentials or external calls."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from Crypto.PublicKey import RSA

import build_environment as build
import publish_release as publisher
from portable_update import APP, LAUNCHER
from release_assets import metadata


class EnvironmentTests(unittest.TestCase):
    def test_reject_changes_to_template_and_locks(self):
        with self.assertRaisesRegex(ValueError, "V10"):
            build.verify_template(b"MZ")
        expected = json.loads(build.INPUTS.read_bytes())["environment"]
        for item in ("compiler", "stdlib", "crypto", "dependencies", "python", "python_dll", "zlib"):
            with self.subTest(item=item), \
                    patch.object(build, "environment_inputs", return_value={**expected, item: "other"}), \
                    self.assertRaisesRegex(ValueError, item):
                build.verify_environment()

    def test_git_gate_ignores_neither_dirty_tree_nor_hidden_python_sources(self):
        for result in ([b" M file.py"], [b"", b"engines/extra.py"], [b"", b"", b"private.pem"]):
            with patch.object(build, "verify_environment"), \
                    patch.object(build.subprocess, "check_output", side_effect=[v.decode() for v in result]), \
                    self.assertRaises(ValueError):
                build.checked_head()

    def test_signer_rejects_in_tree_key_without_reading_it(self):
        with self.assertRaisesRegex(ValueError, "仓库外"):
            build.load_signing_key(build.ROOT / "example.pem")

    def test_build_record_binds_head_binaries_and_public_key(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in (APP, LAUNCHER):
            (root / file).write_bytes(b"test fixture")
        public = build.SOURCE / "release_public_key.pem"
        key = RSA.import_key(public.read_bytes())
        head = "b" * 40
        with patch.object(build, "checked_head", return_value=head):
            build.write_program_record(root, head, public)
        build.verify_program_record(root, head, key)
        with self.assertRaises(ValueError):
            build.verify_program_record(root, "a" * 40, key)
        with self.assertRaises(ValueError):
            build.verify_program_record(root, head, RSA.generate(1024).public_key())
        for file in (APP, LAUNCHER):
            (root / file).write_bytes(b"changed")
            with self.assertRaises(ValueError):
                build.verify_program_record(root, head, key)
            (root / file).write_bytes(b"test fixture")


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.head = "b" * 40
        self.tag = "v1.3.1"
        self.refs = {"refs/heads/main": self.head, "refs/tags/" + self.tag: self.head}
        self.proof = [self.root / "release.json", self.root / "release.json.sig"]
        self.payload = self.root / "update.zip"
        for file in [self.payload, *self.proof]:
            file.write_bytes(file.name.encode("utf-8"))
        self.report = dict(upload={self.payload.name: metadata(self.payload)}, reused={}, mode="patch")
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(publisher, "APP_VERSION", self.tag[1:]))
        self.enterContext(patch.object(publisher, "checked_head", return_value=self.head))
        self.enterContext(patch.object(publisher, "release_notes", return_value="notes"))
        self.enterContext(patch.object(publisher, "verify_bundle"))
        self.plan = self.enterContext(patch.object(publisher, "plan", return_value=([self.payload], self.report)))
        self.proofs = self.enterContext(patch.object(publisher, "verify_attestation", return_value=self.proof))
        self.remote = self.enterContext(patch.object(publisher, "check_remote"))
        self.refs_mock = self.enterContext(patch.object(publisher, "remote_refs", return_value=self.refs))
        self.git = self.enterContext(patch.object(publisher, "git", side_effect=self.local_read))
        self.draft = self.enterContext(patch.object(publisher, "draft_release", side_effect=self.promote))
        self.promoted = False

    def local_read(self, *args):
        if args == ("branch", "--show-current"):
            return "main"
        if args[:2] == ("remote", "get-url"):
            return "https://github.com/cr3atL/comic-studio.git"
        self.fail(f"unexpected git action {args}")

    def promote(self, gh, tag, notes, files, go_live, *, expected, before_publish):
        self.assertTrue(go_live)
        self.assertEqual(files, [self.payload, *self.proof])
        self.assertEqual(expected, {f.name: metadata(f) for f in files})
        before_publish()
        self.promoted = True

    def run_publish(self):
        publisher.publish("fake-gh", self.root, build.SOURCE / "release_public_key.pem", [], True)

    def test_promote_rechecks_payload_and_remote_after_readback(self):
        self.run_publish()
        self.assertTrue(self.promoted)
        for check in (self.remote, self.proofs, self.refs_mock, self.plan):
            self.assertEqual(check.call_count, 2)

    def test_missing_tag_does_not_create_tag_or_draft_on_publish(self):
        self.refs_mock.return_value = {"refs/heads/main": self.head}
        with self.assertRaisesRegex(SystemExit, "草稿"):
            self.run_publish()
        self.draft.assert_not_called()

    def test_different_push_destination_rejected(self):
        self.git.side_effect = lambda *a: "git@github.com:other/project" if "--push" in a else self.local_read(*a)
        with self.assertRaisesRegex(SystemExit, "推送地址"):
            self.run_publish()
        self.refs_mock.assert_not_called()

    def test_newer_tag_wrong_target_or_changed_main_blocks_promotion(self):
        for key in ("refs/tags/v1.3.2", "refs/tags/v1.3.1^{}", "refs/heads/main"):
            self.refs_mock.side_effect = [self.refs, {**self.refs, key: "c" * 40}]
            with self.subTest(key=key), self.assertRaises(SystemExit):
                self.run_publish()
            self.assertFalse(self.promoted)

    def test_changed_inputs_during_verification_block_promotion(self):
        self.plan.side_effect = [([self.payload], self.report), ([self.payload], {**self.report, "mode": "full"})]
        with self.assertRaisesRegex(SystemExit, "发布计划"):
            self.run_publish()
        self.assertFalse(self.promoted)

    def test_missing_proof_never_reaches_remote(self):
        self.proofs.side_effect = FileNotFoundError("missing")
        with self.assertRaises(FileNotFoundError):
            self.run_publish()
        self.refs_mock.assert_not_called()
        self.draft.assert_not_called()
