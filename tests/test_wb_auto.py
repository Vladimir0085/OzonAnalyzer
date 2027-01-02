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

    def test_wait_for_own_chrome_before_the_first_card_and_limit_manual_recheck(self):
        from unittest.mock import Mock, patch
        from ozon_app.wb_chrome import WbChromeError
        wb.save_card(self.db, "A", "https://www.wildberries.ru/catalog/987654321/detail.aspx", "Другая", 1)
        window = Mock()
        button = Mock()
        button.window_text.return_value = "Новая вкладка"
        window.descendants.side_effect = [[], [], [object()], [button]]
        with patch("ozon_app.wb_chrome._chrome_window",
                   side_effect=[WbChromeError("Нет окна"), window, window]) as lookup, \
             patch("ozon_app.wb_chrome.time.sleep"), \
             patch("ozon_app.wb_chrome.collect_card", return_value=self.quote("123456789", "", 4321)) as collect:
            result = auto_wb_after_ozon(self.db, nm_ids=["123456789", "123456789", "000000000"],
                                        launcher=lambda url: SimpleNamespace(pid=4321),
                                        probe=lambda: {4321, 777}, closer=lambda pid: (True, "закрыт"))
        self.assertEqual([call.args for call in lookup.call_args_list], [(4321,)] * 3)
        self.assertEqual((result["total"], result["saved"]), (1, 1))
        self.assertEqual(collect.call_count, 1)
        self.assertEqual(collect.call_args.args[0], "123456789")

    def test_stop_while_waiting_for_window_closes_only_service_chrome(self):
        from unittest.mock import Mock, patch
        from ozon_app.wb_chrome import WbChromeError
        close = Mock(return_value=(True, "закрыт"))
        with patch("ozon_app.wb_chrome._chrome_window", side_effect=WbChromeError("Нет окна")), \
             patch("ozon_app.wb_chrome.time.sleep", side_effect=lambda _: prices.request_stop(self.db)), \
             patch("ozon_app.wb_chrome.collect_card") as collect:
            result = auto_wb_after_ozon(self.db, launcher=lambda url: SimpleNamespace(pid=4321),
                                        probe=lambda: {4321, 777}, closer=close)
        self.assertEqual(result["state"], "cancelled")
        collect.assert_not_called()
        close.assert_called_once_with(4321)

    def test_no_fallback_to_personal_window_if_service_pid_missing_or_timeout(self):
        from unittest.mock import patch
        from ozon_app.wb_chrome import WbChromeError, wait_for_automation_chrome
        with patch("ozon_app.wb_chrome._chrome_window") as lookup:
            for pid, seconds in [(None, 20), (0, 20), (4321, 0)]:
                with self.assertRaises(WbChromeError):
                    wait_for_automation_chrome(pid, cancelled=lambda: False, timeout=seconds)
            lookup.assert_not_called()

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

    def test_incomplete_close_does_not_mark_closed_or_launch_second_browser(self):
        with self.db.transaction() as con:
            con.execute("INSERT INTO browser_price_launches(job_id,attempted_at,outcome,owner_pid) VALUES(?,101,'started',31)",(self.job,))
        attempts = []
        result = auto_wb_after_ozon(self.db, launcher=lambda _: self.fail("overlapping Chrome"),
            probe=lambda: {31}, closer=lambda pid: (bool(attempts.append(pid)), "timeout"))
        self.assertEqual(result["state"], "failed")
        self.assertEqual(attempts,[31])
        with self.db.read() as con:
            self.assertEqual(tuple(con.execute("SELECT closed_at,close_detail FROM browser_price_launches").fetchone()),(None,"timeout"))

    def test_retry_logs_once_and_never_records_failure_as_closed(self):
        from unittest.mock import patch
        from ozon_app.wb_auto import close_orphaned_ozon_chrome
        for ok in (False, True):
            with self.db.transaction() as con:
                con.execute("UPDATE browser_price_jobs SET reason='Повтор' WHERE id=?", (self.job,))
                con.execute("INSERT OR REPLACE INTO browser_price_launches(job_id,attempted_at,outcome,owner_pid) VALUES(?,101,'started',31)",(self.job,))
            with patch("ozon_app.wb_auto.request_graceful_close", return_value=(ok,"checked")) as close:
                self.assertEqual(close_orphaned_ozon_chrome(self.db), "checked")
                self.assertIsNone(close_orphaned_ozon_chrome(self.db))
                close.assert_called_once_with(31)
            with self.db.read() as con:
                self.assertEqual(con.execute("SELECT closed_at IS NOT NULL FROM browser_price_launches").fetchone()[0],ok)
                self.assertEqual(con.execute("SELECT status FROM marketplace_events ORDER BY id DESC LIMIT 1").fetchone()[0], "success" if ok else "failed")


if __name__ == '__main__':
    unittest.main()
