"""A handoff contains only the current, editable cut and its explicitly referenced media."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid
import zipfile
import zlib

from PIL import Image

from config import write_json_atomic
from engines.handoff_fields import HandoffError
from engines.handoff_html import _build_offline_html
from engines.handoff_media import MAX_MANIFEST, archive_members, prepare, validate_media


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise HandoffError("交接包工程清单有重名字段。")
    return values


def _manifest(archive):
    members = archive_members(archive)
    try:
        raw = archive.read("project.json").decode("utf-8-sig")
        project = json.loads(raw, object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HandoffError("无法读取交接包工程清单。") from exc
    return prepare(project, members=members)


def _media_error(label, path, exc):
    reason = "媒体损坏或无法读取" if isinstance(exc, (OSError, zipfile.BadZipFile)) else str(exc)
    return f"{label} · {reason} · {path.name}"


def _write_handoff_zip(project, target, master_audio_path, project_dir):
    document, media = prepare(project, project_dir=project_dir, master_audio_path=master_audio_path)
    document["exported_at"] = int(time.time())
    raw = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False).encode()
    if len(raw) > MAX_MANIFEST:
        raise HandoffError("工程清单过大，请分集导出。")
    previews, issues = {}, []
    with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED) as archive:
        for name, (source, label) in media.items():
            try:
                before = source.stat()
                preview = validate_media(source, preview=name.startswith("images/"))
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                issues.append(_media_error(label, source, exc))
                continue
            if preview:
                previews[name] = preview
            with source.open("rb") as src, archive.open(name, "w", force_zip64=before.st_size >= 2**31) as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
                after = os.fstat(src.fileno())
                if (not os.path.samestat(before, after) or before.st_size != after.st_size
                        or before.st_mtime_ns != after.st_mtime_ns):
                    issues.append(f"{label} · 文件在交接期间发生变化 · {source.name}")
        if issues:
            raise HandoffError(issues)

        rows, lines = [], []
        for i, panel in enumerate(document["panels"]):
            text = panel["text"].strip()
            if text:
                lines.append(text)
            rows.append({**panel, "idx": i, "img_rel": panel["image_rel"], "text": text,
                         "img_data_uri": previews.get(panel["image_rel"], "")})
        words = sum(len(text.replace(" ", "").replace("\n", "")) for text in lines)
        archive.writestr("分镜图文对照表.html", _build_offline_html(document["name"], rows, words))
        archive.writestr("完整文案.txt", "\n".join(lines))
        archive.writestr("project.json", raw)

    return {"panel_count": len(rows), "total_words": words,
            "image_count": sum(bool(p["image_rel"]) for p in rows),
            "audio_count": sum(bool(p["audio_rel"]) for p in rows),
            "backup_count": sum(bool(p["backup_rel"]) for p in rows),
            "has_master_audio": bool(document["master_audio_rel"])}


def export_handoff_zip(project, zip_output_path, master_audio_path=None, project_dir=None):
    """Replace an approved output only after validating its references and reading all ZIP CRCs."""
    output = Path(zip_output_path).absolute()
    if output.suffix.lower() != ".zip":
        raise HandoffError("请选择 .zip 格式的交接包文件名。")
    with tempfile.TemporaryDirectory(prefix=".handoff-", dir=output.parent) as temp:
        stage = Path(temp) / "package.zip"
        result = _write_handoff_zip(project, stage, master_audio_path, project_dir)
        with zipfile.ZipFile(stage) as archive:
            _manifest(archive)
            damaged = archive.testzip()
            if damaged:
                raise HandoffError(f"交接包写入校验失败 · {damaged}")
        stage.replace(output)
    return {"zip_path": zip_output_path, **result}


def import_handoff_zip(zip_path, projects_root):
    """Read only allowlisted materials into a private stage, then publish a new project."""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            return _import_project(archive, projects_root)
    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
        raise HandoffError("交接包损坏或不完整，请重新导出。") from exc


def _import_project(archive, projects_root):
    root = Path(projects_root).resolve()
    pid = "proj_" + uuid.uuid4().hex[:8]
    pdir = root / pid
    document, media = _manifest(archive)
    # Validate the CRCs of the offline preview and text too, but never copy or render them.
    for name in set(archive.namelist()) - media.keys() - {"project.json"}:
        if not name.endswith("/"):
            with archive.open(name) as stream:
                while stream.read(1024 * 1024):
                    pass
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".handoff-", dir=root) as temp:
        stage = Path(temp) / "project"
        for sub in ("images", "audio", "backups"):
            (stage / sub).mkdir(parents=True)
        issues = []
        for name, (_, label) in media.items():
            target = stage / name
            try:
                with archive.open(name) as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                validate_media(target)
            except (OSError, ValueError, Image.DecompressionBombError, zipfile.BadZipFile) as exc:
                issues.append(_media_error(label, target, exc))
        if issues:
            raise HandoffError(issues)
        now = time.time()
        document.update(id=pid, name=document["name"] + "_导入", created_at=int(now), updated_at=int(now))
        for panel in document["panels"]:
            panel["ver"] = int(now * 1000)
            for field in ("image", "audio"):
                rel = panel[field + "_rel"]
                panel[field + "_path"] = str(pdir / rel) if rel else None
        write_json_atomic(stage / "project.json", document)
        if os.path.lexists(pdir):
            raise FileExistsError(f"目标工程已存在 · {pid}")
        stage.rename(pdir)
    return document
