import subprocess
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

from ozon_app.chrome_links import ChromeLinkError, chrome_process_ids, close_chrome_tree, find_chrome, open_in_chrome, open_wb_card_in_chrome


class ChromeLinksTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pf = self.root / 'ProgramFiles'
        self.local = self.root / 'LocalAppData'
        self.env = {'PROGRAMFILES': str(self.pf), 'LOCALAPPDATA': str(self.local)}
        self.url = 'https://www.ozon.ru/product/our-pot-5246875559/?at=tracking'

    def make_chrome(self, base):
        path = base / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fake-chrome')
        return path

    def test_finds_installed_chrome_in_standard_path_without_starting_it(self):
        pf_chrome = self.make_chrome(self.pf)
        local_chrome = self.make_chrome(self.local)
        self.assertEqual(find_chrome(self.env, which=lambda _name: None), pf_chrome)
        self.assertTrue(local_chrome.exists())

    def test_falls_back_to_path_and_reports_when_chrome_is_absent(self):
        portable = self.root / 'portable' / 'chrome.exe'
        portable.parent.mkdir()
        portable.write_bytes(b'fake')
        self.assertEqual(find_chrome({}, which=lambda name: str(portable) if name == 'chrome' else None), portable)
        self.assertIsNone(find_chrome({}, which=lambda _name: None))

    def test_launches_chrome_with_url_without_waiting_or_using_shell(self):
        chrome = self.make_chrome(self.pf)
        calls = []
        sentinel = object()

        def fake_popen(args, **kwargs):
            calls.append((args, kwargs))
            return sentinel

        result = open_in_chrome(self.url, env=self.env, which=lambda _name: None, popen=fake_popen)
        self.assertIs(result, sentinel)
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args, [str(chrome), self.url])
        self.assertNotIn('shell', kwargs)
        self.assertTrue(kwargs['close_fds'])
        self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
        self.assertEqual(kwargs['stderr'], subprocess.DEVNULL)

    def test_only_full_https_ozon_product_links_are_passed_to_chrome(self):
        chrome = self.make_chrome(self.pf)
        calls = []
        for url in ('', 'http://www.ozon.ru/product/x-123456/',
                    'https://ozon.ru.evil.invalid/product/x-123456/',
                    'https://example.com/product/x-123456/',
                    'https://www.ozon.ru/seller/123456/',
                    'https://user@www.ozon.ru/product/x-123456/',
                    'file:///C:/Windows/win.ini',
                    self.url + '\r\n--disable-extensions'):
            with self.subTest(url=url):
                with self.assertRaises(ChromeLinkError):
                    open_in_chrome(url, env=self.env, popen=lambda *a, **k: calls.append((a, k)))
        self.assertEqual(calls, [])
        self.assertTrue(chrome.exists())

    def test_missing_chrome_is_reported_without_calling_default_browser(self):
        calls = []
        with self.assertRaises(ChromeLinkError) as caught:
            open_in_chrome(self.url, env={}, which=lambda _name: None,
                           popen=lambda *a, **k: calls.append((a, k)))
        self.assertIn('Chrome не найден', str(caught.exception))
        self.assertIn('по умолчанию не изменялся', str(caught.exception))
        self.assertEqual(calls, [])

    def test_wb_card_links_are_validated_and_opened_in_chrome_with_canonical_url(self):
        chrome = self.make_chrome(self.pf)
        calls = []
        sentinel = object()
        url = 'https://wildberries.ru/catalog/987654321/detail.aspx/?targetUrl=abc'
        result = open_wb_card_in_chrome(url, env=self.env, which=lambda _name: None,
                                         popen=lambda args, **kwargs: calls.append((args, kwargs)) or sentinel)
        self.assertIs(result, sentinel)
        self.assertEqual(calls[0][0], [str(chrome), 'https://www.wildberries.ru/catalog/987654321/detail.aspx'])
        self.assertNotIn('shell', calls[0][1])
        for bad in (self.url, 'https://www.wildberries.ru/catalog/abc/detail.aspx',
                    'http://www.wildberries.ru/catalog/987654321/detail.aspx', 'javascript:alert(1)'):
            with self.subTest(bad=bad), self.assertRaises(ChromeLinkError) as caught:
                open_wb_card_in_chrome(bad, env=self.env, which=lambda _name: None,
                                       popen=lambda *a, **k: calls.append((a, k)))
            self.assertIn('Wildberries', str(caught.exception))

    def test_chrome_launch_failure_raises_clear_error_instead_of_silent_fallback(self):
        self.make_chrome(self.pf)

        def fail(_args, **_kwargs):
            raise OSError('launch denied')

        with self.assertRaises(ChromeLinkError) as caught:
            open_in_chrome(self.url, env=self.env, which=lambda _name: None, popen=fail)
        self.assertIn('Не удалось запустить Google Chrome', str(caught.exception))
        self.assertIn('по умолчанию не изменялся', str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, OSError)

    def test_chrome_process_ids_parse_tasklist_and_close_only_verified_chrome(self):
        listed = subprocess.CompletedProcess([], 0, b'"chrome.exe","4242","Console","1","123 456 K"\r\n"chrome.exe","5555","Console","1","1 K"\r\n', b'')
        killed = subprocess.CompletedProcess([], 0, b'', b'')
        with patch('ozon_app.chrome_links._hidden_process', return_value=listed) as tasklist:
            if __import__('os').name != 'nt':
                self.skipTest('Windows process probe')
            self.assertEqual(chrome_process_ids(), {4242, 5555})
            self.assertIn('tasklist', tasklist.call_args.args[0][0])
        with patch('ozon_app.chrome_links._hidden_process', side_effect=[listed, killed]) as helper:
            ok, message = close_chrome_tree(4242)
        self.assertTrue(ok); self.assertIn('закрыт', message)
        self.assertEqual(helper.call_count, 2)
        kill_cmd = helper.call_args_list[1].args[0]
        self.assertEqual(kill_cmd[:4], ['taskkill', '/PID', '4242', '/T']); self.assertEqual(kill_cmd[-1], '/F')
        # PID не из списка chrome.exe → taskkill не вызывается.
        with patch('ozon_app.chrome_links._hidden_process', return_value=listed) as helper:
            ok, message = close_chrome_tree(9999)
        self.assertTrue(ok); self.assertEqual(helper.call_count, 1)
        # Ошибка tasklist — не считаем процесс своим/закрытым.
        with patch('ozon_app.chrome_links._hidden_process', return_value=subprocess.CompletedProcess([],1,b'',b'')):
            self.assertIsNone(chrome_process_ids())
            ok, _ = close_chrome_tree(4242)
        self.assertFalse(ok)
