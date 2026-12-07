"""Shared primary navigation and engineering secondary tabs."""
from PySide6.QtCore import Qt, QSize, QRect, QRectF, QPoint, QPointF, QEvent, Signal, Property, QPropertyAnimation, QEasingCurve, QVariantAnimation, QTimer
from PySide6.QtGui import QColor, QPainter, QPen, QPainterPath, QFontMetrics, QFont, QRegion, QCursor
from PySide6.QtWidgets import QStyledItemDelegate, QStyle, QTabBar, QWidget, QVBoxLayout, QToolButton, QApplication, QLabel, QSizePolicy
from fluent_ui import visual
from fluent_ui.components.section_index import SortProjection
from services.i18n import t, i18n_engine


class CompactTitleLabel(QLabel):
    """An intrinsic title that can yield width without losing its full tooltip."""
    def __init__(self, *args):
        super().__init__(*args)
        self.setFont(visual.font())
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)
        self.setAccessibleName(text)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QColor(visual.colors()['text']))
        painter.drawText(self.contentsRect(), Qt.AlignVCenter,
                         self.fontMetrics().elidedText(self.text(), Qt.ElideRight, self.contentsRect().width()))


class SortCycleButton(QToolButton):
    """One click advances the shared projection; the label shows its state."""
    mode_changed = Signal(object)

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.title = title
        self.mode = SortProjection.MANUAL
        self.setAutoRaise(True)
        self.setFixedHeight(visual.COMPACT_CONTROLS.action_extent)
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(self._cycle)
        visual.theme.changed.connect(self.refresh)
        i18n_engine.language_changed.connect(self.refresh)
        self.refresh()

    def set_mode(self, mode):
        self.mode = SortProjection.from_display(mode)
        self.refresh()

    def _cycle(self):
        self.set_mode(self.mode.next())
        self.mode_changed.emit(self.mode)

    def refresh(self, *_):
        from fluent_ui.icons import Icon
        self.setText('')
        self.setIcon({SortProjection.MANUAL: Icon.MANUAL_ORDER, SortProjection.A_Z: Icon.SORT_ASC, SortProjection.Z_A: Icon.SORT_DESC}[self.mode].icon())
        self.setIconSize(QSize(16,16))
        self.setFixedWidth(visual.COMPACT_CONTROLS.action_extent)
        source = {
            '分类显示排序': {SortProjection.MANUAL: '分类排序：手动', SortProjection.A_Z: '分类排序：名称 A→Z', SortProjection.Z_A: '分类排序：名称 Z→A'},
            '标签显示排序': {SortProjection.MANUAL: '标签排序：手动', SortProjection.A_Z: '标签排序：名称 A→Z', SortProjection.Z_A: '标签排序：名称 Z→A'},
        }[self.title][self.mode]
        self.setToolTip(t(source))
        self.setAccessibleName(self.toolTip())
        c = visual.colors()
        self.setStyleSheet(f'QToolButton {{ color: {c["text_primary"]}; border: none; background: transparent; }} '
                          f'QToolButton:hover, QToolButton:focus {{ background: {c["surface_hover"]}; }} '
                          f'QToolButton:pressed {{ background: {c["surface_selected"]}; }} '
                          f'QToolButton:disabled {{ color: {c["text_muted"]}; }}')


