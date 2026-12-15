"""Resolve a stale desktop edit without replacing the current project."""
from PyQt6.QtWidgets import QMessageBox


def resolve_conflict(board, error):
    box = QMessageBox(QMessageBox.Icon.Warning, "工程已变更", str(error), parent=board)
    export = box.addButton("另存交接包", QMessageBox.ButtonRole.ActionRole)
    text = box.addButton("另存文案", QMessageBox.ButtonRole.ActionRole)
    discard = box.addButton("放弃本次编辑", QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton("继续编辑", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    choice = box.clickedButton()
    if choice is export:
        board._write_handoff_package()
    elif choice is text:
        try:
            board._download_script_txt()
        except OSError as exc:
            QMessageBox.warning(board, "文案导出失败", str(exc))
    elif choice is discard:
        if QMessageBox.question(board, "确认放弃", "放弃本窗口尚未保存的修改？磁盘中的工程会保留。",
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        board._project_dirty = False
        if board._managed_workspace:
            board.return_to_lobby.emit()
        else:
            board._load_all_projects()
