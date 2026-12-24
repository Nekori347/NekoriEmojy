"""First-use choice for ambiguous legacy send behavior; no automatic paste."""
from PySide6.QtWidgets import QLabel
from PySide6.QtGui import QFont
from fluent_ui import visual
from fluent_ui.components.dialogs import NekoriDialog
from services.i18n import translated, t
from services.send_mode_preferences import DELIVERY_MODE, NEEDS_CHOICE, explicit_mode_choice


class SendModePrompt(NekoriDialog):
    def __init__(self, parent):
        super().__init__(parent, "0.3.2 · 发送机制升级", code="SEND/MODE")
        self.mode = None
        self.setMinimumWidth(560)
        self.add_hint("原来的双击／回车发送与单击模式已整合为两种表情使用方式。请选择你接下来希望使用的方式。")
        for title, description in (
            ("仅复制", "主图库：单击选中，双击或按 Enter 复制。快捷面板：单击复制。只写入剪贴板，不自动粘贴。"),
            ("快速发送", "主图库与快捷面板：单击表情自动粘贴到当前输入位置；也可选中后按 Enter 发送。浏览时保留原有输入焦点，无可用输入目标时仅复制。"),
        ):
            heading = translated(QLabel, title, self)
            font = visual.font()
            font.setWeight(QFont.Medium)
            heading.setFont(font)
            self.add_widget(heading)
            self.add_hint(description)
        self.add_hint("拖拽仍可独立使用；模式与静态图发送格式可随时在设置中更改。")
        self.add_hint("选择后请重新执行操作，本次不会自动粘贴。若暂不选择，下次相关操作时会再次询问。")
        self.later_button = self.add_button("稍后", on_click=self.reject)
        self.later_button.ghost = True
        self.copy_button = self.add_button("使用仅复制", role="primary", on_click=lambda: self.choose("copy_only"))
        self.send_button = self.add_button("使用快速发送", role="primary", on_click=lambda: self.choose("quick_send"))
        width = max(self.copy_button.sizeHint().width(), self.send_button.sizeHint().width())
        for button in (self.copy_button, self.send_button):
            button.setMinimumWidth(width)
            button.setAutoDefault(False)
        self.later_button.setAutoDefault(False)
        # No Enter default leading to an automatic paste preference.
        self.later_button.setFocus()
        self.adjustSize()

    def choose(self, mode):
        if mode not in ("copy_only", "quick_send"):
            raise ValueError(DELIVERY_MODE)
        self.mode = mode
        self.accept()


def ensure_send_mode(window):
    """Return True only when the preceding operation was already authorized.

    A first-use choice explicitly persists the mode, but the intercepted
    gesture is not replayed. A subsequent gesture uses the new contract.
    """
    config = window.config
    if not config.get(NEEDS_CHOICE, False):
        return True
    host = window.window()
    owner = getattr(window, "send_mode_owner", None) or host
    # Prevent repeat prompting via the other surface inside a nested event loop.
    if getattr(config, "_send_mode_prompt_open", False):
        return False
    config._send_mode_prompt_open = True
    try:
        dialog = SendModePrompt(host)
        if dialog.exec() and dialog.mode:
            original = dict(config.config)
            try:
                config.update(explicit_mode_choice(dialog.mode))
            except (OSError, RuntimeError):
                config.config.clear()
                config.config.update(original)
                notice = getattr(window, "feedback_host", None)
                if notice is None:
                    notice = getattr(window, "feedback_owner", None)
                if notice is not None:
                    notice.notice(t("保存失败"), t("请重试"), error=True)
                return False
            settings = getattr(owner, "setting_interface", None)
            if settings is not None and hasattr(settings, "sync_external_preference"):
                settings.sync_external_preference(DELIVERY_MODE, dialog.mode)
                settings.sync_external_preference(NEEDS_CHOICE, False)
            callback = getattr(owner, "on_settings_changed", None)
            if callable(callback):
                callback(DELIVERY_MODE)
    finally:
        config._send_mode_prompt_open = False
    return False
