from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from ozon_app import period_ceiling as pc
from ozon_app.aggregation import aggregate_calculations
from ozon_app.models import Product
from ozon_app.overview_current import current_overview_metrics, planned_overview_metrics
from ozon_app.seller_reports import SellerReportsClient
from ozon_app.seller_sync import _sync_volume_steps
from ozon_app.service import AppService
from tests.test_calculation_etalon import _sale, _return, _write_accrual_report


class PeriodCeilingTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = AppService(self.root / "data")
        self.db = self.service.db
        self.db.save_product(Product("A", "Горшок", 80, 40))
        self.day = date(2026, 12, 5)

    def report(self, name, rows):
        path = self.root / (name + ".xlsx")
        _write_accrual_report(path, rows)
        result = self.service.complete_import(self.service.prepare_import([path]).sessions[0])
        return result.run_id

    def steps(self, levels=((2, 2), (4, 4), (6, 6), (8, 8)), stamp="2026-10-01T00:00:00+03:00"):
        with self.db.transaction() as con:
            pc.record_steps(con, "42", stamp, {"A": levels})

    def order(self, posting, qty, price, *, number="100-1", scheme="FBO", stamp="2026-12-05T12:00:00+03:00"):
        with self.db.transaction() as con:
            con.execute("INSERT INTO ozon_order_lines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("42", scheme, posting, "111", "A", number, stamp, "", "delivered",
                         qty, 999, "RUB", round(qty * price * 100), "", "", 0))

    def test_split_and_single_have_one_base_and_finance_is_unchanged(self):
        run = self.report("orders", [
            _sale("101-1-1", self.day, "A", 1, 200),
            _sale("100-1-1", self.day, "A", 1, 184),
            _sale("100-1-2", self.day, "A", 9, 184),
            _return("100-1-2", self.day, "A", 2, 184),
        ])
        before = self.db.load_calculation(run)
        self.steps()
        self.db.refresh_period_prices()
        self.db.refresh_period_prices()
        after = self.db.load_calculation(run)
        self.assertEqual(before.totals(), after.totals())
        p = after.products[0]
        self.assertEqual((p.units, p.ceiling_units, p.ceiling_price), (9, 9, 200))
        self.assertEqual(self.db.ceiling_price_history()[0]["ceiling_breakdown"], "200 ₽ × 9")
        self.assertEqual(p.average_price(), before.products[0].average_price())
        self.assertAlmostEqual(current_overview_metrics(p, after.tax_rate, 220).average_price,
                               p.average_price() * 1.1)

    def test_tier_uses_whole_api_order_but_weights_only_sales_in_report(self):
        self.steps()
        self.order("100-1-1", 1, 184)
        self.order("100-1-2", 9, 184, scheme="FBS")
        run = self.report("split", [
            _sale("101-1-1", self.day, "A", 1, 200),
            _sale("100-1-1", self.day, "A", 1, 184),
        ])
        p = self.db.load_calculation(run).products[0]
        self.assertEqual((p.ceiling_units, p.ceiling_price), (2, 200))

    def test_weighted_change_and_multiple_periods_no_rounding(self):
        self.steps()
        first = self.report("nov", [_sale("090-1-1", date(2026, 11, 25), "A", 1, 245)])
        second = self.report("dec", [
            _sale("101-1-1", self.day, "A", 1, 245),
            _sale("101-2-1", self.day, "A", 13, 225),
            _sale("101-3-1", self.day, "A", 1, 260),
            _sale("101-4-1", self.day, "A", 9, 239),
        ])
        dec = self.db.load_calculation(second)
        prod = dec.products[0]
        self.assertEqual(prod.ceiling_price, 251.25)
        self.assertEqual(prod.ceiling_units, 24)
        a = current_overview_metrics(prod, dec.tax_rate, 260)
        b = planned_overview_metrics(prod, dec.tax_rate, 260)
        self.assertAlmostEqual(a.average_price, prod.average_price() * 260 / 251.25)
        self.assertEqual(a.profitability, b.profitability)
        combined = aggregate_calculations([dec, self.db.load_calculation(first)])
        self.assertAlmostEqual(combined.products[0].ceiling_price, (245 * 15 + 260 * 10) / 25)

    def test_return_in_later_month_reverses_original_base(self):
        d = date(2026, 11, 25)
        old = self.report("previous", [_sale("100-1-1", d, "A", 1, 200), _sale("100-2-1", d, "A", 1, 220)])
        new = self.report("refund", [_return("100-1-1", self.day, "A", 1, 200)])
        refund = self.db.load_calculation(new)
        self.assertIsNone(refund.products[0].ceiling_price)
        item = aggregate_calculations([self.db.load_calculation(old), refund]).products[0]
        self.assertEqual((item.ceiling_price, item.ceiling_units), (220, 1))

    def test_only_own_seller_checks_at_order_time_are_used(self):
        self.steps()
        self.order("100-1-1", 10, 225)
        run = self.report("api", [_sale("100-1-1", self.day, "A", 10, 225)])
        with self.db.transaction() as con:
            con.execute("UPDATE source_files SET sheet_name='Seller API/42' WHERE run_id=?", (run,))
            for client, kind, cents in (("99", "seller", 30000), ("42", "site", 20900), ("42", "seller", 24500)):
                con.execute("""INSERT INTO ozon_price_observations
                    (client_id,article,kind,price_kopecks,observed_at,confirmed_at)
                    VALUES(?,'A',?,?,'2026-12-05T07:00:00+00:00','2026-12-05T10:00:00+00:00')""",
                            (client, kind, cents))
        self.db.refresh_period_prices()
        p = self.db.load_calculation(run).products[0]
        self.assertEqual((p.ceiling_price, p.ceiling_note), (245, "ПЦ по истории API"))

    def test_future_setting_alone_does_not_prove_historical_discount(self):
        self.steps(stamp="2026-12-30T10:00:00+03:00")
        run = self.report("unknown", [_sale("100-1-1", self.day, "A", 2, 196)])
        self.assertIsNone(self.db.load_calculation(run).products[0].ceiling_price)
        self.db.save_manual_ceiling_price(run, "A", 201)
        self.db.refresh_period_prices()
        self.assertEqual(self.db.load_calculation(run).products[0].ceiling_price, 201)

    def test_ambiguous_discount_rounding_is_flagged_and_not_used_as_full_price(self):
        self.steps(((2, 10),))
        run = self.report("ambiguous", [
            _sale("1-1-1", self.day, "A", 1, 205),
            _sale("1-2-1", self.day, "A", 1, 206),
            _sale("1-3-1", self.day, "A", 2, 185),
        ])
        p = self.db.load_calculation(run).products[0]
        self.assertTrue(p.estimated_ceiling)
        self.assertEqual((p.ceiling_price, p.ceiling_units), (205.5, 2))

    def test_daily_step_read_ignores_failed_rows_and_preserves_history(self):
        self.order("100-1-1", 1, 200, stamp=datetime.now(timezone.utc).isoformat())
        self.steps(stamp="2020-01-01T00:00:00+03:00")
        client = object.__new__(SellerReportsClient)
        client._post = Mock(return_value={"stairways": [
            {"sku": 111, "status": "SUCCESS", "enabled": True,
             "stairway": {"steps": [{"quantity": 2, "discount": 4}]}},
            {"sku": 222, "status": "FAILED", "enabled": False},
        ]})
        for _ in range(2):
            _sync_volume_steps(self.db, "42", client, lambda: False)
        client._post.assert_called_once_with("/v1/product/stairway-discount/by-quantity/get", {"skus": ["111"]})
        with self.db.read() as con:
            tiers = pc._tiers(con)["42", "A"]
            self.assertEqual(len(tiers), 2)
            self.assertEqual(tiers[max(tiers)], [(2, 4)])
            self.assertEqual(tiers[min(tiers)][0], (2, 2))
