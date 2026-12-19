from datetime import date, datetime, timedelta
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ozon_app.api_key_expiry import (
    KEY_EXPIRY_SETTING, expiry_message, expiry_status, forget_key_info, load_key_info,
    parse_issue_date, remind_api_key_expiry, save_key_info,
)
from ozon_app.database import Database
from ozon_app.demand_schedule import Plan, bind, write_json
from ozon_app.demand_worker import tick
from ozon_app.seller_prices import SellerCredentials
from ozon_app.seller_sync import OzonSyncResult
from ozon_app.service import AppService
from ozon_app import windows_schedule


class ApiKeyExpiryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.db = Database(self.temp / 'store' / 'ozpriceanalyzer.sqlite3')

    def test_issued_date_roundtrip_and_90_day_expiry_without_storing_secret(self):
        info = save_key_info(self.db, '101', '05.12.2026', today=date(2026, 12, 18))
        self.assertEqual(info, {'client_id': '101', 'issued_on': '2026-12-05', 'last_notified_on': None})
        self.assertEqual(load_key_info(self.db), info)
        status = expiry_status(info['issued_on'], today=date(2026, 12, 18))
        self.assertEqual(status.issued_on, date(2026, 12, 5))
        self.assertEqual(status.expires_on, date(2026, 12, 5) + timedelta(days=90))
        self.assertEqual(status.days_left, (status.expires_on - date(2026, 12, 18)).days)
        self.assertFalse(status.expired)
        raw = self.db.get_setting(KEY_EXPIRY_SETTING, '')
        self.assertEqual(set(__import__('json').loads(raw)), {'client_id', 'issued_on', 'last_notified_on'})

    def test_date_parser_accepts_russian_and_iso_rejects_future_and_garbage(self):
        self.assertEqual(parse_issue_date('05.12.2026'), date(2026, 12, 5))
        self.assertEqual(parse_issue_date('2026-12-05'), date(2026, 12, 5))
        with self.assertRaises(ValueError):
            parse_issue_date('19.12.2026', today=date(2026, 12, 18))
        for bad in ('', '32.12.2026', '2026-13-01', 'вчера'):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                parse_issue_date(bad)

    def test_daily_reminder_starts_exactly_seven_days_before_and_not_earlier(self):
        issued = date(2026, 10, 1)
        save_key_info(self.db, '101', issued, today=date(2026, 10, 1))
        sent = []

        def notifier(title, body):
            sent.append((title, body))
            return True

        status = expiry_status(issued)
        expires = status.expires_on
        self.assertIsNone(remind_api_key_expiry(self.db, today=expires - timedelta(days=8), notifier=notifier))
        self.assertEqual(sent, [])

        result = remind_api_key_expiry(self.db, today=expires - timedelta(days=7), client_id='101', notifier=notifier)
        self.assertEqual(result.days_left, 7)
        self.assertEqual(len(sent), 1)
        self.assertIn('истекает', sent[0][0])
        self.assertIn('ещё 7 дн.', sent[0][1])
        self.assertIn(expires.strftime('%d.%m.%Y'), sent[0][1])
        self.assertEqual(load_key_info(self.db)['last_notified_on'], (expires - timedelta(days=7)).isoformat())

        # Повторный тик в тот же день не дублирует уведомление.
        self.assertIsNone(remind_api_key_expiry(self.db, today=expires - timedelta(days=7), notifier=notifier))
        self.assertEqual(len(sent), 1)

        # На следующий день напоминание снова одно.
        self.assertIsNotNone(remind_api_key_expiry(self.db, today=expires - timedelta(days=6), notifier=notifier))
        self.assertIsNotNone(remind_api_key_expiry(self.db, today=expires, notifier=notifier))
        self.assertIn('Сегодня истекает', sent[-1][0])
        self.assertIn('последний день', sent[-1][1])
        self.assertIsNotNone(remind_api_key_expiry(self.db, today=expires + timedelta(days=3), notifier=notifier))
        self.assertEqual(sent[-1][0], 'Срок API-ключа Ozon истёк')
        self.assertIn('3 дн. назад', sent[-1][1])
        self.assertEqual(len(sent), 4)

    def test_missing_bad_mismatched_or_failed_delivery_does_not_mark_as_notified(self):
        today = date(2026, 12, 18)
        self.assertIsNone(remind_api_key_expiry(self.db, today=today, notifier=lambda *_: self.fail('no metadata')))
        save_key_info(self.db, '101', today - timedelta(days=85), today=today)
        self.assertIsNone(remind_api_key_expiry(self.db, today=today, client_id='202',
                                                notifier=lambda *_: self.fail('wrong account')))
        calls = []

        def unavailable(*args):
            calls.append(args)
            return False

        self.assertIsNone(remind_api_key_expiry(self.db, today=today, client_id='101', notifier=unavailable))
        self.assertIsNone(load_key_info(self.db)['last_notified_on'])
        self.assertIsNone(remind_api_key_expiry(self.db, today=today, notifier=lambda *_: 1 / 0))
        self.assertIsNone(load_key_info(self.db)['last_notified_on'])
        self.assertIsNotNone(remind_api_key_expiry(self.db, today=today, client_id='101', notifier=lambda *_: True))
        self.assertEqual(load_key_info(self.db)['last_notified_on'], today.isoformat())
        self.assertEqual(len(calls), 1)

        self.db.set_setting(KEY_EXPIRY_SETTING, 'not-json')
        self.assertIsNone(load_key_info(self.db))
        self.assertIsNone(remind_api_key_expiry(self.db, today=today, notifier=lambda *_: self.fail('bad metadata')))

    def test_replacing_key_or_disconnect_clears_old_reminders(self):
        today = date(2026, 12, 18)
        save_key_info(self.db, '101', today - timedelta(days=85), today=today)
        self.assertIsNotNone(remind_api_key_expiry(self.db, today=today, notifier=lambda *_: True))
        self.assertEqual(load_key_info(self.db)['last_notified_on'], today.isoformat())
        save_key_info(self.db, '101', today, today=today)
        self.assertIsNone(load_key_info(self.db)['last_notified_on'])
        self.assertIsNone(remind_api_key_expiry(self.db, today=today, notifier=lambda *_: self.fail('new key far from expiry')))
        forget_key_info(self.db, '202')
        self.assertIsNotNone(load_key_info(self.db))
        forget_key_info(self.db, '101')
        self.assertIsNone(load_key_info(self.db))

    def test_worker_ticks_send_once_even_when_no_refresh_is_due(self):
        home = self.temp / 'timer'
        service = AppService(self.temp / 'worker-store')
        creds = SellerCredentials('101', 'test-key')
        stamp = datetime(2026, 12, 18, 12, 0).timestamp()
        save_key_info(service.db, '101', date(2026, 12, 18) - timedelta(days=85), today=date(2026, 12, 18))
        profile = bind(Plan(minutes=180), '101', service.paths['root'], windows_schedule.command_id(), now=stamp)
        write_json(home / 'schedule.json', profile)
        checks = []

        def sync(*args, **kwargs):
            checks.append(1)
            return OzonSyncResult()

        with patch('ozon_app.api_key_expiry.notify_windows', return_value=True) as notify:
            tick(home, background=True, credentials=creds, service=service,
                 session='logged-in', clock=lambda: stamp, refresh=sync)
            tick(home, background=True, credentials=creds, service=service,
                 session='logged-in', clock=lambda: stamp + 15, refresh=sync)
        notify.assert_called_once()
        title, body = notify.call_args.args
        self.assertIn('API-ключа Ozon', title)
        self.assertIn('ещё 5 дн.', body)
        self.assertNotIn(creds.api_key, title + body)
        self.assertLessEqual(len(checks), 1)

    def test_expiry_message_does_not_contain_secret(self):
        save_key_info(self.db, '101', '05.12.2026', today=date(2026, 12, 18))
        title, body = expiry_message(expiry_status('05.12.2026', today=date(2027, 2, 28)))
        self.assertIn('ещё 5 дн.', body)
        self.assertNotIn('api_key', body.casefold())
