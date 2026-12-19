"""Надёжная вставка Ctrl+V в текстовые поля при любой раскладке клавиатуры."""
from __future__ import annotations

import sys
import tkinter as tk
from tkinter import ttk


_TEXT_WIDGETS = (tk.Entry, tk.Text, ttk.Entry, ttk.Combobox, ttk.Spinbox)
_VK_V = 0x56
_CONTROL_MASK = 0x4


def _editable(widget) -> bool:
    if not isinstance(widget, _TEXT_WIDGETS):
        return False
    try:
        if isinstance(widget, ttk.Widget):
            # readonly Combobox/Entry (например, поля ключа API) обрабатывают
            # вставку собственными проверяющими командами и сюда не попадают.
            return not (widget.instate(["disabled"]) or widget.instate(["readonly"]))
        return str(widget.cget("state")) not in ("disabled", "readonly")
    except tk.TclError:
        return False


def handle_paste_key(event):
    """Дополнить стандартный <<Paste>> для Ctrl+V в нелатинской раскладке.

    Tk связывает <<Paste>> с Control-Key-v по символу. В русской раскладке
    физическая клавиша V приходит как «м», поэтому стандартная вставка не
    срабатывает. На Windows распознаём физический VK_V (0x56) и генерируем
    штатное виртуальное событие вставки только для редактируемых текстовых
    полей. В латинской раскладке событие уже обработано классом Tk, поэтому
    здесь ничего не делаем и не вставляем второй раз.
    """
    if sys.platform != "win32":
        return None
    widget = getattr(event, "widget", None)
    if not _editable(widget):
        return None
    if not (int(getattr(event, "state", 0)) & _CONTROL_MASK):
        return None
    if int(getattr(event, "keycode", 0)) != _VK_V:
        return None
    # Latin Ctrl+V (включая Caps Lock) уже штатно обработан Tk.
    if str(getattr(event, "keysym", "")).casefold() == "v":
        return None
    try:
        widget.event_generate("<<Paste>>")
    except tk.TclError:
        return None
    return "break"


def install_clipboard_paste_fallback(root):
    """Глобальная подстраховка для всех Entry/Combobox/Spinbox/Text, включая диалоги."""
    root.bind_all("<Control-KeyPress>", handle_paste_key, add="+")