class HierarchyLocationHeader(QWidget):
    """Parent/current and optional return child; scrubbing explores the full path.

    This widget only emits explicit navigation on release. Its preview and
    animation never modify Gallery state or create native child windows.
    """
    navigate_requested = Signal(str)
    axis_left = 2  # Existing horizontal scrub ticks, shared with the lower rule.

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(visual.font())
        self.path = []
        self._old_path = []
        self.return_item = None
        self._old_return = None
        self.count_label = QLabel(self)
        self.count_label.setProperty("role", "hierarchy-count")
        self.count_label.setAlignment(Qt.AlignVCenter)
        self.count_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.StrongFocus)
        self._progress = 1.0
        self._press = None
        self._preview = None
        self._scrub_position = None
        self._dragged = False
        self.setMinimumWidth(120)
        self.setCursor(Qt.PointingHandCursor)
        self.animation = QPropertyAnimation(self, b'progress', self)
        self.animation.setDuration(visual.HIERARCHY_DURATION_MS)
        self.animation.setEasingCurve(QEasingCurve.OutCubic)
        visual.theme.changed.connect(self._layout_counts)
        visual.theme.accent_changed.connect(self.update)

    def sizeHint(self):
        # Offer the current title's real width to the heading layout. The
        # heading band can still cap/yield it when search needs the space.
        text = self.path[-1][1] if self.path else ''
        width = QFontMetrics(visual.font('page_title')).horizontalAdvance(text)
        return QSize(max(self.minimumWidth(), 24 + width + 8), visual.HIERARCHY_HEADER_HEIGHT)

    def _get_progress(self):
        return self._progress

    def _set_progress(self, value):
        self._progress = value
        self._layout_counts()

    progress = Property(float, _get_progress, _set_progress)

    def set_path(self, path, return_item=None):
        path = [(n['id'], n['name']) for n in path]
        return_item = (return_item["id"], return_item["name"]) if return_item else None
        if path == self.path and return_item == self.return_item:
            return
        old = self.path
        self._from_display = getattr(self,'_release_display',None) or (self._display_rows() if self.path else [])
        self._release_display = None
        self.animation.stop()
        self.path, self._old_path = path, old
        self.updateGeometry()
        self.return_item, self._old_return = return_item, self.return_item
        self._preview = None
        self._scrub_position = None
        self.setFixedHeight(visual.HIERARCHY_HEADER_HEIGHT)
        self.setAccessibleName(' / '.join(n[1] for n in path))
        self.setToolTip(self.accessibleName() + ('\n' + t('回到刚才的子分支') + ': ' + return_item[1] if return_item else ''))
        self._layout_counts()
        self._direction = -1 if old and path and path[-1][0] in [n[0] for n in old[:-1]] else 1
        self._progress = 1.0
        if old and self.isVisible() and QApplication.platformName() not in ('offscreen','minimal'):
            self.animation.setStartValue(0.0)
            self.animation.setEndValue(1.0)
            visual.start_animation(self.animation, visual.HIERARCHY_DURATION_MS)
        self._layout_counts()

    def _rows(self, path, return_item=None):
        rows = {}
        top, step = visual.HIERARCHY_CURRENT_TOP, visual.HIERARCHY_ANCESTOR_STEP
        visible=path[-2:]
        for index,node in enumerate(visible):
            distance=len(visible)-1-index
            rows[node[0]] = (node[1], top-distance*step, distance == 0)
        if return_item:
            rows[return_item[0]] = (return_item[1], top+visual.HIERARCHY_TITLE_HEIGHT, False)
        return rows

    def current_rect(self):
        return QRectF(24, visual.HIERARCHY_CURRENT_TOP, max(0, self.width()-24), visual.HIERARCHY_TITLE_HEIGHT)

    def return_rect(self):
        r = self.current_rect()
        return QRectF(r.left(), r.bottom(), r.width(), 16)

    def set_counts(self, text):
        self.count_label.setText(text)
        self.count_label.setToolTip(text)
        self.count_label.setAccessibleName(text)
        self.setToolTip(' / '.join(n[1] for n in self.path) + '\n' + text +
                        ('\n' + t('回到刚才的子分支') + ': ' + self.return_item[1] if self.return_item else ''))
        self.setAccessibleName(self.toolTip())
        self._layout_counts()

    def _layout_counts(self):
        font = visual.font('page_title')
        title_width = QFontMetrics(font).horizontalAdvance(self.path[-1][1] if self.path else '')
        r = self.current_rect()
        gap = visual.COMPACT_CONTROLS.spacing*2
        count_font = visual.font('data');count_font.setPixelSize(11)
        count_font.setWeight(QFont.Medium)
        if self.count_label.font()!=count_font:self.count_label.setFont(count_font)
        style=f"color: {visual.colors()['text_secondary']};"
        if self.count_label.styleSheet()!=style:self.count_label.setStyleSheet(style)
        size = self.count_label.sizeHint()
        fits = title_width + gap + size.width() <= r.width()
        self.count_label.setVisible(fits and bool(self.count_label.text()) and self._progress == 1.0 and self._preview is None)
        self.count_label.setGeometry(int(r.left()+title_width+gap), int(r.center().y()-size.height()/2), size.width(), size.height())
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_counts()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self._press is not None:
            self._press = self._preview = self._scrub_position = None
            self._layout_counts()
        elif event.key() == Qt.Key_Down and self.return_item:
            self.navigate_requested.emit(self.return_item[0])
        elif event.key() == Qt.Key_Up and len(self.path) > 1:
            self.navigate_requested.emit(self.path[-2][0])
        else:
            return super().keyPressEvent(event)
        event.accept()

    def _row_style(self, row, return_item, key):
        child = bool(return_item and key == return_item[0] and not row[2])
        return (visual.TYPOGRAPHY['page_title']['size'] if row[2] else 12 if child else 13,
                visual.HIERARCHY_TITLE_HEIGHT if row[2] else 16 if child else 18,
                600 if row[2] else 400, 1.0 if row[2] else .48 if child else .56)

    def _display_rows(self):
        """Interpolate each source role to its destination, including font weight."""
        rows = self._rows(self.path, self.return_item)
        old = self._rows(self._old_path, self._old_return) if self._progress < 1 else {}
        progress, direction = self._progress, getattr(self, '_direction', 1)
        source_return, dest_return = self._old_return, self.return_item
        snapshot = {r[0]:r for r in getattr(self,'_from_display',[]) } if old and self._scrub_position is None else {}
        if snapshot:
            old = {key:(r[1],r[2],r[5]>=550) for key,r in snapshot.items()}
        if self._scrub_position is not None:
            lower = int(self._scrub_position)
            upper = min(len(self.path)-1, lower+1)
            progress = self._scrub_position-lower
            rows = self._rows(self.path[:upper+1])
            old = self._rows(self.path[:lower+1]) if upper != lower else {}
            source_return = dest_return = None
            direction = 1
        result = []
        for key in dict.fromkeys([*old, *rows]):
            dest, source = rows.get(key), old.get(key)
            text, y, current = dest or source
            end_style = self._row_style(dest or source, dest_return if dest else source_return, key)
            size, height, weight, contrast = end_style
            opacity = 1.0
            if old:
                start_y = source[1] if source else y+direction*22
                end_y = dest[1] if dest else y-direction*22
                y = start_y+(end_y-start_y)*progress
                start_style = tuple(snapshot[key][i] for i in (3,4,5,6)) if key in snapshot else self._row_style(source, source_return, key) if source else end_style
                size, height, weight, contrast = [a+(b-a)*progress for a,b in zip(start_style,end_style)]
                opacity = progress if source is None else 1-progress if dest is None else 1.0
            result.append((key, text, y, size, height, weight, contrast, opacity))
        return result

    def _ticks(self, rows):
        # Only displayed rows have ticks: never the complete ancestor path.
        return [(y+height/2, 10 if weight >= 550 else 7, opacity)
                for _,_,y,_,height,weight,_,opacity in rows if opacity > .001]

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        c = visual.colors()
        painter.setClipRect(self.rect())
        rows = self._display_rows()
        for key, text, y, size, height, weight, contrast, opacity in rows:
            font = visual.font()
            font.setPixelSize(round(size))
            font.setWeight(QFont.Weight(round(weight)))
            painter.setFont(font)
            color = QColor(c['text'])
            color.setAlphaF(opacity*contrast)
            painter.setPen(color)
            rect = QRectF(24, y, max(0,self.width()-24), height)
            reserve = self.count_label.width()+8 if self.path and key == self.path[-1][0] and self.count_label.isVisible() else 0
            painter.drawText(rect, Qt.AlignVCenter, painter.fontMetrics().elidedText(text, Qt.ElideRight, max(0,int(rect.width())-reserve)))
        # Parent identity is fixed geometry, not part of any animated title.
        path = self.path if self._preview is None else self.path[:self._preview+1]
        if len(path) > 1:
            y = visual.HIERARCHY_CURRENT_TOP-visual.HIERARCHY_ANCESTOR_STEP+9
            painter.setPen(QPen(QColor(c['text_secondary']),1,Qt.SolidLine,Qt.RoundCap))
            painter.drawLine(14,y+4,16,y-4)
            painter.drawLine(18,y+4,20,y-4)
        center = self.current_rect().center().y()
        painter.setPen(QPen(QColor(c['accent']),3))
        painter.drawLine(17,int(center-9),17,int(center+9))
        for y, length, opacity in self._ticks(rows):
            color = QColor(c['border'])
            color.setAlphaF(opacity)
            painter.setPen(QPen(color,1))
            painter.drawLine(self.axis_left,int(y),length,int(y))
        painter.setPen(QPen(QColor(c['border']),1))
        painter.drawLine(self.axis_left,self.height()-1,self.width(),self.height()-1)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton or not self.path:
            return super().mousePressEvent(event)
        self._return_pressed = bool(self.return_item and self.return_rect().contains(event.position()))
        if self._return_pressed:
            event.accept()
            return
        self._press = event.position().toPoint()
        self._dragged = False
        distance = 1 if self._press.y() < visual.HIERARCHY_CURRENT_TOP else 0
        self._pressed_index = max(0,len(self.path)-1-distance)
        # A press is not a scrub preview: keep source roles until movement.
        self._preview = self._scrub_position = None
        self._layout_counts()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._press is None:
            return super().mouseMoveEvent(event)
        dy = event.position().y()-self._press.y()
        if abs(dy) >= QApplication.startDragDistance():
            self._dragged = True
        if self._dragged:
            self.animation.stop()
            self._scrub_position = max(0, min(len(self.path)-1, len(self.path)-1 - dy / visual.HIERARCHY_SCRUB_STEP))
            self._preview = round(self._scrub_position)
            self._layout_counts()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and getattr(self, '_return_pressed', False):
            self._return_pressed = False
            if self.return_item and self.return_rect().contains(event.position()):
                self.navigate_requested.emit(self.return_item[0])
            event.accept()
            return
        if event.button() != Qt.LeftButton or self._press is None:
            return super().mouseReleaseEvent(event)
        target = self.path[self._preview if self._preview is not None else self._pressed_index][0]
        self._release_display=self._display_rows()
        self._press = self._preview = None
        self._scrub_position = None
        if target==self.path[-1][0] and self._dragged:
            self._from_display=self._release_display
            self._release_display=None
            self._old_path=self.path[:]
            self.animation.setStartValue(0.0)
            self.animation.setEndValue(1.0)
            visual.start_animation(self.animation, visual.HIERARCHY_DURATION_MS)
        self._layout_counts()
        self.navigate_requested.emit(target)


