"""Compare duplicate candidates and collect choices for the import worker."""
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QRectF
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import RadioButton

from fluent_ui import visual
from fluent_ui.components.controls import ButtonPaint, CheckBox, TransparentToolButton
from fluent_ui.components.dialogs import NekoriDialog
from fluent_ui.components.hover_preview import PreviewImage
from fluent_ui.icons import Icon
from services.i18n import t


class DuplicateApplyCheckBox(ButtonPaint, CheckBox):
    """Use the shared keyboard-focus ring around the compact checkbox row."""

    def __init__(self, parent):
        super().__init__(parent)
        self._init_surface()
        self.setFocusPolicy(Qt.StrongFocus)

    def paintEvent(self, event):
        CheckBox.paintEvent(self, event)

    def focus_indicator_visible(self):
        return self.keyboard_focus_visible()

    def paint_focus_indicator(self, painter):
        width = min(self.width()-4, self.fontMetrics().horizontalAdvance(self.text())+34)
        painter.setPen(QPen(QColor(visual.accent()), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(QRectF(2, 2, max(0, width), max(0, self.height()-4)), 4, 4)


class ElidedLabel(QLabel):
    def __init__(self, text, parent):
        super().__init__(parent)
        self.full_text = text
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignCenter)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setToolTip(str(text))
        self.setText(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(self.full_text, Qt.ElideMiddle, self.contentsRect().width()))


class ComparisonBadge(QLabel):
    def __init__(self, text, parent):
        super().__init__(text, parent)
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignCenter)
        self.setFixedHeight(23)
        self.setFixedWidth(min(self.fontMetrics().horizontalAdvance(text)+22, 122))
        self.setToolTip(str(text))
        self.setText(self.fontMetrics().elidedText(text, Qt.ElideMiddle, self.width()-18))
        self.refresh_theme()
        visual.theme.changed.connect(self.refresh_theme)

    def refresh_theme(self):
        colors = visual.colors()
        self.setStyleSheet(f"color: {colors['text']}; background-color: {colors['control']};"
                           "border-radius: 8px; padding: 0 8px;")


class CandidatePreview(PreviewImage):
    def __init__(self, source, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(224)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.setAlignment(Qt.AlignCenter)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.advance)
        self.image = None
        self.frame = self.first = 0
        self.dimmed = False
        self.description = ''
        if isinstance(source, QImage):
            self.setPixmap(QPixmap.fromImage(source))
            self.description = f'{source.width()} × {source.height()} · {source.sizeInBytes()/1024:.1f} KiB'
            return
        from PIL import Image
        try:
            self.image = Image.open(source)
            self.first = self.frame = int(bool(self.image.info.get('default_image')))
            self.description = f'{self.image.width} × {self.image.height} · {Path(source).stat().st_size/1024:.1f} KiB'
            self.advance()
        except (OSError, ValueError, Image.DecompressionBombError):
            self.stop()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        if self.pixmap() is None or self.pixmap().isNull():
            painter.setPen(QColor(visual.colors()['text_secondary']))
            painter.drawText(self.rect().adjusted(0, 40, 0, 0), Qt.AlignCenter, t('无法预览'))
        if self.dimmed:
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(self.rect()), 8, 8)
            painter.setClipPath(clip)
            painter.fillRect(self.rect(), QColor(0, 0, 0, 84))

    def advance(self):
        if self.image is None:
            return
        try:
            self.image.seek(self.frame)
            duration = max(20, int(self.image.info.get('duration', 100) or 100))
            image = self.image.convert('RGBA')
            image.thumbnail((640, 480))
            frame = QImage(image.tobytes(), image.width, image.height, QImage.Format_RGBA8888).copy()
            self.setPixmap(QPixmap.fromImage(frame))
            if getattr(self.image, 'n_frames', 1) > 1:
                self.frame += 1
                if self.frame >= self.image.n_frames:
                    self.frame = self.first
                self.timer.start(duration)
        except (OSError, ValueError):
            self.stop()

    def stop(self):
        self.timer.stop()
        if self.image is not None:
            self.image.close()
            self.image = None


