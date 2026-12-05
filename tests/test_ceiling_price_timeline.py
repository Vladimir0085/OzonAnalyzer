import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from ozon_app.ceiling_price_timeline import ozon_price_timeline, report_price_end
from ozon_app.database import Database
from ozon_app.price_monitor_storage import save_snapshots, timeline_observations
from ozon_app.seller_prices import SELLER_PRICE, SITE_PRICE, PriceSnapshot


class CeilingPriceTimelineTests(unittest.TestCase):
    def test_api_continues_reports_per_article_and_keeps_actual_check_times(self):
        with TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")

            def save(client, kind, day, hour, prices):
                local = datetime(2026, 12, day, hour).astimezone()
                stamp = local.astimezone(timezone.utc).isoformat()
                save_snapshots(db, client, (PriceSnapshot(kind, stamp, prices),))

            save("43", SELLER_PRICE, 1, 9, {"pot": 17400})
            save("42", SELLER_PRICE, 5, 9, {"POT": 22000})
            save("42", SITE_PRICE, 5, 10, {"POT": 20000})
            save("42", SELLER_PRICE, 5, 14, {"POT": 23000})
            save("42", SELLER_PRICE, 6, 11, {"POT": 23000, "second": 13500})
            save("42", SITE_PRICE, 7, 10, {"POT": 19500})
            cutoff, timeline = ozon_price_timeline(timeline_observations(db, "42"))

        self.assertEqual(cutoff, {"pot": date(2026, 12, 5), "second": date(2026, 12, 6)})
        self.assertEqual(report_price_end("2026-12-01", "2026-12-07", cutoff["pot"]), "2026-12-04")
        self.assertIsNone(report_price_end("2026-12-05", "2026-12-07", cutoff["pot"]))
        self.assertEqual(report_price_end("2026-11-01", "2026-11-30", cutoff["pot"]), "2026-11-30")
        self.assertEqual(report_price_end("2026-12-01", "2026-12-07", cutoff.get("old")), "2026-12-07")

        first, changed, rechecked, site_changed = [row for row in timeline if row.article == "POT"]
        self.assertEqual((first.seller.price, first.site.price), (22000, 20000))
        self.assertEqual((changed.seller.price, changed.site.price), (23000, 20000))
        self.assertEqual(changed.site.checked_at, first.site.checked_at)
        self.assertEqual((rechecked.seller.price, rechecked.seller.checked_at.day), (23000, 6))
        self.assertEqual((site_changed.seller.checked_at.day, site_changed.site.price), (6, 19500))
        self.assertEqual(site_changed.site.checked_at.day, 7)