# Kept for callers of the original presentation component.
HierarchyRail = HierarchyLocationHeader


def sort_named(items, mode):
    """Temporary display order; SQLite's canonical order remains untouched."""
    return SortProjection.from_display(mode).project(items, name=lambda item: item['name'])


def workspace_edge_color():
    """Neutral ink for the gallery sheet and its two open connections."""
    color=QColor(visual.colors()['text_secondary']);color.setAlpha(160)
    return color


def open_ear_path(left,right,top,baseline,right_limit,left_limit=.5):
    """The same real lower flare and rounded upper corners for both ears."""
    radius=7
    path=QPainterPath();path.moveTo(max(left_limit,left-radius),baseline)
    path.quadTo(left,baseline,left,baseline-radius)
    path.lineTo(left,top+radius);path.quadTo(left,top,left+radius,top)
    path.lineTo(right-radius,top);path.quadTo(right,top,right,top+radius)
    path.lineTo(right,baseline-radius);path.quadTo(right,baseline,min(right_limit,right+radius),baseline)
    return path


class WorkspaceTools(QWidget):
    """Static layout container; the shared sheet owns its open contour."""
    pass


class WorkspaceSheet(QWidget):
    """One shaped fill and one final, input-transparent structure owner."""
    def __init__(self,parent=None):
        super().__init__(parent)
        self.row=self.pane=None
        self.outline=_WorkspaceOutline(self)
        visual.theme.changed.connect(self.invalidate_structure)
        visual.theme.accent_changed.connect(self.invalidate_structure)

    def bind_structure(self,row,pane):
        self.row,self.pane=row,pane
        row.sheet=self;pane.setProperty('shared_structure',True)
        for widget in (row,pane):widget.installEventFilter(self)
        self.outline.setGeometry(self.rect());self.outline.show();self.outline.raise_()
        self.invalidate_structure()

    def invalidate_structure(self,*_):
        self.update();self.outline.update()

    def eventFilter(self,obj,event):
        if event.type() in (QEvent.Move,QEvent.Resize,QEvent.Show,QEvent.Hide,QEvent.LayoutRequest):self.invalidate_structure()
        return super().eventFilter(obj,event)

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.outline.setGeometry(self.rect());self.outline.raise_()

    def structure_paths(self):
        """Fill and stroke read the same current Qt tab and pane geometry."""
        shape=QPainterPath();clip=QPainterPath();clip.setFillRule(Qt.WindingFill);rules=[]
        if self.row is None or self.pane is None:return shape,clip,rules
        half=.5/self.devicePixelRatioF();left=half;right=self.width()-half
        row=self.row;baseline=self.pane.y()-half;bottom=self.pane.geometry().bottom()+1-half
        radius=getattr(self.pane,'corner_radius',12)
        shape.moveTo(left,baseline);shape.lineTo(right,baseline);shape.lineTo(right,bottom-radius)
        shape.quadTo(right,bottom,right-radius,bottom);shape.lineTo(left+radius,bottom)
        shape.quadTo(left,bottom,left,bottom-radius);shape.closeSubpath()
        # The lower flare is allowed outside tab text/arrow clipping. The
        # actual smooth contour is always a painter path, never a QRegion mask.
        clip.addRect(QRectF(0,baseline-7-1.4/2,self.width(),self.height()))
        ears=[];tabs=row.tabs;body=row._selected_body()
        if body is not None and tabs._tab_viewport().intersects(body):
            origin=tabs.mapTo(self,QPoint())
            visible=tabs._tab_viewport().translated(origin)
            clip.addRegion(visible)
            ears.append((origin.x()+body.left()+half,origin.x()+body.right()+half,origin.y()+5+half,visible))
        tools=row.tools
        if tools is not None and tools.isVisible():
            r=QRect(tools.mapTo(self,QPoint()),tools.size())
            clip.addRect(QRectF(r));ears.append((r.left()+half,r.right()+half,r.top()+half,None))
        for a,b,top,visible in ears:
            ear=open_ear_path(a,b,top,baseline,right,left);ear.closeSubpath()
            if visible is not None:
                view=visible.boundingRect()
                ear_clip=QPainterPath();ear_clip.setFillRule(Qt.WindingFill);ear_clip.addRegion(visible)
                ear_clip.addRect(QRectF(view.left()-7,baseline-7,view.width()+14,7+half))
                ear=ear.intersected(ear_clip)
            shape=shape.united(ear)
            rule=QPainterPath();rule.moveTo(a+6-half,baseline);rule.lineTo(b-6-half,baseline)
            rules.append((rule,visible))
        return shape,clip,rules

    def paintEvent(self,event):
        shape,clip,_=self.structure_paths()
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);p.setClipPath(clip)
        p.fillPath(shape,QColor(visual.colors()['surface']))


