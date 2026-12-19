from datetime import date, timedelta
import tempfile
import unittest
from pathlib import Path

from ozon_app import browser_prices as prices
from ozon_app.competitor_price_impact import analyze_competitor_impact
from ozon_app.models import Product
from ozon_app.price_monitor_storage import save_snapshots
from ozon_app.seller_prices import PriceSnapshot
from ozon_app.service import AppService


class CompetitorImpactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = AppService(Path(tmp.name) / 'store').db
        self.db.save_product(Product(article='A', name='Горшок', material_cost=30, labor_cost=10), source='test')
        self.db.save_product(Product(article='B', name='Без истории'), source='test')
        prices.save_card(self.db, 'A', 'https://www.ozon.ru/product/test-111111111/', 'competitor', 'Конкурент', 1)
        save_snapshots(self.db, '101', (PriceSnapshot('seller', '2026-01-01T09:00:00+03:00', {'A': 10000}),))

    def day(self, n):
        return date(2026, 1, 1) + timedelta(days=n)

    def add_observation(self, n, competitor_price, qty_orders, status='Доставлен'):
        day = self.day(n); next_day = day + timedelta(days=1)
        run = day.strftime('%Y%m%d').ljust(32, '0')
        with self.db.transaction() as con:
            if competitor_price is not None:
                con.execute("INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)",
                            (run, day.isoformat(), day.isoformat(), 1.0, 1, 1, 'ok'))
                con.execute("INSERT INTO browser_price_observations(run_id,product_id,checked_at,card_kopecks,regular_kopecks,title) "
                            "VALUES(?,?,?,?,?,?)", (run, '111111111', f'{day.isoformat()}T10:00:00+03:00', competitor_price, competitor_price, 'Товар'))
            if qty_orders:
                posting = f'p{n}' + ('c' if status != 'Доставлен' else '')
                con.execute("INSERT INTO ozon_order_lines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            ('101', 'orders_fbo', posting, f'sku{n}', 'A', 'n', f'{day.isoformat()} 12:00:00', '', status,
                             qty_orders, 9000, 'RUB', None, day.isoformat(), day.isoformat(), 0))
            for scheme in ('orders_fbo',):
                con.execute("INSERT OR REPLACE INTO ozon_order_days VALUES(?,?,?,?)",
                            ('101', scheme, day.isoformat(), next_day.isoformat()))

    def test_known_descriptive_effect_lost_units_revenue_profit(self):
        for n in range(14):
            # 7 дней конкурент дешевле (80 ₽ против 100 ₽), 7 — равна: 1 против 3 шт./день.
            self.add_observation(n, 8000 if n < 7 else 10000, 1 if n < 7 else 3)
        result = {r.article: r for r in analyze_competitor_impact(self.db, '101')}
        a = result['A']
        self.assertTrue(a.sufficient)
        self.assertEqual((a.aligned_days, a.cheaper_days, a.other_days), (14, 7, 7))
        self.assertEqual((a.cheaper_avg, a.other_avg), (1, 3))
        self.assertEqual(a.lost_units_per_day, 2)
        self.assertEqual(a.lost_revenue_per_day_kopecks, 20000)
        self.assertEqual(a.lost_profit_per_day_kopecks, 12000)
        self.assertAlmostEqual(a.days[0].gap_percent, 20.0)
        self.assertEqual(a.days[0].cheaper_count, 1)
        self.assertIsNone(result['B'].lost_units_per_day if result['B'].sufficient else None)

    def test_insufficient_history_and_missing_competition_do_not_invent_losses(self):
        for n in range(7):
            self.add_observation(n, 8000, 1)
        a = {r.article: r for r in analyze_competitor_impact(self.db, '101')}['A']
        self.assertFalse(a.sufficient)
        self.assertEqual(a.aligned_days, 7)
        self.assertIsNone(a.cheaper_avg)
        self.assertEqual(a.lost_units_per_day, 0)
        self.assertIn('из 14 нужных', a.reason)
        self.assertEqual(a.status, 'insufficient')
        # Нет цен конкурента — строка товара всё равно есть с честным статусом.
        b = {r.article: r for r in analyze_competitor_impact(self.db, '101')}['B']
        self.assertFalse(b.sufficient)
        self.assertEqual(b.aligned_days, 0)

    def test_cancelled_orders_preliminary_days_and_other_accounts_are_excluded(self):
        for n in range(14):
            self.add_observation(n, 8000 if n < 7 else 10000, 1 if n < 7 else 3)
        # Отменённые не считаются спросом; другой кабинет и предварительный сегодняшний день не попадают.
        self.add_observation(0, None, 50, status='Отменён')
        with self.db.transaction() as con:
            con.execute("UPDATE ozon_order_days SET checked_on=? WHERE day=?",
                        (self.day(13).isoformat(), self.day(13).isoformat()))
            con.execute("INSERT INTO ozon_order_lines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ('999', 'orders_fbo', 'other', 'other-sku', 'A', 'n', f'{self.day(0)} 10:00:00', '', 'Доставлен',
                         99, 9000, 'RUB', None, self.day(0).isoformat(), self.day(0).isoformat(), 0))
        a = next(r for r in analyze_competitor_impact(self.db, '101') if r.article == 'A')
        self.assertEqual(a.aligned_days, 13)  # предварительный 14-й день исключён
        self.assertEqual(a.cheaper_days, 7)
        self.assertEqual(next(d for d in a.days if d.day == self.day(0)).orders, 1)
        self.assertFalse(any(r.article != 'A' and r.sufficient for r in analyze_competitor_impact(self.db, '999')))

    def test_missing_cost_does_not_fabricate_profit(self):
        self.db.save_product(Product(article='C', name='Без себестоимости'), source='test')
        prices.save_card(self.db, 'C', 'https://www.ozon.ru/product/test-222222222/', 'competitor', 'К', 1)
        save_snapshots(self.db, '101', (PriceSnapshot('seller', '2026-01-01T09:00:00+03:00', {'C': 10000}),))
        for n in range(14):
            day = self.day(n)
            run = ('c' + day.strftime('%Y%m%d')).ljust(32, '0')
            with self.db.transaction() as con:
                con.execute("INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)", (run, day.isoformat(), day.isoformat(), 1., 1, 1, 'ok'))
                con.execute("INSERT INTO browser_price_observations(run_id,product_id,checked_at,card_kopecks,regular_kopecks,title) VALUES(?,?,?,?,?,?)",
                            (run, '222222222', f'{day.isoformat()}T10:00:00+03:00', 8000 if n < 7 else 10000, 10000, 'C'))
                con.execute("INSERT INTO ozon_order_lines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            ('101', 'orders_fbo', f'c{n}', f'cs{n}', 'C', 'n', f'{day.isoformat()} 12:00:00', '', 'Доставлен',
                             1 if n < 7 else 3, 9000, 'RUB', None, day.isoformat(), day.isoformat(), 0))
                con.execute("INSERT OR REPLACE INTO ozon_order_days VALUES(?,?,?,?)", ('101', 'orders_fbo', day.isoformat(), (day + timedelta(days=1)).isoformat()))
        c = next(r for r in analyze_competitor_impact(self.db, '101') if r.article == 'C')
        self.assertTrue(c.sufficient)
        self.assertIsNone(c.lost_profit_per_day_kopecks)
