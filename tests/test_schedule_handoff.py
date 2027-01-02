"""Seller retries vs. scheduled Ozon and WB checks. No network or real Chrome."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ozon_app import browser_prices as prices, wb_prices
from ozon_app.competitor_checks import OZON_SETTING, WB_SETTING
from ozon_app.demand_schedule import API_RETRY, SCHEDULED, Plan, State, bind, write_json
from ozon_app.demand_worker import tick
from ozon_app.models import Product
from ozon_app.price_freshness import latest_summary
from ozon_app.seller_prices import SellerCredentials
from ozon_app.seller_sync import OzonSyncResult
from ozon_app.service import AppService
from ozon_app.wb_auto import auto_wb_after_ozon
from ozon_app.wb_chrome import WbChromeQuote
from ozon_app.windows_schedule import command_id


def at(hour, minute=0, second=0):
    return datetime(2027, 1, 2, hour, minute, second).timestamp()


class ScheduleHandoffTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "timer"
        self.service = AppService(root / "data")
        self.db = self.service.db
        self.db.set_setting(prices.ENABLED, "1")
        self.db.save_product(Product(article="A", name="Горшок"))
        prices.save_card(self.db, "A", "https://www.ozon.ru/product/test-333333333/", "competitor", "Конкурент", 1)
        wb_prices.save_card(self.db, "A", "https://www.wildberries.ru/catalog/123456789/detail.aspx", "Товар WB", 1)
        self.creds = SellerCredentials("101", "test")
        self.plan = Plan(mode="clock", times=("06:30", "20:15"), startup=False)
        self.profile = bind(self.plan, "101", self.service.paths["root"], command_id(), now=at(4))
        write_json(self.home / "schedule.json", self.profile)
        self.calls = []
        self.launches = []

    def retry_at(self, when):
        state = State.read(self.home, self.profile)
        state.arm(self.profile, self.plan)
        state.retry = when
        state.save(self.home, self.profile)

    def step(self, start, end=None, *, error=False, own=True, cancelled=False):
        now = start

        def refresh(*args, **kwargs):
            nonlocal now
            self.calls.append(start)
            now = end or start
            return OzonSyncResult(our_prices_at=start if own else None, cancelled=cancelled,
                                  errors=["Отчёт ещё не готов"] if error else [])

        tick(self.home, background=True, credentials=self.creds, service=self.service, clock=lambda: now,
             session="today", refresh=refresh)
        return State.read(self.home, self.profile)

    def done(self, timestamp):
        job = prices.latest_job(self.db)
        self.assertEqual(job["state"], "pending")
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=? WHERE id=?", (timestamp, job["id"]))
        return job["id"]

    def wb(self):
        def launch(url):
            self.launches.append(url)
            return SimpleNamespace(pid=4321)

        def collect(nm, url, process_id):
            return WbChromeQuote(nm, "Товар WB", "Москва", 34000, 35100, "2027-01-02T06:45:00+07:00")

        with patch("ozon_app.wb_auto.time.sleep"):
            return auto_wb_after_ozon(self.db, launcher=launch, collector=collect, probe=lambda: {4321},
                                      closer=lambda pid: (True, "закрыт"))

    def test_morning_overlap_then_late_api_retries_then_evening(self):
        self.retry_at(at(6, 29, 13))
        state = self.step(at(6, 29, 13), at(6, 34, 25), error=True)
        self.assertEqual(state.next, at(20, 15))
        self.assertEqual(self.step(at(6, 34, 26)).retry, at(6, 39, 25))
        self.assertEqual(self.calls, [at(6, 29, 13)])
        self.assertEqual(prices.latest_job(self.db)["reason"], SCHEDULED)
        self.assertEqual(latest_summary(self.db, "101").reason, SCHEDULED)
        self.assertIsNone(self.wb())
        self.step(state.retry, error=True)
        job = self.done(at(6, 40, 11))
        self.assertEqual(self.wb()["saved"], 1)
        for hour in (8, 10, 11):
            self.step(at(hour, 54), error=hour < 11)
            self.assertIsNone(self.wb())
        self.assertEqual(len(self.launches), 1)
        summary = latest_summary(self.db, "101")
        self.assertEqual((summary.job_id, summary.competitor_at), (job, at(6, 40, 11)))
        self.assertTrue(summary.warning)
        with self.db.read() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM browser_price_jobs").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM marketplace_events WHERE summary LIKE '%объединена%'").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM marketplace_events WHERE status='skipped' AND reference=?",
                                         (job,)).fetchone()[0], 4)
        self.step(at(20, 15))
        self.assertNotEqual(self.done(at(20, 20)), job)
        self.assertEqual(self.wb()["saved"], 1)
        self.assertEqual(len(self.launches), 2)

    def test_retry_due_exactly_at_slot_or_after_waking_up(self):
        self.retry_at(at(6, 30))
        self.step(at(6, 30), error=True)
        self.assertEqual(prices.latest_job(self.db)["reason"], SCHEDULED)
        self.done(at(6, 34))
        self.step(at(21))
        self.assertEqual(prices.latest_job(self.db)["reason"], SCHEDULED)
        self.assertEqual(self.calls, [at(6, 30), at(21)])

    def test_first_recovery_still_checks_both_marketplaces(self):
        first = self.step(at(6, 30), error=True, own=False)
        self.assertIsNone(prices.latest_job(self.db))
        self.step(first.retry, error=True)
        job = self.done(at(6, 42))
        self.assertEqual(self.wb()["job_id"], job)
        self.step(at(9))
        self.assertEqual(prices.latest_job(self.db)["id"], job)
        self.assertIsNone(self.wb())

    def test_wb_only_overlap(self):
        self.db.set_setting(OZON_SETTING, "0")
        self.retry_at(at(6, 29))
        self.step(at(6, 29), at(6, 34), error=True)
        self.assertIsNone(prices.latest_job(self.db))
        self.assertEqual(self.wb()["saved"], 1)
        self.step(at(8))
        self.assertIsNone(self.wb())

    def test_overlap_without_own_price_then_first_recovery(self):
        self.retry_at(at(5, 10))
        self.step(at(5, 10), error=True)
        initial = self.done(at(5, 15))
        self.assertEqual(self.wb()["job_id"], initial)
        self.retry_at(at(6, 29))
        state = self.step(at(6, 29), at(6, 34), error=True, own=False)
        self.assertIsNone(self.wb())
        self.assertEqual(latest_summary(self.db, "101").reason, SCHEDULED)
        self.step(state.retry)
        recovered = self.done(at(6, 45))
        self.assertNotEqual(recovered, initial)
        self.assertEqual(self.wb()["job_id"], recovered)
        self.assertIsNone(self.wb())

    def test_login_just_before_clock_slot_does_not_duplicate_browser_or_wb(self):
        self.profile["plan"]["startup"] = True
        write_json(self.home / "schedule.json", self.profile)
        self.step(at(6, 27))
        job = prices.latest_job(self.db)["id"]
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='running' WHERE id=?", (job,))
        self.step(at(6, 30))
        self.assertEqual(latest_summary(self.db, "101").job_id, job)
        with self.db.transaction() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM browser_price_jobs").fetchone()[0], 1)
            con.execute("UPDATE browser_price_jobs SET state='done',updated=? WHERE id=?", (at(6, 36), job))
        self.assertEqual(self.wb()["job_id"], job)
        self.assertIsNone(self.wb())
        self.assertEqual(len(self.launches), 1)

    def test_retry_keeps_interval_deadline_while_report_unavailable(self):
        plan = Plan(mode="interval", minutes=15, startup=False)
        state = State(session="today", next=at(6, 30), retry=at(6, 25))
        state.begin(API_RETRY, at(6, 25), plan, "today")
        state.finish(OzonSyncResult(errors=["Нет отчёта"]), at(6, 26), plan)
        self.assertEqual(state.retry, at(6, 30))
        self.assertEqual(state.due(plan, at(6, 30), "today"), SCHEDULED)

    def test_stop_before_first_success_or_during_seller_does_not_restart(self):
        self.step(at(6, 30), error=True, own=False)
        with patch("ozon_app.browser_prices.time.time", return_value=at(6, 31)):
            prices.request_stop(self.db)
        self.step(at(6, 35))
        self.assertIsNone(prices.latest_job(self.db))
        self.step(at(20, 15), cancelled=True)
        self.assertIsNone(prices.latest_job(self.db))
        self.assertIsNone(self.wb())

    def test_legacy_job_only_hands_off_if_used_by_a_new_slot(self):
        job = prices.queue_job(self.db, API_RETRY, automatic=True, now=at(6))
        self.done(at(6, 12))
        self.assertIsNone(self.wb())
        self.step(at(6, 30))
        self.assertEqual(self.wb()["job_id"], job)
        self.assertIsNone(self.wb())

    def test_disabled_wb_stays_disabled(self):
        self.db.set_setting(WB_SETTING, "0")
        self.retry_at(at(6, 29))
        self.step(at(6, 29), at(6, 33))
        self.done(at(6, 41))
        self.assertIsNone(self.wb())
        self.assertFalse(self.launches)
