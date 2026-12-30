import json
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from ozon_app.marketplace_journal import OZON_API, recent
from ozon_app.order_files import status_group
from ozon_app.order_sync import SCHEMES, _save_range, order_plan, sync_orders
from ozon_app.seller_prices import SellerConnectionError, SellerCredentials, SellerPriceError
from ozon_app.seller_reports import REPORT_NAMES, SellerReportSnapshot, SellerReportsClient
from ozon_app.seller_sync import OzonSyncResult
from ozon_app.service import AppService
from tests.test_order_cohorts import contents, row


DAY = date(2026, 12, 30)
PREVIOUS = DAY - timedelta(days=1)
FBO, FBS = SCHEMES


def product(sku=1000, qty=2):
    return dict(sku=sku, quantity=qty, offer_id="POT",
                price={"amount": "225", "currency": "RUB"},
                selling_price={"amount": "200.05", "currency": "RUB"})


def posting(number="n1", status="delivering", sub="posting_in_pickup_point", **changes):
    return dict(posting_number=number, order_number="ord-" + number, status=status, substatus=sub,
                in_process_at="2026-12-29T21:00:00.417Z", products=[product()]) | changes


def page(*rows, cursor=""):
    return {"postings": list(rows), "has_next": bool(cursor), "cursor": cursor}


class PostingApiTests(unittest.TestCase):
    def setUp(self):
        self.api = SellerReportsClient(SellerCredentials("101", "test"))

    def test_real_response_format_two_pages_multiple_items_exact_moscow_day(self):
        for scheme, path in [(FBO, "/v3/posting/fbo/list"), (FBS, "/v4/posting/fbs/list")]:
            self.api._post = Mock(side_effect=[
                page(posting(products=[product(), product("2000")]), cursor="c1"),
                page(posting("n2", "cancelled", "posting_canceled")),
            ])
            lines = self.api.fetch_order_lines(scheme, DAY, DAY)
            first, second = self.api._post.call_args_list
            self.assertEqual(first.args[0], path)
            self.assertEqual(first.args[1]["filter"], {
                "since": "2026-12-29T21:00:00.000Z", "to": "2026-12-30T20:59:59.999Z"})
            self.assertEqual([x.args[1]["cursor"] for x in (first, second)], ["", "c1"])
            self.assertEqual([(r.posting, r.sku) for r in lines], [("n1", "1000"), ("n1", "2000"), ("n2", "1000")])
            self.assertEqual(lines[0].accepted, "2026-12-30 00:00:00+03:00")
            self.assertEqual((lines[0].paid, lines[0].currency, lines[0].tariff), (20005, "RUB", 45000))
            self.assertEqual((lines[1].status, status_group(lines[2].status)), ("Ожидает в ПВЗ", "cancelled"))

    def test_terminal_status_wins_over_substatus_and_transfer_is_not_delivery(self):
        self.api._post = Mock(return_value=page(
            posting(status="delivered", delivering_date="2026-12-30T12:00:00Z"),
            posting("n2", "awaiting_deliver", "posting_transferring_to_delivery"),
            posting("n3", sub="posting_on_way_to_city"), posting("n4", status="awaiting_packaging")))
        rows = self.api.fetch_order_lines(FBS, DAY, DAY)
        self.assertEqual([r.status for r in rows], ["Доставлен", "Ожидает отгрузки", "Доставляется", "Ожидает сборки"])
        self.assertEqual(rows[0].delivered, "")

    def test_never_expose_partial_or_invalid_data(self):
        for replies in [
            [{}], [{"postings": []}], [{"postings": [], "has_next": True}],
            [page(posting(), cursor="c"), page(posting("n2"), cursor="c")],
            [page(posting(), cursor="c"), page(posting())],
            [page(posting(), cursor="c"), page()],
            [page(posting(products=[]))], [page(posting(products=[product(), product()]))],
            [page(posting(status="new_status"))], [page(posting(in_process_at="2026-12-30T21:00:00Z"))],
            [page(posting(in_process_at="2026-12-30 12:00:00"))],
            [page(posting(products=[product(qty=0)]))], [page(posting(products=[product(qty=1.5)]))],
            [page(posting(products=[product(sku=None)]))],
            [page(posting(products=[product() | {"selling_price": {"amount": "NaN", "currency": "RUB"}}]))],
        ]:
            with self.subTest(replies=replies), self.assertRaises(SellerPriceError):
                self.api._post = Mock(side_effect=replies)
                self.api.fetch_order_lines(FBS, DAY, DAY)


class DirectSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "orders"
        self.db = AppService(Path(tmp.name)).db
        self.api = SellerReportsClient(SellerCredentials("101", "test"), journal_db=self.db)
        self.api.fetch_orders_period = Mock(side_effect=AssertionError("Unexpected CSV request"))
        with self.db.transaction() as con:
            for scheme in SCHEMES:
                for i in range((DAY - date(2026, 11, 1)).days):
                    day = date(2026, 11, 1) + timedelta(days=i)
                    con.execute("INSERT INTO ozon_order_days VALUES(?,?,?,?)", ("101", scheme, str(day), str(DAY)))

    def sync(self, cancelled=lambda: False):
        result = OzonSyncResult()
        with patch("ozon_app.seller_accrual_period.sleep"):
            sync_orders(self.db, self.folder, "101", self.api, DAY, lambda _: None, result, cancelled)
        return result

    def stored(self, scheme=FBO):
        with self.db.read() as con:
            return con.execute("SELECT * FROM ozon_order_lines WHERE client='101' AND scheme=? ORDER BY posting",
                               (scheme,)).fetchall()

    def events(self, scheme=FBO):
        return [dict(e) for e in recent(self.db, OZON_API) if e["operation"] == REPORT_NAMES[scheme]]

    def test_primary_is_api_manual_and_repeated_no_duplicates_or_cross_scheme_updates(self):
        with patch.object(self.api, "_read", side_effect=[
            json.dumps(p).encode() for p in (page(posting()), page(posting()), page(posting(status="delivered")), page())
        ]):
            self.assertFalse(self.sync().errors)
            # A missing known position on the second FBS read should use reserve, not erase the order.
            self.api.fetch_orders_period.side_effect = [SellerReportSnapshot(
                FBS, DAY, contents(row("n1", str(DAY), "Доставляется", qty=2)), 1)]
            self.assertFalse(self.sync().errors)
        self.api.fetch_orders_period.assert_called_once_with(FBS, DAY, DAY)
        self.assertEqual([r["status"] for r in self.stored()], ["Доставлен"])
        self.assertEqual([r["status"] for r in self.stored(FBS)], ["Ожидает в ПВЗ"])
        self.assertEqual(self.stored(FBS)[0]["accepted"], "2026-12-30 00:00:00+03:00")
        self.assertIn("изменений статуса — 1", self.events()[0]["summary"])
        self.assertIn("Прямой API", self.events()[0]["summary"])
        self.assertIn("нет ранее полученных", self.events(FBS)[0]["details"])
        self.assertIn("Резервный CSV", self.events(FBS)[0]["summary"])
        self.assertEqual(self.events(FBS)[0]["status"], "success")
        self.assertEqual(sum(e["technical"] for e in recent(self.db, technical=True)), 4)
        self.assertFalse((self.folder / "orders-by-month" / "2026-12" / "orders_fbo.csv").exists())

    def test_open_older_posting_refreshed_again_today_while_closed_day_not_needed(self):
        known = row("n1", str(PREVIOUS), "Доставляется", qty=2)
        known[3] = "2026-12-29 15:00:00+03:00"
        _save_range(self.db, self.folder, "101", FBO, PREVIOUS, PREVIOUS, DAY,
                    contents(known, scheme=FBO), lambda: False)
        self.api._post = Mock(side_effect=[
            page(posting(status="delivered", in_process_at="2026-12-29T12:00:00Z")), page()])
        self.assertFalse(self.sync().errors)
        self.assertEqual(self.api._post.call_args_list[0].args[1]["filter"]["since"], "2026-12-28T21:00:00.000Z")
        self.assertEqual(self.stored()[0]["is_open"], 0)
        self.assertEqual(order_plan(self.db, "101", FBO, DAY, PREVIOUS, direct=True), [(DAY, DAY)])
        self.assertEqual(self.events(FBS)[0]["status"], "empty")

    def test_delivery_and_money_survive_sparse_direct_reply(self):
        _save_range(self.db, self.folder, "101", FBO, DAY, DAY, DAY,
                    contents(row("n1", str(DAY), delivered="2026-12-30 14:00"), scheme=FBO), lambda: False)
        self.api._post = Mock(side_effect=[page(posting(status="delivered",
            products=[dict(sku=1000, offer_id="POT", quantity=1)])), page()])
        self.assertFalse(self.sync().errors)
        r = self.stored()[0]
        self.assertEqual((r["delivered"], r["paid"], r["currency"]), ("2026-12-30 14:00:00", 14010, "RUB"))

    def test_initial_reconciliation_of_recent_naive_times_only_once(self):
        _save_range(self.db, self.folder, "101", FBO, PREVIOUS, PREVIOUS, DAY,
                    contents(row("n1", str(PREVIOUS)), scheme=FBO), lambda: False)
        self.api._post = Mock(side_effect=[
            page(posting(status="delivered", in_process_at="2026-12-29T12:00:00Z")), page(), page(), page()])
        self.assertFalse(self.sync().errors)
        self.assertEqual(self.stored()[0]["accepted"], "2026-12-29 15:00:00+03:00")
        self.assertFalse(self.sync().errors)
        starts = [c.args[1]["filter"]["since"] for c in self.api._post.call_args_list if "fbo" in c.args[0]]
        self.assertEqual(starts, ["2026-11-30T21:00:00.000Z", "2026-12-29T21:00:00.000Z"])

    def test_broken_second_page_then_csv_saves_only_the_verified_file(self):
        self.api._post = Mock(side_effect=[page(posting(), cursor="c"), {"has_next": False}, page()])
        self.api.fetch_orders_period.side_effect = [SellerReportSnapshot(
            FBO, DAY, contents(row("n2", str(DAY)), scheme=FBO), 1)]
        self.assertFalse(self.sync().errors)
        self.assertEqual([r["posting"] for r in self.stored()], ["n2"])
        self.assertEqual([r["status"] for r in self.events()], ["success", "started"])
        self.assertIn("страница", self.events()[0]["details"])
        self.assertTrue(list(self.folder.rglob("*.csv")))

    def test_both_sources_fail_do_not_mark_day_checked_or_stop_other_scheme(self):
        self.api._post = Mock(side_effect=[SellerConnectionError("Нет связи")] * 3 + [page(posting("n3"))])
        self.api.fetch_orders_period.side_effect = SellerPriceError("Файл не получен")
        out = self.sync()
        self.assertEqual(len(out.errors), 1)
        self.assertEqual(self.events()[0]["status"], "failed")
        for reason in ("Нет связи", "Файл не получен"):
            self.assertIn(reason, self.events()[0]["details"])
        self.assertEqual(self.stored(FBS)[0]["posting"], "n3")
        with self.db.read() as con:
            self.assertIsNone(con.execute("SELECT checked_on FROM ozon_order_days WHERE day=? AND scheme=?",
                                          (str(DAY), FBO)).fetchone()[0])

    def test_cancel_between_pages_never_starts_csv_or_fbs(self):
        self.api._post = Mock(return_value=page(posting(), cursor="next"))
        self.sync(lambda: self.api._post.called)
        self.assertEqual(self.api._post.call_count, 1)
        self.assertFalse(self.stored())
        self.assertEqual([r["status"] for r in self.events()], ["cancelled"])
        self.assertFalse(self.events(FBS))

    def test_failed_save_rolls_back_orders_and_success_log_no_reserve(self):
        self.api._post = Mock(side_effect=[page(posting()), page()])
        with self.db.transaction() as con:
            con.execute("""CREATE TRIGGER cannot_log BEFORE INSERT ON marketplace_events
                         WHEN NEW.status='success' BEGIN SELECT RAISE(ABORT,'test'); END""")
        self.assertEqual(len(self.sync().errors), 1)
        self.assertEqual(self.stored(), [])
        self.assertEqual(self.events()[0]["status"], "failed")
