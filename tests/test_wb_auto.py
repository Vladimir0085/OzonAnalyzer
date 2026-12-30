import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ozon_app import browser_prices as prices
from ozon_app import wb_prices as wb
from ozon_app.models import Product
from ozon_app.service import AppService
from ozon_app.wb_auto import auto_wb_after_ozon
from ozon_app.wb_chrome import WbChromeQuote


class WbAutoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = AppService(Path(tmp.name) / 'data').db
        self.db.set_setting(prices.ENABLED, '1')
        self.db.save_product(Product(article='A', name='Горшок'))
        prices.save_card(self.db, 'A', 'https://www.ozon.ru/product/test-333333333/', 'competitor', 'Конкурент', 1)
        wb.save_card(self.db, 'A', 'https://www.wildberries.ru/catalog/123456789/detail.aspx', 'Горшок WB', 2)
        self.job = prices.queue_job(self.db, 'По расписанию', automatic=True, now=100)
        self.assertTrue(self.job)
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=200,message='39 из 39' WHERE id=?", (self.job,))

    def quote(self, nm, url, process_id=None):
        assert process_id == 4321
        return WbChromeQuote(nm, 'Горшок WB', 'Москва', 34000, 35100, '2026-12-22T20:00:00+07:00')

    def test_wb_uses_own_profile_then_closes_only_its_process(self):
        events = []
        def launch(url):
            events.append(('launch', url)); return SimpleNamespace(pid=4321, poll=lambda: None)
        def collect(nm, url, process_id=None):
            events.append(('collect', nm, process_id)); return self.quote(nm, url, process_id)
        def close(pid):
            events.append(('close', pid)); return True, 'закрыт мягко'
        result = auto_wb_after_ozon(self.db, collector=collect, launcher=launch,
                                    probe=lambda: {4321, 777}, closer=close)
        self.assertEqual(result['state'], 'done'); self.assertEqual(result['saved'], 1)
        self.assertEqual(result['closed'], 'закрыт мягко')
        self.assertEqual(events[0], ('launch', 'about:blank'))
        self.assertEqual(events[1][0:2], ('collect', '123456789'))
        self.assertEqual(events[1][2], 4321)
        self.assertIn(('close', 4321), events)
        self.assertNotIn(('close', 777), events)  # обычный Chrome пользователя не тронут
        with self.db.read() as con:
            row = con.execute('SELECT price_kopecks,regular_kopecks,source FROM wb_price_observations').fetchone()
            self.assertEqual((row['price_kopecks'], row['regular_kopecks'], row['source']), (34000, 35100, 'Chrome WB'))
        # one completed run per Ozon job, not every worker tick
        self.assertIsNone(auto_wb_after_ozon(self.db, collector=self.quote, probe=lambda: {777}))

    def test_stop_in_gap_blocks_wb_and_retry_but_not_next_schedule(self):
        from ozon_app.price_freshness import begin_cycle
        from ozon_app.competitor_stop import collection_state
        import time
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET updated=?", (time.time(),))
        self.assertEqual(collection_state(self.db)[1]["state"], "waiting")
        cycle = begin_cycle(self.db, "test", "По расписанию", None)
        prices.request_stop(self.db)
        self.assertEqual(collection_state(self.db), (False, None))
        self.assertIsNone(auto_wb_after_ozon(self.db, launcher=lambda _: self.fail("WB restarted")))
        self.assertIsNone(prices.queue_job(self.db, "По расписанию", automatic=True, cycle_id=cycle))
        self.assertIsNone(prices.queue_job(self.db, "Повтор после ошибки", automatic=True))
        self.assertTrue(prices.queue_job(self.db, "По расписанию", automatic=True))

    def test_stop_during_background_wb(self):
        from ozon_app.competitor_stop import collection_state
        from unittest.mock import patch
        calls = []
        def collect(nm, url, process_id):
            self.assertEqual(collection_state(self.db)[1]["state"], "running")
            calls.append(nm)
            prices.request_stop(self.db)
            return self.quote(nm, url, process_id)
        with patch("ozon_app.wb_auto.time.sleep"):
            result = auto_wb_after_ozon(self.db, collector=collect,
                launcher=lambda url: SimpleNamespace(pid=4321), probe=lambda: {777,4321},
                closer=lambda pid: (calls.append(pid) is None, "закрыт"))
        self.assertEqual(calls, ["123456789", 4321])
        self.assertEqual((result["state"],result["saved"]), ("cancelled", 0))
        self.assertEqual(collection_state(self.db), (False, None))
        self.assertIsNone(auto_wb_after_ozon(self.db))
        with self.db.read() as con:
            self.assertEqual(con.execute("SELECT status FROM marketplace_events ORDER BY id DESC LIMIT 1").fetchone()[0], "cancelled")

    def test_all_pending_and_running_jobs_are_cancelled(self):
        first = prices.queue_job(self.db, "Ручное")
        prices.claim(self.db, "test")
        prices.save_card(self.db,"A","https://www.ozon.ru/product/test-444444444/", "competitor","Ещё",1)
        second = prices.queue_job(self.db, "По расписанию", automatic=True)
        self.assertNotEqual(first,second)
        prices.request_stop(self.db)
        with self.db.read() as con:
            self.assertEqual([r[0] for r in con.execute("SELECT state FROM browser_price_jobs WHERE id IN (?,?)",(first,second))], ["cancelled"]*2)
        self.assertIsNone(auto_wb_after_ozon(self.db))

    def test_transient_uia_error_is_retried_then_saved(self):
        calls = []
        def collect(nm, url, process_id=None):
            calls.append(nm)
            if len(calls) < 2: raise TimeoutError(None)
            return self.quote(nm, url, process_id)
        result = auto_wb_after_ozon(self.db, collector=collect,
                                    launcher=lambda url: SimpleNamespace(pid=4321, poll=lambda: None),
                                    probe=lambda: {4321}, closer=lambda pid: (True, 'закрыт'))
        self.assertEqual(result['state'], 'done'); self.assertEqual(result['saved'], 1)
        self.assertEqual(len(calls), 2)

    def test_own_public_price_confirmation_does_not_start_wb(self):
        # A job created by the Price Ladder only confirms our own public prices.
        own = prices.queue_job(self.db, 'Проверка цен сайта (наши карточки)', now=300, follow_wb=False)
        self.assertTrue(own)
        with self.db.transaction() as con:
            self.assertEqual(con.execute('SELECT follow_wb FROM browser_price_jobs WHERE id=?', (own,)).fetchone()[0], 0)
            con.execute("UPDATE browser_price_jobs SET state='done',updated=400,message='14 из 14' WHERE id=?", (own,))
        self.assertIsNone(auto_wb_after_ozon(self.db, launcher=lambda _: self.fail('WB must not start')))

    def test_regular_ozon_competitor_job_keeps_wb_handoff_enabled(self):
        regular = prices.queue_job(self.db, 'Проверка конкурентов Ozon', now=300)
        with self.db.transaction() as con:
            self.assertEqual(con.execute('SELECT follow_wb FROM browser_price_jobs WHERE id=?', (regular,)).fetchone()[0], 1)
            con.execute("UPDATE browser_price_jobs SET state='done',updated=400,message='1 из 1' WHERE id=?", (regular,))
        q = self.quote
        result = auto_wb_after_ozon(self.db, collector=q, launcher=lambda _: SimpleNamespace(pid=4321),
                                    probe=lambda: {4321}, closer=lambda pid: (True, 'closed'))
        self.assertEqual((result['state'], result['saved']), ('done', 1))

    def test_waiting_wb_is_not_reported_for_own_site_confirmation(self):
        from ozon_app.competitor_stop import active_wb
        own = prices.queue_job(self.db, 'Проверка цен сайта (наши карточки)', follow_wb=False)
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=? WHERE id=?", (__import__('time').time(), own))
            self.assertIsNone(active_wb(con))


if __name__ == '__main__':
    unittest.main()
