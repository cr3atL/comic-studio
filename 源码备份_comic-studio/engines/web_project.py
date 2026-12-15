"""Legacy web edits using the desktop project format and immutable media revisions."""
from pathlib import Path
import time
import uuid

from PIL import Image

from engines import project_store as store
from engines.project_history import HISTORY_KEY, ProjectHistory

_MEDIA_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".tif", ".tiff",
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma",
    ".mp4", ".mov", ".webm", ".mkv", ".avi",
}


def local_file(directory, relative):
    """Only serve project media, never the document, lock file or adjacent projects."""
    parts = str(relative).replace("\\", "/").split("/")
    if len(parts) < 2 or parts[0] not in ("images", "audio", "backups", "uploads"):
        raise ValueError("文件不在工程媒体目录中")
    target = Path(directory)
    for part in parts:
        target = store._direct_child(target, part)
    if target.suffix.lower() not in _MEDIA_EXTENSIONS or not target.is_file():
        raise FileNotFoundError("媒体文件不存在")
    return target


class WebProject(dict):
    """Only project fields are serialized. Revision, history and staged writes stay on the server."""

    def __init__(self, root, pid, expected=None):
        original, self.revision = store.load_project(root, pid)
        if expected is not None and expected != self.revision:
            raise store.ProjectConflict("工程已在其他窗口修改，请保留本次修改后刷新页面。")
        self.root = Path(root)
        self.directory = store.project_directory(root, pid)
        self.pending = {}
        history = original.pop(HISTORY_KEY, None)
        super().__init__(original)
        for row in self["panels"]:
            for kind, folder in (("image", "images"), ("audio", "audio")):
                rel = row.get(kind + "_rel")
                absolute = row.get(kind + "_path")
                if not rel and isinstance(absolute, str) and absolute:
                    rel = f"{folder}/{Path(absolute).name}"
                if rel:
                    try:
                        file = local_file(self.directory, rel)
                    except (ValueError, OSError):
                        continue
                    row[kind + "_path"] = str(file)
                    row[kind + "_rel"] = file.relative_to(self.directory).as_posix()
        self.history = ProjectHistory(self, history, self._selected())

    def _selected(self):
        return self["panels"][0]["id"] if self["panels"] else None

    def save(self, label):
        step = self.history.change(self, self._selected(), label)
        if not step and not self.pending:
            return self
        steps, cursor = self.history.appended(step)
        document = {**self, "updated_at": int(time.time())}
        if steps:
            document[HISTORY_KEY] = ProjectHistory.payload(steps, cursor)
        self.revision = store.save_project(self.root, document, self.revision, media=self.pending)
        self["updated_at"] = document["updated_at"]
        self.history.steps, self.history.cursor = steps, cursor
        self.history.reset_baseline(self, self._selected())
        self.pending.clear()
        return self

    def _new_media(self, source, folder):
        path = Path(source)
        suffix = path.suffix.lower()
        if not suffix or not path.is_file():
            raise ValueError("未生成有效的媒体文件")
        relative = f"{folder}/{uuid.uuid4().hex}{suffix}"
        self.pending[relative] = path
        return relative

    def source_image(self, panel):
        rel = panel.get("image_rel")
        if rel in self.pending:
            return self.pending[rel]
        return local_file(self.directory, rel)

    def replace_image(self, panel, source, *, derived=False):
        with Image.open(source) as image:
            width, height = image.size
            image.verify()
        if derived and not panel.get("backup_rel"):
            panel["backup_rel"] = self._new_media(self.source_image(panel), "backups")
        if not derived:
            panel["backup_rel"] = None
        relative = self._new_media(source, "images")
        panel.update(image_rel=relative, image_path=str(self.directory / relative),
                     width=width, height=height, ver=time.time_ns() // 1_000_000)
        panel.pop("cleanup_revision", None)

    def replace_audio(self, panel, result):
        relative = self._new_media(result["audio_path"], "audio")
        panel.update(audio_rel=relative, audio_path=str(self.directory / relative),
                     caption_cues=result.get("caption_cues", []),
                     caption_source_text=(panel.get("text") or "").strip(),
                     duration=result["duration"], ver=time.time_ns() // 1_000_000)
        if result.get("audio_duration"):
            panel["audio_duration"] = result["audio_duration"]
        else:
            panel.pop("audio_duration", None)

    def add_panel(self, source=None, text="", duration=3.5, insert_index=None):
        panel = store.make_blank_panel(text, duration)
        if source:
            self.replace_image(panel, source)
        if type(insert_index) is int and 0 <= insert_index <= len(self["panels"]):
            self["panels"].insert(insert_index, panel)
        else:
            self["panels"].append(panel)
        return panel
