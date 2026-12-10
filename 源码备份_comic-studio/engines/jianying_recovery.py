"""Decode Jianying documents and restore omitted timeline material settings."""

import base64
import binascii
import json
import os
from collections import Counter
from pathlib import Path

from diagnostics import LOGGER


# File format from JY-Draft-Decrypt (MIT), commit 4c63c9a035f8c72c1202c900e2d928df6f6dfcce.
# See the bundled JY-Draft-Decrypt license in _internal/licenses.
_MUX_OFFSETS = (0, 7, 20, 33, 40, 47, 59, 66, 76, 89, 99, 127)
_FIELD_SIZE = 4
_TAG_SIZE = 16

DRAFT_ROOT_MARKER = "##_draftpath_placeholder_0E685133-18CE-45ED-8CB8-2904A212EC80_##"
DRAFT_DOCUMENTS = (
    "draft_content.json", "draft_info.json", "template.json",
    "draft_content.json.bak", "draft_info.json.bak", "template.json.bak", "template-2.tmp",
)


class DraftDecodeError(ValueError):
    """The draft document is neither supported JSON nor a supported envelope."""


def read_draft_json(path, root):
    raw = path.read_bytes()
    payload = raw.removeprefix(b"\xef\xbb\xbf").strip()
    name = path.relative_to(root).as_posix()
    encrypted = not payload.startswith(b"{")
    if encrypted:
        if len(payload) < _MUX_OFFSETS[-1] + _FIELD_SIZE:
            raise DraftDecodeError("草稿文件长度不符合加密格式")

        fields = []
        payload_parts = []
        previous = 0
        for offset in _MUX_OFFSETS:
            fields.append(payload[offset:offset + _FIELD_SIZE])
            payload_parts.append(payload[previous:offset])
            previous = offset + _FIELD_SIZE
        payload_parts.append(payload[previous:])
        try:
            ciphertext = base64.b64decode(b"".join(payload_parts), validate=True)
        except binascii.Error as exc:
            raise DraftDecodeError("草稿文件编码不符合加密格式") from exc
        if len(ciphertext) <= _TAG_SIZE:
            raise DraftDecodeError("草稿密文缺少完整性校验数据")

        try:
            from Crypto.Cipher import AES
            cipher = AES.new(b"".join(fields[:8]), AES.MODE_GCM, nonce=b"".join(fields[8:]))
        except (ImportError, OSError) as exc:
            raise RuntimeError("无法加载剪映草稿解密组件。请查看日志并检查便携版运行库。") from exc
        try:
            payload = cipher.decrypt_and_verify(ciphertext[:-_TAG_SIZE], ciphertext[-_TAG_SIZE:])
        except ValueError as exc:
            raise DraftDecodeError("剪映草稿解密校验失败，文件可能损坏或采用其他格式") from exc

    try:
        doc = json.loads(payload.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise DraftDecodeError("草稿内容无法读取为 JSON") from exc
    if not isinstance(doc, dict):
        raise DraftDecodeError("草稿的 JSON 结构无效")
    if encrypted:
        LOGGER.info("Jianying encrypted document decoded; file=%s bytes=%d", name, len(payload))
    return doc, encrypted


def _material_index(materials):
    index = {}
    for group, entries in materials.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            key = entry["id"]
            value = (group, entry)
            if key in index and index[key] != value:
                raise DraftDecodeError("剪映草稿包含内容不同但 ID 相同的素材")
            index[key] = value
    return index


def restore_timeline_materials(doc, backups, name):
    materials = doc.get("materials")
    if not isinstance(materials, dict):
        return
    references = set()
    for track in doc.get("tracks") or []:
        for segment in track.get("segments") or []:
            for ref in (segment.get("material_id"), *(segment.get("extra_material_refs") or [])):
                if isinstance(ref, str) and ref:
                    references.add(ref)
    missing = references - _material_index(materials).keys()
    if not missing:
        return
    restored = Counter()
    for backup in backups:
        if backup.get("id") != doc.get("id") or backup.get("tracks") != doc.get("tracks"):
            continue
        backup_materials = backup.get("materials")
        if not isinstance(backup_materials, dict):
            continue
        for material_id, (group, entry) in _material_index(backup_materials).items():
            if material_id in missing:
                materials.setdefault(group, []).append(entry)
                missing.remove(material_id)
                restored[group] += 1
        if not missing:
            break
    if restored:
        LOGGER.info("Jianying timeline settings restored; file=%s references=%d recovered=%d groups=%s",
                    name, len(references), sum(restored.values()), dict(restored))
    if missing:
        LOGGER.warning("Jianying timeline has unresolved material references; file=%s count=%d", name, len(missing))


def stage_recovered_documents(root):
    """Restore timelines from an extracted pack without altering the user's input."""
    directories = [root]
    timelines = root / "Timelines"
    if timelines.is_dir():
        directories.extend(folder for folder in timelines.iterdir() if folder.is_dir())
    documents = {}
    encrypted_files = set()
    for directory in directories:
        names = DRAFT_DOCUMENTS + (("draft_meta_info.json",) if directory == root else ())
        for name in names:
            path = directory / name
            if not path.is_file():
                continue
            try:
                doc, encrypted = read_draft_json(path, root)
            except DraftDecodeError as exc:
                LOGGER.warning("Jianying package document not decoded; file=%s reason=%s",
                               path.relative_to(root).as_posix(), exc)
                continue
            documents[path] = doc
            if encrypted:
                encrypted_files.add(path)
    if not encrypted_files:
        return False, {}

    for path in documents:
        if path.name in ("draft_content.json", "draft_info.json", "template.json"):
            companions = (path.with_name(path.name + ".bak"), path.with_name("template-2.tmp"))
            restore_timeline_materials(documents[path], (documents[p] for p in companions if p in documents),
                                       path.relative_to(root).as_posix())

    effect_sources = _collect_effect_resources(documents.values())
    for path, doc in documents.items():
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return True, effect_sources


def _collect_effect_resources(documents):
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return {}
    cache = (Path(local_app_data) / "JianyingPro/User Data/Cache/effect").resolve()
    resources = {}
    discovered = {}
    for doc in documents:
        materials = doc.get("materials")
        if not isinstance(materials, dict):
            continue
        for effect in materials.get("video_effects") or []:
            raw = effect.get("path", "")
            resource_id = effect.get("resource_id") or effect.get("effect_id")
            if not isinstance(raw, str) or not raw or raw.startswith(DRAFT_ROOT_MARKER + "/"):
                continue
            if not isinstance(resource_id, str) or not resource_id.isascii() or not resource_id.isdecimal():
                continue
            path = Path(raw)
            if not path.is_absolute():
                continue
            path = path.resolve()
            effect_cache = (cache / resource_id).resolve()
            if not effect_cache.is_relative_to(cache) or not path.is_relative_to(effect_cache):
                continue
            if path not in discovered:
                if not (path / "config.json").is_file():
                    LOGGER.warning("Jianying effect cache unavailable; resource_id=%s", resource_id)
                    continue
                parts = path.relative_to(cache)
                prefix = "ImportedMaterials/Effects/" + parts.as_posix()
                files = {
                    prefix + "/" + item.relative_to(path).as_posix(): item
                    for item in path.rglob("*") if item.is_file() and item.resolve().is_relative_to(path)
                }
                resources.update(files)
                discovered[path] = prefix
                LOGGER.info("Jianying effect resources staged; resource_id=%s files=%d", resource_id, len(files))
            effect["path"] = DRAFT_ROOT_MARKER + "/" + discovered[path]
    return resources

