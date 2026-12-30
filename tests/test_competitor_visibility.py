from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from ozon_app import browser_prices as prices
from ozon_app import wb_prices as wb
from ozon_app.competitor_checks import HIDDEN_PRICES_SETTING, hidden_prices_enabled
from ozon_app.competitor_visibility import (
    REPORT_INCLUDED_SETTING,
    manual_included,
    ozon_selections,
    set_manual_included,
    wb_selections,
)
from ozon_app.models import Product
from ozon_app.price_ladder import build_ladder
from ozon_app.service import AppService
from tests.test_browser_prices import report


class CompetitorVisibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = AppService(Path(temporary.name) / "store").db
        self.db.save_products([
            Product("SKU", "Наш товар", category="Категория"),
            Product("SECOND", "Другой товар", category="Категория"),
        ], source="test")

    def _ozon(self, article, pid, qty, rub, name):
        url = f"https://www.ozon.ru/product/variant-{pid}/"
        prices.save_card(self.db, article, url, "competitor", name, qty)
        data = report("manual", product_id=pid, url=url, value=rub, title=name)
        data["run_id"] = str(int(pid)).zfill(32)[-32:]
        prices.import_manual(self.db, data)

    def test_ozon_single_with_price_hides_only_same_article_and_can_be_overridden(self):
        self._ozon("SKU", "111111111", 1, 500, "Одиночный Ozon")
        self._ozon("SKU", "222222222", 2, 300, "Набор Ozon")
        self._ozon("SECOND", "333333333", 2, 200, "Набор без одиночного")
        selection = ozon_selections(self.db)["SKU"]
        self.assertEqual([c["product_id"] for c in selection.active], ["111111111"])
        self.assertEqual([c["product_id"] for c in selection.hidden], ["222222222"])
        self.assertEqual([c["product_id"] for c in selection.auto_hidden], ["222222222"])
        self.assertEqual(selection.manually_included, ())
        other = ozon_selections(self.db)["SECOND"]
        self.assertEqual([c["product_id"] for c in other.active], ["333333333"])
        self.assertEqual(other.hidden, ())
        # Минимум Ozon: только одиночный 500 ₽, а не набор 300/2=150 ₽.
        sku_row = next(r for r in build_ladder(self.db) if r.article == "SKU")
        self.assertEqual(sku_row.competitor_min, 500.0)
        self.assertEqual(sku_row.pack_qty, 1)
        # Ручная галочка возвращает конкретный набор в отчёт и расчёт.
        set_manual_included(self.db, "ozon", "SKU", "222222222", True)
        selection = ozon_selections(self.db)["SKU"]
        self.assertEqual({c["product_id"] for c in selection.active}, {"111111111", "222222222"})
        self.assertEqual([c["product_id"] for c in selection.manually_included], ["222222222"])
        self.assertEqual(selection.hidden, ())
        sku_row = next(r for r in build_ladder(self.db) if r.article == "SKU")
        self.assertEqual(sku_row.competitor_min, 150.0)
        self.assertEqual(sku_row.pack_qty, 2)
        # Снятие галочки снова скрывает набор.
        set_manual_included(self.db, "ozon", "SKU", "222222222", False)
        selection = ozon_selections(self.db)["SKU"]
        self.assertEqual([c["product_id"] for c in selection.active], ["111111111"])
        self.assertEqual([c["product_id"] for c in selection.hidden], ["222222222"])
        self.assertEqual(next(r for r in build_ladder(self.db) if r.article == "SKU").competitor_min, 500.0)

    def test_ozon_single_error_does_not_hide_multipacks(self):
        self._ozon("SKU", "111111111", 1, 500, "Одиночный Ozon")
        self._ozon("SKU", "222222222", 2, 300, "Набор Ozon")
        with self.db.transaction() as con:
            con.execute(
                "INSERT OR REPLACE INTO browser_price_card_checks(product_id,state,message,updated,job_id) "
                "VALUES('111111111','error','Цена не подтверждена',123,'')"
            )
        selection = ozon_selections(self.db)["SKU"]
        self.assertEqual({c["product_id"] for c in selection.active}, {"111111111", "222222222"})
        self.assertEqual(selection.hidden, ())
        self.assertEqual(next(r for r in build_ladder(self.db) if r.article == "SKU").competitor_min, 150.0)

    def test_wb_rule_is_separate_fresh_and_manual_checkbox_override_changes_minimum(self):
        now = datetime.fromisoformat("2026-12-27T15:00:00+07:00")
        single = wb.save_card(self.db, "SKU", "https://www.wildberries.ru/catalog/111111111/detail.aspx", "Одиночный WB", 1)
        multi = wb.save_card(self.db, "SKU", "https://www.wildberries.ru/catalog/222222222/detail.aspx", "Набор WB", 2)
        wb.record_price(self.db, single, 30000, checked_at=(now - timedelta(minutes=5)).isoformat())
        wb.record_price(self.db, multi, 45000, checked_at=(now - timedelta(minutes=5)).isoformat())
        # Одиночный Ozon не влияет на WB и наоборот.
        self._ozon("SKU", "333333333", 1, 400, "Ozon одиночный")
        selection = wb_selections(self.db, now=now)["SKU"]
        self.assertEqual([c["nm_id"] for c in selection.active], [single])
        self.assertEqual([c["nm_id"] for c in selection.hidden], [multi])
        self.assertEqual(wb.competitors_by_article(self.db, now=now)["SKU"][0], 300.0)
        set_manual_included(self.db, "wb", "SKU", multi, True)
        selection = wb_selections(self.db, now=now)["SKU"]
        self.assertEqual({c["nm_id"] for c in selection.active}, {single, multi})
        self.assertEqual(wb.competitors_by_article(self.db, now=now)["SKU"][0], 225.0)
        self.assertEqual(next(r for r in build_ladder(self.db, now=now) if r.article == "SKU").wb_min, 225.0)
        # Если одиночная цена устарела, правило не скрывает наборы.
        later = now + timedelta(hours=25)
        selection = wb_selections(self.db, now=later)["SKU"]
        self.assertEqual(selection.hidden, ())
        self.assertEqual({c["nm_id"] for c in selection.active}, {single, multi})
        self.assertEqual(wb.competitors_by_article(self.db, now=later), {})

    def test_manual_choice_persists_and_is_scoped_to_article_and_platform(self):
        set_manual_included(self.db, "ozon", "SKU", "222222222", True)
        self.assertEqual(manual_included(self.db), {"ozon:SKU:222222222"})
        self.assertIn("ozon:SKU:222222222", self.db.get_setting(REPORT_INCLUDED_SETTING))
        reopened = AppService(Path(self.db.path).parent.parent / "store").db
        self.assertEqual(manual_included(reopened), {"ozon:SKU:222222222"})
        self.assertNotIn("wb:SKU:222222222", manual_included(self.db))
        self.assertNotIn("ozon:SECOND:222222222", manual_included(self.db))

    def test_hidden_prices_setting_defaults_off_and_controls_ozon_job_queue(self):
        import json

        def queued_ids(job_id):
            with self.db.read() as con:
                items = con.execute("SELECT items FROM browser_price_jobs WHERE id=?", (job_id,)).fetchone()["items"]
            return {it["product_id"] for it in json.loads(items)}

        self._ozon("SKU", "111111111", 1, 500, "Одиночный Ozon")
        self._ozon("SKU", "222222222", 2, 300, "Набор Ozon")
        self.assertFalse(hidden_prices_enabled(self.db))
        self.assertEqual(self.db.get_setting(HIDDEN_PRICES_SETTING, ""), "")
        job = prices.queue_job(self.db, "Ручная проверка")
        self.assertEqual(queued_ids(job), {"111111111"})
        prices.cancel_pending(self.db)
        # Явно добавленный в отчёт набор уже активен и собирается при выключенной настройке.
        set_manual_included(self.db, "ozon", "SKU", "222222222", True)
        job = prices.queue_job(self.db, "Ручная проверка")
        self.assertEqual(queued_ids(job), {"111111111", "222222222"})
        prices.cancel_pending(self.db)
        set_manual_included(self.db, "ozon", "SKU", "222222222", False)
        # Галочка настроек включает получение цен всех скрытых наборов.
        self.db.set_setting(HIDDEN_PRICES_SETTING, "1")
        self.assertTrue(hidden_prices_enabled(self.db))
        job = prices.queue_job(self.db, "Ручная проверка")
        self.assertEqual(queued_ids(job), {"111111111", "222222222"})

    def test_hidden_prices_setting_controls_wb_collection_queue(self):
        now = datetime.fromisoformat("2026-12-27T15:00:00+07:00")
        single = wb.save_card(self.db, "SKU", "https://www.wildberries.ru/catalog/111111111/detail.aspx", "Одиночный WB", 1)
        multi = wb.save_card(self.db, "SKU", "https://www.wildberries.ru/catalog/222222222/detail.aspx", "Набор WB", 2)
        wb.record_price(self.db, single, 30000, checked_at=(now - timedelta(minutes=5)).isoformat())
        wb.record_price(self.db, multi, 45000, checked_at=(now - timedelta(minutes=5)).isoformat())
        self.assertEqual({str(c["nm_id"]) for c in wb.cards_for_collection(self.db, now=now)}, {single})
        self.db.set_setting(HIDDEN_PRICES_SETTING, "1")
        self.assertEqual({str(c["nm_id"]) for c in wb.cards_for_collection(self.db, now=now)}, {single, multi})
        self.db.set_setting(HIDDEN_PRICES_SETTING, "0")
        set_manual_included(self.db, "wb", "SKU", multi, True)
        self.assertEqual({str(c["nm_id"]) for c in wb.cards_for_collection(self.db, now=now)}, {single, multi})


if __name__ == "__main__":
    unittest.main()
