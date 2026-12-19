import tkinter as tk
import unittest
from tkinter import ttk
from types import SimpleNamespace

from ozon_app.clipboard_paste import handle_paste_key, install_clipboard_paste_fallback


class ClipboardPasteTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.geometry("320x220+20+20")
        self.addCleanup(self.root.destroy)
        self.root.clipboard_clear()
        self.root.clipboard_append("https://www.ozon.ru/product/new-123456789/")
        self.root.update()

    def pasted(self, widget, *, keysym="м", keycode=0x56, state=0x4):
        widget.pack()
        self.root.update()
        widget.focus_set()
        event = SimpleNamespace(widget=widget, keysym=keysym, keycode=keycode, state=state)
        result = handle_paste_key(event)
        self.root.update()
        return result

    def test_ctrl_v_russian_layout_works_for_all_entry_widget_classes(self):
        url = "https://www.ozon.ru/product/new-123456789/"
        classes = [
            (ttk.Entry, lambda: ttk.Entry(self.root)),
            (tk.Entry, lambda: tk.Entry(self.root)),
            (ttk.Combobox, lambda: ttk.Combobox(self.root)),
            (ttk.Spinbox, lambda: ttk.Spinbox(self.root, from_=0, to=10000)),
        ]
        for kind, factory in classes:
            with self.subTest(widget=kind.__name__):
                widget = factory()
                self.assertEqual(self.pasted(widget), "break")
                self.assertEqual(widget.get(), url)
                widget.destroy()

        text = tk.Text(self.root)
        self.assertEqual(self.pasted(text), "break")
        self.assertEqual(text.get("1.0", "end-1c"), url)
        text.destroy()

    def test_latin_layout_is_left_to_tk_default_without_duplicate_paste(self):
        widget = ttk.Entry(self.root)
        widget.insert(0, "old")
        self.assertIsNone(self.pasted(widget, keysym="v"))
        self.assertEqual(widget.get(), "old")
        widget.destroy()

    def test_readonly_disabled_and_non_text_widgets_never_paste(self):
        variable = tk.StringVar(self.root, "old")
        readonly = ttk.Entry(self.root, textvariable=variable, state="readonly")
        self.assertIsNone(self.pasted(readonly))
        self.assertEqual(variable.get(), "old")
        readonly.destroy()
        plain = tk.Entry(self.root)
        plain.insert(0, "old")
        plain.configure(state="disabled")
        self.assertIsNone(self.pasted(plain))
        self.assertEqual(plain.get(), "old")
        plain.destroy()
        button = ttk.Button(self.root, text="Кнопка")
        self.assertIsNone(self.pasted(button))
        button.destroy()

    def test_install_binds_global_fallback_for_later_dialogs(self):
        before = self.root.bind_all("<Control-KeyPress>")
        install_clipboard_paste_fallback(self.root)
        after = self.root.bind_all("<Control-KeyPress>")
        self.assertTrue(after)
        self.assertNotEqual(before, after)
        dialog = tk.Toplevel(self.root)
        entry = ttk.Entry(dialog)
        entry.pack()
        self.root.update_idletasks()
        # Widget in a dialog created after startup is covered by the same
        # all-tag handler; direct invocation validates the paste itself.
        self.assertEqual(self.pasted(entry), "break")
        self.assertEqual(entry.get(), "https://www.ozon.ru/product/new-123456789/")
        dialog.destroy()
