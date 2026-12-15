"""Stable, normalized source geometry, independent of the current row number."""
import math
from pathlib import Path
import uuid

from PIL import Image
from engines.direction_plan import image_hash
from engines.project_store import project_media_dir
from portable_update import safe_path, UpdateError

FULL = [0., 0., 1., 1.]
SOURCE_KEYS = ("source_rect", "source_image_id", "source_number", "source_manual", "focus_regions",
               "draft_regions", "shot_anchor", "shot_role", "shot_note", "original_order", "direction_plan", "motion_plan")


def forget_source(panel):
    for key in SOURCE_KEYS:
        panel.pop(key, None)


def checked_box(value):
    if (isinstance(value, (list, tuple)) and len(value) == 4
            and all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in value)):
        l, t, r, b = value
        if r-l >= .005 and b-t >= .005:
            return list(value)
    return None


def regions(values):
    found = []
    for item in values[:24] if isinstance(values, list) else ():
        if not isinstance(item, dict):
            continue
        box = checked_box(item.get("box"))
        confidence = item.get("confidence", 0.)
        if not box or type(confidence) not in (float, int) or not 0 <= confidence <= 1:
            continue
        label, kind = item.get("label", ""), item.get("kind", "subject")
        if not isinstance(label, str) or not isinstance(kind, str):
            continue
        found.append(dict(box=box, label=label.strip()[:60], kind=kind[:24], confidence=confidence))
    return found


def sub_box(rect, sub):
    left, top, right, bottom = rect
    return [left + (right-left)*sub[0], top + (bottom-top)*sub[1],
            left + (right-left)*sub[2], top + (bottom-top)*sub[3]]


def box_pixels(box, size):
    width, height = size
    return tuple(round(x*y) for x, y in zip(box, (width, height, width, height)))


def local_region(box, rect):
    """Return None if the actual subject center was cropped away."""
    left, top, right, bottom = rect
    x, y = (box[0]+box[2])/2, (box[1]+box[3])/2
    if not left <= x <= right or not top <= y <= bottom:
        return None
    return ((x-left)/(right-left), (y-top)/(bottom-top))


def source_path(directory, panel, *, original=True):
    # Limit image reads for external vision to project-owned files even if an
    # imported document contains an unrelated local absolute path.
    directory = Path(directory).absolute()
    rel = (panel.get("backup_rel") if original else None) or panel.get("image_rel")
    path = Path(rel or panel.get("image_path") or "")
    if not path.is_absolute():
        path = directory / path
    if (".." in path.parts or path.parent not in (directory / "images", directory / "backups")
            or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp")):
        raise ValueError("仅支持工程内的分镜图片，请先将图片导入工程。")
    try:
        path = safe_path(path)
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("原始漫画格缺失或包含链接，请检查素材。")
    except UpdateError as exc:
        raise ValueError("素材路径包含链接。") from exc
    return path


def _write_image(im, directory, created):
    path = directory / f"shot_{uuid.uuid4().hex}.png"
    with path.open("xb") as stream:
        created.append(path)
        # No EXIF, arbitrary text or recursive PIL references in project files.
        image = im.convert("RGB")
        image.info.clear()
        image.save(stream, "PNG")
    return path


def bind_slice(panel, im, directory, created, originals):
    forget_source(panel)
    rect = checked_box(im.info.get("comic_crop")) or list(FULL)
    original = im.info.get("comic_source")
    if isinstance(original, Image.Image) and rect != FULL:
        key = id(original)
        if key not in originals:
            backups = project_media_dir(directory.parent, directory.name, "backups")
            originals[key] = _write_image(original, backups, created)
        path = originals[key]
        panel["backup_rel"] = path.relative_to(directory).as_posix()
    else:
        path = Path(panel["image_path"])
        rect = list(FULL)
    panel.update(source_image_id=image_hash(path), source_rect=rect,
                 source_manual=bool(im.info.get("comic_manual")), focus_regions=regions(im.info.get("comic_regions")))
    if type(im.info.get("comic_index")) is int:
        panel["source_number"] = im.info["comic_index"]


def apply_crop(panel, directory, box, created, *, manual=False):
    """Create an immutable working image, retaining a full-size source for later changes."""
    if not checked_box(box) or (not manual and (panel.get("source_manual") or box == panel.get("source_rect", FULL))):
        return False
    src = source_path(directory, panel)
    if panel.get("source_image_id") and image_hash(src) != panel["source_image_id"]:
        raise ValueError("原图已变化，请重新核对取景。")
    with Image.open(src) as original:
        bounds = box_pixels(box, original.size)
        if min(bounds[2]-bounds[0], bounds[3]-bounds[1]) < (1 if manual else 32):
            return False
        if not panel.get("backup_rel"):
            backup = _write_image(original, project_media_dir(directory.parent, directory.name, "backups"), created)
            panel["backup_rel"] = backup.relative_to(directory).as_posix()
            # Re-encoding a legacy JPEG to a lossless PNG changes the byte hash.
            panel["source_image_id"] = image_hash(backup)
        image = original.crop(bounds)
        path = _write_image(image, project_media_dir(directory.parent, directory.name, "images"), created)
        panel.update(source_rect=box, image_path=str(path), image_rel=path.relative_to(directory).as_posix(),
                     width=image.width, height=image.height, upscaled=False, ver=path.stat().st_mtime_ns // 1000000)
    for key in ("cleanup_revision", "motion_plan", "direction_plan", "subject_fx", "subject_fy"):
        panel.pop(key, None)
    return True
