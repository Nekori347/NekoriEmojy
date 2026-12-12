"""Presentation of FeedbackHost's existing jobs inside its owner's caption."""
from collections import deque
from shiboken6 import isValid
from PySide6.QtCore import QObject,Qt,QTimer,QPoint,QRect,QRectF,QVariantAnimation,QEasingCurve,QEvent
from PySide6.QtGui import QPainter,QColor,QPen
from PySide6.QtWidgets import QAbstractButton,QFrame,QVBoxLayout,QHBoxLayout,QScrollArea,QWidget,QLabel,QApplication
from fluent_ui import visual
from fluent_ui.icons import Icon
from fluent_ui.components.controls import PushButton,TransparentToolButton,ButtonPaint,focus_input
from fluent_ui.components.softframe import SoftframeProgress
from services.i18n import t,i18n_engine,bind_text

ACTIVE={'running','waiting'}
RETAINED={'error','warning','partial','cancelled','interrupted'}


def appearance(job):
    c=visual.colors();state=job['state']
    if state=='error':return Icon.ERROR,c['danger']
    if state in RETAINED:return Icon.WARNING,c['warning']
    if state=='success':return Icon.SUCCESS,c['success']
    return (Icon.SCAN_TEXT if job['kind']=='ocr' else Icon.IMPORT if job['kind']=='import' else Icon.INFO),c['text']


def motion_enabled():
    if not visual.animations_enabled():return False
    import sys,ctypes
    if sys.platform=='win32':
        allowed=ctypes.c_int(1)
        ctypes.windll.user32.SystemParametersInfoW(0x1042,0,ctypes.byref(allowed),0)
        return bool(allowed.value)
    return True


def task_material():
    c=visual.colors();fill=QColor(c['window_base'])
    fill.setAlpha(100)
    return fill


class TaskMaterial(QWidget):
    def __init__(self,parent):
        super().__init__(parent);self.setAttribute(Qt.WA_TransparentForMouseEvents);self.hide()
    def paintEvent(self,event):
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing)
        edge=QColor(visual.colors()['border_soft']);edge.setAlpha(55)
        p.setPen(QPen(edge,1));p.setBrush(task_material())
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5,.5,-.5,-.5),6,6)
        if self.height()>28:
            # The expanded rows sit over gallery text, unlike the caption.
            # Keep that reading surface quiet without darkening the HUD.
            from PySide6.QtGui import QPainterPath
            clip=QPainterPath();clip.addRoundedRect(QRectF(self.rect()).adjusted(.5,.5,-.5,-.5),6,6)
            p.setClipPath(clip);fill=QColor(visual.colors()['window_base']);fill.setAlpha(230)
            p.fillRect(QRect(0,24,self.width(),self.height()-24),fill)


class NotificationControlSurface(QWidget):
    """The two existing actions share one local, thin outline."""
    def paintEvent(self,event):
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(visual.colors()['border_soft']),1));p.setBrush(task_material())
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5,.5,-.5,-.5),7,7)


class NotificationClearButton(TransparentToolButton):
    def paintEvent(self,event):
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);c=visual.colors()
        p.setOpacity(1 if self.isEnabled() else .45)
        r=QRectF(self.rect()).adjusted(1,1,-1,-1)
        if self._hover or self.isDown():
            fill=QColor(c['text']);fill.setAlphaF(.12 if self.isDown() else .07*self._hover)
            p.setPen(Qt.NoPen);p.setBrush(fill);p.drawRoundedRect(r,5,5)
        if self.keyboard_focus_visible():
            p.setPen(QPen(QColor(c['accent']),1));p.setBrush(Qt.NoBrush);p.drawRoundedRect(r,5,5)
        color=c['danger'] if self._hover or self.isDown() else c['text_secondary']
        Icon.DELETE.render(p,QRectF((self.width()-14)/2,(self.height()-14)/2,14,14),fill=color)


