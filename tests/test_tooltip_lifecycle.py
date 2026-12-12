import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

from ozon_app.widget_tooltips import HoverTooltip


class TooltipLifecycleTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            if "display" in str(error):
                self.skipTest("Tk display is unavailable")
            raise
        self.addCleanup(self.root.destroy)
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True)
        self.source = ttk.Frame(self.notebook)
        self.other = ttk.Frame(self.notebook)
        self.notebook.add(self.source, text="Overview")
        self.notebook.add(self.other, text="Analysis")
        self.card = ttk.Label(self.source, text="Logistics")
        self.card.pack()
        self.root.update()
        self.tip = HoverTooltip(self.card, "Formula", bind_hover=False)
        self.addCleanup(self.tip.hide)

    def test_tab_switch_dismisses_visible_tooltip(self):
        self.tip.show(10, 10)
        self.assertIsNotNone(self.tip.tipwindow)
        self.assertEqual(str(self.tip.tipwindow.transient()), str(self.root))
        self.assertFalse(self.root.tk.getboolean(self.tip.tipwindow.attributes("-topmost")))
        self.notebook.select(self.other)
        self.root.update()
        self.assertIsNone(self.tip.tipwindow)

    def test_focus_loss_cancels_pending_tooltip(self):
        self.tip.arm()
        self.assertIsNotNone(self.tip._after)
        self.root.event_generate("<FocusOut>")
        self.assertIsNone(self.tip._after)
        self.assertIsNone(self.tip.tipwindow)

    def test_hover_check_dismisses_tooltip_if_leave_event_was_missed(self):
        with patch.object(self.tip, "_hover_position", return_value=(10, 10)):
            self.tip._show_if_hovered()
        self.assertIsNotNone(self.tip.tipwindow)
        self.assertIsNotNone(self.tip._check_after)
        with patch.object(self.tip, "_hover_position", return_value=None):
            self.tip._cancel_timer("_check_after")
            self.tip._check_hover()
        self.assertIsNone(self.tip.tipwindow)
        self.assertIsNone(self.tip._check_after)
