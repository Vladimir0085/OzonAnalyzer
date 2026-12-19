import tempfile
import threading
import unittest
from pathlib import Path

from ozon_app import browser_prices as prices
from ozon_app.database import Database
from ozon_app.models import Product
from ozon_app.price_update_notifications import (
    deliver_async, deliver_price_update_notification, success_notification,
)
from tests.test_browser_prices import CLIENT, report


def items_for(*roles):
    return [{"product_id": str(1000 + i), "mappings": [{"role": role} for role in row]}
            for i, row in enumerate(roles)]


class PriceUpdateNotificationTextTests(unittest.TestCase):
    def test_full_competitor_run_reports_success_and_exact_count(self):
        notice = success_notification(items_for(("competitor",), ("competitor",), ("competitor",)), 3)
        self.assertEqual(notice['title'], 'Цены конкурентов успешно обновлены')
        self.assertEqual(notice['message'], 'Подтверждено московских цен конкурентов: 3 из 3.')

    def test_single_targeted_checks_have_honest_one_card_wording(self):
        comp = success_notification(items_for(("competitor",)), 1)
        own = success_notification(items_for(("own",)), 1)
        self.assertEqual(comp, {'title': 'Цена конкурента подтверждена',
                                'message': 'Цена конкурента на Ozon подтверждена: 1 из 1.'})
        self.assertEqual(own, {'title': 'Наша карточка проверена',
                               'message': 'Наша цена на Ozon подтверждена: 1 из 1.'})

    def test_our_only_and_mixed_jobs_use_truthful_titles_and_counts(self):
        own = success_notification(items_for(("own",), ("own",)), 2)
        self.assertEqual(own['title'], 'Наши цены на Ozon успешно обновлены')
        self.assertIn('наших цен: 2 из 2', own['message'])
        mixed = success_notification(items_for(("competitor",), ("competitor",), ("own",)), 3)
        self.assertEqual(mixed['title'], 'Цены Ozon успешно обновлены')
        self.assertEqual(mixed['message'], 'Цены конкурентов и наших карточек подтверждены: 3 из 3.')
        # Одна и та же карточка может быть привязана и как наша, и как конкурентная.
        both = success_notification([{"product_id": "5", "mappings": [{"role": "own"}, {"role": "competitor"}]}], 1)
        self.assertIn('наших карточек', both['message'])

    def test_incomplete_or_empty_results_never_get_success_text(self):
        two = items_for(("competitor",), ("competitor",))
        self.assertIsNone(success_notification(two, 1))
        self.assertIsNone(success_notification(two, 3))
        self.assertIsNone(success_notification([], 0))
        self.assertIsNone(success_notification(None, 1))
        self.assertIsNone(success_notification(items_for(("unknown",)), 1))


class PriceUpdateNotificationDeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / 'store' / 'ozpriceanalyzer.sqlite3')
        self.db.save_products([Product(article='SKU', name='Горшок')], source='test')
        self.counter = 0

    def new_job(self, role='competitor'):
        self.counter += 1
        pid = str(9300000000 + self.counter)
        url = f'https://www.ozon.ru/product/notify-test-{pid}/'
        prices.save_card(self.db, 'SKU', url, role, f'Карточка {self.counter}', 1)
        job = prices.queue_job(self.db, 'Проверка', product_ids={pid})
        prices.claim(self.db, CLIENT)
        return job, pid, url

    def finish_data(self, job, pid, url, *, completed=True, run=None):
        data = report(job, product_id=pid, url=url, value=123, title='Проверенная карточка')
        data['run_id'] = run or ('a' * 31 + str(self.counter))
        data['completed'] = completed
        return data

    def test_only_successful_done_job_offers_notification_for_first_finish(self):
        job, pid, url = self.new_job('competitor')
        result = prices.finish_job(self.db, job, CLIENT, self.finish_data(job, pid, url))
        self.assertTrue(result['accepted'])
        self.assertEqual(result['notification']['title'], 'Цена конкурента подтверждена')
        self.assertEqual(result['notification']['message'], 'Цена конкурента на Ozon подтверждена: 1 из 1.')
        repeated = prices.finish_job(self.db, job, CLIENT, self.finish_data(job, pid, url))
        self.assertTrue(repeated['accepted'])
        self.assertIsNone(repeated.get('notification'))

        # Частичный результат (completed=False) и ошибка не дают успешного тоста.
        job2, pid2, url2 = self.new_job('competitor')
        partial = prices.finish_job(self.db, job2, CLIENT, self.finish_data(job2, pid2, url2, completed=False))
        self.assertIsNone(partial.get('notification'))
        self.assertNotEqual(prices.latest_job(self.db)['state'], 'done')
        job3, pid3, url3 = self.new_job('competitor')
        failed = prices.finish_job(self.db, job3, CLIENT, error='Нет связи с Chrome')
        self.assertIsNone(failed.get('notification'))
        self.assertEqual(prices.latest_job(self.db)['state'], 'failed')

    def test_delivery_once_per_job_survives_repeated_calls_and_is_recorded(self):
        job, pid, url = self.new_job()
        calls = []

        def sender(title, message):
            calls.append((title, message))
            return True

        self.assertTrue(deliver_price_update_notification(
            self.db, job, 'Цены конкурентов успешно обновлены', 'Подтверждено: 1 из 1.', notifier=sender, now=123))
        self.assertFalse(deliver_price_update_notification(
            self.db, job, 'Другой заголовок', 'Другой текст', notifier=sender, now=124))
        self.assertEqual(calls, [('Цены конкурентов успешно обновлены', 'Подтверждено: 1 из 1.')])
        with self.db.read() as con:
            row = con.execute('SELECT * FROM browser_price_notifications WHERE job_id=?', (job,)).fetchone()
        self.assertEqual((row['job_id'], row['notified_at'], row['delivered'], row['title']),
                         (job, 123, 1, 'Цены конкурентов успешно обновлены'))

    def test_failed_or_raising_notifier_is_not_marked_delivered_and_is_not_spammed(self):
        job, _, _ = self.new_job()
        calls = []

        def unavailable(*args):
            calls.append(args)
            return False

        self.assertFalse(deliver_price_update_notification(self.db, job, 'T', 'M', notifier=unavailable))
        self.assertFalse(deliver_price_update_notification(self.db, job, 'T', 'M', notifier=unavailable))
        self.assertEqual(len(calls), 1)
        with self.db.read() as con:
            self.assertEqual(con.execute('SELECT delivered FROM browser_price_notifications WHERE job_id=?', (job,)).fetchone()[0], 0)
        job2, _, _ = self.new_job()
        self.assertFalse(deliver_price_update_notification(self.db, job2, 'T', 'M', notifier=lambda *_: 1 / 0))
        # Исключение не уходит в поток/HTTP; отметка осталась «не доставлено».
        with self.db.read() as con:
            self.assertEqual(con.execute('SELECT delivered FROM browser_price_notifications WHERE job_id=?', (job2,)).fetchone()[0], 0)
        job3, _, _ = self.new_job()
        self.assertFalse(deliver_price_update_notification(self.db, job3, 'T', 'M', notifier=lambda *_: 1 / 0))

    def test_async_delivery_returns_immediately_then_records_success(self):
        job, _, _ = self.new_job()
        calls = []

        def sender(title, message):
            calls.append((title, message))
            return True

        thread = deliver_async(self.db, job, 'Цены конкурентов успешно обновлены', 'Подтверждено: 1 из 1.', notifier=sender)
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), 1)
        with self.db.read() as con:
            self.assertEqual(con.execute('SELECT delivered FROM browser_price_notifications WHERE job_id=?', (job,)).fetchone()[0], 1)
        self.assertFalse(deliver_price_update_notification(self.db, job, 'T', 'M', notifier=sender))
        self.assertEqual(len(calls), 1)
