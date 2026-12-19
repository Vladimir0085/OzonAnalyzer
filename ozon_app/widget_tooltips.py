from __future__ import annotations

import tkinter as tk
from typing import Callable


TooltipText = str | Callable[[], str]


class _TooltipLayer:
    """Keep at most one pending or visible tooltip per application window."""

    def __init__(self, owner: tk.Misc) -> None:
        self.current: HoverTooltip | None = None
        for event in ("<FocusOut>", "<<NotebookTabChanged>>", "<ButtonPress>", "<KeyPress>"):
            owner.bind(event, self.dismiss, add="+")
        for event in ("<Unmap>", "<Destroy>"):
            owner.bind(event, self._dismiss_hidden, add="+")

    def activate(self, tooltip: HoverTooltip) -> None:
        if self.current is not tooltip:
            self.dismiss()
            self.current = tooltip

    def dismiss(self, _event=None) -> None:
        if self.current is not None:
            self.current.hide()

    def _dismiss_hidden(self, event) -> None:
        ancestor = self.current.widget if self.current else None
        while ancestor is not None:
            if ancestor is event.widget:
                self.dismiss()
                return
            ancestor = ancestor.master


class HoverTooltip:
    """Delayed, owner-relative tooltip for a widget or a region inside it."""

    DELAY_MS = 400
    CHECK_MS = 80
    WRAP_LENGTH = 460

    def __init__(
        self,
        widget: tk.Misc,
        text: TooltipText,
        *,
        delay_ms: int | None = None,
        bind_hover: bool = True,
        pointer_test: Callable[[int, int], bool] | None = None,
        topmost: bool = False,
    ) -> None:
        self.widget = widget
        self.owner = widget.winfo_toplevel()
        self._text = text
        self._pointer_test = pointer_test
        self.topmost = topmost
        self.delay_ms = self.DELAY_MS if delay_ms is None else int(delay_ms)
        self.tipwindow: tk.Toplevel | None = None
        self._after: str | None = None
        self._check_after: str | None = None
        self._bound: set[str] = set()
        self._layer = getattr(self.owner, "_tooltip_layer", None)
        if self._layer is None:
            self._layer = self.owner._tooltip_layer = _TooltipLayer(self.owner)
        if bind_hover:
            self.bind_tree(widget)

    def text(self) -> str:
        value = self._text() if callable(self._text) else self._text
        return str(value or "").strip()

    def set_text(self, text: TooltipText) -> None:
        self._text = text

    def bind_tree(self, widget: tk.Misc) -> None:
        """Bind the widget and its current descendants (call again for new children)."""
        key = str(widget)
        if key not in self._bound:
            widget.bind("<Enter>", self.arm, add="+")
            widget.bind("<Leave>", self._on_leave, add="+")
            self._bound.add(key)
        for child in widget.winfo_children():
            self.bind_tree(child)

    def arm(self, _event=None) -> None:
        if self.tipwindow is not None or self._after is not None:
            return
        self._layer.activate(self)
        try:
            self._after = self.owner.after(self.delay_ms, self._show_if_hovered)
        except tk.TclError:
            self.hide()

    def _on_leave(self, event) -> None:
        if not self._pointer_inside(event.x_root, event.y_root):
            self.hide()

    def _pointer_inside(self, x: int, y: int) -> bool:
        try:
            target = self.widget.winfo_containing(x, y)
            if target is None or target.winfo_toplevel() is not self.owner:
                return False
            while target is not None and target is not self.widget:
                target = target.master
            return target is not None and (self._pointer_test is None or self._pointer_test(x, y))
        except (tk.TclError, KeyError):
            return False

    def _hover_position(self) -> tuple[int, int] | None:
        try:
            if not self.widget.winfo_viewable() or not self.owner.winfo_viewable():
                return None
            focused = self.owner.focus_displayof()
            if focused is None or focused.winfo_toplevel() is not self.owner:
                return None
            x, y = self.widget.winfo_pointerxy()
            return (x, y) if self._pointer_inside(x, y) else None
        except (tk.TclError, KeyError):
            return None

    def _show_if_hovered(self) -> None:
        self._after = None
        pos = self._hover_position()
        if pos is None:
            self.hide()
            return
        self.show(pos[0] + 14, pos[1] + 18)
        if self.tipwindow is not None:
            self._check_after = self.owner.after(self.CHECK_MS, self._check_hover)

    def _check_hover(self) -> None:
        self._check_after = None
        if self.tipwindow is None or self._hover_position() is None:
            self.hide()
        else:
            self._check_after = self.owner.after(self.CHECK_MS, self._check_hover)

    def show(self, x: int | None = None, y: int | None = None) -> None:
        if self.tipwindow is not None:
            return
        text = self.text()
        if not text:
            self.hide()
            return
        self._layer.activate(self)
        self._cancel_timer("_after")
        try:
            if x is None or y is None:
                x = self.widget.winfo_rootx() + 14
                y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            tip = self.tipwindow = tk.Toplevel(self.owner, takefocus=False)
            tip.withdraw()
            tip.transient(self.owner)
            tip.overrideredirect(True)
            tip.bind("<Enter>", lambda _event: self.hide(), add="+")
            label = tk.Label(
                tip,
                text=text,
                justify="left",
                relief="solid",
                borderwidth=1,
                padx=8,
                pady=5,
                wraplength=self.WRAP_LENGTH,
                background="#fffde7",
                foreground="#111111",
                font="TkDefaultFont",
            )
            label.pack()
            screen_width = tip.winfo_screenwidth()
            screen_height = tip.winfo_screenheight()
            x = max(0, min(int(x), screen_width - label.winfo_reqwidth() - 4))
            if int(y) + label.winfo_reqheight() > screen_height:
                y = max(0, int(y) - label.winfo_reqheight() - 30)
            tip.geometry(f"+{x}+{int(y)}")
            tip.deiconify()
            # Заголовки таблиц требуют окна поверх главного окна Windows.
            if self.topmost:
                tip.attributes("-topmost", True)
            tip.lift()
        except tk.TclError:
            self.hide()

    def _cancel_timer(self, attr: str) -> None:
        job = getattr(self, attr)
        if job is not None:
            setattr(self, attr, None)
            try:
                self.owner.after_cancel(job)
            except tk.TclError:
                pass

    def hide(self) -> None:
        if self._layer.current is self:
            self._layer.current = None
        self._cancel_timer("_after")
        self._cancel_timer("_check_after")
        tip, self.tipwindow = self.tipwindow, None
        if tip is not None:
            try:
                tip.destroy()
            except tk.TclError:
                pass
