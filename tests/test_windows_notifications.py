import base64
import subprocess
import unittest
from types import SimpleNamespace

from ozon_app.windows_notifications import _powershell, notify_windows


class WindowsNotificationsTests(unittest.TestCase):
    def test_invokes_hidden_powershell_with_encoded_native_toast_script(self):
        calls = []

        def runner(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(returncode=0, stdout='TOAST_OK\r\n')

        title = 'Срок API-ключа Ozon истекает'
        body = 'API-ключ действует ещё 7 дн. Обновите его в кабинете Ozon.'
        self.assertTrue(notify_windows(title, body, platform='win32', runner=runner))
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertTrue(args[0].lower().endswith('windowspowershell\\v1.0\\powershell.exe'))
        self.assertIn('-EncodedCommand', args)
        self.assertIn('-WindowStyle', args)
        self.assertNotIn('shell', kwargs)
        self.assertFalse(kwargs['check'])
        self.assertEqual(kwargs['timeout'], 20)
        encoded = args[args.index('-EncodedCommand') + 1]
        script = base64.b64decode(encoded).decode('utf-16le')
        self.assertIn('Windows.UI.Notifications.ToastNotificationManager', script)
        self.assertIn('ShowBalloonTip', script)
        for value in (title, body):
            token = base64.b64encode(value.encode('utf-8')).decode('ascii')
            self.assertIn(token, script)

    def test_success_requires_zero_exit_and_native_marker(self):
        for returncode, stdout in ((0, 'TOAST_OK'), (0, 'BALLOON_OK')):
            with self.subTest(returncode=returncode, stdout=stdout):
                runner = lambda *a, _r=returncode, _s=stdout, **k: SimpleNamespace(returncode=_r, stdout=_s)
                self.assertTrue(notify_windows('Title', 'Message', platform='win32', runner=runner))
        for returncode, stdout in ((1, 'TOAST_OK'), (1, 'BALLOON_OK'), (0, ''), (0, 'error')):
            with self.subTest(returncode=returncode, stdout=stdout):
                runner = lambda *a, _r=returncode, _s=stdout, **k: SimpleNamespace(returncode=_r, stdout=_s)
                self.assertFalse(notify_windows('Title', 'Message', platform='win32', runner=runner))

    def test_launch_error_timeout_and_non_windows_are_not_reported_as_sent(self):
        def boom(*_args, **_kwargs):
            raise OSError('powershell missing')

        def slow(*_args, **_kwargs):
            raise subprocess.TimeoutExpired('powershell', 20)

        self.assertFalse(notify_windows('Title', 'Body', platform='win32', runner=boom))
        self.assertFalse(notify_windows('Title', 'Body', platform='win32', runner=slow))
        self.assertFalse(notify_windows('Title', 'Body', platform='linux', runner=lambda *a, **k: self.fail('must not run')))
        self.assertFalse(notify_windows('', 'Body', platform='win32', runner=lambda *a, **k: self.fail('must not run')))

    def test_script_escapes_user_text_with_base64_instead_of_xml_interpolation(self):
        script = _powershell('<tag> & "quote"', 'Строка с <b>разметкой</b> и апострофом \'')
        title_token = base64.b64encode('<tag> & "quote"'.encode('utf-8')).decode('ascii')
        self.assertIn(title_token, script)
        self.assertNotIn('$title = \'<tag>', script)
        self.assertIn('[Convert]::FromBase64String', script)
