import tempfile
import unittest
from pathlib import Path

from ozon_app import browser_prices as prices
from ozon_app.browser_autostart import LAUNCH_RETRY_SECONDS, launch_pending_chrome
from ozon_app.chrome_links import ChromeLinkError
from ozon_app.models import Product
from ozon_app.service import AppService


class BrowserAutostartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = AppService(Path(tmp.name) / 'store').db
        self.db.set_setting(prices.ENABLED, '1')
        self.db.save_product(Product(article='A', name='Горшок'), source='test')
        self.url = 'https://www.ozon.ru/product/test-333333333/'
        prices.save_card(self.db, 'A', self.url, 'competitor', 'Конкурент', 1)

    def test_pending_job_opens_chrome_once_then_cools_down(self):
        job = prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        calls = []
        def launcher(url):
            calls.append(url); return object()
        self.assertEqual(launch_pending_chrome(self.db, now=100, launcher=launcher), 'started')
        self.assertEqual(calls, [job])
        self.assertEqual(launch_pending_chrome(self.db, now=101, launcher=launcher), 'already_started')
        self.assertEqual(len(calls), 1)
        self.assertEqual(launch_pending_chrome(self.db, now=100 + LAUNCH_RETRY_SECONDS, launcher=launcher), 'already_started')
        self.assertEqual(len(calls), 1)
        prices.claim(self.db, 'c' * 32, now=200)
        self.assertEqual(launch_pending_chrome(self.db, now=1000, launcher=launcher), 'none')
        self.assertEqual(len(calls), 1)

    def test_after_stop_no_late_browser_start_or_wb(self):
        from ozon_app.wb_auto import auto_wb_after_ozon
        from ozon_app.competitor_stop import collection_state
        first = prices.queue_job(self.db, "По расписанию", automatic=True)
        self.assertTrue(first)
        prices.request_stop(self.db)
        self.assertEqual(collection_state(self.db), (False, None))
        for delta in (1, 60, 601, 7200):
            import time
            self.assertEqual(launch_pending_chrome(self.db, now=time.time()+delta,
                launcher=lambda url: self.fail("unexpected Chrome launch")), "none")
            self.assertIsNone(auto_wb_after_ozon(self.db, launcher=lambda url: self.fail("unexpected WB launch")))
        self.assertIsNone(prices.claim(self.db, "a"*32))

    def test_unverified_browser_is_not_closed(self):
        from unittest.mock import patch
        from ozon_app.chrome_process import request_graceful_close
        with patch("ozon_app.chrome_process.chrome_process_ids", return_value={731}), \
             patch("ozon_app.chrome_process.is_automation_browser", return_value=False), \
             patch("ozon_app.chrome_process._run") as kill:
            self.assertFalse(request_graceful_close(731)[0])
            kill.assert_not_called()

    def test_launch_error_is_recorded_and_retried_after_cooldown(self):
        prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        def bad(_url): raise ChromeLinkError('Google Chrome не найден.')
        self.assertEqual(launch_pending_chrome(self.db, now=100, launcher=bad), 'error')
        with self.db.read() as con:
            row = con.execute('SELECT outcome,detail FROM browser_price_launches').fetchone()
        self.assertEqual(row['outcome'], 'error'); self.assertIn('не найден', row['detail'])
        calls = []
        self.assertEqual(launch_pending_chrome(self.db, now=100 + LAUNCH_RETRY_SECONDS, launcher=lambda u: calls.append(u) or object()), 'started')
        self.assertEqual(len(calls), 1)

    def test_connected_extension_claims_without_opening_a_second_chrome_tab(self):
        job = prices.queue_job(self.db, 'Проверка', now=100)
        self.db.set_setting(prices.LAST_SEEN, '99')
        calls = []
        self.assertEqual(launch_pending_chrome(self.db, now=100, launcher=calls.append), 'connected')
        self.assertFalse(calls)
        self.assertEqual(prices.claim(self.db, 'c' * 32, now=101)['job_id'], job)

    def test_recent_done_job_is_reused_instead_of_second_chrome_check(self):
        first = prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=?,message=? WHERE id=?",
                        (1100, 'Подтверждённых московских цен: 1 из 1.', first))
        # Повтор API в пределах часа получает тот же уже успешно проверенный job:
        # новое уведомление и новый обход Chrome не создаются.
        again = prices.queue_job(self.db, 'Повтор после ошибки', automatic=True, now=1200, prices_at=1050)
        self.assertEqual(again, first)
        with self.db.read() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM browser_price_jobs').fetchone()[0], 1)
        # После допустимого часа расхождение уже большое — нужна новая проверка.
        new = prices.queue_job(self.db, 'Повтор после ошибки', automatic=True, now=5000, prices_at=5000)
        self.assertNotEqual(new, first)
        # Ручной запрос не подменяется старым завершённым заданием.
        prices.cancel_pending(self.db)
        manual = prices.queue_job(self.db, 'Ручная проверка', automatic=False, now=5100)
        self.assertNotEqual(manual, new); self.assertNotEqual(manual, first)

    def test_new_card_or_incomplete_done_job_is_not_covered_by_old_result(self):
        first = prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=1100 WHERE id=?", (first,))
        prices.save_card(self.db, 'A', 'https://www.ozon.ru/product/test-444444444/', 'competitor', 'Новый', 1)
        new = prices.queue_job(self.db, 'Повтор', automatic=True, now=1200, prices_at=1200)
        self.assertNotEqual(new, first)
