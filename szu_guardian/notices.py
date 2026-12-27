"""Read the same plain-text notices in source and one-file builds."""
from pathlib import Path

from PySide6.QtWidgets import QComboBox, QDialog, QTextEdit, QVBoxLayout

DOCUMENTS = (
    ("项目与协议来源", "THIRD_PARTY_NOTICES.md"),
    ("项目许可 · MIT", "LICENSE"),
    ("Vidar-Team · MIT", "licenses/Vidar-Team-MIT.txt"),
    ("Apache License 2.0", "licenses/Apache-2.0.txt"),
    ("组件说明", "COMPONENTS.md"),
    ("Qt · GNU LGPL 3.0", "licenses/LGPL-3.0.txt"),
    ("GNU GPL 3.0", "licenses/GPL-3.0.txt"),
    ("OpenSSL", "licenses/OpenSSL-3.5.9.txt"),
    ("Python、运行库与打包工具", "licenses/Runtime-Notices.txt"),
)


def read(index: int) -> str:
    return (Path(__file__).resolve().parents[1] / DOCUMENTS[index][1]).read_text(encoding="utf-8")


class NoticeDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("开源许可与致谢")
        self.resize(720, 520)
        layout = QVBoxLayout(self)
        self.choose = QComboBox()
        self.choose.addItems([title for title, _ in DOCUMENTS])
        layout.addWidget(self.choose)
        self.view = QTextEdit()
        self.view.setReadOnly(True)
        layout.addWidget(self.view)
        self.choose.currentIndexChanged.connect(self.show_text)
        self.show_text(0)

    def show_text(self, index):
        try:
            text = read(index)
        except (OSError, UnicodeError):
            text = "未能读取许可文件。请检查程序完整性，或在项目源码中查看 " + DOCUMENTS[index][1]
        self.view.setPlainText(text)
