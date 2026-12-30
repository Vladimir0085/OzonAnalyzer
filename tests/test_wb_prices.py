import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from ozon_app import browser_prices as bp
from ozon_app import wb_prices as wb
from ozon_app.models import Product
from ozon_app.service import AppService


class WildberriesLinksTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = AppService(Path(tmp.name) / "s").db
        self.db.save_product(Product("A", "Наш товар", category="Категория"), source="t")
        self.db.save_product(Product("B", "Архивный", active=False), source="t")

    def test_unavailable_product_is_excluded_until_a_new_price_is_confirmed(self):
        nm = wb.save_card(self.db, "A", "https://www.wildberries.ru/catalog/336196788/detail.aspx", "WB", 2)
        wb.record_price(self.db, nm, 43400, checked_at="2026-12-23T06:31:00+07:00")
        wb.record_unavailable(self.db, nm, "2026-12-23T19:25:00+07:00")
        now = datetime.fromisoformat("2026-12-23T19:30:00+07:00")
        self.assertTrue(wb.is_out_of_stock(wb.latest_prices(self.db)[nm]))
        self.assertEqual(wb.competitors_by_article(self.db, now=now), {})
        self.assertEqual([row["price_kopecks"] for row in wb.history(self.db, nm)], [43400])
        wb.record_price(self.db, nm, 44800, checked_at="2026-12-23T19:29:00+07:00")
        self.assertEqual(wb.competitors_by_article(self.db, now=now)["A"][0], 224)

    def test_full_wb_url_is_validated_and_canonicalized(self):
        for url in (
            "https://www.wildberries.ru/catalog/123456789/detail.aspx",
            "https://wildberries.ru/catalog/123456789/detail.aspx/?targetUrl=abc",
            "HTTPS://WWW.WILDBERRIES.RU/catalog/123456789/detail.aspx",
        ):
            with self.subTest(url=url):
                self.assertEqual(wb.card_url(url), ("123456789", "https://www.wildberries.ru/catalog/123456789/detail.aspx"))
        for bad in ("", "http://www.wildberries.ru/catalog/123456789/detail.aspx", "https://www.ozon.ru/product/test-123456789/",
                    "https://www.wildberries.ru/catalog/abc/detail.aspx", "https://www.wildberries.ru/catalog/123456789",
                    "https://user:pass@www.wildberries.ru/catalog/123456789/detail.aspx", "javascript:alert(1)"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wb.card_url(bad)

    def test_save_update_delete_only_active_own_articles_and_separate_from_ozon(self):
        nm = wb.save_card(self.db, "A", "https://wildberries.ru/catalog/987654321/detail.aspx/?x=1", "  Конкурент WB  ", 3)
        self.assertEqual(nm, "987654321")
        cards = wb.cards(self.db)
        self.assertEqual(len(cards), 1)
        self.assertEqual((cards[0]["article"], cards[0]["nm_id"], cards[0]["name"], cards[0]["pack_qty"]), ("A", "987654321", "Конкурент WB", 3))
        self.assertEqual(cards[0]["url"], "https://www.wildberries.ru/catalog/987654321/detail.aspx")
        self.assertEqual(cards[0]["our_product_name"], "Наш товар")
        self.assertEqual(bp.cards(self.db), [])
        # Повторное сохранение обновляет упаковку и имя, а не плодит дубликат.
        wb.save_card(self.db, "A", "https://www.wildberries.ru/catalog/987654321/detail.aspx", "", 2)
        cards = wb.cards(self.db)
        self.assertEqual(len(cards), 1); self.assertEqual((cards[0]["name"], cards[0]["pack_qty"]), ("WB 987654321", 2))
        with self.assertRaises(ValueError): wb.save_card(self.db, "B", "https://www.wildberries.ru/catalog/987654321/detail.aspx", "x", 1)
        with self.assertRaises(ValueError): wb.save_card(self.db, "Нет", "https://www.wildberries.ru/catalog/987654321/detail.aspx", "x", 1)
        for bad in (0, -1, 10001, True, "2"):
            with self.subTest(pack=bad), self.assertRaises(ValueError): wb.save_card(self.db, "A", "https://www.wildberries.ru/catalog/987654321/detail.aspx", "x", bad)
        # Один WB-товар может быть аналогом двух наших позиций.
        wb.save_card(self.db, "A", "https://www.wildberries.ru/catalog/111111111/detail.aspx", "Второй", 1)
        self.assertEqual(len(wb.cards(self.db)), 2)
        wb.delete_card(self.db, "A", "987654321")
        self.assertEqual([r["nm_id"] for r in wb.cards(self.db)], ["111111111"])

    def test_price_history_and_best_wb_per_piece_for_article(self):
        checked_now = datetime.fromisoformat("2026-12-19T12:10:00+07:00")
        # Все три — наборы, одиночного конкурента нет: сравниваем цену за штуку.
        for nm, name, qty in (("111111111", "Первый", 5), ("222222222", "Второй", 3), ("333333333", "Третий", 2)):
            wb.save_card(self.db, "A", f"https://www.wildberries.ru/catalog/{nm}/detail.aspx", name, qty)
        with self.assertRaises(ValueError): wb.record_price(self.db, "999999999", 10000)
        for bad in (0, -1, True, "100"):
            with self.subTest(price=bad), self.assertRaises(ValueError): wb.record_price(self.db, "111111111", bad)
        with self.assertRaises(ValueError): wb.record_price(self.db, "111111111", 10000, regular_kopecks=0)
        with self.assertRaises(ValueError): wb.record_price(self.db, "111111111", 10000, checked_at="not-a-date")
        with self.assertRaises(ValueError): wb.record_price(self.db, "111111111", 10000, checked_at="2026-12-19T12:00:00")
        wb.record_price(self.db, "111111111", 100000, checked_at="2026-12-19T12:00:00+07:00")
        wb.record_price(self.db, "222222222", 45000, checked_at="2026-12-19T12:01:00+07:00", comment="первый замер")
        wb.record_price(self.db, "222222222", 42000, regular_kopecks=52000, checked_at="2026-12-19T12:05:00+07:00", comment="после снижения")
        wb.record_price(self.db, "333333333", 30000, checked_at="2026-12-19T12:02:00+07:00")
        self.assertEqual(wb.competitors_by_article(self.db, now=checked_now)["A"], (140.0, "Второй", "https://www.wildberries.ru/catalog/222222222/detail.aspx", 3))
        self.assertEqual([r["price_kopecks"] for r in wb.history(self.db, "222222222")], [42000, 45000])
        self.assertEqual(wb.history(self.db, "222222222")[0]["comment"], "после снижения")
        # Более свежий замер третьего меняет победителя WB: 270 / 2 =135 ₽/шт.
        wb.record_price(self.db, "333333333", 27000, checked_at="2026-12-19T12:06:00+07:00")
        self.assertEqual(wb.competitors_by_article(self.db, now=checked_now)["A"][0], 135.0)
        # Более старое наблюдение, внесённое позже, не перекрывает свежее.
        wb.record_price(self.db, "333333333", 99999, checked_at="2026-12-19T11:00:00+07:00")
        self.assertEqual(wb.competitors_by_article(self.db, now=checked_now)["A"][0], 135.0)
        from ozon_app.price_ladder import build_ladder
        row = next(r for r in build_ladder(self.db, now=checked_now) if r.article == "A")
        self.assertEqual(row.wb_min, 135.0)
        self.assertEqual(row.wb_name, "Третий")
        self.assertTrue(row.wb_url.endswith("/catalog/333333333/detail.aspx"))

        # История остаётся доступной, но старую цену нельзя показывать как текущий минимум.
        stale_now = checked_now + timedelta(hours=25)
        self.assertEqual(wb.competitors_by_article(self.db, now=stale_now), {})
        stale_row = next(r for r in build_ladder(self.db, now=stale_now) if r.article == "A")
        self.assertIsNone(stale_row.wb_min)
        self.assertEqual(len(wb.history(self.db, "333333333")), 3)

    def test_price_history_orders_different_timezones_by_instant(self):
        wb.save_card(self.db, "A", "https://www.wildberries.ru/catalog/111111111/detail.aspx", "WB", 1)
        wb.record_price(self.db, "111111111", 10000, checked_at="2026-12-19T21:00:00+07:00")
        wb.record_price(self.db, "111111111", 11000, checked_at="2026-12-19T15:30:00+00:00")
        latest = wb.latest_prices(self.db)["111111111"]
        self.assertEqual(latest["price_kopecks"], 11000)
        self.assertEqual([r["price_kopecks"] for r in wb.history(self.db, "111111111")], [11000, 10000])
