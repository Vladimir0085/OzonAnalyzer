from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ozon_app.aggregation import aggregate_calculations
from ozon_app.calculator import detect_ceiling_prices
from ozon_app.models import AccrualRow, Product
from ozon_app.price_analysis import build_price_analysis_points
from ozon_app.service import AppService
from tests.test_calculation_etalon import _sale, _write_accrual_report


class CeilingPriceTests(unittest.TestCase):
    def test_latest_order_date_with_one_item_across_shipments(self):
        old = AccrualRow(
            "Oct.xlsx", "Начисления", 2, "100-0001-1", date(2026, 10, 30),
            "Выручка", "A", "1", "Горшок", 1, 290, 290, "Продажи",
            order_date=date(2026, 10, 22),
        )
        latest = replace(
            old, accrual_id="100-0002-1", order_date=date(2026, 10, 24), accrual_date=date(2026, 10, 28),
            accrual_type="Сумма реализации", uses_ceiling_price=True, seller_price=300,
        )
        split = replace(latest, accrual_id="100-0003-1", order_date=date(2026, 10, 25), seller_price=280)
        rows = [
            old, latest, split, replace(split, accrual_id="100-0003-2", seller_price=0),
            replace(latest, accrual_type="Баллы за скидки", seller_price=100),
            replace(latest, accrual_type="Возврат суммы реализации", service_group="Возвраты"),
            replace(latest, article="B", quantity=2),
            replace(latest, article="C", accrual_id=""),
        ]
        self.assertEqual(detect_ceiling_prices(rows), {"A": 300})
        same_day_other_price = replace(latest, accrual_id="100-0004-1", seller_price=288)
        self.assertEqual(detect_ceiling_prices(rows + [same_day_other_price]), {})

    def test_manual_price_overrides_report_price_and_sticks_to_period(self):
        with TemporaryDirectory() as root:
            root = Path(root)
            service = AppService(root / "data")
            db = service.db
            db.save_product(Product("A", "Горшок", 100, 50))
            first_day, second_day = date(2026, 10, 1), date(2026, 11, 1)
            first = root / "oct.xlsx"
            second = root / "nov.xlsx"
            _write_accrual_report(first, [_sale("100-1-1", first_day, "A", 2, 290)])
            _write_accrual_report(second, [_sale("100-2-1", second_day, "A", 1, 310)])
            service.complete_import_batch(service.prepare_import([first, second]).sessions)
            first_id, second_id = [run.id for run in db.list_runs()]
            self.assertIsNone(db.load_calculation(first_id).products[0].ceiling_price)
            self.assertEqual(db.load_calculation(second_id).products[0].ceiling_price, 310)
            db.save_manual_ceiling_price(first_id, "A", 300.25)
            second_totals = db.load_calculation(second_id).totals()
            db.save_manual_ceiling_price(second_id, "A", 301)
            db.save_manual_ceiling_price(second_id, "A", 302)
            edited = db.load_calculation(second_id)
            self.assertEqual(edited.products[0].automatic_ceiling_price, 310)
            self.assertEqual(edited.totals(), second_totals)
            points = build_price_analysis_points(db.list_runs(), {"A"}, db.load_calculation)
            self.assertEqual([point.ceiling_price for point in points], [300.25, 302])
            overview = aggregate_calculations([db.load_calculation(run.id) for run in db.list_runs()])
            self.assertEqual(overview.products[0].ceiling_price, 302)

            _write_accrual_report(first, [_sale("100-1-1", first_day, "A", 1, 305)])
            session = service.prepare_import([first]).sessions[0]
            replacement = service.complete_import(session, replace_run_ids=[first_id])
            product = db.load_calculation(replacement.run_id).products[0]
            self.assertEqual(product.automatic_ceiling_price, 305)
            self.assertEqual(product.manual_ceiling_price, 300.25)
            self.assertEqual(product.ceiling_price, 300.25)

    def test_expanded_period_keeps_manual_price_for_the_same_month(self):
        with TemporaryDirectory() as root:
            root = Path(root)
            service = AppService(root / "data")
            db = service.db
            db.save_product(Product("A", "Горшок", 100, 50))
            october_start = date(2026, 10, 1)
            october_end = date(2026, 10, 31)
            early_sale = _sale("100-1-1", october_start, "A", 1, 300)
            late_sale = _sale("100-2-1", october_end, "A", 1, 305)

            def import_report(filename, rows):
                report = root / filename
                _write_accrual_report(report, rows)
                return service.complete_import(service.prepare_import([report]).sessions[0])

            partial = import_report("early_oct.xlsx", [early_sale])
            db.save_manual_ceiling_price(partial.run_id, "A", 297)
            full = import_report("oct.xlsx", [early_sale, late_sale])
            self.assertEqual(full.products[0].automatic_ceiling_price, 305)
            self.assertEqual(full.products[0].ceiling_price, 297)

            november = import_report("nov.xlsx", [_sale("100-3-1", date(2026, 11, 1), "A", 1, 310)])
            self.assertEqual(november.products[0].ceiling_price, 310)
            self.assertIsNone(november.products[0].manual_ceiling_price)
            self.assertEqual([row["manual_price"] for row in db.ceiling_price_history()], [None, 297, 297])
            graph = build_price_analysis_points(db.list_runs(), {"A"}, db.load_calculation)
            self.assertEqual([point.ceiling_price for point in graph], [297, 297, 310])
            overview = aggregate_calculations([partial, full])
            self.assertEqual(overview.products[0].ceiling_price, 297)

            db.save_manual_ceiling_price(full.run_id, "A", 299)
            self.assertEqual(db.load_calculation(partial.run_id).products[0].ceiling_price, 297)
            self.assertEqual(db.load_calculation(full.run_id).products[0].ceiling_price, 299)
            self.assertEqual(db.load_calculation(november.run_id).products[0].ceiling_price, 310)

            archived = db.product_map()["A"]
            archived.active = False
            db.save_product(archived)
            self.assertEqual(db.ceiling_price_history(show_archived=False), [])
            self.assertEqual([row["manual_price"] for row in db.ceiling_price_history()], [None, 299, 297])

    def test_later_report_updates_previous_ceiling_and_deduplicates_shipments(self):
        with TemporaryDirectory() as root:
            root = Path(root)
            service = AppService(root / "data")
            db = service.db
            db.save_product(Product("A", "Горшок", 100, 50))
            first, second = root / "oct.xlsx", root / "nov.xlsx"
            october, later_october, november = date(2026, 10, 20), date(2026, 10, 26), date(2026, 11, 2)
            _write_accrual_report(first, [
                _sale("100-0001-1", october, "A", 1, 300),
                _sale("100-0002-1", later_october, "A", 1, 288),
            ])
            _write_accrual_report(second, [
                _sale("100-0001-1", november, "A", 1, 300),
                _sale("100-0002-2", november, "A", 3, 288),
            ])
            first_run = service.complete_import(service.prepare_import([first]).sessions[0])
            self.assertEqual(first_run.products[0].ceiling_price, 288)
            second_run = service.complete_import(service.prepare_import([second]).sessions[0])
            revised = db.load_calculation(first_run.run_id)
            self.assertEqual(revised.products[0].ceiling_price, 300)
            self.assertEqual(second_run.products[0].ceiling_price, 300)
            self.assertEqual(revised.totals(), first_run.totals())

            db.delete_run(second_run.run_id)
            self.assertEqual(db.load_calculation(first_run.run_id).products[0].ceiling_price, 288)

    def test_backfill_archived_report_preserves_calculation(self):
        with TemporaryDirectory() as root:
            root = Path(root)
            service = AppService(root / "data")
            db = service.db
            db.save_product(Product("A", "Горшок", 100, 50))
            report = root / "old.xlsx"
            _write_accrual_report(report, [_sale("100-1-1", date(2026, 10, 1), "A", 1, 290)])
            run_id = service.complete_import(service.prepare_import([report]).sessions[0]).run_id
            totals_before = db.load_calculation(run_id).totals()
            with db.transaction() as connection:
                connection.execute("ALTER TABLE runs DROP COLUMN ceiling_shipments_indexed")
                connection.execute("ALTER TABLE runs ADD COLUMN ceiling_prices_checked INTEGER DEFAULT 1")
                connection.execute("DROP TABLE ceiling_price_shipments")
            service = AppService(root / "data")
            self.assertEqual(service.db.pending_ceiling_price_run_ids(), [run_id])
            self.assertIsNone(service.db.load_calculation(run_id).products[0].ceiling_price)
            service.backfill_ceiling_prices(run_id)
            saved = service.db.load_calculation(run_id)
            self.assertEqual(saved.products[0].ceiling_price, 290)
            self.assertEqual(saved.totals(), totals_before)
            self.assertEqual(service.db.pending_ceiling_price_run_ids(), [])
