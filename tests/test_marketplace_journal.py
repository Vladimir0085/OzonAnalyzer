import json
import tkinter as tk
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ozon_app import browser_prices, wb_prices
from ozon_app.database import Database
from ozon_app.marketplace_journal import OZON_API, OZON_CHROME, WB_CHROME, recent, record
from ozon_app.marketplace_journal_ui import MarketplaceJournal
from ozon_app.models import Product
from ozon_app.price_monitor_storage import save_snapshots
from ozon_app.price_upload import PriceChange, send_price_changes
from ozon_app.seller_prices import PriceSnapshot, PriceSyncResult, SellerConnectionError, SellerCredentials, SellerPriceClient
from ozon_app.seller_reports import REPORT_NAMES
from ozon_app.seller_sync import refresh_financial_reports, refresh_prices_and_orders
from ozon_app.service import AppService
from ozon_app.wb_auto import collect_wb_for_job
from ozon_app.wb_chrome import WbChromeQuote
from tests.test_browser_prices import CLIENT, URL, report
from tests.test_seller_sync import FIRST, SellerStub


class MarketplaceJournalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = AppService(Path(directory.name))
        self.db = self.service.db
        self.db.save_product(Product("A", "Товар"))
        self.db.save_product(Product("B", "Другой товар"))

    def test_ozon_partial_results_persist_and_duplicate_report_is_not_logged_twice(self):
        browser_prices.save_card(self.db, "A", URL, "own", "Наша карточка", 1)
        other = "444444444"
        browser_prices.save_card(self.db, "B", f"https://www.ozon.ru/product/test-{other}/",
                                 "competitor", "Конкурент", 1)
        job_id = browser_prices.queue_job(self.db, "Проверка")
        browser_prices.claim(self.db, CLIENT)
        response = report(job_id, title="Горшок")
        response.update(expected_count=2, processed_count=2)
        response["rows"].append({"product_id": other, "status": "not_found"})
        for _ in range(2):
            browser_prices.finish_job(self.db, job_id, CLIENT, response)
        reopened = Database(self.db.path)
        events = recent(reopened, OZON_CHROME)
        self.assertEqual([row["status"] for row in events], ["partial", "started", "started"])
        details = json.loads(events[0]["details"])
        self.assertTrue(any("Горшок" in row and "442,00" in row and "491,00" in row for row in details))
        self.assertTrue(any(other in row and "Товар не найден" in row for row in details))

    def test_wb_reports_failed_card_and_closes_only_its_chrome(self):
        for article, product_id in (("A", "123456789"), ("B", "987654321")):
            wb_prices.save_card(self.db, article, f"https://www.wildberries.ru/catalog/{product_id}/detail.aspx",
                                article, 1)
        def collect(nm_id, _url, process_id):
            self.assertEqual(process_id, 42)
            if nm_id == "987654321":
                raise ValueError("На карточке не найдена цена с Кошельком.")
            return WbChromeQuote(nm_id, "Горшок WB", "Москва", 34000, 35100, "2026-12-23T06:00:00+03:00")
        close = Mock(return_value=(True, "Chrome закрыт."))
        with patch("ozon_app.wb_auto.time.sleep"):
            collect_wb_for_job(self.db, {"id": "scheduled-test"}, collector=collect,
                               launcher=lambda _url: SimpleNamespace(pid=42), probe=lambda: {42, 420},
                               closer=close)
        close.assert_called_once_with(42)
        final = recent(self.db, WB_CHROME)[0]
        self.assertEqual(final["status"], "partial")
        self.assertIn("340,00", final["details"])
        self.assertIn("987654321: На карточке не найдена цена с Кошельком", final["details"])

    def test_seller_prices_orders_and_finance_have_separate_outcomes(self):
        account = SimpleNamespace(client_id="100")
        save_snapshots(self.db, account.client_id, (
            PriceSnapshot("seller", "2026-11-28T12:00:00Z", {"POT": 10000, "OLD": 9000}),
            PriceSnapshot("site", "2026-11-28T12:00:00Z", {"POT": 10000}),
        ))
        client = SellerStub()
        client.sync = lambda: PriceSyncResult((
            PriceSnapshot("seller", "2026-12-01T12:00:00Z", {"POT": 20000}),
            PriceSnapshot("site", "2026-12-01T12:00:00Z", {"POT": 10000}),
        ))
        refresh_prices_and_orders(self.service, account, FIRST, lambda _msg: None, client=client)
        with patch("ozon_app.seller_accrual_period.sleep"):
            refresh_financial_reports(self.service, account, FIRST, client=client, notify=lambda _msg: None)
        events = recent(self.db, OZON_API)
        prices = {row["operation"]: row for row in events}
        self.assertEqual(prices["Получение цен продавца"]["status"], "partial")
        self.assertIn("OLD: API не вернул цену", prices["Получение цен продавца"]["details"])
        self.assertEqual(prices["Получение цен на сайте"]["status"], "unknown")
        self.assertIn("ещё не подтвердил обновление", prices["Получение цен на сайте"]["details"])
        for scheme in ("orders_fbo", "orders_fbs"):
            check = next(row for row in events if row["operation"] == REPORT_NAMES[scheme] and
                         "01.12.2026" in row["summary"])
            self.assertEqual(check["status"], "empty")
        self.assertTrue(any(row["operation"] == REPORT_NAMES["accruals"] and row["status"] == "success" for row in events))
        self.assertNotIn("111-0001-1", str([dict(row) for row in events]))

    def test_upload_distinguishes_accepted_refused_and_unknown_without_network(self):
        changes = [PriceChange(article, "Горшок", 100, 120) for article in ("A", "B", "C")]
        client = Mock()
        client._post.return_value = {"result": [
            {"offer_id": "A", "updated": True},
            {"offer_id": "B", "updated": False, "errors": [{"message": "Цена ниже минимума"}]},
            {"offer_id": "EXTRA", "updated": True},
        ]}
        result = send_price_changes(client, changes, journal_db=self.db)
        self.assertEqual(result.updated, ["A"])
        event = recent(self.db, OZON_API)[0]
        self.assertEqual(event["status"], "partial")
        self.assertEqual(event["summary"], "Принято: 1. Отклонено: 1. Нет подтверждения: 1.")
        self.assertIn("Цена ниже минимума", event["details"])
        client._post.side_effect = SellerConnectionError("Соединение прервано.")
        with self.assertRaises(SellerConnectionError):
            send_price_changes(client, changes, journal_db=self.db)
        event = recent(self.db, OZON_API)[0]
        self.assertEqual(event["status"], "unknown")
        self.assertIn("перед повтором", event["summary"])

    def test_http_diagnostics_do_not_store_request_or_signed_download_url(self):
        client = SellerPriceClient(SellerCredentials("101", "secret-key"), journal_db=self.db)
        with patch.object(client, "_read", side_effect=[b'{"items":[]}', b"data"]):
            client._post("/v5/product/info/prices", {"cursor": "secret-cursor"})
            client._download("https://ozon.ru/download?signature=private-signature")
        self.assertEqual(recent(self.db, OZON_API), [])
        events = [dict(row) for row in recent(self.db, OZON_API, technical=True)]
        self.assertEqual(len(events), 2)
        for secret in ("secret-key", "secret-cursor", "private-signature"):
            self.assertNotIn(secret, str(events))

    def test_window_displays_saved_details_and_filters_by_source(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        record(self.db, WB_CHROME, "Проверка цен", "failed", "Цена не получена", ["Карточка отсутствует"])
        record(self.db, OZON_API, "Отчёт", "empty", "Заказов нет")
        dialog = MarketplaceJournal(root, self.db)
        dialog.source.set(WB_CHROME)
        dialog.reset()
        self.assertEqual(len(dialog.tree.get_children()), 1)
        self.assertIn("Карточка отсутствует", dialog.details.get("1.0", "end"))
