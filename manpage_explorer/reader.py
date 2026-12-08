# Reader schemes and ManualHighlighter from Repolindo 0.0.1-exp7.
# Copyright (C) 2026 brunonlinespace; GPL-3.0-or-later
import re
from PyQt6.QtGui import QColor, QFont, QSyntaxHighlighter, QTextCharFormat
READER_SCHEMES = {
    "manual-dark": {
        "label": "Manual — Dark",
        "background": "#151719",
        "foreground": "#e6e6e6",
        "heading": "#9cdcfe",
        "option": "#d7ba7d",
        "reference": "#4ec9b0",
        "variable": "#c586c0",
        "path": "#ce9178",
        "semantic": True,
    },
    "manual-light": {
        "label": "Manual — Light",
        "background": "#ffffff",
        "foreground": "#202124",
        "heading": "#005a9c",
        "option": "#8a5200",
        "reference": "#00695c",
        "variable": "#7b1fa2",
        "path": "#a31515",
        "semantic": True,
    },
    "plain-dark": {
        "label": "Plain — Dark",
        "background": "#151719",
        "foreground": "#e6e6e6",
        "semantic": False,
    },
    "plain-light": {
        "label": "Plain — Light",
        "background": "#ffffff",
        "foreground": "#202124",
        "semantic": False,
    },
}
READER_SCHEME_ORDER = tuple(READER_SCHEMES)

_OPTION_RE = re.compile(r"(?<![\w-])--?[A-Za-z0-9][A-Za-z0-9-]*")
_REFERENCE_RE = re.compile(r"\b[A-Za-z0-9_.:+-]+\([0-9A-Za-z]+\)")
_VARIABLE_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")
_PATH_RE = re.compile(r"(?<![\w.])/(?:[^\s,;:()<>]+)")


class ManualHighlighter(QSyntaxHighlighter):
    """Cheap block-local semantic highlighting for already-rendered man text."""

    def __init__(self, document) -> None:
        super().__init__(document)
        self._active = True
        self._semantic = True
        self._formats: dict[str, QTextCharFormat] = {}
        self.configure(READER_SCHEMES["manual-dark"], active=True)

    @staticmethod
    def _format(colour: str, *, bold: bool = False) -> QTextCharFormat:
        value = QTextCharFormat()
        value.setForeground(QColor(colour))
        if bold:
            value.setFontWeight(QFont.Weight.Bold)
        return value

    def configure(self, scheme: dict, *, active: bool) -> None:
        self._active = bool(active)
        self._semantic = bool(scheme.get("semantic", False))
        if self._semantic:
            self._formats = {
                "heading": self._format(str(scheme["heading"]), bold=True),
                "option": self._format(str(scheme["option"])),
                "reference": self._format(str(scheme["reference"])),
                "variable": self._format(str(scheme["variable"])),
                "path": self._format(str(scheme["path"])),
            }
        else:
            self._formats = {}
        self.rehighlight()

    def set_active(self, active: bool) -> None:
        value = bool(active)
        if value == self._active:
            return
        self._active = value
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        if not self._active or not self._semantic or not text:
            return
        stripped = text.strip()
        # Rendered man section headings are normally unindented all-caps lines.
        if (
            text == stripped
            and 1 < len(stripped) <= 80
            and any(ch.isalpha() for ch in stripped)
            and stripped.upper() == stripped
            and "(" not in stripped
        ):
            self.setFormat(0, len(text), self._formats["heading"])
            return
        for pattern, key in (
            (_REFERENCE_RE, "reference"),
            (_OPTION_RE, "option"),
            (_VARIABLE_RE, "variable"),
            (_PATH_RE, "path"),
        ):
            fmt = self._formats[key]
            for match in pattern.finditer(text):
                self.setFormat(match.start(), match.end() - match.start(), fmt)


