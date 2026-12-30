"""Forecast archive integration. Temporary database, fake seller, no desktop or network."""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ozon_app import profit_forecast as pf
from ozon_app.demand_schedule import Plan, bind, write_json
from ozon_app.demand_worker import tick
from ozon_app.models import ProductResult, RunCalculation
from ozon_app.price_monitor_storage import save_snapshots
from ozon_app.seller_prices import PriceSnapshot, PriceSyncResult, SellerCredentials
from ozon_app.service import AppService
from ozon_app.windows_schedule import command_id

NOW = datetime.fromisoformat("2026-12-05T20:15:00+03:00")


class ForecastTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        isolate = patch.dict(os.environ, OZON_APP_DATA=str(self.root))
        isolate.start()
        self.addCleanup(isolate.stop)
        self.service = AppService(self.root)
        self.db = self.service.db
        self.client = "101"
        self.nov = self.report(11, 30)
        self.db.save_manual_ceiling_price(self.nov, "A", 100)
        self.db.set_run_created_at(self.nov, "2026-12-02 07:00:00")

    def report(self, month, end, *, units=2, financial=150):
        r = ProductResult("A", "Горшок", 40, 10, units=units, revenue_no_points=200,
                          commission=-20, returns_cancels=-30, financial_result=financial)
        calc = RunCalculation(None, date(2026, month, 1), date(2026, month, end),
                              .05, [r], 0, {}, {})
        return self.db.save_run(calc, {})

    def sale(self, day="2026-12-06", qty=2):
        rid = self.report(12, 25, financial=140)
        with self.db.transaction() as c:
            c.execute("""INSERT INTO ceiling_price_shipments VALUES
                         (?, 'A','1','1-1',?,'2026-12-19',100)""", (rid, qty))
            c.execute("""INSERT INTO ozon_order_lines VALUES
                ('101','orders_fbo','1-1','sku','A','1',?,'','Доставлен',?,
                 10000,'RUB',NULL,?,?,0)""", (day, qty, day, day))
        return rid

    def save(self, at=NOW, price=10000, client="101", kind="seller", capture=None):
        with patch.object(pf, "_now", return_value=capture or at):
            return save_snapshots(self.db, client, (PriceSnapshot(kind, at.isoformat(), {"A": price}),))

    def history(self):
        with self.db.read() as c:
            return pf.daily_archive(c, self.client)

    def test_background_worker_without_ui_persists_even_when_orders_fail(self):
        home = self.root / "timer"
        profile = bind(Plan(), self.client, self.root, command_id(), now=NOW.timestamp()-3600)
        write_json(home / "schedule.json", profile)
        reply = PriceSyncResult((PriceSnapshot("seller", NOW.isoformat(), {"A": 10000}),))
        with patch("ozon_app.seller_sync.SellerReportsClient") as stub, \
             patch("ozon_app.seller_sync.sync_orders", side_effect=OSError("offline")), \
             patch("ozon_app.demand_worker._queue_browser_prices"), \
             patch.object(pf, "_now", return_value=NOW):
            stub.return_value.sync.return_value = reply
            for _ in range(2):
                tick(home, background=True, credentials=SellerCredentials("101", "fake"),
                     clock=NOW.timestamp, session="local-test")
            self.assertEqual(stub.return_value.sync.call_count, 1)
        self.assertEqual(len(self.history()), 1)
        self.assertAlmostEqual(self.history()["2026-12-06", "A"]["unit_profit"], 20.)

    def test_repeat_confirmation_moscow_midnight_and_no_site_substitution(self):
        self.save()
        self.save()
        self.save(NOW+timedelta(hours=2), 11000)
        self.save(NOW+timedelta(hours=4), 11000)
        self.save(NOW+timedelta(days=3), 13000, kind="site")
        self.save(NOW-timedelta(days=2), 20000, capture=NOW)
        h = self.history()
        self.assertEqual(list(h), [("2026-12-06", "A"), ("2026-12-07", "A")])
        self.assertEqual(h["2026-12-06", "A"]["price_kopecks"], 11000)
        with self.db.read() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM profit_forecasts").fetchone()[0], 3)

    def test_no_future_and_no_backdated_snapshots(self):
        self.save(capture=NOW+timedelta(days=1))
        self.save(at=NOW+timedelta(days=3), capture=NOW)
        self.assertFalse(self.history())

    def test_same_day_seed_once_never_yesterday(self):
        with patch.object(pf, "archive_safely"):
            self.save()
        with patch.object(pf, "_now", return_value=NOW+timedelta(days=1)):
            pf.seed_today(self.db, self.client)
            self.assertFalse(self.history())
        with patch.object(pf, "_now", return_value=NOW):
            pf.seed_today(self.db, self.client)
            pf.seed_today(self.db, self.client)
        self.assertEqual(len(self.history()), 1)

    def test_frozen_returns_original_orders_and_revised_fact(self):
        self.save()
        rid = self.sale()
        self.db.delete_run(self.nov)
        row, = pf.compare(self.db, self.client, [rid, rid])
        self.assertEqual(row.expected, 40.)
        self.assertEqual(row.actual, 30.)
        self.assertAlmostEqual(row.gap, -10)
        raw = self.history()["2026-12-06", "A"]
        self.assertEqual(json.loads(raw["inputs"])["returns_cancels"], -30.)
        with self.db.transaction() as c:
            c.execute("UPDATE product_results SET financial_result=160 WHERE run_id=?", (rid,))
        new, = pf.compare(self.db, self.client, [rid])
        self.assertEqual((new.expected, new.actual), (40, 50))

    def test_ambiguous_day_and_mismatched_count_are_not_imputed(self):
        self.save()
        rid = self.sale(qty=3)
        self.assertIn("возвраты", pf.compare(self.db, self.client, [rid])[0].reason)
        with self.db.transaction() as c:
            c.execute("UPDATE ozon_order_lines SET hi='2026-12-07',qty=2")
            c.execute("UPDATE ceiling_price_shipments SET quantity=2 WHERE run_id=?", (rid,))
        row, = pf.compare(self.db, self.client, [rid])
        self.assertIsNone(row.expected)
        self.assertIn("дата", row.reason)

    def test_reconstruction_never_populates_archive_or_uses_future_source(self):
        with patch.object(pf, "archive_safely"):
            self.save()
        rid = self.sale()
        self.assertIsNone(pf.compare(self.db, self.client, [rid])[0].expected)
        row, = pf.compare(self.db, self.client, [rid], reconstructed=True)
        self.assertEqual(row.expected, 40)
        self.db.set_run_created_at(self.nov, "2026-12-09 08:00:00")
        self.assertIsNone(pf.compare(self.db, self.client, [rid], reconstructed=True)[0].expected)
        self.assertFalse(self.history())

    def test_account_isolation_and_unidentified_report(self):
        self.save()
        self.save(client="202")
        rid = self.sale()
        with self.assertRaises(ValueError):
            pf.compare(self.db, self.client, [rid])
        with self.db.read() as c:
            self.assertTrue(pf.daily_archive(c, "202")["2026-12-06", "A"]["reason"])
            self.assertFalse(pf.daily_archive(c, "303"))

    def test_failed_archive_does_not_cancel_prices(self):
        with patch.object(pf, "_archive", side_effect=ValueError("bad data")), \
             self.assertLogs(pf.__name__, "ERROR"):
            self.assertEqual(self.save(), (1, 0))
        self.assertFalse(self.history())
        with self.db.read() as c:
            self.assertEqual(c.execute("SELECT status FROM marketplace_events WHERE operation=?",
                                       (pf.OPERATION,)).fetchone()[0], "failed")

    def test_weighted_totals_signed_and_absolute_error_and_coverage(self):
        rows = [pf.Match(1, "A", "", 1, 100, 50, 100, 60),
                pf.Match(1, "B", "", 1, 300, -30, 300, -60),
                pf.Match(1, "C", "", 1, 400, 500, reason="gap")]
        res = pf.summarize(rows)
        self.assertEqual((res.actual_rate, res.predicted_rate, res.difference, res.mae), (5, 0, 20, 10))
        self.assertEqual(res.cost / res.all_cost, .5)
        self.assertIsNone(pf.summarize([rows[-1]]).difference)

    def test_forecast_tab_before_and_after_report_load(self):
        import tkinter as tk
        from tkinter import ttk
        from types import SimpleNamespace
        from ozon_app.profit_forecast_ui import ForecastTab, MODES
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("No Tk display")
        self.addCleanup(root.destroy)
        root.withdraw()
        ids = []
        app = SimpleNamespace(db=self.db, price_monitor=SimpleNamespace(account_id=self.client),
                              _active_report_run_ids=lambda: ids, cost_catalog_tabs=ttk.Notebook(root))
        tab = ForecastTab(app)
        self.save()
        tab.mode.set(MODES[1])
        tab.refresh()
        self.assertIn("06.12.2026", tab.headline.get())
        tab.mode.set(MODES[0])
        tab.refresh()
        self.assertIn("выберите отчёт", tab.headline.get())
        ids.append(self.sale())
        tab.refresh()
        self.assertIn("-10,00 п.п.", tab.headline.get())
        self.assertIn("2026-12-06", tab.rows[tab.tree.selection()[0]][0])
        self.assertEqual(len(self.history()), 1)
