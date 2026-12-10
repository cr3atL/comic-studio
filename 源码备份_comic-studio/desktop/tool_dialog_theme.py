"""Local colors and control states shared by the editing tool dialogs."""
from string import Template

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPainter, QPalette, QPen
from PyQt6.QtWidgets import QCheckBox, QComboBox, QListView, QStyle, QStyleOptionButton


_LOBBY = dict(
    window="#212528", field="#292f33", surface="#262b2f", text="#f1f5f2",
    muted="#b5c0c0", border="#626e72", hover="#343d40", inactive="#353b3e",
    dim="#aeb8b8", focus="#9bd6bf", primary="#9bd6bf", on_primary="#14251e",
    primary_hover="#b2e2cf", selected="#395b50", on_selected="#f1faf5",
    error="#ffb4ad", warning="#f5ce87", canvas="#1b1e21",
)
_WORKBENCH = dict(
    window="#ffffff", field="#ffffff", surface="#f5f7f8", text="#23313b",
    muted="#4f616e", border="#85949e", hover="#e9f0f3", inactive="#edf0f2",
    dim="#52616d", focus="#226f60", primary="#246b59", on_primary="#ffffff",
    primary_hover="#185845", selected="#d2eae1", on_selected="#184d40",
    error="#a52c26", warning="#805009", canvas="#edf1f3",
)


_STYLE = Template("""
QWidget { color:$text; font-family:"Microsoft YaHei UI","Microsoft YaHei",sans-serif; font-size:14px; }
QDialog, QMessageBox, QWidget#toolBody { background:$window; }
QLabel, QCheckBox { background:transparent; border:0; }
QLabel#muted { color:$muted; }
QLabel[state="success"] { color:$focus; }
QLabel[state="error"] { color:$error; }
QLabel[state="warning"] { color:$warning; }
QFrame#testPanel, QFrame#panelCard {
    background:$surface; border:1px solid $border; border-radius:6px;
}
QFrame#panelCard[chosen="true"] { background:$selected; border:2px solid $focus; }
QLabel#previewImage, QScrollArea#imageArea, QWidget#imageViewport { background:$canvas; }
QScrollArea { background:$window; border:0; }
QPushButton, QToolButton, QComboBox, QLineEdit, QPlainTextEdit {
    background:$field; color:$text; border:1px solid $border; border-radius:5px;
    padding:0 9px; min-height:32px;
    selection-background-color:$selected; selection-color:$on_selected;
}
QPlainTextEdit { padding:5px 9px; }
QLineEdit, QPlainTextEdit { placeholder-text-color:$muted; }
QLineEdit:read-only, QPlainTextEdit:read-only { background:$surface; color:$text; }
QPlainTextEdit[state="error"] { color:$error; }
QPlainTextEdit[state="warning"] { color:$warning; }
QPlainTextEdit[state="success"] { color:$focus; }
QPushButton, QToolButton { background:$surface; padding:0 11px; }
QPushButton:hover, QToolButton:hover, QComboBox:hover { background:$hover; }
QPushButton:pressed, QToolButton:pressed, QPushButton:checked { background:$selected; color:$on_selected; }
QPushButton#primary { background:$primary; color:$on_primary; border-color:$primary; font-weight:bold; }
QPushButton#primary:hover { background:$primary_hover; }
QComboBox { padding-right:26px; combobox-popup:0; }
QComboBox::drop-down { border:0; width:24px; }
QComboBox::down-arrow { image:none; }
QComboBox QLineEdit { background:transparent; border:0; padding:0; min-height:0; }
QAbstractItemView {
    background:$field; color:$text; border:1px solid $border; padding:2px;
    selection-background-color:$selected; selection-color:$on_selected;
}
QAbstractItemView::item { min-height:28px; padding:1px 8px; }
QAbstractItemView::item:selected { background:$selected; color:$on_selected; }
QMenu { background:$field; color:$text; border:1px solid $border; padding:4px; }
QMenu::item { background:$field; color:$text; padding:6px 18px; }
QMenu::item:selected { background:$selected; color:$on_selected; }
QMenu::item:disabled { background:$field; color:$dim; }
QMenu::separator { height:1px; background:$border; margin:3px 7px; }
QCheckBox { spacing:7px; padding:3px 2px; border:2px solid transparent; }
QCheckBox::indicator { width:14px; height:14px; background:$field; border:1px solid $border; border-radius:3px; }
QCheckBox::indicator:checked { background:#246b59; border-color:$focus; image:none; }
QSlider { border:2px solid transparent; border-radius:4px; }
QSlider::groove:horizontal { height:4px; background:$border; }
QSlider::handle:horizontal { width:14px; margin:-5px 0; border-radius:7px; background:$focus; }
QCheckBox:focus, QSlider:focus, QPushButton:focus, QToolButton:focus,
QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus { border:2px solid $focus; }
QPushButton#primary:focus { border:2px solid $on_primary; }
QComboBox QLineEdit:focus { border:0; }
QPushButton:disabled, QPushButton#primary:disabled, QToolButton:disabled, QComboBox:disabled,
QLineEdit:disabled, QPlainTextEdit:disabled {
    color:$dim; background:$inactive; border-color:$border; placeholder-text-color:$dim;
}
QCheckBox:disabled, QLabel:disabled, QAbstractItemView::item:disabled { color:$dim; }
QScrollBar:vertical { background:$window; width:10px; margin:0; }
QScrollBar:horizontal { background:$window; height:10px; margin:0; }
QScrollBar::handle:vertical { background:$border; min-height:24px; border-radius:4px; }
QScrollBar::handle:horizontal { background:$border; min-width:24px; border-radius:4px; }
QScrollBar::add-line, QScrollBar::sub-line { width:0; height:0; }
QScrollBar::add-page, QScrollBar::sub-page { background:$window; }
QToolTip { background:$surface; color:$text; border:1px solid $border; padding:4px; }
""")


