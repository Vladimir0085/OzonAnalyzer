from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from ozon_app.analysis_price_history import AnalysisPrices
from ozon_app.order_demand import OrderDemand, order_account
from ozon_app.order_demand_points import demand_points
from ozon_app.order_sync import _save_range, import_orders
from ozon_app.price_analysis_export import export_order_demand
from ozon_app.price_monitor_storage import save_snapshots
from ozon_app.seller_prices import PriceSnapshot
from ozon_app.service import AppService
from tests.test_order_cohorts import FBO, FBS, contents, row


class DemandTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = AppService(self.root).db
        self.first = date(2025, 12, 1)

    def test_coverage_unique_orders_statuses_and_account_in_one_daily_export(self):
        d = self.first
        d2, d3, d4 = [d+timedelta(days=i) for i in (1, 2, 3)]
        fbo_row = row("p1", str(d), qty=4)
        fbs_row = row("p2", str(d), "Отменён", qty=2)
        other_sku = row("p2", str(d), "Отменён", sku="456", qty=3)
        fbo_row[-1] = fbs_row[-1] = other_sku[-1] = "one-basket"
        other_sku[2] = "B"
        for scheme, rows in [(FBO, [fbo_row]), (FBS, [fbs_row, other_sku])]:
            for _ in range(2):
                _save_range(self.db, self.root, "1", scheme, d, d2, d4,
                            contents(*rows, scheme=scheme), lambda: False)
        _save_range(self.db, self.root, "1", FBO, d3, d3, d4, contents(scheme=FBO), lambda: False)
        for scheme in (FBO, FBS):
            _save_range(self.db, self.root, "1", scheme, d4, d4, d4, contents(scheme=scheme), lambda: False)
        manual = self.root / "other.csv"
        manual.write_bytes(contents(row("somebody", str(d), qty=25)))
        import_orders(self.db, "2", FBS, [manual])
        self.assertIsNone(order_account(self.db, None))
        orders = OrderDemand.read(self.db, "1")
        days = orders.days({"pot", "B"}, today=d4)
        self.assertEqual([r.units for r in days], [9, 0, None, 0])
        self.assertEqual([r.complete for r in days], [True, True, False, False])
        self.assertEqual((days[0].orders, days[0].delivered, days[0].cancelled, days[0].open), (1, 4, 5, 0))
        self.assertIn("FBS", days[2].coverage)
        self.assertIn("Сегодня", days[3].coverage)
        self.assertEqual(orders.days({"POT"}, years={2024}), [])
        self.assertEqual(orders.days({"POT"})[0].units, 6)
        self.assertEqual(self.db.list_runs(), [])
        with closing(load_workbook(export_order_demand(self.root / "out.xlsx", {"POT": "=Name"}, orders, None))) as book:
            sheet = book.active
            rows = list(sheet.values)
            self.assertEqual([r[3:5] for r in rows[1:]], [(6, 1), (0, 0), (None, None), (0, 0)])
            self.assertEqual(sheet["B2"].data_type, "s")

    def test_manual_csv_has_no_implied_zero_and_price_does_not_move_back_to_orders(self):
        start = self.first
        file = self.root / "own.csv"
        rows = [row("new", str(start), "Доставляется", qty=5), row("new2", str(start+timedelta(days=2)), qty=1)]
        rows[1][-1] = ""
        file.write_bytes(contents(*rows))
        import_orders(self.db, "1", FBS, [file])
        orders = OrderDemand.read(self.db, None)
        days = orders.days({"POT"})
        self.assertEqual([v.units for v in days], [5, None, 1])
        self.assertEqual([v.orders for v in days], [1, None, None])
        self.assertFalse(any(v.complete for v in days))
        # Two checks on day two, separated from both order days; no financial report.
        for kind, hour, amount in (("seller", 10, 30000), ("site", 14, 29700)):
            stamp = datetime(2025, 12, 2, hour, tzinfo=timezone.utc)
            save_snapshots(self.db, "1", (PriceSnapshot(kind, stamp.isoformat(), {"Pot": amount}),))
        history = AnalysisPrices.read(self.db, "1")
        table, chart = demand_points(days, history, "1", "POT")
        self.assertEqual([(p.ordered, p.ceiling_price, p.site_price) for p in table],
                         [(5, None, None), (None, 300, 297), (1, 300, 297)])
        self.assertTrue(all(p.units is None and p.net_profit is None for p in chart))
        actual = [p for p in chart if not p.demand]
        self.assertEqual([p.at.astimezone(timezone.utc).hour for p in actual], [10,14])
        self.assertEqual([p.ordered for p in chart if p.ordered is not None], [5,1])