class DuplicateDialog(NekoriDialog):
    """Synchronous package imports retain their existing replace action."""

    def __init__(self, parent, existing, incoming, decide):
        super().__init__(parent, '发现重复表情')
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setModal(False)
        self.setWindowModality(Qt.NonModal)
        self.resize(700, 430)
        self.set_semantic('warning')
        self.previews = []
        self.choice = 'skip'
        comparison = QHBoxLayout()
        self.body.addLayout(comparison, 1)
        for title, source in (('已有表情', existing), ('本次导入', incoming)):
            column = QVBoxLayout()
            column.addWidget(QLabel(t(title), self))
            preview = CandidatePreview(source, self)
            self.previews.append(preview)
            column.addWidget(preview, 1)
            if isinstance(source, (str, Path)):
                column.addWidget(ElidedLabel(Path(source).name, self))
            column.addWidget(QLabel(preview.description, self))
            comparison.addLayout(column, 1)
        self.add_button('保留两张', on_click=lambda: self.select('keep'))
        self.add_button('替换已有', role='danger', on_click=lambda: self.select('replace'))
        cancel = self.add_button('取消本张导入', on_click=self.reject)
        cancel.setDefault(True)
        cancel.setFocus()
        self.finished.connect(lambda _: self._finish(decide))

    def select(self, choice):
        self.choice = choice
        self.accept()

    def abort(self):
        self.reject()

    def _finish(self, decide):
        for preview in self.previews:
            preview.stop()
        decide(self.choice)


