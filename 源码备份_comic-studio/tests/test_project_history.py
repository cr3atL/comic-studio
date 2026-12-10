import copy
import json
import unittest

from engines.project_history import LIMIT, ProjectHistory


class ProjectHistoryTests(unittest.TestCase):
    def setUp(self):
        self.project = {"id": "a", "name": "工程", "updated_at": 1,
                        "panels": [{"id": k, "text": ""} for k in ("p", "q")]}
        self.history = ProjectHistory(self.project, selected="p")

    def record(self, label):
        step = self.history.change(self.project, "p", label)
        self.history.steps, self.history.cursor = self.history.appended(step)
        self.history.reset_baseline(self.project, "p")

    def restore(self, redo=False):
        project, selected, cursor, _ = self.history.target(self.project, redo)
        self.project = project
        self.history.cursor = cursor
        self.history.reset_baseline(project, selected)

    def test_typing_and_immediate_delete_are_separate_even_before_autosave(self):
        for text in ("新", "新文案"):
            self.project["panels"][0]["text"] = text
            self.history.record_text(self.project["panels"][0], "p")
        self.project["panels"].pop(0)
        self.record("删除分镜")
        self.assertEqual(len(self.history.steps), 2)
        self.restore()
        self.assertEqual(self.project["panels"][0]["text"], "新文案")
        self.restore()
        self.assertEqual(self.project["panels"][0]["text"], "")
        self.restore(True)
        self.restore(True)
        self.assertEqual([p["id"] for p in self.project["panels"]], ["q"])

    def test_batch_order_properties_and_media_paths_survive_reopening(self):
        original = copy.deepcopy(self.project)
        self.project["panels"][0].update(image_rel="images/edit.png", image_path="E:/old/edit.png")
        self.project["panels"].reverse()
        self.project["master_audio_rel"] = "audio/voice.wav"
        self.record("批量编辑")
        saved = json.loads(json.dumps(self.history.payload(self.history.steps, self.history.cursor)))
        self.project["panels"][1]["image_path"] = "F:/moved/images/edit.png"
        self.history = ProjectHistory(self.project, saved)
        self.restore()
        self.assertEqual(self.project["name"], original["name"])
        self.assertEqual(self.project["panels"], original["panels"])
        self.assertNotIn("master_audio_rel", self.project)
        self.restore(True)
        self.assertEqual(self.project["panels"][1]["image_rel"], "images/edit.png")
        self.assertEqual(self.project["master_audio_rel"], "audio/voice.wav")

    def test_redo_branch_retention_limit_and_noop(self):
        for i in range(LIMIT + 5):
            self.project["name"] = str(i)
            self.record("重命名")
        self.assertEqual(len(self.history.steps), LIMIT)
        self.restore()
        self.project["updated_at"] = 999
        self.record("仅保存")
        self.assertIsNotNone(self.history.target(self.project, True))
        self.project["name"] = "另一条编辑分支"
        self.record("重命名")
        self.assertIsNone(self.history.target(self.project, True))
        for _ in range(LIMIT):
            self.restore()
        self.assertIsNone(self.history.target(self.project, False))