class _WorkspaceOutline(QWidget):
    """Pure decoration above children; no independent geometry or state."""
    def __init__(self,sheet):
        super().__init__(sheet)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)

    def paintEvent(self,event):
        shape,clip,rules=self.parentWidget().structure_paths()
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);p.setClipPath(clip)
        p.setBrush(Qt.NoBrush);p.setPen(QPen(workspace_edge_color(),1.4,Qt.SolidLine,Qt.FlatCap,Qt.RoundJoin))
        p.drawPath(shape)
        for rule,visible in rules:
            p.save()
            if visible is not None:p.setClipRegion(visible,Qt.IntersectClip)
            p.drawPath(rule);p.restore()


class AttachedTabRow(QWidget):
    """Tab/tool layout and geometry notifications; the sheet owns painting."""
    def __init__(self,parent=None):
        super().__init__(parent);self.tabs=None;self.tools=None;self.sheet=None

    def bind_structure(self,tabs,tools):
        self.tabs,self.tools=tabs,tools
        tabs.currentChanged.connect(self.invalidate_structure)
        for widget in (tabs,tools):widget.installEventFilter(self)
        for button in tabs._scroll_buttons:button.clicked.connect(self.invalidate_structure)

    def invalidate_structure(self,*_):
        if self.sheet is not None:self.sheet.invalidate_structure()

    def eventFilter(self,obj,event):
        if event.type() in (QEvent.Move,QEvent.Resize,QEvent.Show,QEvent.Hide,QEvent.LayoutRequest):self.invalidate_structure()
        return super().eventFilter(obj,event)

    def _selected_body(self):
        if self.tabs is not None and self.tabs.isVisible() and self.tabs.currentIndex()>=0:
            return self.tabs.content_tab_rect(self.tabs.currentIndex())
        return None