class NoticeCover(QFrame):
    """A temporary foreground notice above the independently updating task."""
    def __init__(self,view):
        super().__init__(view.window);self.view=view;self.hide()
        self.front=QFrame(self);self.front.setObjectName('CaptionNoticeCover')
        from fluent_ui.components.feedback import FeedbackTitle
        self.icon=QLabel(self.front);self.label=FeedbackTitle(self.front)
        self.label.setFont(visual.font('secondary'))
        self.close=TransparentToolButton(Icon.CLOSE,self.front);self.close.setFixedSize(20,20)
        bind_text(self.close,'关闭','setToolTip');self.close.clicked.connect(view.host.dismiss)
        self.detail=TransparentToolButton(Icon.INFO,self.front);self.detail.setFixedSize(20,20)
        bind_text(self.detail,'查看详情','setToolTip');self.detail.clicked.connect(view.show_current_details)
        self.action=PushButton(self.front);self.action.ghost=True;self.action.setFixedSize(76,20)
        self.action.clicked.connect(lambda:view.host._task_action(view.overlay))
        from fluent_ui.components.notification_timing import CountdownLine
        self.countdown=CountdownLine(self.front,view.deadline)
        self.key=None
    def present(self,key,job):
        h=self.view.host
        self.key=key
        caption=job.get('caption')
        text=(t(caption) if hasattr(caption,'source') else caption) or job['title']+(' · '+job['content'].replace('\n',' ') if job['content'] else '')
        self.action.setText(job['action_text'] or t('继续'))
        action_width=max(76,self.action.fontMetrics().horizontalAdvance(self.action.text())+18)
        self.action.setFixedWidth(action_width)
        trailing=28+(24 if job['details'] else 0)+(action_width+6 if job['resume'] else 0)
        area=self.view.notice_area
        width=min(max(1,area.width()-24),self.label.fontMetrics().horizontalAdvance(text)+16+22+trailing)
        self.setGeometry(area.center().x()-width//2,area.y(),width,area.height())
        self.front.setGeometry(self.rect())
        self.countdown.setGeometry(5,self.height()-2,max(0,self.width()-10),2)
        c=visual.colors();fill=QColor(c['window_base']);r,g,b,_=fill.getRgb()
        self.front.setStyleSheet(f'QFrame#CaptionNoticeCover {{background:rgba({r},{g},{b},214);border:1px solid {c["border_soft"]};border-radius:5px;}} QLabel {{background:transparent;border:none;}}')
        glyph,tone=appearance(job);self.icon.setPixmap(glyph.icon(color=tone).pixmap(16,16))
        self.label.setText(text);self.label.setToolTip(text);self.label.setStyleSheet('color:'+tone)
        self.action.setVisible(bool(job['resume']))
        self.action.move(self.width()-action_width-36,(self.height()-20)//2)
        width=max(1,self.width()-trailing-38)
        x=8
        self.icon.setGeometry(x,(self.height()-16)//2,16,16);self.label.setGeometry(x+22,0,width,self.height())
        self.close.move(self.width()-30,(self.height()-20)//2)
        self.detail.move(self.width()-(action_width+62 if job['resume'] else 54),(self.height()-20)//2);self.detail.setVisible(bool(job['details']))
        self.setVisible(self.view.window.isVisible());self.raise_()
        self.view.deadline.set_presented(self.isVisible())

    def hideEvent(self,event):
        self.view.deadline.set_presented(False)
        super().hideEvent(event)


class TaskEar(ButtonPaint,QAbstractButton):
    def __init__(self,view):
        super().__init__(view.window);self.view=view;self._init_surface();self.setFixedSize(36,14)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.motion=QVariantAnimation(self);self.motion.setStartValue(0.0);self.motion.setEndValue(1.0)
        self.motion.setDuration(1800);self.motion.setLoopCount(-1);self.motion.valueChanged.connect(lambda *_:self.update())
        self.clicked.connect(view.toggle);self.hide()

    def dot_offsets(self,phase):
        import math
        values=[]
        for i in range(3):
            local=phase-i*150
            if 0<=local<130:value=-2.5*math.sin(local/130*math.pi/2)
            elif 130<=local<560:
                q=(local-130)/430;value=-2.5*math.exp(-5*q)*math.cos(3*math.pi*q)
            else:value=0.0
            values.append(value)
        return values

    def paintEvent(self,event):
        p=QPainter(self);p.setRenderHint(QPainter.Antialiasing);c=visual.colors()
        p.setOpacity(1 if self.isEnabled() else .45)
        tone=c['accent'] if self._hover or self.isDown() else c['text_secondary']
        if self.keyboard_focus_visible():
            p.setPen(QPen(QColor(c['accent']),1));p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(self.rect()).adjusted(2,2,-2,-2),5,5)
        p.setPen(QPen(QColor(tone),1.5,Qt.SolidLine,Qt.RoundCap,Qt.RoundJoin))
        if self.view.opened and self.view.expansion>.99:
            p.drawLine(14,8,18,4);p.drawLine(18,4,22,8);return
        phase=float(self.motion.currentValue() or 0)*1800
        offsets=self.dot_offsets(phase) if self.motion.state()==QVariantAnimation.Running else [0,0,0]
        p.setPen(Qt.NoPen);p.setBrush(QColor(tone))
        for i,offset in enumerate(offsets):p.drawEllipse(QRectF(9+i*8-1.4,7+offset-1.4,2.8,2.8))


class CaptionFeedback(QObject):
    """View selection/lifetime only; queue and recognition states stay in FeedbackHost."""
    def __init__(self,host,window):
        super().__init__(host);self.host=host;self.window=window
        self.notification_button=None
        self.primary=None;self.overlay=None;self.pending=deque();self.hovered=set()
        self.opened=False;self.expansion=0.0;self._scroll_position=0
        self.fold=QVariantAnimation(self);self.fold.setDuration(220);self.fold.setEasingCurve(QEasingCurve.InOutCubic)
        self.fold.valueChanged.connect(self._fold_step);self.fold.finished.connect(self._fold_finished)
        self.material=TaskMaterial(window)
        self.overlay_timer=QTimer(self)
        from fluent_ui.components.notification_timing import DisplayDeadline
        self.deadline=DisplayDeadline(self.overlay_timer,self,motion_enabled)
        self.deadline.expired.connect(self.expire_overlay)
        self.leave_timer=QTimer(self);self.leave_timer.setSingleShot(True);self.leave_timer.setInterval(180)
        self.leave_timer.timeout.connect(self.collapse_if_outside)
        self.panel=QFrame(window);self.panel.setObjectName('CaptionTaskList')
        self.panel.hide()
        self.list_left_padding=12
        outer=QVBoxLayout(self.panel);outer.setContentsMargins(self.list_left_padding,4,0,4)
        self.scroll=QScrollArea(self.panel);self.scroll.setWidgetResizable(True);self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff);outer.addWidget(self.scroll)
        self.content=QWidget();self.rows_layout=QVBoxLayout(self.content);self.rows_layout.setContentsMargins(0,0,0,0);self.rows_layout.setSpacing(2)
        self.scroll.setWidget(self.content);self.scroll.viewport().setAutoFillBackground(False)
        from fluent_ui.presentation.scrollbar import install_scrollbars
        install_scrollbars(self.panel)
        self.controls=NotificationControlSurface(window);self.controls.hide()
        self.ear=TaskEar(self);self.ear.setParent(self.controls)
        self.cover=NoticeCover(self)
        self.clear_button=NotificationClearButton(Icon.DELETE,self.controls);self.clear_button.setFixedSize(22,22)
        bind_text(self.clear_button,'清除成功与信息提示','setToolTip')
        bind_text(self.clear_button,'清除成功与信息提示','setAccessibleName')
        self.clear_button.clicked.connect(host.clear_completed)
        self.clear_button.installEventFilter(self)
        self.controls.installEventFilter(self)
        self.panel.installEventFilter(self);self.ear.installEventFilter(self)
        self.cover.installEventFilter(self);host.strip.installEventFilter(self)
        QApplication.instance().focusChanged.connect(self._focus_changed)
        host.strip.layout().setEnabled(False)
        host.action_button.setFixedHeight(22)
        self.detail=TransparentToolButton(Icon.INFO,host.strip);self.detail.setFixedSize(20,20)
        bind_text(self.detail,'查看详情','setToolTip');self.detail.clicked.connect(lambda:self.show_current_details(self.primary))
        self.actions=self._action_box(host.strip,self.detail,host.action_button,host.close_button)
        for widget in (self.detail,host.action_button,host.close_button,self.cover.close,self.cover.detail,self.cover.action):
            widget.installEventFilter(self)
        window.installEventFilter(self)
        # Read bounds again when the real caption controls have been laid out,
        # rather than relying on the window's pre-resize event filter alone.
        self.caption_widgets=[]
        self._watch_caption(window)
        # Only passive caption surfaces forward a press to native window move.
        # Buttons and the expanded list keep their existing input contracts.
        self.drag_surfaces=(host.strip,host.title_label,host.state_icon,host.progress,
                            host.count_label,self.actions,self.cover,self.cover.front,self.cover.label,self.cover.icon)
        for widget in self.drag_surfaces:widget.installEventFilter(self)
        i18n_engine.language_changed.connect(self.refresh)
        visual.theme.motion_changed.connect(self.reposition)
        self.refresh_theme()

    def reparent(self,window):
        if self.window is window:return
        self.window.removeEventFilter(self);self.window=window
        self.panel.setParent(window);self.controls.setParent(window);self.material.setParent(window);self.cover.setParent(window);window.installEventFilter(self)
        self._watch_caption(window)
        self.refresh()

    def _watch_caption(self,window):
        for widget in self.caption_widgets:widget.removeEventFilter(self)
        title=getattr(window,'titleBar',None)
        if title is not None and hasattr(title,'themeButton'):
            if self.notification_button is None:
                self.notification_button=TransparentToolButton(Icon.NOTIFICATIONS,title)
                self.notification_button.setFixedSize(title.themeButton.size())
                self.notification_button.hide()
                self.notification_button.clicked.connect(self.toggle)
                self.notification_button.installEventFilter(self)
            else:
                old=self.notification_button.parentWidget()
                if old is not title:
                    if getattr(old,'notificationButton',None) is self.notification_button:del old.notificationButton
                    self.notification_button.setParent(title)
            title.notificationButton=self.notification_button
            layout=title.hBoxLayout
            layout.insertWidget(layout.indexOf(title.themeButton)+1,self.notification_button)
            layout.setAlignment(self.notification_button,Qt.AlignBottom)
        elif self.notification_button is not None:
            self.notification_button.hide()
        self.caption_widgets=[] if title is None else [title]+[getattr(title,n) for n in ('pinButton','minBtn','titleLabel','iconLabel','themeButton','notificationButton') if hasattr(title,n)]
        for widget in self.caption_widgets:widget.installEventFilter(self)

    def refresh_theme(self):
        self.panel.setStyleSheet('QFrame#CaptionTaskList,QScrollArea,QWidget {background:transparent;border:none;}')
        self.material.update();self.ear.update()
        for key in self.host.named_tasks:self.paint_row(key)
        self.refresh()

    def sync(self,key,previous):
        job=self.host.named_tasks[key]
        self.paint_row(key)
        if job['state'] in ACTIVE:
            self.pending=deque(k for k in self.pending if k!=key)
            if self.overlay==key:self.overlay=None;self.deadline.stop();self.next_overlay()
        if job.get('announce',True) and job['state'] not in ACTIVE and (previous is None or previous['state']!=job['state']):
            if self.overlay!=key and key not in self.pending:self.pending.append(key)
            self.next_overlay()
        self.refresh()

    def reannounce(self,key):
        job=self.host.named_tasks.get(key)
        if not job:return
        if self.overlay==key:self.deadline.start(5500 if job['state'] in RETAINED else 3500 if job['state']=='success' else 2600,key)
        elif key not in self.pending:self.pending.append(key);self.next_overlay()
        self.refresh()

    def next_overlay(self):
        if self.overlay is not None:return
        while self.pending:
            key=self.pending.popleft();job=self.host.named_tasks.get(key)
            if job and job.get('announce',True) and job['state'] not in ACTIVE:
                self.overlay=key
                self.deadline.start(5500 if job['state'] in RETAINED else 3500 if job['state']=='success' else 2600,key)
                break

    def expire_overlay(self):
        key=self.overlay;self.overlay=None;self.deadline.stop()
        job=self.host.named_tasks.get(key)
        if job and job['state'] not in RETAINED:self.host.remove_task(key)
        self.next_overlay();self.refresh()

    def removed(self,key):
        self.pending=deque(k for k in self.pending if k!=key)
        if self.overlay==key:self.overlay=None;self.deadline.stop()
        if self.primary==key:self.primary=None
        self.next_overlay();self.refresh()

    def ordered(self):
        jobs=self.host.named_tasks
        def priority(key):
            job=jobs[key]
            if job['state'] in ACTIVE:
                return 2 if job['kind']=='animation_backfill' else int(job['state']=='waiting')
            return 3 if job['state'] in RETAINED else 4
        return sorted(jobs,key=priority)

    def choose_primary(self):
        jobs=self.host.named_tasks;current=jobs.get(self.primary,{})
        if current.get('state')=='running' and current.get('kind')!='animation_backfill':return
        self.primary=next((key for key in self.ordered() if jobs[key]['state'] in ACTIVE),None)

    def refresh(self,*_):
        self.choose_primary()
        for i,key in enumerate(self.ordered()):
            row=self.host._named_widgets[key][0]
            if self.rows_layout.itemAt(i) is None or self.rows_layout.itemAt(i).widget() is not row:
                self.rows_layout.removeWidget(row);self.rows_layout.insertWidget(i,row)
        job=self.host.named_tasks.get(self.primary)
        if job:self.paint_header(self.primary,job)
        else:
            self._sync_action_role(self.host.action_button,None)
            self.host.strip.hide();self.detail.hide()
            if self.overlay:self.layout_header(False)
        if not self.host.named_tasks:self.collapse()
        self.reposition()

    def _has_focus(self):
        if not isValid(self.window):return False
        focus=QApplication.focusWidget()
        return self.window.isActiveWindow() and focus_input().keyboard and focus is not None and any(
            root is not None and root.isVisible() and (focus is root or root.isAncestorOf(focus))
            for root in (self.host.strip,self.cover,self.panel,self.controls,self.ear,self.clear_button,self.notification_button))

    def _focus_changed(self,*_):
        if not isValid(self.window):return
        if not self._has_focus() and (self.opened or self.ear.isVisible()):self.leave_timer.start()
        self.reposition()

    def _sync_timeout(self):
        pause=self.window.isVisible() and (self._has_focus() or any(
            w in self.hovered for w in (self.cover,self.panel,self.controls,self.ear,self.clear_button,self.notification_button)))
        self.deadline.pause() if pause else self.deadline.resume()

    def _controls(self):
        available=bool(self.host.named_tasks) and self.window.isVisible()
        eligible=len(self.host.named_tasks)>=2 and self.window.isVisible()
        show=eligible and (self.opened or bool(self.hovered) or self._has_focus() or self.leave_timer.isActive())
        self.ear.setVisible(show)
        if self.notification_button is not None:
            self.notification_button.setVisible(available and self.notification_button.parentWidget() is getattr(self.window,'titleBar',None))
        focus=QApplication.focusWidget()
        control_focus=focus_input().keyboard and focus is not None and self.window.isActiveWindow() and any(
            root.isVisible() and (focus is root or root.isAncestorOf(focus)) for root in (self.controls,self.panel))
        interacting=bool(self.hovered.intersection((self.controls,self.panel,self.ear,self.clear_button,self.notification_button))) or control_focus
        leaving=self.leave_timer.isActive() and not self.clear_button.isHidden()
        self.clear_button.setVisible(available and self.opened and self.expansion>=.999 and bool(self.host.clearable_tasks()) and (interacting or leaving))
        self.controls.setVisible(show or not self.clear_button.isHidden())
        source='收起通知' if self.opened else '展开通知'
        if self.ear.toolTip()!=t(source):bind_text(self.ear,source,'setToolTip')
        if self.ear.accessibleName()!=t(source):bind_text(self.ear,source,'setAccessibleName')
        if self.notification_button is not None:
            if self.notification_button.toolTip()!=t(source):bind_text(self.notification_button,source,'setToolTip')
            if self.notification_button.accessibleName()!=t(source):bind_text(self.notification_button,source,'setAccessibleName')
        moving=show and not self.opened and motion_enabled() and any(j['state']=='running' for j in self.host.named_tasks.values())
        if moving and self.ear.motion.state()!=QVariantAnimation.Running:self.ear.motion.start()
        elif not moving:self.ear.motion.stop();self.ear.update()
        self._sync_timeout()

    def bounds(self):
        title=getattr(self.window,'titleBar',None)
        left=92;right=self.window.width()-92
        if title is not None:
            for name in ('iconLabel','themeButton','notificationButton','titleLabel'):
                widget=getattr(title,name,None)
                if widget is not None and not widget.isHidden():left=max(left,widget.mapTo(self.window,QPoint(widget.width(),0)).x()+12)
            boundary = getattr(title, 'pinButton', title.minBtn)
            right=min(right,boundary.mapTo(self.window,QPoint()).x()-12)
        return min(left,max(8,right-1)),max(88,right)


    def layout_header(self,is_task):
        h=self.host;left,right=self.bounds();available=max(1,right-left)
        self.header_area=QRect(left,8,available,24)
        self.notice_area=QRect(self.header_area)
        # The foreground notice shares this area; it never takes width away
        # from the live task. Its own close action remains above covered inputs.
        h.strip.setGeometry(self.header_area)
        self._layout_row(h.strip,h.state_icon,h.title_label,h.progress,h.count_label,self.actions,is_task)

    def _layout_row(self,row,icon,label,progress,count,operations,active):
        action=operations.members[1]
        action.setFixedWidth(max(52,action.fontMetrics().horizontalAdvance(action.text())+16))
        self._place_actions(operations,row.width()-4,row.height()//2)
        limit=max(1,operations.x()-6)
        icon.setGeometry(4,row.height()//2-8,16,16)
        start=26
        if active:
            count_width=min(72,max(0,(limit-start)//3))
            budget=max(1,limit-start-count_width-12)
            name=min(112,max(0,(budget-32)//3))
            label.setGeometry(start,0,name,row.height())
            progress.setGeometry(start+name+6,row.height()//2-5,max(1,budget-name),10)
            count.setGeometry(limit-count_width,0,count_width,row.height())
        else:
            name=min(112,max(0,(limit-start)//3))
            label.setGeometry(start,0,name,row.height())
            count.setGeometry(start+name+6,0,max(1,limit-start-name-6),row.height())


    @staticmethod
    def _action_box(parent,info,primary,close,abandon=None):
        box=QWidget(parent);layout=QHBoxLayout(box)
        layout.setContentsMargins(0,0,0,0);layout.setSpacing(6)
        box.members=(info,primary,close) if abandon is None else (info,primary,abandon,close);box.order=()
        for widget in box.members:
            widget.setParent(box)
            policy=widget.sizePolicy();policy.setRetainSizeWhenHidden(False);widget.setSizePolicy(policy)
        return box

    @staticmethod
    def _place_actions(box,right,center):
        # Details precede task actions; dismissal always stays far right.
        order=box.members
        layout=box.layout()
        if order!=box.order:
            for widget in box.members:layout.removeWidget(widget)
            for widget in order:layout.addWidget(widget)
            box.order=order
        size=layout.sizeHint();box.setGeometry(right-size.width(),center-size.height()//2,size.width(),size.height())
        layout.activate()

    def layout_rows(self):
        self.panel.layout().activate();self.rows_layout.activate()
        for key,widgets in self.host._named_widgets.items():
            row,icon,label,progress,count,action,info,close=widgets
            self._layout_row(row,icon,label,progress,count,row.operations,self.host.named_tasks[key]['state'] in ACTIVE)


    @staticmethod
    def _sync_action_role(button,job):
        """Only a live job's cancel callback is a destructive task action."""
        role='danger' if job and job['state'] in ACTIVE and job['cancel'] is not None else ''
        if button.property('role')!=role:
            # ButtonPaint reads this dynamic property directly. It is not a QSS
            # role, so the property change needs an explicit repaint.
            button.setProperty('role',role);button.update()

    def paint_header(self,key,job):
        h=self.host;is_task=job['state'] in ACTIVE;glyph,tone=appearance(job)
        h.state_icon.setPixmap(glyph.icon(color=tone).pixmap(16,16))
        text=job['title'] if is_task else job['title']+(' · '+job['content'].replace('\n',' ') if job['content'] else '')
        h.title_label.setText(text);h.title_label.setToolTip(job['title']+('\n'+job['content'] if job['content'] else ''))
        h.title_label.setStyleSheet('color:'+tone+';background:transparent;border:none;')
        h.title_label.setWordWrap(False);h.title_label.setMaximumWidth(16777215)
        h.count_label.setText(job.get('count_text') if job.get('count_text') is not None else f'{job["current"]} / {job["total"]}' if job['total'] else '');h.count_label.setFont(visual.font('data_small'))
        h.progress.setVisible(is_task);h.count_label.setVisible(is_task);h.content_label.hide()
        if is_task:h.progress.setRange(0,job['total'] or 0);h.progress.setValue(job['current'])
        callback=job['cancel'] if is_task else job['resume']
        h._action=callback
        h.action_button.setText(job['action_text'] or t('取消' if job['state']=='waiting' else '停止' if is_task else '继续'))
        h.action_button.setEnabled(True);h.action_button.setVisible(callback is not None)
        self._sync_action_role(h.action_button,job)
        self.detail.setVisible(bool(job['details']))
        h.close_button.setVisible(not is_task and not job['details'])
        h.strip.setToolTip(h.title_label.toolTip());self.layout_header(is_task)
        h.strip.setVisible(self.window.isVisible());h.strip.raise_()

    def paint_row(self,key):
        from fluent_ui.components.feedback import FeedbackTitle
        h=self.host;job=h.named_tasks[key]
        if key not in h._named_widgets:
            row=QFrame(self.content);line=QHBoxLayout(row);line.setEnabled(False)
            icon=QLabel(row);icon.setFixedSize(16,16);line.addWidget(icon)
            label=FeedbackTitle(row);line.addWidget(label)
            progress=SoftframeProgress(row);progress.setFixedHeight(10);progress.setMinimumWidth(0);progress.setTextVisible(False);line.addWidget(progress,1)
            count=FeedbackTitle(row);count.setMinimumWidth(0);count.setFont(visual.font('data_small'));line.addWidget(count)
            action=PushButton(row);action.setFixedHeight(22);line.addWidget(action)
            detail=TransparentToolButton(Icon.INFO,row);detail.setFixedSize(20,20);line.addWidget(detail)
            close=TransparentToolButton(Icon.CLOSE,row);close.setFixedSize(20,20);line.addWidget(close)
            row.abandon=PushButton(row);row.abandon.setFixedHeight(22)
            row.abandon.clicked.connect(lambda:self._abandon_task(key))
            row.operations=self._action_box(row,detail,action,close,row.abandon)
            close.clicked.connect(lambda:h.dismiss_task(key));action.clicked.connect(lambda:h._task_action(key));detail.clicked.connect(lambda:h._task_details(key))
            for widget in (action,detail,row.abandon,close):widget.installEventFilter(self)
            h._named_widgets[key]=(row,icon,label,progress,count,action,detail,close)
            self.rows_layout.addWidget(row)
        row,icon,label,bar,count,action,detail,close=h._named_widgets[key]
        glyph,tone=appearance(job);icon.setPixmap(glyph.icon(color=tone).pixmap(16,16))
        row.setStyleSheet(f'QFrame {{background:transparent;border:none;}} QLabel {{color:{tone};}}')
        label.setText(job['title']);label.setFont(visual.font('secondary'));label.setToolTip(job['title'])
        active=job['state'] in ACTIVE
        count.setWordWrap(not active);count.setMinimumWidth(0);count.setMaximumWidth(16777215)
        row.layout().setStretchFactor(count,0 if active else 1)
        count.setText((job.get('count_text') if job.get('count_text') is not None else f'{job["current"]} / {job["total"]}') if active and job['total'] else job['content']);count.setToolTip(job['content'])
        bar.setVisible(active);bar.setRange(0,job['total'] or 0);bar.setValue(job['current'])
        action.setVisible(bool(job['cancel'] if active else job['resume']))
        action.setText(job['action_text'] or t('取消' if job['state']=='waiting' else '停止' if active else '继续'))
        self._sync_action_role(action,job)
        row.abandon.setText(t('放弃任务'))
        row.abandon.setFixedWidth(max(52,row.abandon.fontMetrics().horizontalAdvance(row.abandon.text())+16))
        row.abandon.setVisible(not active and bool(job.get('abandon')))
        detail.setVisible(bool(job['details']));detail.setToolTip(t('查看详情'));close.setVisible(not active and job.get('dismissible',True))
        row.setFixedHeight(34 if active else 56)

    def _abandon_task(self,key):
        job=self.host.named_tasks.get(key,{})
        callback=job.get('abandon')
        if job.get('state')=='interrupted' and callback:callback()

    def show_current_details(self,key=None):
        key=key or self.overlay or self.primary
        if key:self.host._task_details(key)

    def _fold_step(self,value):
        self.expansion=float(value);self.reposition()

    def _fold_finished(self):
        if not self.opened:self.panel.hide()
        else:self.scroll.verticalScrollBar().setValue(self._scroll_position)
        self.ear.update();self.host.obstruction_changed.emit()

    def expand(self):
        if not self.host.named_tasks or self.opened:return
        self.opened=True;self.leave_timer.stop();self.panel.show();self.ear.motion.stop()
        self.fold.stop();self.fold.setStartValue(self.expansion);self.fold.setEndValue(1.0)
        if motion_enabled():self.fold.start()
        else:self._fold_step(1);self._fold_finished()
        self.reposition();self.host.obstruction_changed.emit()

    def collapse(self):
        if not self.opened:return
        self.opened=False;self._scroll_position=self.scroll.verticalScrollBar().value()
        self.fold.stop();self.fold.setStartValue(self.expansion);self.fold.setEndValue(0.0)
        if motion_enabled():self.fold.start()
        else:self._fold_step(0);self._fold_finished()
        self.hovered.discard(self.panel)

    def toggle(self):
        self.collapse() if self.opened else self.expand()

    def collapse_if_outside(self):
        if self.fold.state()==QVariantAnimation.Running:self.leave_timer.start();return
        if not self.hovered and not self._has_focus():self.collapse()
        self.reposition()


    def reposition(self):
        h=self.host
        self.layout_header(self.primary in h.named_tasks)
        desired=sum(row[0].height()+2 for row in h._named_widgets.values())+10
        top=self.header_area.bottom()+2
        control_height=max(self.clear_button.height(),self.ear.height())+4
        gap=4
        height=min(desired,280,max(0,self.window.height()-top-control_height-2*gap))
        extent=round(height*self.expansion)
        self.panel.setGeometry(self.header_area.x()-self.list_left_padding,top,
                               self.header_area.width()+self.list_left_padding,extent)
        self.layout_rows()
        self._controls()
        # Both controls share a real band after the rows; neither enters the
        # viewport or cover. The collapsed surface has no reserved empty band.
        clear_width=self.clear_button.width()+6 if not self.clear_button.isHidden() else 0
        group_width=clear_width+(self.ear.width()+4 if not self.ear.isHidden() else 4)
        x=self.header_area.center().x()-group_width//2
        y=top+extent+gap
        self.controls.setGeometry(x,y,group_width,control_height)
        self.clear_button.move(2,(control_height-self.clear_button.height())//2)
        self.ear.move(2+clear_width,(control_height-self.ear.height())//2)
        area=self.header_area.adjusted(-4,0,4,0)
        if extent:
            area.setLeft(self.panel.x()-4)
            area.setBottom(y+control_height+gap)
        self.material.setGeometry(area)
        self.material.setVisible(bool(self.primary or extent) and self.window.isVisible())
        self.material.raise_();h.strip.raise_();self.panel.raise_();self.controls.raise_()
        if self.overlay in h.named_tasks:
            self.cover.present(self.overlay,h.named_tasks[self.overlay])
            if self.cover.isVisible() and not self.window.isMinimized():
                h.notice_presented(self.overlay)
        else:self.cover.hide();self.cover.key=None
        self.material.update();self.ear.update()


    def eventFilter(self,obj,event):
        if not isValid(self.window):return False
        kind=event.type()
        if (kind in (QEvent.MouseButtonPress,QEvent.MouseButtonDblClick) and event.button()==Qt.LeftButton
                and obj in getattr(self,'drag_surfaces',())):
            title=getattr(self.window,'titleBar',None)
            point=title.mapFromGlobal(event.globalPosition().toPoint()) if title is not None else None
            if title is not None and title.rect().contains(point):
                if kind==QEvent.MouseButtonDblClick:
                    from PySide6.QtGui import QMouseEvent
                    forwarded=QMouseEvent(kind,QPointF(point),event.globalPosition(),event.button(),event.buttons(),event.modifiers())
                    title.mouseDoubleClickEvent(forwarded)
                    event.accept();return True
                handle=self.window.windowHandle()
                if handle is not None and handle.startSystemMove():
                    event.accept();return True
        if kind in (QEvent.FocusIn,QEvent.FocusOut,QEvent.KeyPress):
            self._focus_changed()
        if obj in (self.controls,self.ear,self.panel,self.clear_button,self.cover,self.host.strip,self.notification_button):
            if kind==QEvent.Enter:
                self.hovered.add(obj);self.leave_timer.stop();self.reposition()
            elif kind==QEvent.Leave:
                if obj in self.hovered:
                    self.hovered.discard(obj);self.leave_timer.start()
                self.reposition()
            elif kind==QEvent.Hide:
                self.hovered.discard(obj);self._sync_timeout()
        elif obj is self.window:
            if kind in (QEvent.Resize,QEvent.Show):self.refresh()
            elif kind==QEvent.Hide:
                self.hovered.clear();self.leave_timer.stop();self._sync_timeout()
                self.host.strip.hide();self.panel.hide();self.controls.hide();self.ear.hide();self.clear_button.hide();self.material.hide();self.cover.hide();self.ear.motion.stop()
                if self.notification_button is not None:self.notification_button.hide()
            elif kind==QEvent.WindowDeactivate:
                self.hovered.clear()
                if self.opened or self.ear.isVisible():self.leave_timer.start()
                self._sync_timeout()
        elif obj in self.caption_widgets and kind in (QEvent.Move,QEvent.Resize,QEvent.Show,QEvent.Hide):
            self.reposition()
        return False
