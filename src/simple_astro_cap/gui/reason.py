"""The line under a greyed control that says why it is greyed."""

from __future__ import annotations

from PySide6.QtCore import QSize
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QFormLayout, QLabel, QSizePolicy


class ReasonLabel(QLabel):
    """Small muted text on a form row of its own, added under the last row.

    The row is hidden while there is nothing to say. The text wraps to the
    width the form already has and asks for none itself, so it can neither
    widen the panel nor sit over another control.
    """

    def __init__(self, form: QFormLayout, span: bool = False) -> None:
        super().__init__()
        self._form = form
        self.setWordWrap(True)
        # Expanding, with a width hint of nothing (below): the form gives it
        # the width of the field column and it adds nothing to that width.
        # Its height is set here to what the text needs at that width
        # (_fit): left to itself the form allows a line too many.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        font = self.font()
        font.setItalic(True)
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 0.9)
        self.setFont(font)
        # Quieter than a label, plainer than a greyed control: it is there to be read.
        palette = self.palette()
        colour = palette.color(QPalette.ColorRole.WindowText)
        colour.setAlphaF(0.7)
        palette.setColor(QPalette.ColorRole.WindowText, colour)
        self.setPalette(palette)
        if span:
            form.addRow(self)
        else:
            form.addRow("", self)  # under the field, not under its label
        form.setRowVisible(self, False)

    def sizeHint(self) -> QSize:
        return QSize(0, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def _fit(self) -> None:
        if self.text() and self.width() > 0:
            self.setFixedHeight(self.heightForWidth(self.width()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def say(self, text: str) -> None:
        """Show ``text``, or hide the row when it is empty."""
        if text != self.text():
            self.setText(text)
            self._fit()
        self._form.setRowVisible(self, bool(text))
