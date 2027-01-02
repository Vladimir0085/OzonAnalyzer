"""Exercise service-profile shutdown without opening any browser on the test host."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ozon_app import chrome_process as chrome


class ShutdownTests(unittest.TestCase):
    def simulate(self, owners, *, confirmed=True, exit_code=0):
        handle = Mock()
        post = Mock()
        gui = SimpleNamespace(
            EnumWindows=lambda callback, arg: [callback(w, arg) for w in owners],
            GetClassName=lambda w: "Chrome_WidgetWin_1" if w != 55 else "utility",
            IsWindowVisible=lambda w: w != 44,
            GetWindow=lambda w, what: int(w == 33),
            PostMessage=post,
        )
        wait = Mock(side_effect=lambda h, ms: exit_code if ms else 258)
        libraries = {
            "win32api": SimpleNamespace(OpenProcess=lambda *_: handle),
            "win32gui": gui,
            "win32process": SimpleNamespace(GetWindowThreadProcessId=lambda w: (0, owners[w])),
            "win32event": SimpleNamespace(WaitForSingleObject=wait, WAIT_OBJECT_0=0, WAIT_TIMEOUT=258),
            "win32con": SimpleNamespace(WM_CLOSE=16, GW_OWNER=4, SYNCHRONIZE=1048576),
        }
        with patch.dict(sys.modules, libraries), patch.object(chrome, "chrome_process_ids", return_value={7, 8}), \
             patch.object(chrome, "is_automation_browser", side_effect=[True, confirmed]), \
             patch.object(chrome, "_run") as command:
            ok, detail = chrome.request_graceful_close(7)
            command.assert_not_called()
        handle.Close.assert_called_once()
        return ok, detail, post, wait

    def test_only_visible_main_window_of_dedicated_owner_gets_close(self):
        ok, _, post, wait = self.simulate({11: 7, 22: 8, 33: 7, 44: 7, 55: 7})
        self.assertTrue(ok)
        post.assert_called_once_with(11, 16, 0, 0)
        self.assertEqual(wait.call_args.args[1], 12000)

    def test_timeout_never_kills_or_claims_success(self):
        ok, detail, post, _ = self.simulate({11: 7}, exit_code=258)
        self.assertFalse(ok)
        self.assertIn("12 с", detail)
        post.assert_called_once()

    def test_foreign_or_ambiguous_windows_are_left_open(self):
        for owners, verified in (({11: 7, 12: 7}, True), ({11: 7}, False), ({22: 8}, True)):
            ok, _, post, _ = self.simulate(owners, confirmed=verified, exit_code=258)
            self.assertFalse(ok)
            post.assert_not_called()