class DuplicateBatchDialog(NekoriDialog):
    """Compare one pair at a time and submit the batch after the last decision."""

    def __init__(self, parent, candidates, storage, decide):
        super().__init__(parent, '重复添加提示')
        self.setModal(False)
        self.setWindowModality(Qt.NonModal)
        self.resize(780, 430)
        self.candidates = candidates
        self.storage = storage
        self.choices = []
        self.previews = []
        self.close_button = TransparentToolButton(Icon.CLOSE, self.header)
        self.close_button.setFixedSize(28, 28)
        self.close_button.setAccessibleName(t('关闭'))
        self.close_button.setToolTip(t('关闭'))
        self.close_button.clicked.connect(self.reject)
        self.header_layout.addWidget(self.close_button)

        self.comparison = QHBoxLayout()
        self.comparison.setSpacing(12)
        self.body.addLayout(self.comparison, 1)
        self.reuse = RadioButton(t('使用已存在文件导入'), self)
        self.keep = RadioButton(t('保留两者'), self)
        self.apply_all = DuplicateApplyCheckBox(self)
        for index, control in enumerate((self.reuse, self.keep, self.apply_all)):
            control.setFont(visual.font())
            self.actions.insertWidget(index, control)
        for radio in (self.reuse, self.keep):
            radio.setMinimumWidth(radio.fontMetrics().horizontalAdvance(radio.text()) + 28)
        self.import_button = self.add_button('导入表情', role='primary', on_click=self._submit)
        self.import_button.setDefault(True)
        self.reuse.toggled.connect(self._refresh_choice)
        self.finished.connect(lambda _: self._finish(decide))
        self.show_candidate()
        self.setMinimumWidth(max(620, self.actions.minimumSize().width()))

    def refresh_theme(self):
        super().refresh_theme()
        colors = visual.colors()
        self.setStyleSheet(self.styleSheet() + f"""
            QLabel[role="duplicateDetails"] {{ color: {colors['text_secondary']}; }}
        """)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_apply_all()

    def _fit_apply_all(self):
        self.apply_all.setMinimumWidth(self.apply_all.fontMetrics().horizontalAdvance(self.apply_all.text()) + 34)

    def show_candidate(self):
        for preview in self.previews:
            preview.stop()
        self.previews = []
        while self.comparison.count():
            column = self.comparison.takeAt(0).widget()
            column.hide()
            column.deleteLater()
        index = len(self.choices)
        remaining = len(self.candidates) - index
        title = t('重复添加提示')
        if remaining > 1:
            title = t('重复添加提示（{count}）').format(count=remaining)
        self.title_label.setText(title)
        self.setWindowTitle(title)
        self.apply_all.setText(t('全部应用（{count}）').format(count=remaining))
        self._fit_apply_all()
        self.apply_all.setVisible(remaining > 1)
        self.apply_all.setChecked(False)
        self.reuse.setChecked(True)
        candidate = self.candidates[index]
        record = self.storage.index.resource(candidate.existing)
        name = record['display_name'] if record else ''
        if name == Path(candidate.existing).name or Path(name).suffix.lower() == '.tmp':
            name = ''
        incoming = candidate.source
        incoming_name = Path(incoming).name if isinstance(incoming, (str, Path)) else ''
        if Path(incoming_name).suffix.lower() == '.tmp':
            incoming_name = ''
        existing_categories = self.storage.get_categories_by_image(candidate.existing)
        target = self.storage.node(candidate.target.parent_node)
        incoming_categories = [target['name']] if target and target['id'] != '__library__' else []
        self._add_candidate('已存在', candidate.existing, name, existing_categories)
        self._add_candidate('新的文件', incoming, incoming_name, incoming_categories)
        self._refresh_choice()
        self.refresh_theme()

    def _add_candidate(self, identity, source, filename, categories):
        column = QWidget(self)
        layout = QVBoxLayout(column)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        comparison = QGridLayout()
        preview = CandidatePreview(source, column)
        self.previews.append(preview)
        comparison.addWidget(preview, 0, 0)
        badge = ComparisonBadge(t(identity), column)
        badge.setAttribute(Qt.WA_TransparentForMouseEvents)
        comparison.addWidget(badge, 0, 0, Qt.AlignCenter)
        layout.addLayout(comparison, 1)

        name = ElidedLabel(filename or t('图片文件'), column)
        name.setProperty('typography', 'section_title')
        name.setFont(visual.font('section_title'))
        layout.addWidget(name)
        details = QLabel(preview.description, column)
        details.setAlignment(Qt.AlignCenter)
        details.setProperty('role', 'duplicateDetails')
        details.setProperty('typography', 'secondary')
        details.setFont(visual.font('secondary'))
        layout.addWidget(details)

        row = QHBoxLayout()
        row.setSpacing(4)
        row.addStretch()
        names = categories or [t('未分类')]
        for category in names[:2]:
            row.addWidget(ComparisonBadge(category, column))
        if len(names) > 2:
            more = ComparisonBadge(f'+{len(names)-2}', column)
            more.setToolTip(' · '.join(names))
            row.addWidget(more)
        row.addStretch()
        layout.addLayout(row)
        self.comparison.addWidget(column, 1)

    def _refresh_choice(self, *_):
        if len(self.previews) == 2:
            self.previews[1].dimmed = self.reuse.isChecked()
            self.previews[1].update()

    def _submit(self):
        self.select('reuse' if self.reuse.isChecked() else 'keep')

    def select(self, choice):
        count = len(self.candidates) - len(self.choices) if self.apply_all.isChecked() else 1
        self.choices.extend([choice] * count)
        if len(self.choices) < len(self.candidates):
            self.show_candidate()
        elif choice == 'skip':
            super().reject()
        else:
            self.accept()

    def reject(self):
        self.select('skip')

    def closeEvent(self, event):
        # Qt's default close must not dismiss the remaining comparisons.
        self.reject()
        event.setAccepted(not self.isVisible())

    def abort(self):
        """Cancel the pending task without advancing the comparison UI."""
        super().reject()

    def _finish(self, decide):
        for preview in self.previews:
            preview.stop()
        self.choices.extend(['skip'] * (len(self.candidates)-len(self.choices)))
        decide(self.choices)
