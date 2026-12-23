import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ozon_app import browser_prices as prices
from ozon_app import wb_prices as wb
from ozon_app.models import Product
from ozon_app.service import AppService
from ozon_app.wb_auto import auto_wb_after_ozon
from ozon_app.wb_chrome import WbChromeQuote


class WbAutoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = AppService(Path(tmp.name) / 'data').db
        self.db.set_setting(prices.ENABLED, '1')
        self.db.save_product(Product(article='A', name='Горшок'))
        prices.save_card(self.db, 'A', 'https://www.ozon.ru/product/test-333333333/', 'competitor', 'Конкурент', 1)
        wb.save_card(self.db, 'A', 'https://www.wildberries.ru/catalog/123456789/detail.aspx', 'Горшок WB', 2)
        self.job = prices.queue_job(self.db, 'По расписанию', automatic=True, now=100)
        self.assertTrue(self.job)
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=200,message='39 из 39' WHERE id=?", (self.job,))

    def quote(self, nm, url, process_id=None):
        assert process_id == 4321
        return WbChromeQuote(nm, 'Горшок WB', 'Москва', 34000, 35100, '2026-12-22T20:00:00+07:00')

    def test_wb_uses_own_profile_then_closes_only_its_process(self):
        events = []
        def launch(url):
            events.append(('launch', url)); return SimpleNamespace(pid=4321, poll=lambda: None)
        def collect(nm, url, process_id=None):
            events.append(('collect', nm, process_id)); return self.quote(nm, url, process_id)
        def close(pid):
            events.append(('close', pid)); return True, 'закрыт мягко'
        result = auto_wb_after_ozon(self.db, collector=collect, launcher=launch,
                                    probe=lambda: {4321, 777}, closer=close)
        self.assertEqual(result['state'], 'done'); self.assertEqual(result['saved'], 1)
        self.assertEqual(result['closed'], 'закрыт мягко')
        self.assertEqual(events[0], ('launch', 'about:blank'))
        self.assertEqual(events[1][0:2], ('collect', '123456789'))
        self.assertEqual(events[1][2], 4321)
        self.assertIn(('close', 4321), events)
        self.assertNotIn(('close', 777), events)  # обычный Chrome пользователя не тронут
        with self.db.read() as con:
            row = con.execute('SELECT price_kopecks,regular_kopecks,source FROM wb_price_observations').fetchone()
            self.assertEqual((row['price_kopecks'], row['regular_kopecks'], row['source']), (34000, 35100, 'Chrome WB'))
        # one completed run per Ozon job, not every worker tick
        self.assertIsNone(auto_wb_after_ozon(self.db, collector=self.quote, probe=lambda: {777}))

    def test_transient_uia_error_is_retried_then_saved(self):
        calls = []
        def collect(nm, url, process_id=None):
            calls.append(nm)
            if len(calls) < 2: raise TimeoutError(None)
            return self.quote(nm, url, process_id)
        result = auto_wb_after_ozon(self.db, collector=collect,
                                    launcher=lambda url: SimpleNamespace(pid=4321, poll=lambda: None),
                                    probe=lambda: {4321}, closer=lambda pid: (True, 'закрыт'))
        self.assertEqual(result['state'], 'done'); self.assertEqual(result['saved'], 1)
        self.assertEqual(len(calls), 2)


if __name__ == '__main__':
    unittest.main()
