from datetime import date, timedelta
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ozon_app.api_key_expiry import load_key_info, remind_api_key_expiry, save_key_info
from ozon_app.database import Database
from ozon_app.price_monitor_ui import PriceMonitor
from ozon_app.seller_prices import PriceSnapshot, PriceSyncResult, SellerCredentials


class ApiKeyExpiryUiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / 'store' / 'ozpriceanalyzer.sqlite3')
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.root.seller_sync_panel = SimpleNamespace(
            busy=False, scheduler=SimpleNamespace(disconnected=lambda: None),
        )
        self.root.db = self.db
        self.old = SellerCredentials('101', 'unit-test-old-key')
        patcher = patch('ozon_app.price_monitor_ui.load_credentials', return_value=self.old)
        patcher.start()
        self.addCleanup(patcher.stop)
        # UI-тесты обязаны быть изолированы от рабочего DPAPI-хранилища:
        # иначе тестовый ключ 101 может затереть реальные учётные данные.
        saver = patch('ozon_app.price_monitor_ui.save_credentials')
        self.saved_secure_store = saver.start()
        self.addCleanup(saver.stop)
        forgetter = patch('ozon_app.price_monitor_ui.forget_credentials')
        self.forgotten_secure_store = forgetter.start()
        self.addCleanup(forgetter.stop)
        self.monitor = PriceMonitor(self.root)
        self.monitor.refresh = lambda: None
        self.monitor.open()
        self.root.update_idletasks()
        self.dialog = self.monitor.dialog

    def test_existing_key_without_date_is_not_guessed_and_user_can_save_date(self):
        self.assertEqual(self.monitor.key_issued_on, None)
        self.assertEqual(self.dialog.issue_date.get(), '')
        self.assertIn('Дата выпуска не указана', self.dialog.expiry_hint.get())
        today = date.today()
        issued = today - timedelta(days=10)
        self.dialog.issue_date.set(issued.strftime('%d.%m.%Y'))
        self.dialog.save_date_button.invoke()
        info = load_key_info(self.db)
        self.assertEqual(info, {'client_id': '101', 'issued_on': issued.isoformat(), 'last_notified_on': None})
        self.assertEqual(self.monitor.key_issued_on, issued.isoformat())
        self.assertEqual(self.dialog.issue_date.get(), issued.isoformat())
        hint = self.dialog.expiry_hint.get()
        self.assertIn('Ключ действует 90 дней', hint)
        self.assertIn('Осталось 80 дн.', hint)
        self.assertIn('за 7 дней', hint.casefold())
        self.assertIn('сохранена', self.dialog.feedback.get())

    def test_partial_price_refresh_does_not_claim_current_site_price(self):
        from ozon_app.price_monitor_storage import save_snapshots

        save_snapshots(self.db, '101', (
            PriceSnapshot('seller', '2026-12-19T08:00:00+00:00', {'A': 27700}),
            PriceSnapshot('site', '2026-12-19T08:05:00+00:00', {'A': 25300}),
        ))
        self.monitor.pending = (self.db, self.old)
        self.monitor.results.put(PriceSyncResult((
            PriceSnapshot('seller', '2026-12-19T10:30:00+00:00', {'A': 24300}),
            PriceSnapshot('site', '2026-12-19T10:32:00+00:00', {'A': 25300}),
        )))
        self.monitor._finish()
        self.assertTrue(self.monitor.status.get().startswith('Частично обновлено'))
        self.assertIn('не подтвердил', self.monitor.status.get())

        self.monitor.pending = (self.db, self.old)
        self.monitor.results.put(PriceSyncResult((
            PriceSnapshot('seller', '2026-12-19T10:40:00+00:00', {'A': 24300}),
            PriceSnapshot('site', '2026-12-19T10:41:00+00:00', {'A': 23200}),
        )))
        self.monitor._finish()
        self.assertTrue(self.monitor.status.get().startswith('Проверено'))
        self.assertIn('Цена сайта: 1 арт.', self.monitor.status.get())

    def test_invalid_and_future_dates_show_clear_error_and_do_not_overwrite(self):
        issued = date.today() - timedelta(days=10)
        save_key_info(self.db, '101', issued, today=date.today())
        self.monitor.key_issued_on = issued.isoformat()
        self.dialog.issue_date.set('32.13.2026')
        self.dialog.save_date_button.invoke()
        self.assertIn('Укажите дату выпуска', self.dialog.feedback.get())
        self.assertEqual(load_key_info(self.db)['issued_on'], issued.isoformat())
        self.dialog.issue_date.set((date.today() + timedelta(days=1)).strftime('%d.%m.%Y'))
        self.dialog.save_date_button.invoke()
        self.assertIn('не может быть в будущем', self.dialog.feedback.get())
        self.assertEqual(load_key_info(self.db)['issued_on'], issued.isoformat())

    def test_connecting_same_old_key_keeps_unknown_date_but_new_key_starts_today(self):
        # Повторно сохранили тот же старый ключ без даты — не выдумываем срок.
        self.dialog.connect_button.invoke()
        self.assertIsNone(load_key_info(self.db))
        self.assertIsNone(self.monitor.key_issued_on)
        # Заменили ключ — считаем его выпущенным сегодня и сбрасываем старые напоминания.
        with patch('ozon_app.price_monitor_ui.save_credentials') as saved:
            self.dialog.key.set('unit-test-new-key')
            self.dialog.connect_button.invoke()
        saved.assert_called_once()
        info = load_key_info(self.db)
        self.assertEqual(info['client_id'], '101')
        self.assertEqual(info['issued_on'], date.today().isoformat())
        self.assertIsNone(info['last_notified_on'])
        self.assertEqual(self.monitor.key_issued_on, date.today().isoformat())
        self.assertEqual(self.dialog.issue_date.get(), date.today().isoformat())
        self.assertIn('Осталось 90 дн.', self.dialog.expiry_hint.get())

    def test_disconnect_forgets_expiry_metadata(self):
        issued = date.today() - timedelta(days=10)
        save_key_info(self.db, '101', issued, today=date.today())
        self.monitor.key_issued_on = issued.isoformat()
        self.dialog.issue_date.set(issued.isoformat())
        with patch('ozon_app.price_monitor_ui.forget_credentials') as forgotten:
            self.dialog.disconnect_button.invoke()
        forgotten.assert_called_once()
        self.assertIsNone(self.monitor.credentials)
        self.assertIsNone(self.monitor.key_issued_on)
        self.assertIsNone(load_key_info(self.db))
        self.assertEqual(self.dialog.issue_date.get(), '')
        self.assertIn('Ключ не подключён', self.dialog.expiry_hint.get())

    def test_new_key_does_not_inherit_old_date_and_same_key_does_not_reset_notice(self):
        today = date.today()
        issued = today - timedelta(days=85)
        save_key_info(self.db, '101', issued, today=today)
        self.monitor.key_issued_on = issued.isoformat()
        self.dialog.issue_date.set(issued.isoformat())
        self.assertIsNotNone(remind_api_key_expiry(self.db, today=today, notifier=lambda *_: True))
        self.assertEqual(load_key_info(self.db)['last_notified_on'], today.isoformat())

        # Та же дата и тот же ключ: повторное сохранение не сбрасывает отметку
        # о показанном сегодня уведомлении.
        self.dialog.connect_button.invoke()
        self.assertEqual(load_key_info(self.db)['last_notified_on'], today.isoformat())
        self.assertEqual(load_key_info(self.db)['issued_on'], issued.isoformat())

        # Заменили ключ, поле всё ещё показывает старую дату: новый ключ
        # получает сегодняшнюю дату, старые напоминания сбрасываются.
        with patch('ozon_app.price_monitor_ui.save_credentials'):
            self.dialog.key.set('unit-test-rotated-key')
            self.dialog.connect_button.invoke()
        info = load_key_info(self.db)
        self.assertEqual(info['issued_on'], today.isoformat())
        self.assertIsNone(info['last_notified_on'])
        self.assertEqual(self.monitor.key_issued_on, today.isoformat())
        self.assertEqual(self.dialog.issue_date.get(), today.isoformat())
        self.assertIn('Осталось 90 дн.', self.dialog.expiry_hint.get())
