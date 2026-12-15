"""Display every broken reference without expanding a message box beyond the screen."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout


def show_handoff_error(parent, title, error):
    issues = getattr(error, "issues", None) or (str(error) or title,)
    details = "\n".join(issues)
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    if len(issues) > 1:
        layout.addWidget(QLabel(f"发现 {len(issues)} 项问题"))
    if len(issues) == 1 and len(details) < 80:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.setText(details)
        label.setWordWrap(True)
        label.setMinimumWidth(320)
        layout.addWidget(label)
    else:
        view = QPlainTextEdit()
        view.setPlainText(details)
        view.setAccessibleName("交接问题清单")
        view.setReadOnly(True)
        layout.addWidget(view)
        dialog.resize(560, 320)
    buttons = QDialogButtonBox()
    copy = buttons.addButton("复制详情", QDialogButtonBox.ButtonRole.ActionRole)
    copy.clicked.connect(lambda: QApplication.clipboard().setText(details))
    close = buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
    close.setDefault(True)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()