class NavigationItem(QStyledItemDelegate):
    def __init__(self, view, *, show_focus=True):
        super().__init__(view)
        self.view = view
        self._show_focus = show_focus
        self._indicator = QRectF()
        self._selection_motion = QVariantAnimation(self)
        self._selection_motion.setDuration(visual.MOTION.select)
        self._selection_motion.setEasingCurve(visual.MOTION.easing)
        self._selection_motion.valueChanged.connect(self._slide_indicator)
        self._selection_timer=QTimer(self);self._selection_timer.setSingleShot(True)
        self._selection_timer.timeout.connect(self._selection_changed)
        view.selectionModel().selectionChanged.connect(lambda *_:self._selection_timer.start(0))
        view.verticalScrollBar().valueChanged.connect(self._snap_indicator)
        if hasattr(view, 'collapsed'):
            view.collapsed.connect(self._snap_indicator)
            view.expanded.connect(self._snap_indicator)
        visual.theme.changed.connect(view.viewport().update)
        visual.theme.accent_changed.connect(view.viewport().update)

    def _indicator_target(self):
        selected=[i for i in self.view.selectionModel().selectedIndexes() if i.column()==0]
        if len(selected)!=1:
            return QRectF()
        return self._indicator_for_index(selected[0])

    def _indicator_for_index(self,index):
        rect=self.view.visualRect(index)
        if rect.isEmpty():return QRectF()
        depth,parent=0,index.parent()
        while parent.isValid():
            depth+=1;parent=parent.parent()
        return QRectF(10+min(depth*6,24),rect.top()+11,2,max(2,rect.height()-22))

    def _collapsed_selection_rect(self):
        """Map a hidden selection to its visible collapsed ancestor, not its identity."""
        if not hasattr(self.view,'isExpanded'):return QRectF()
        selected=[i for i in self.view.selectionModel().selectedIndexes() if i.column()==0]
        if len(selected)!=1 or not self.view.visualRect(selected[0]).isEmpty():return QRectF()
        ancestor=selected[0].parent()
        target=None
        # Only the selection's ancestry is inspected. An outer collapsed node
        # hides inner ones, so the last collapsed ancestor is the visible one.
        while ancestor.isValid():
            if not self.view.isExpanded(ancestor):target=ancestor
            ancestor=ancestor.parent()
        if target is None:return QRectF()
        indicator=self._indicator_for_index(target)
        return self._selection_background(indicator) if not indicator.isEmpty() else QRectF()

    def _slide_indicator(self,value):
        self._indicator=value
        self.view.viewport().update()

    def _snap_indicator(self,*_):
        self._selection_motion.stop()
        self._indicator=self._indicator_target()
        self.view.viewport().update()

    def _selection_changed(self,*_):
        target=self._indicator_target()
        self._selection_motion.stop()
        if target.isEmpty() or self._indicator.isEmpty() or not visual.animations_enabled():
            self._indicator=target
        else:
            self._selection_motion.setStartValue(self._indicator)
            self._selection_motion.setEndValue(target)
            visual.start_animation(self._selection_motion, visual.MOTION.select)
        self.view.viewport().update()

    def _paint_indicator(self,painter,rect,selected):
        moving=self._selection_motion.state()==QVariantAnimation.Running or self._selection_timer.isActive()
        indicator=self._indicator if moving else self._indicator_target()
        if indicator.isEmpty() and selected:
            indicator=QRectF(rect.left()+6,rect.top()+8,2,rect.height()-16)
        painter.save();painter.setClipRect(rect)
        painter.setPen(Qt.NoPen);painter.setBrush(QColor(visual.accent()))
        painter.drawRoundedRect(indicator,1,1)
        painter.restore()

    def _selection_background(self,indicator):
        return QRectF(indicator.left()-6,indicator.top()-8,
                      self.view.viewport().width()-indicator.left()+2,indicator.height()+16)

    def paint_selection_layer(self,painter):
        """Paint once in viewport coordinates, below item icons and text."""
        if self._indicator_target().isEmpty():
            hint=self._collapsed_selection_rect()
            if not hint.isEmpty():
                painter.save();painter.setClipRect(self.view.viewport().rect(),Qt.ReplaceClip)
                painter.setRenderHint(QPainter.Antialiasing)
                color=QColor(visual.accent());color.setAlpha(140)
                painter.setPen(QPen(color,1,Qt.DashLine));painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(hint.adjusted(.5,.5,-.5,-.5),4,4)
                painter.restore()
            return
        moving=self._selection_motion.state()==QVariantAnimation.Running or self._selection_timer.isActive()
        indicator=self._indicator if moving else self._indicator_target()
        if indicator.isEmpty():return
        highlight=self._selection_background(indicator)
        painter.save();painter.setClipRect(self.view.viewport().rect(),Qt.ReplaceClip)
        painter.setRenderHint(QPainter.Antialiasing);painter.setPen(Qt.NoPen)
        fill=QColor(visual.colors()['selected']);fill.setAlpha(180);painter.setBrush(fill)
        painter.drawRoundedRect(highlight,4,4)
        painter.setBrush(QColor(visual.accent()));painter.drawRoundedRect(indicator,1,1)
        painter.restore()

    def sizeHint(self, option, index):
        from fluent_ui.components.section_index import SectionHeader
        height = SectionHeader.HEIGHT if index.data(SectionHeader.ROLE) else max(34, self.view.iconSize().height()+16)
        return QSize(super().sizeHint(option, index).width(), height)

    def paint(self, painter, option, index):
        from fluent_ui.components.section_index import SectionHeader
        section = index.data(SectionHeader.ROLE)
        if section:
            if index.column() == 0:
                SectionHeader.paint(painter, option.rect.adjusted(8, 0, -8, 0), section)
            return
        if hasattr(self.view, 'chevron_rect'):
            if index.column() == 0:
                self._paint_category(painter, option, index)
            return
        c = visual.colors()
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        tree = hasattr(self.view, 'chevron_rect')
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(option.rect).adjusted(4, 3, -4, -3)
        if index.column() == 0:
            rect.setRight(self.view.viewport().width()-4)
            if selected or hovered:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(c['selected'] if selected else c['hover']))
                painter.drawRoundedRect(rect, 4, 4)
            self._paint_indicator(painter,rect,selected)
            if self._show_focus and option.state & QStyle.State_HasFocus:
                painter.setPen(QPen(QColor(c['border']),1,Qt.DotLine))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(rect,6,6)
        if tree and index.column() == 2:
            item = self.view.itemFromIndex(index)
            if item.childCount():
                from PySide6.QtCore import QPointF
                from PySide6.QtGui import QPolygonF
                x,y=option.rect.center().x(),option.rect.center().y()
                points=[(x-3,y-2),(x,y+1),(x+3,y-2)] if item.isExpanded() else [(x-2,y-3),(x+1,y),(x-2,y+3)]
                painter.setPen(QPen(QColor(c['muted']),1.5))
                painter.drawPolyline(QPolygonF([QPointF(a,b) for a,b in points]))
            painter.restore()
            return
        text_rect=option.rect.adjusted(20 if index.column()==0 else 0,0,-8,0)
        icon=index.data(Qt.DecorationRole)
        if index.column()==0 and icon is not None:
            size=self.view.iconSize().width()
            icon.paint(painter,text_rect.left(),text_rect.center().y()-size//2,size,size)
            text_rect.setLeft(text_rect.left()+size+8)
        font=option.font
        font.setBold(selected and index.column()==0)
        painter.setFont(font)
        painter.setPen(QColor(c['text'] if index.column()==0 else c['muted']))
        text=painter.fontMetrics().elidedText(str(index.data(Qt.DisplayRole) or ''),Qt.ElideRight,max(0,text_rect.width()))
        painter.drawText(text_rect,Qt.AlignVCenter | (Qt.AlignRight if index.column() else Qt.AlignLeft),text)
        painter.restore()

    def _paint_category(self, painter, option, index):
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QPolygonF
        item = self.view.itemFromIndex(index)
        c = visual.colors()
        selected = bool(option.state & QStyle.State_Selected)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(option.rect).adjusted(4, 3, -4, -3)
        painter.setPen(Qt.NoPen)
        if option.state & QStyle.State_MouseOver and not selected:
            hover=QPainterPath();hover.addRoundedRect(rect,4,4)
            if not self._indicator_target().isEmpty():
                moving=self._selection_motion.state()==QVariantAnimation.Running or self._selection_timer.isActive()
                indicator=self._indicator if moving else self._indicator_target()
                if not indicator.isEmpty():
                    selection=QPainterPath();selection.addRoundedRect(self._selection_background(indicator),4,4)
                    hover=hover.subtracted(selection)
            painter.fillPath(hover,QColor(c['hover']))
        if selected and self._indicator_target().isEmpty():
            # Multi-selection keeps each actual selected row highlighted;
            # only the single-location transition crosses item boundaries.
            fill=QColor(c['selected']);fill.setAlpha(180);painter.setBrush(fill)
            painter.drawRoundedRect(rect,4,4)
            painter.setBrush(QColor(visual.accent()))
            painter.drawRoundedRect(QRectF(rect.left()+6,rect.top()+8,2,rect.height()-16),1,1)
        if option.state & QStyle.State_HasFocus:
            painter.setPen(QPen(QColor(c['border']), 1, Qt.DotLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect, 4, 4)
        trailing = self.view.chevron_rect(item)
        right = trailing.left() if item.childCount() else rect.right()
        text_rect = option.rect.adjusted(14,0,0,0)
        text_rect.setRight(int(right-4))
        size = self.view.iconSize().width()
        item.icon(0).paint(painter, text_rect.left(), text_rect.center().y()-size//2, size, size)
        text_rect.setLeft(text_rect.left()+size+8)
        font = visual.font()
        font.setBold(selected)
        painter.setFont(font)
        painter.setPen(QColor(c['text']))
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(item.text(0), Qt.ElideRight, max(0,text_rect.width())))
        if item.childCount():
            x,y = trailing.center().x(), trailing.center().y()
            points = [(x-3,y-2),(x,y+1),(x+3,y-2)] if item.isExpanded() else [(x-2,y-3),(x+1,y),(x-2,y+3)]
            painter.setPen(QPen(QColor(c['text_secondary']), 1.5))
            painter.drawPolyline(QPolygonF([QPointF(a,b) for a,b in points]))
        painter.restore()


class ContentPane(QWidget):
    """The open-top surface immediately below an attached TabStrip."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(visual.font())
        self.content_layout = QVBoxLayout(self)
        self.content_layout.setContentsMargins(1, 0, 1, 10)
        self.content_layout.setSpacing(0)
        visual.theme.changed.connect(self.update)
        visual.theme.accent_changed.connect(self.update)

    def resizeEvent(self,event):
        super().resizeEvent(event)
        # Clip children as well as the pane paint, keeping the open top intact.
        from PySide6.QtGui import QRegion
        radius=getattr(self,'corner_radius',12);w=self.width();h=self.height()
        path=QPainterPath();path.moveTo(0,0);path.lineTo(w,0);path.lineTo(w,h-radius)
        path.quadTo(w,h,w-radius,h);path.lineTo(radius,h);path.quadTo(0,h,0,h-radius);path.closeSubpath()
        mask=QRegion(path.toFillPolygon().toPolygon())
        if self.property('gallery_workspace') and not self.property('shared_structure'):
            # QRegion is integer/binary; leave the painted contour's AA fringe
            # intact instead of clipping its partially covered corner pixels.
            mask=mask.united(mask.translated(-1,0)).united(mask.translated(1,0))
            mask=mask.united(mask.translated(0,-1)).united(mask.translated(0,1))
            mask=mask.intersected(QRegion(self.rect()))
        self.setMask(mask)

    def paintEvent(self, event):
        if self.property('shared_structure'):return
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);c=visual.colors()
        r=QRectF(self.rect()).adjusted(.5,0,-.5,-.5)
        radius=getattr(self,'corner_radius',12)
        path=QPainterPath();path.moveTo(r.left(),0);path.lineTo(r.right(),0)
        path.lineTo(r.right(),r.bottom()-radius);path.quadTo(r.right(),r.bottom(),r.right()-radius,r.bottom())
        path.lineTo(r.left()+radius,r.bottom());path.quadTo(r.left(),r.bottom(),r.left(),r.bottom()-radius);path.closeSubpath()
        p.fillPath(path,QColor(c['surface']))
        # Top boundary is owned by the attached tabs, never doubled here.
        path=QPainterPath();path.moveTo(r.left(),0);path.lineTo(r.left(),r.bottom()-radius)
        path.quadTo(r.left(),r.bottom(),r.left()+radius,r.bottom());path.lineTo(r.right()-radius,r.bottom())
        path.quadTo(r.right(),r.bottom(),r.right(),r.bottom()-radius);path.lineTo(r.right(),0)
        p.setPen(QPen(workspace_edge_color(),1.4) if self.property('gallery_workspace') else QPen(QColor(c['border_soft']),1));p.drawPath(path)


class TabStrip(QTabBar):
    """Notebook tabs: the pane's top boundary detours around the active tab."""
    def __init__(self, parent=None, *, location_divider=False):
        super().__init__(parent)
        self.location_divider = location_divider
        self.setFont(visual.font())
        self.setObjectName('NekoriTabStrip')
        self.setExpanding(False)
        self.setDrawBase(False)
        self.setUsesScrollButtons(True)
        # Qt can give a style-provided icon to either native scroll button.
        # That leaves its arrowType as NoArrow, so remember each native role
        # before replacing the object name used for our shared styling.
        self._scroll_backward = self.findChild(QToolButton, 'ScrollLeftButton', Qt.FindDirectChildrenOnly)
        self._scroll_forward = self.findChild(QToolButton, 'ScrollRightButton', Qt.FindDirectChildrenOnly)
        self._scroll_buttons = tuple(b for b in (self._scroll_backward, self._scroll_forward) if b)
        for button in self._scroll_buttons:
            button.setObjectName('NekoriTabScroll')
            button.installEventFilter(self)
        self._style_scroll_buttons()
        self.setElideMode(Qt.ElideRight)
        self.setFixedHeight(43)
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self._wheel_remainder = 0.0
        self._hovered_tab = -1
        self._pointer_inside = False
        self._line_state = QPointF(0,1)  # local vertical offset and opacity
        self._line_target = QRectF()
        self._line_motion = QVariantAnimation(self)
        self._line_motion.setDuration(250)
        self._line_motion.setEasingCurve(QEasingCurve.Linear)
        # A local upward reveal inside y=7..15, not a slide between tabs.
        # Let the emergence remain visible before the small settling rebound.
        for time,state in ((0,QPointF(3,0)),(.12,QPointF(2.95,.15)),
                           (.32,QPointF(2.1,.7)),(.60,QPointF(-.75,1)),
                           (.80,QPointF(.25,1)),(1,QPointF(0,1))):
            self._line_motion.setKeyValueAt(time,state)
        self._line_motion.valueChanged.connect(self._move_line)
        self.currentChanged.connect(self._animate_line)
        visual.theme.changed.connect(self.update)
        visual.theme.changed.connect(self._style_scroll_buttons)
        visual.theme.accent_changed.connect(self.update)

    def _style_scroll_buttons(self, *_):
        c = visual.colors()
        style = (f'QToolButton#NekoriTabScroll {{ color: {c["text_secondary"]}; background: transparent; '
                 'border: none; border-radius: 5px; margin: 9px 1px; }} '
                 f'QToolButton#NekoriTabScroll:hover {{ color: {c["text_primary"]}; background: {c["surface_hover"]}; }} '
                 f'QToolButton#NekoriTabScroll:pressed {{ color: {c["accent"]}; background: {c["surface_selected"]}; }} '
                 f'QToolButton#NekoriTabScroll:disabled {{ color: {c["text_muted"]}; background: transparent; }}')
        for button in self._scroll_buttons:
            button.setStyleSheet(style)
            button.setCursor(Qt.PointingHandCursor if button.isEnabled() else Qt.ArrowCursor)

    def eventFilter(self, watched, event):
        if watched in self._scroll_buttons and event.type() == QEvent.EnabledChange:
            watched.setCursor(Qt.PointingHandCursor if watched.isEnabled() else Qt.ArrowCursor)
        return super().eventFilter(watched, event)

    def tabLayoutChange(self):
        super().tabLayoutChange()
        if self.location_divider and isinstance(self.parentWidget(),AttachedTabRow):
            self.parentWidget().invalidate_structure()

    def _tab_viewport(self):
        # QTabBar owns scroll-button placement, including style/DPI changes.
        # Its tabRect() coordinates can extend underneath those child buttons.
        region = QRegion(self.rect())
        for button in self.findChildren(QToolButton, options=Qt.FindDirectChildrenOnly):
            if button.isVisible():
                region -= QRegion(button.geometry())
        return region

    def wheelEvent(self, event):
        # Qt's default QTabBar wheel handler changes currentIndex(). Route
        # both wheel notches and touchpad pixels through Qt's own scroll
        # buttons, which already own the visible range and its boundaries.
        pixels = event.pixelDelta()
        angles = event.angleDelta()
        delta = (pixels.x() if abs(pixels.x()) > abs(pixels.y()) else -pixels.y()) if not pixels.isNull() else (
            angles.x() if abs(angles.x()) > abs(angles.y()) else -angles.y())
        unit = 48 if not pixels.isNull() else 120
        self._wheel_remainder += delta / unit
        steps = int(abs(self._wheel_remainder))
        towards_right = self._wheel_remainder > 0
        self._wheel_remainder -= (1 if towards_right else -1) * steps
        forward = towards_right != self.isRightToLeft()
        button = self._scroll_forward if forward else self._scroll_backward
        if button is None or not button.isVisible() or not button.isEnabled():
            self._wheel_remainder = 0.0
            event.accept()
            return
        for _ in range(steps):
            if not button.isEnabled():
                self._wheel_remainder = 0.0
                break
            button.click()
        if event.phase() == Qt.ScrollEnd:
            self._wheel_remainder = 0.0
        event.accept()

    def _target_line(self, viewport=None):
        if self.currentIndex()<0:
            return QRectF()
        rect=self.content_tab_rect(self.currentIndex())
        if not (viewport or self._tab_viewport()).intersects(rect):
            return QRectF()
        # Match the actual rounded tab body, excluding the location-divider
        # gap. The painter already clips partial tabs behind scroll buttons.
        return QRectF(rect.left()+8,9,max(0,rect.width()-16),3)

    def _move_line(self,value):
        self._line_state=value
        self.update(QRectF(self._line_target.left(),7,self._line_target.width(),8).toAlignedRect())

    def _animate_line(self,*_):
        target=self._target_line()
        self._line_target=target
        self._line_motion.stop()
        if target.isEmpty() or not self.isVisible() or not visual.animations_enabled():
            # The selected tab owns the static line. A zero-duration keyed
            # QVariantAnimation need not evaluate its final reveal keyframe.
            self._line_state=QPointF(0,1)
        else:
            self._line_state=QPointF(3,0)
            visual.start_animation(self._line_motion, 250)
        self.update()
        if isinstance(self.parentWidget(),AttachedTabRow):self.parentWidget().invalidate_structure()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self._line_motion.stop()
        self._line_target=self._target_line()
        self._line_state=QPointF(0,1)

    def mouseMoveEvent(self, event):
        self._pointer_inside = True
        hovered = self.tabAt(event.position().toPoint())
        if hovered != self._hovered_tab:
            self._hovered_tab = hovered
            self.update()
        super().mouseMoveEvent(event)

    def enterEvent(self, event):
        self._pointer_inside = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._pointer_inside = False
        self._hovered_tab = -1
        self.update()
        super().leaveEvent(event)

    def tabSizeHint(self, index):
        gap = visual.TAB_LOCATION_GAP if self.location_divider and index == 0 and self.count() > 1 else 0
        return QSize(min(max(96, min(240, self.width()-48)), max(72, self.fontMetrics().horizontalAdvance(self.tabText(index))+36+(22 if not self.tabIcon(index).isNull() else 0)))+gap, 43)

    def content_tab_rect(self, index):
        rect = self.tabRect(index)
        if self.location_divider and index == 0 and self.count() > 1:
            rect.adjust(0, 0, -visual.TAB_LOCATION_GAP, 0)
        return rect

    def set_tabs(self, labels, current=0):
        if labels == [self.tabText(i) for i in range(self.count())]:
            if self.currentIndex()==current:
                return
            self.blockSignals(True)
            self.setCurrentIndex(current)
            self.blockSignals(False)
            self._animate_line()
            return
        self.blockSignals(True)
        self._wheel_remainder = 0.0
        while self.count():
            self.removeTab(0)
        for label in labels:
            index = self.addTab(label)
            self.setTabToolTip(index, label)
        self.setCurrentIndex(current)
        self.blockSignals(False)
        self._animate_line()
        self.updateGeometry()
        self.update()

    def paintEvent(self, event):
        # Qt owns horizontal geometry. Local reveal state can follow a moved
        # or resized tab directly; there is no cross-tab rectangle to repair.
        viewport = self._tab_viewport()
        target = self._target_line(viewport)
        self._line_target = target
        # Qt moves tabs beneath a stationary pointer when its scroll buttons
        # are used. A cached mouseMove tab index then paints a moving ghost.
        pointer = self.mapFromGlobal(QCursor.pos())
        hovered = self.tabAt(pointer) if self._pointer_inside and viewport.contains(pointer) else -1
        self._hovered_tab = hovered
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setClipRegion(viewport)
        c = visual.colors()
        y = self.height()-0.5
        selected = self.content_tab_rect(self.currentIndex()) if self.currentIndex() >= 0 else None
        # Neutral pane boundary, with a separate rounded active contour.
        edge=workspace_edge_color() if self.location_divider else QColor(c['border'])
        painter.setPen(QPen(edge,1.4 if self.location_divider else 1))
        if not self.location_divider:
            if selected:
                painter.drawLine(0, int(y), selected.left(), int(y))
                painter.drawLine(selected.right(), int(y), self.width(), int(y))
            else:
                painter.drawLine(0, int(y), self.width(), int(y))
        boundary = QPainterPath()
        external=isinstance(self.parentWidget(),AttachedTabRow) and self.parentWidget().tabs is self
        if selected and not external:
            left, right = selected.left()+0.5, selected.right()+0.5
            radius, top = 7, 5.5
            boundary.moveTo(max(0, left-radius), y)
            boundary.quadTo(left, y, left, y-radius)
            boundary.lineTo(left, top+radius)
            boundary.quadTo(left, top, left+radius, top)
            boundary.lineTo(right-radius, top)
            boundary.quadTo(right, top, right, top+radius)
            boundary.lineTo(right, y-radius)
            boundary.quadTo(right, y, min(self.width(), right+radius), y)
            fill = QPainterPath(boundary)
            fill.closeSubpath()
            painter.fillPath(fill, QColor(c['surface']))
        painter.setPen(QPen(edge,1.4 if self.location_divider else 1))
        painter.drawPath(boundary)
        if self.location_divider and self.count() > 1:
            x = self.tabRect(0).right()-visual.TAB_LOCATION_GAP//2
            painter.setPen(QPen(QColor(c['border']), visual.TAB_DIVIDER_WIDTH))
            painter.drawLine(x, 13, x, self.height()-9)
        for i in range(self.count()):
            rect = self.content_tab_rect(i)
            if not viewport.intersects(rect):
                continue
            active = i == self.currentIndex()
            if not active and i == hovered:
                painter.fillRect(rect.adjusted(3, 8, -3, -4), QColor(c['hover']))
            painter.setPen(QColor(c['text'] if active else c['muted']))
            font = self.font()
            font.setBold(active)
            painter.setFont(font)
            icon=self.tabIcon(i);text_rect=rect.adjusted(12,10,-12,-1)
            if not icon.isNull():
                # Keep the icon and label as a centred group. A fixed icon cell
                # must never be borrowed by the label's centring/elision.
                label_width=min(max(0,text_rect.width()-24),painter.fontMetrics().horizontalAdvance(self.tabText(i)))
                group_left=text_rect.center().x()-(label_width+24)//2
                icon.paint(painter,int(group_left),int(text_rect.center().y())-9,18,18)
                text_rect.setLeft(int(group_left)+24)
                text_rect.setWidth(label_width)
            painter.drawText(text_rect,Qt.AlignCenter,painter.fontMetrics().elidedText(self.tabText(i),Qt.ElideRight,max(0,text_rect.width())))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(c['accent']))
        # Icons start at y=17; this band stays inside the rounded tab contour
        # and above both icons and text, including the small rebound.
        painter.setClipRect(QRectF(target.left(),7,target.width(),8),Qt.IntersectClip)
        painter.setOpacity(self._line_state.y())
        painter.drawRoundedRect(target.translated(0,self._line_state.x()),1.5,1.5)
        painter.end()
