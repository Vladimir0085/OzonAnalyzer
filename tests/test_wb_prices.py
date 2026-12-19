import tempfile
import unittest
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
