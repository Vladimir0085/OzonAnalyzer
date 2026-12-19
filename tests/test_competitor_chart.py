from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import uuid

from ozon_app.browser_prices import save_card
from ozon_app.competitor_chart import CompetitorPricePoint, competitor_price_history, competitor_price_tooltip
from ozon_app.database import Database
from ozon_app.models import Product


class CompetitorChartTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Database(Path(directory.name) / "test.sqlite3")
        self.db.save_product(Product("A", "Товар A"))
        self.db.save_product(Product("B", "Товар B"))

    def card(self, article, product_id, role, name, pack_qty):
        save_card(
            self.db, article, f"https://www.ozon.ru/product/test-{product_id}/",
            role, name, pack_qty,
        )

    def test_price_tooltip_lists_each_series_once(self):
        point = CompetitorPricePoint(
            datetime(2026, 12, 18, 14, 36, tzinfo=timezone.utc),
            own_price=145.0, minimum=176.0, median=251.5, competitor_count=2,
        )
        text = competitor_price_tooltip(point, lambda value: "—" if value is None else f"{value:g} ₽/шт.")
        self.assertEqual(text.count("Наша карточка:"), 1)
        self.assertEqual(text.count("Минимум конкурентов:"), 1)
        self.assertEqual(text.count("Медиана конкурентов:"), 1)
        self.assertEqual(text.count("Подтверждено карточек конкурентов:"), 1)
        self.assertIn("Наша карточка: 145 ₽/шт.", text)
        self.assertIn("Минимум конкурентов: 176 ₽/шт.", text)
        self.assertIn("Медиана конкурентов: 251.5 ₽/шт.", text)
        self.assertIn("Подтверждено карточек конкурентов: 2", text)
        self.assertTrue(text.startswith("Проверка Ozon · "))

    def add_run(self, day, observations, expected=None):
        run_id = uuid.uuid4().hex
        at = datetime(2026 if day[0] == 12 else 2025, day[0], day[1], 10, tzinfo=timezone.utc)
        stamp = at.isoformat()
        expected = len(observations) if expected is None else expected
        with self.db.transaction() as con:
            con.execute(
                "INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)",
                (run_id, stamp, stamp, at.timestamp(), expected, len(observations), "test"),
            )
            con.executemany(
                """INSERT INTO browser_price_observations
                   (run_id,product_id,checked_at,card_kopecks,regular_kopecks,title)
                   VALUES(?,?,?,?,?,?)""",
                [(run_id, pid, stamp, price, price, "Тест") for pid, price in observations],
            )
        return at

    def test_uses_confirmed_prices_per_item_and_primary_own_card(self):
        self.card("A", "100001", "own", "Z — запасная наша карточка", 1)
        self.card("A", "100002", "own", "A — основная наша карточка", 2)
        self.card("A", "200001", "competitor", "Конкурент 1", 3)
        self.card("A", "200002", "competitor", "Конкурент 2", 1)
        self.card("A", "200003", "competitor", "Конкурент 3", 2)
        # Same competitor ID mapped to another SKU must not leak into A.
        self.card("B", "200004", "competitor", "Другой товар", 1)

        self.add_run((12, 10), [
            ("100001", 90000), ("100002", 40000),
            ("200001", 60000), ("200002", 35000), ("200003", 50000),
            ("200004", 1000),
        ])

        points = competitor_price_history(self.db, "A", {2026})
        self.assertEqual(len(points), 1)
        point = points[0]
        self.assertEqual(point.own_price, 200.0)
        self.assertEqual(point.minimum, 200.0)
        self.assertEqual(point.median, 250.0)
        self.assertEqual(point.competitor_count, 3)

    def test_keeps_partial_runs_without_inventing_missing_own_price_and_filters_years(self):
        self.card("A", "300001", "own", "Наша карточка", 1)
        self.card("A", "300002", "competitor", "Конкурент", 2)
        old_at = self.add_run((11, 30), [("300002", 50000)])
        new_at = self.add_run((12, 10), [("300001", 30000), ("300002", 40000)], expected=5)

        all_points = competitor_price_history(self.db, "A")
        self.assertEqual(len(all_points), 2)
        self.assertEqual(all_points[0].at, old_at)
        self.assertIsNone(all_points[0].own_price)
        self.assertEqual(all_points[0].minimum, 250.0)
        self.assertEqual(all_points[1].at, new_at)
        self.assertEqual(all_points[1].own_price, 300.0)
        self.assertEqual(competitor_price_history(self.db, "A", {2026}), [all_points[1]])
        self.assertEqual(competitor_price_history(self.db, "A", {2024}), [])
        self.assertEqual(competitor_price_history(self.db, ""), [])


if __name__ == "__main__":
    unittest.main()
