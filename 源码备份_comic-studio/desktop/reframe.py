"""Reopen the full source after drafting, including for rows created by a previous split."""
from pathlib import Path

from PIL import Image
from PyQt6.QtWidgets import QMessageBox

from desktop.shot_editor import ShotEditorDialog
from engines.direction_plan import image_hash
from engines.shot_candidates import analyze_shot, frame_suggestions
from engines.shot_sources import FULL, apply_crop, checked_box, regions, source_path


def edit_source(board, pid):
    if board.has_running_task() or not board.flush_pending_save():
        return
    index, original = board._find_panel(pid)
    if not original:
        return
    directory = Path(board._proj_dir(board.project["id"]))
    aspect = (board.project.get("smart_direction") or {}).get("aspect", "4:3")
    old = board.project
    selection = board.selected_panel_id
    created = []
    try:
        source = source_path(directory, original)
        with Image.open(source) as image:
            raw = image.convert("RGB")
        known = regions(original.get("focus_regions"))
        if known:
            visual = [{**r, "kind": "subject" if r["kind"] in ("action", "scene") else r["kind"]} for r in known]
            analysis = frame_suggestions(raw, aspect, visual, [])
        else:
            analysis = analyze_shot(raw, aspect)
        initial = tuple(checked_box(original.get("source_rect")) or FULL)
        editor = ShotEditorDialog(dict(image=raw, number=original.get("source_number", index+1),
                                       crop=initial, analysis=analysis), aspect, board)
        try:
            if not editor.exec():
                return
            boxes = editor.crops
        finally:
            editor.deleteLater()
        panels = list(old["panels"])
        current = dict(original)
        current.update(source_manual=True, source_image_id=image_hash(source),
                       focus_regions=known or analysis["regions"])
        for n, box in enumerate(boxes):
            row = current
            if n:
                row = board._make_blank_panel()
                for key in ("source_image_id", "source_number", "focus_regions", "backup_rel"):
                    if key in current:
                        row[key] = current[key]
                row["source_manual"] = True
                if not row.get("backup_rel"):
                    row["image_rel"] = original.get("image_rel")
                    row["image_path"] = original.get("image_path")
                panels.insert(index+n, row)
            if n or tuple(box) != initial:
                if not apply_crop(row, directory, list(box), created, manual=True):
                    raise ValueError("取景范围过小，请重新框选。")
                for key in ("subject_override", "jianying_motion", "framing_review"):
                    row.pop(key, None)
        panels[index] = current
        board.project = {**old, "panels": panels}
        board.selected_panel_id = pid
        board._save_project("调整取景与拆镜")
    except (OSError, ValueError) as exc:
        board.project = old
        board.selected_panel_id = selection
        for path in created:
            path.unlink(missing_ok=True)
        QMessageBox.warning(board, "取景未保存", str(exc))
        return
    board._rebuild_rows()
    board._scroll_to_panel_soon(pid)