def apply_tool_theme(dialog, width, height):
    colors = _LOBBY
    owner = dialog.parentWidget()
    while owner is not None:
        if owner.inherits("BrowserPane") or owner.inherits("StoryboardPane"):
            colors = _WORKBENCH
            break
        owner = owner.parentWidget()
    # Native subcontrols and transient popup windows also consult these palette roles.
    palette = dialog.palette()
    role = QPalette.ColorRole
    for key, name in (
        (role.Window, "window"), (role.WindowText, "text"), (role.Base, "field"),
        (role.AlternateBase, "surface"), (role.Text, "text"), (role.Button, "surface"),
        (role.ButtonText, "text"), (role.PlaceholderText, "muted"),
        (role.Highlight, "selected"), (role.HighlightedText, "on_selected"),
    ):
        palette.setColor(key, QColor(colors[name]))
    for key in (role.WindowText, role.Text, role.ButtonText, role.PlaceholderText):
        palette.setColor(QPalette.ColorGroup.Disabled, key, QColor(colors["dim"]))
    dialog.setPalette(palette)
    dialog.setStyleSheet(_STYLE.substitute(colors))
    screen = dialog.screen().availableGeometry()
    dialog.resize(min(width, screen.width() - 24), min(height, screen.height() - 60))


def set_state(widget, key, value):
    widget.setProperty(key, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


class ToolComboBox(QComboBox):
    """Keep the native keyboard behavior and draw an arrow in the active text color."""
    def __init__(self):
        super().__init__()
        self.setView(QListView(self))

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(self.palette().buttonText().color(), 1.7,
                            Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        x, y = self.width() - 14, self.height() // 2
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)


class ToolCheckBox(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            option = QStyleOptionButton()
            self.initStyleOption(option)
            mark = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self).center()
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(Qt.GlobalColor.white, 1.8,
                                Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            x, y = mark.x(), mark.y()
            painter.drawLine(x - 4, y, x - 1, y + 3)
            painter.drawLine(x - 1, y + 3, x + 5, y - 4)
