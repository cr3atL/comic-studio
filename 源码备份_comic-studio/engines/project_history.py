"""Undoable changes to one storyboard. Media revisions are immutable files."""
import base64
import copy
import json
from pathlib import Path
import zlib


HISTORY_KEY = "_edit_history"
LIMIT = 50
CLEANUP_LABEL = "清气泡与裁白边"


def _delta(step):
    return json.loads(zlib.decompress(base64.b64decode(step["delta"], validate=True)))


def _fields(project):
    return {k: v for k, v in project.items() if k not in ("panels", "updated_at", HISTORY_KEY)}


def _row_state(panel):
    # Relative media paths travel with a portable project.
    if panel is None:
        return None
    row = dict(panel)
    for media in ("image", "audio"):
        if row.get(media + "_rel"):
            row.pop(media + "_path", None)
    return row


class ProjectHistory:
    @staticmethod
    def valid_payload(saved):
        if not isinstance(saved, dict) or saved.get("version") != 1:
            return False
        steps, cursor = saved.get("steps"), saved.get("cursor")
        return (isinstance(steps, list) and len(steps) <= LIMIT and type(cursor) is int
                and 0 <= cursor <= len(steps)
                and all(isinstance(s, dict) and isinstance(s.get("label"), str)
                        and isinstance(s.get("selection"), list) and len(s["selection"]) == 2
                        and (isinstance(s.get("delta"), str)
                             or isinstance(s.get("text"), list) and len(s["text"]) == 3)
                        for s in steps))

    def __init__(self, project, saved=None, selected=None):
        self.steps = []
        self.cursor = 0
        if self.valid_payload(saved):
            self.steps, self.cursor = saved["steps"], saved["cursor"]
        self.reset_baseline(project, selected)

    def reset_baseline(self, project, selected):
        self.fields = copy.deepcopy(_fields(project))
        self.rows = {p["id"]: copy.deepcopy(p) for p in project["panels"]}
        self.selected = selected
        self.typing = None

    def change(self, project, selected, label):
        rows = {p["id"]: p for p in project["panels"]}
        changes = {key: [self.rows.get(key), rows.get(key)] for key in self.rows.keys() | rows.keys()
                   if _row_state(self.rows.get(key)) != _row_state(rows.get(key))}
        diff = {}
        if changes:
            diff["rows"] = changes
        if list(rows) != list(self.rows):
            diff["order"] = [list(self.rows), list(rows)]
        fields = _fields(project)
        if self.fields != fields:
            diff["fields"] = [self.fields, fields]
        if not diff:
            return None
        raw = json.dumps(diff, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return {"label": label, "selection": [self.selected, selected],
                "delta": base64.b64encode(zlib.compress(raw, 1)).decode("ascii")}

    def appended(self, step):
        if not step:
            return self.steps, self.cursor
        steps = (self.steps[:self.cursor] + [step])[-LIMIT:]
        return steps, len(steps)

    def record_text(self, panel, selected):
        pid, text = panel["id"], panel["text"]
        old = self.rows[pid].get("text", "")
        if old == text:
            return
        if self.typing == pid and self.cursor:
            step = self.steps[-1]
            step["text"][2] = text
            if text == step["text"][1]:
                self.steps.pop()
                self.cursor -= 1
                self.typing = None
        else:
            step = {"label": "编辑文案", "selection": [pid, pid], "text": [pid, old, text]}
            self.steps, self.cursor = self.appended(step)
            self.typing = pid
        self.rows[pid]["text"] = text
        self.selected = selected

    @staticmethod
    def payload(steps, cursor):
        return {"version": 1, "steps": steps, "cursor": cursor}

    def legacy_cleanup_versions(self, project_dir):
        """Reconstruct the image list at the last completed pre-marker bulk cleanup."""
        steps = self.steps[:self.cursor]
        if not any(s["label"] == CLEANUP_LABEL for s in steps):
            return {}
        rows = dict(self.rows)
        cleaned = {}
        later_edits = []
        derived = {"擦除图片", "图片超分", "批量超分", "批量处理血色"}
        for step in reversed(steps):
            if "text" in step:
                continue
            changes = _delta(step).get("rows", {})
            if step["label"] == CLEANUP_LABEL and changes and all(
                    after and "cleanup_revision" not in after for _, after in changes.values()):
                finished = max(after.get("ver") or 0 for _, after in changes.values())
                for pid, panel in rows.items():
                    rel = panel.get("image_rel")
                    if pid in changes:
                        cleaned[rel or panel.get("image_path")] = finished
                    elif rel and Path(rel).parent == Path("images"):
                        # Unchanged images have no delta. Only infer these for local
                        # project files that already existed at the time of the batch.
                        try:
                            stat = (Path(project_dir) / rel).stat()
                        except OSError:
                            continue
                        born = getattr(stat, "st_birthtime_ns", None)
                        if born is not None and max(born, stat.st_mtime_ns) // 1_000_000 <= finished:
                            cleaned[rel] = finished
                break
            if step["label"] in derived:
                later_edits.extend(changes.values())
            for pid, (before, _) in changes.items():
                if before is None:
                    rows.pop(pid, None)
                else:
                    rows[pid] = before
        for before, after in reversed(later_edits):
            if before and after and (before.get("image_rel") or before.get("image_path")) in cleaned:
                cleaned[after.get("image_rel") or after.get("image_path")] = after.get("ver") or 0
        return cleaned

    def target(self, project, redo):
        idx = self.cursor if redo else self.cursor - 1
        if not 0 <= idx < len(self.steps):
            return None
        step = self.steps[idx]
        side = int(redo)
        rows = {p["id"]: p for p in project["panels"]}
        candidate = dict(project)
        if "text" in step:
            pid, before, after = step["text"]
            if rows[pid].get("text", "") != (before if redo else after):
                raise ValueError("当前文案与历史版本不一致")
            rows[pid] = {**rows[pid], "text": after if redo else before}
        else:
            diff = _delta(step)
            if "fields" in diff:
                if _fields(project) != diff["fields"][1-side]:
                    raise ValueError("当前工程属性与历史版本不一致")
                candidate = dict(diff["fields"][side])
            if "order" in diff and list(rows) != diff["order"][1-side]:
                raise ValueError("分镜顺序与历史版本不一致")
            for pid, pair in diff.get("rows", {}).items():
                current = _row_state(rows[pid]) if pid in rows else None
                if current != _row_state(pair[1-side]):
                    raise ValueError("当前分镜与历史版本不一致")
                if pair[side] is None:
                    rows.pop(pid)
                else:
                    rows[pid] = pair[side]
            if "order" in diff:
                rows = {pid: rows[pid] for pid in diff["order"][side]}
        candidate["panels"] = list(rows.values())
        if candidate.get("id") != project["id"] or (not rows and step["selection"][side] is not None):
            raise ValueError("工程历史记录不完整")
        return candidate, step["selection"][side], idx + side, step
