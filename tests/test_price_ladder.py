import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ozon_app.models import Product
from ozon_app.price_ladder import build_ladder, clear_overrides, last_refreshed, load_overrides, mark_refreshed, round_dumping_to_rubles, save_override, volume_of
from ozon_app.service import AppService


class PriceLadderTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db=AppService(Path(tmp.name)/'s').db
        for a,n in [('A','Горшок 1 л Без ручек'),('B','Горшок 3 л Без ручек'),('C','Горшок 5 л Без ручек'),('D','Горшок 10 Ручки')]:
            self.db.save_product(Product(article=a,name=n,category='Горшок без ручек' if a!='D' else 'Горшок с ручками'),source='t')
        prices={'A':100.0,'B':90.0,'C':110.0,'D':200.0}
        self.db.ceiling_price_history=lambda **kw: [dict(article=a,automatic_price=v,manual_price=None) for a,v in prices.items()]

    def test_violation_detected_and_editing_repairs_then_breaks_neighbor(self):
        rows={r.article:r for r in build_ladder(self.db)}
        self.assertTrue(rows['A'].violation and rows['B'].violation)
        self.assertFalse(rows['C'].violation or rows['D'].violation)
        save_override(self.db,'B',105)
        rows={r.article:r for r in build_ladder(self.db)}
        self.assertFalse(any(r.violation for r in rows.values()))
        self.assertEqual(rows['B'].edited,105.0); self.assertEqual(rows['B'].ceiling,90.0)
        # Редактируемую цену поднимаем выше 5 л: страдают и она, и следующий товар.
        save_override(self.db,'A',115)
        rows={r.article:r for r in build_ladder(self.db)}
        self.assertTrue(rows['A'].violation); self.assertTrue(rows['B'].violation)
        self.assertFalse(rows['C'].violation)
        self.assertEqual(rows['A'].value,115.0)

    def test_categories_are_independent_missing_price_neutral_and_validation(self):
        self.assertEqual(volume_of('Горшок 10 Ручки'),10.0)
        self.assertEqual(load_overrides(self.db),{})
        for bad in (0,-1,float('nan'),'abc'):
            with self.assertRaises(ValueError): save_override(self.db,'A',bad)
        self.assertEqual(build_ladder(self.db)[3].category,'Горшок с ручками')
        self.assertFalse(next(r for r in build_ladder(self.db) if r.article=='D').violation)

    def test_last_refresh_timestamp_is_persisted_and_marked(self):
        self.assertIsNone(last_refreshed(self.db))
        self.assertEqual(mark_refreshed(self.db, now=1234.5),1234.5)
        self.assertEqual(last_refreshed(self.db),1234.5)

    def test_minimum_confirmed_competitor_price_per_piece_comes_from_competitor_cards(self):
        from ozon_app import browser_prices as bp
        bp.save_card(self.db,'A','https://www.ozon.ru/product/test-303030303/','own','Наша карточка',2)
        bp.save_card(self.db,'A','https://www.ozon.ru/product/test-101010101/','competitor','К1',1)
        bp.save_card(self.db,'A','https://www.ozon.ru/product/test-202020202/','competitor','К2 упаковка',3)
        with self.db.transaction() as con:
            con.execute("INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)",('r'*32,'2026-12-19','2026-12-19',1.,2,2,'ok'))
            con.execute("INSERT INTO browser_price_observations VALUES(?,?,?,?,?,?)",('r'*32,'101010101','2026-12-19T10:00:00+00:00',15000,16000,'K1'))
            con.execute("INSERT INTO browser_price_observations VALUES(?,?,?,?,?,?)",('r'*32,'202020202','2026-12-19T10:00:00+00:00',36000,37000,'K2'))
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot
        save_snapshots(self.db,'101',(
            PriceSnapshot('seller','2026-12-19T10:00:00+07:00',{'A':11150}),
            PriceSnapshot('site','2026-12-19T10:00:00+07:00',{'A':11000}),
        ))
        a=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        # Есть действующий одиночный конкурент K1, поэтому набор K2×3 скрыт.
        self.assertEqual(a.competitor_min,150.0)
        self.assertEqual(a.competitor_name,'К1')
        self.assertEqual(a.pack_qty,1)
        self.assertEqual(a.own_url,'https://www.ozon.ru/product/test-303030303/')
        self.assertEqual(a.own_pack_qty,2)
        self.assertFalse(a.competitor_lower)
        # Ручная галочка «В отчёт» возвращает K2 в расчёт лестницы.
        from ozon_app.competitor_visibility import set_manual_included
        set_manual_included(self.db,'ozon','A','202020202',True)
        a=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        self.assertEqual(a.competitor_min,120.0)  # 360 / 3 шт. дешевле 150 ₽ за шт.
        self.assertEqual(a.competitor_name,'К2 упаковка')
        self.assertEqual(a.competitor_url,'https://www.ozon.ru/product/test-202020202/')
        self.assertEqual(a.own_url,'https://www.ozon.ru/product/test-303030303/')
        self.assertEqual(a.pack_qty,3)  # упаковка конкурента-победителя K2, а не наша
        self.assertEqual(a.own_pack_qty,2)
        self.assertFalse(a.competitor_lower)
        # Демпинг — рекомендация для ПРЕДЕЛЬНОЙ цены продавца: целевая цена
        # сайта (120−1)=119 ₽/шт. на 2 шт. =238 ₽; при текущих111.5→110
        # отношении продавец/сайт рекомендация=238×111.5/110≈241.245 ₽,
        # обычное округление до целого рубля →241 ₽.
        self.assertEqual(a.ceiling,111.5); self.assertEqual(a.site_price,110.0)
        self.assertEqual(a.dumping_price,241.0)
        self.assertEqual(a.dumping_market_price,241.0)
        self.assertEqual(a.dumping_note,'без ограничений лестницы')
        self.assertEqual(a.problem,'в лестнице')
        self.assertIsNone(a.wb_min); self.assertIsNone(a.wb_name); self.assertIsNone(a.wb_url)
        b=next(r for r in build_ladder(self.db,'101') if r.article=='B')
        self.assertIsNone(b.competitor_min); self.assertIsNone(b.competitor_name); self.assertIsNone(b.competitor_url)
        self.assertIsNone(b.dumping_price)
        self.assertIsNone(b.own_url)
        self.assertIsNone(b.pack_qty)
        # Жёлтый сравнивает текущую цену сайта за штуку (110 / 2 = 55 ₽),
        # а не предельную цену или проектную НПЦ. Поэтому даже большая НПЦ
        # не включает подсветку, пока сайт дешевле конкурента.
        save_override(self.db,'A',300)
        a=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        self.assertFalse(a.competitor_lower)
        save_override(self.db,'A',200)
        a=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        self.assertFalse(a.competitor_lower)
        # Новая подтверждённая цена сайта 260 ₽ за нашу пару =130 ₽/шт. >
        # конкурентных120 ₽/шт. => жёлтая. Она не зависит от проектной НПЦ:
        # при НПЦ200 (100 ₽/шт. по формуле старой логики) всё равно жёлтая.
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot
        save_snapshots(self.db,'101',(
            PriceSnapshot('site','2026-12-19T11:00:00+07:00',{'A':26000}),
        ))
        a=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        self.assertEqual(a.site_price,260.0)
        self.assertTrue(a.competitor_lower)
        save_override(self.db,'A',100)
        a=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        self.assertTrue(a.competitor_lower)

    def test_yellow_competitor_is_not_set_without_current_site_price(self):
        from ozon_app import browser_prices as bp
        bp.save_card(self.db,'A','https://www.ozon.ru/product/test-101010101/','own','Наша карточка',1)
        bp.save_card(self.db,'A','https://www.ozon.ru/product/test-202020202/','competitor','Конкурент',1)
        with self.db.transaction() as con:
            con.execute("INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)",('q'*32,'2026-12-19','2026-12-19',1.,1,1,'ok'))
            con.execute("INSERT INTO browser_price_observations VALUES(?,?,?,?,?,?)",('q'*32,'202020202','2026-12-19T10:00:00+00:00',12000,13000,'Конкурент'))
        save_override(self.db,'A',300)
        row=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        self.assertIsNone(row.site_price)
        self.assertFalse(row.competitor_lower)

    def test_dumping_rounds_half_up_and_is_bounded_by_neighbouring_ladder_steps(self):
        for raw, expected in ((232.49,232),(232.50,233),(232.55,233),(232.59,233),(1.49,1),(1.50,2),(1.51,2)):
            with self.subTest(raw=raw): self.assertEqual(round_dumping_to_rubles(raw),expected)
        from ozon_app import browser_prices as bp
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot
        # A(1л)=220, B(3л)=223 с сайтом213 и конкурентом224, C(5л)=233.
        save_snapshots(self.db,'101',(
            PriceSnapshot('seller','2026-12-19T10:00:00+07:00',{'A':22000,'B':22300,'C':23300}),
            PriceSnapshot('site','2026-12-19T10:00:00+07:00',{'A':21000,'B':21300,'C':22000}),
        ))
        bp.save_card(self.db,'B','https://www.ozon.ru/product/test-202020202/','competitor','Конкурент B',1)
        with self.db.transaction() as con:
            con.execute("INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)",('b'*32,'2026-12-19','2026-12-19',1.,1,1,'ok'))
            con.execute("INSERT INTO browser_price_observations VALUES(?,?,?,?,?,?)",('b'*32,'202020202','2026-12-19T10:00:00+00:00',22400,23000,'Конкурент B'))
        rows={r.article:r for r in build_ladder(self.db,'101')}
        b=rows['B']
        # Сырой рыночный ДМП≈233,47 →233 ₽; следующая ступень уже233,
        # поэтому строгая лестница ограничивает рекомендацию до232 ₽.
        self.assertEqual(b.dumping_market_price,233.0)
        self.assertEqual(b.dumping_price,232.0)
        self.assertEqual(b.problem,'в лестнице')
        self.assertIn('ограничен лестницей',b.dumping_note)
        self.assertIn('233',b.dumping_note)
        self.assertIn('232',b.dumping_note)
        # Если предыдущая ступень уже239, целого значения между239 и233 нет.
        save_override(self.db,'A',239)
        b=next(r for r in build_ladder(self.db,'101') if r.article=='B')
        self.assertIsNone(b.dumping_price)
        self.assertIn('нет допустимой цены',b.dumping_note)
        self.assertNotIn('ДМП',b.problem)

    def test_clear_overrides_returns_all_rows_to_source_prices(self):
        save_override(self.db,'A',123.45); save_override(self.db,'B',99.9)
        self.assertEqual(len(load_overrides(self.db)),2)
        self.assertEqual(clear_overrides(self.db),2)
        self.assertEqual(load_overrides(self.db),{})
        rows={r.article:r for r in build_ladder(self.db)}
        self.assertIsNone(rows['A'].edited); self.assertEqual(rows['B'].value,90.0)

    def test_refresh_source_for_account_uses_actual_ozon_seller_prices_not_old_report_ceilings(self):
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot
        save_snapshots(self.db,'101',(
            PriceSnapshot('seller','2026-12-19T10:00:00+07:00',{'A':11150,'B':33300}),
            PriceSnapshot('site','2026-12-19T10:00:00+07:00',{'A':11000,'B':32000}),
        ))
        rows={r.article:r for r in build_ladder(self.db,'101')}
        self.assertEqual(rows['A'].ceiling,111.5); self.assertEqual(rows['B'].ceiling,333.0)
        self.assertEqual(rows['A'].site_price,110.0); self.assertEqual(rows['B'].site_price,320.0)
        self.assertAlmostEqual(rows['A'].value,111.5)
        self.assertAlmostEqual(rows['A'].expected_site_price,110.0)
        save_override(self.db,'A',120)
        changed=next(r for r in build_ladder(self.db,'101') if r.article=='A')
        self.assertAlmostEqual(changed.expected_site_price,120*110/111.5)
        clear_overrides(self.db)

    def test_site_price_is_hidden_after_seller_change_until_rechecked_in_chrome(self):
        from ozon_app import browser_prices as bp
        from ozon_app.price_monitor_storage import save_snapshots
        from ozon_app.seller_prices import PriceSnapshot

        save_snapshots(self.db, '101', (
            PriceSnapshot('seller', '2026-12-19T08:00:00+00:00', {'A': 27700}),
            PriceSnapshot('site', '2026-12-19T08:05:00+00:00', {'A': 25300}),
        ))
        save_snapshots(self.db, '101', (
            PriceSnapshot('seller', '2026-12-19T10:30:00+00:00', {'A': 24300}),
        ))
        row = next(r for r in build_ladder(self.db, '101') if r.article == 'A')
        self.assertEqual(row.ceiling, 243.0)
        self.assertTrue(row.site_price_stale)
        self.assertIsNone(row.site_price)
        self.assertIsNone(row.expected_site_price)
        self.assertIsNone(row.dumping_price)

        # A freshly generated report can still repeat the old public amount.
        # Reconfirmation of 253 must not make it current after the seller change.
        save_snapshots(self.db, '101', (
            PriceSnapshot('site', '2026-12-19T10:32:00+00:00', {'A': 25300}),
        ))
        row = next(r for r in build_ladder(self.db, '101') if r.article == 'A')
        self.assertTrue(row.site_price_stale)
        self.assertIsNone(row.site_price)

        bp.save_card(self.db, 'A', 'https://www.ozon.ru/product/test-303030303/', 'own', 'Наш товар', 1)
        with self.db.transaction() as con:
            con.execute('INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)',
                        ('r' * 32, '2026-12-19', '2026-12-19', 1., 1, 1, 'ok'))
            con.execute('INSERT INTO browser_price_observations VALUES(?,?,?,?,?,?)',
                        ('r' * 32, '303030303', '2026-12-19T10:35:00+00:00', 25300, 27700, 'Наш товар'))
        row = next(r for r in build_ladder(self.db, '101') if r.article == 'A')
        self.assertFalse(row.site_price_stale)
        self.assertEqual(row.site_price, 253.0)
        self.assertEqual(row.site_price_source, 'Chrome')
        self.assertTrue(row.site_change_unconfirmed)
        self.assertEqual(row.expected_site_price, 253.0)

        save_snapshots(self.db, '101', (
            PriceSnapshot('site', '2026-12-19T10:36:00+00:00', {'A': 25300}),
        ))
        row = next(r for r in build_ladder(self.db, '101') if r.article == 'A')
        self.assertEqual(row.site_price, 253.0)
        self.assertEqual(row.site_price_source, 'Chrome')

        with self.db.transaction() as con:
            con.execute('INSERT INTO browser_price_runs VALUES(?,?,?,?,?,?,?)',
                        ('s' * 32, '2026-12-19', '2026-12-19', 1., 1, 1, 'ok'))
            con.execute('INSERT INTO browser_price_observations VALUES(?,?,?,?,?,?)',
                        ('s' * 32, '303030303', '2026-12-19T10:37:00+00:00', 23200, 24300, 'Наш товар'))
        row = next(r for r in build_ladder(self.db, '101') if r.article == 'A')
        self.assertEqual(row.site_price, 232.0)
        self.assertFalse(row.site_change_unconfirmed)

        save_snapshots(self.db, '101', (
            PriceSnapshot('site', '2026-12-19T10:40:00+00:00', {'A': 23200}),
        ))
        row = next(r for r in build_ladder(self.db, '101') if r.article == 'A')
        self.assertEqual(row.site_price, 232.0)
        self.assertEqual(row.site_price_source, 'Ozon API')

    def test_planned_prices_for_multiple_reports_are_stored_by_scope_and_isolated(self):
        self.db.save_scenario_scope_price([2,1], 'A', 123.45)
        self.assertEqual(self.db.scenario_scope_prices({1,2}), {'A':123.45})
        self.assertEqual(self.db.scenario_scope_prices([1,3]), {})
        self.db.save_scenario_scope_price([3,1], 'A', 99)
        self.assertEqual(self.db.scenario_scope_prices([1,2]), {'A':123.45})
        self.db.clear_scenario_scope_prices([1,2])
        self.assertEqual(self.db.scenario_scope_prices([1,2]), {})
        self.assertEqual(self.db.scenario_scope_prices([1,3]), {'A':99.0})
