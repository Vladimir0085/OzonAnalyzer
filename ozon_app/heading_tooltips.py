from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont, ttk

from .controls_always_visible import ControlsAlwaysVisibleOZPriceAnalyzerApp
from .widget_tooltips import HoverTooltip


def _tree_columns(tree: ttk.Treeview) -> tuple[str, ...]:
    configured = tree.cget("displaycolumns")
    if configured in ("#all", ("#all",)):
        return tuple(str(column) for column in tree.cget("columns"))
    if isinstance(configured, (tuple, list)):
        return tuple(str(column) for column in configured)
    return tuple(str(column) for column in tree.tk.splitlist(configured))


def heading_tooltip_text(tree: ttk.Treeview, column: str) -> str:
    """Пояснение столбца, если таблица его задала; иначе полный заголовок."""
    descriptions = getattr(tree, "heading_descriptions", None) or {}
    try:
        return str(descriptions.get(column) or tree.heading(column, "text") or "")
    except (AttributeError, TypeError, tk.TclError):
        return ""


class _HeadingTooltipManager:
    """Keep Treeview headings readable and show the full title on hover."""

    HORIZONTAL_PADDING = 34
    TOOLTIP_DELAY_MS = 250

    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self._tooltip: HoverTooltip | None = None
        self._current_heading: tuple[str, str] | None = None
        self._fit_pending: set[str] = set()

        root.bind_class("Treeview", "<Map>", self._schedule_fit, add="+")
        root.bind_class("Treeview", "<Configure>", self._schedule_fit, add="+")
        root.bind_class("Treeview", "<Motion>", self._on_motion, add="+")
        root.bind_class("Treeview", "<B1-Motion>", self._on_motion, add="+")
        root.bind_class("Treeview", "<Leave>", self._hide_tooltip, add="+")
        root.bind_class("Treeview", "<ButtonPress-1>", self._hide_tooltip, add="+")
        root.bind_class("Treeview", "<MouseWheel>", self._hide_tooltip, add="+")
        root.after_idle(self.fit_all)

    def _heading_font(self, tree: ttk.Treeview) -> tkfont.Font:
        style = ttk.Style(tree)
        font_spec = style.lookup("Treeview.Heading", "font") or "TkHeadingFont"
        try:
            return tkfont.Font(root=tree, font=font_spec)
        except tk.TclError:
            return tkfont.nametofont("TkHeadingFont", root=tree)

    def fit_tree(self, tree: ttk.Treeview) -> None:
        if not tree.winfo_exists():
            return
        try:
            heading_font = self._heading_font(tree)
            for column in _tree_columns(tree):
                text = str(tree.heading(column).get("text", "") or "")
                if not text:
                    continue
                required = max(70, heading_font.measure(text) + self.HORIZONTAL_PADDING)
                config = tree.column(column)
                width = int(config.get("width", 0) or 0)
                minwidth = int(config.get("minwidth", 0) or 0)
                changes = {}
                if width < required:
                    changes["width"] = required
                if minwidth < required:
                    changes["minwidth"] = required
                if changes:
                    tree.column(column, **changes)
        except tk.TclError:
            return

    def fit_all(self) -> None:
        for tree in self._iter_treeviews(self.root):
            self.fit_tree(tree)

    def _iter_treeviews(self, widget: tk.Misc):
        for child in widget.winfo_children():
            if isinstance(child, ttk.Treeview):
                yield child
            yield from self._iter_treeviews(child)

    def _schedule_fit(self, event=None) -> None:
        tree = getattr(event, "widget", None)
        if not isinstance(tree, ttk.Treeview):
            return
        key = str(tree)
        if key in self._fit_pending:
            return
        self._fit_pending.add(key)

        def apply() -> None:
            self._fit_pending.discard(key)
            self.fit_tree(tree)

        try:
            tree.after_idle(apply)
        except tk.TclError:
            self._fit_pending.discard(key)

    @staticmethod
    def _heading_at(tree: ttk.Treeview, x: int, y: int) -> str | None:
        try:
            if tree.identify_region(x, y) != "heading":
                return None
            token = tree.identify_column(x)
            if not token.startswith("#"):
                return None
            index = int(token[1:]) - 1
            columns = _tree_columns(tree)
            return columns[index] if 0 <= index < len(columns) else None
        except (ValueError, tk.TclError):
            return None

    def _on_motion(self, event) -> None:
        tree = event.widget
        if not isinstance(tree, ttk.Treeview):
            self._hide_tooltip()
            return
        column = self._heading_at(tree, event.x, event.y)
        if column is None:
            self._hide_tooltip()
            return

        key = (str(tree), column)
        if self._current_heading != key or self._tooltip is None:
            self._hide_tooltip()
            self._current_heading = key
            self._tooltip = HoverTooltip(
                tree, lambda: heading_tooltip_text(tree, column),
                delay_ms=self.TOOLTIP_DELAY_MS, bind_hover=False,
                topmost=True,
                pointer_test=lambda x, y: self._heading_at(tree, x - tree.winfo_rootx(), y - tree.winfo_rooty()) == column,
            )
        elif self._tooltip.tipwindow is not None:
            return
        # Показываем непосредственно по событию движения указателя над
        # заголовком. Отложенный arm()/_show_if_hovered() дополнительно
        # требовал focus_displayof() и активный реальный указатель — в
        # установленном окне эта проверка не проходила, и подсказка молчала.
        # show() не зависит от этих условий и следует за реальным курсором.
        self._tooltip.show(event.x_root + 14, event.y_root + 18)

    def _hide_tooltip(self, _event=None) -> None:
        if self._tooltip is not None:
            self._tooltip.hide()
        self._tooltip = None
        self._current_heading = None


class FullColumnHeadingsOZPriceAnalyzerApp(ControlsAlwaysVisibleOZPriceAnalyzerApp):
    """v0.5.11: full column headings and heading tooltips everywhere."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._heading_tooltips = _HeadingTooltipManager(self)
        self.after_idle(self._heading_tooltips.fit_all)

    def _apply_ui_scale(self, factor: float) -> None:
        super()._apply_ui_scale(factor)
        if hasattr(self, "_heading_tooltips"):
            self.after_idle(self._heading_tooltips.fit_all)


def run_app() -> None:
    app = FullColumnHeadingsOZPriceAnalyzerApp()
    app.mainloop()
