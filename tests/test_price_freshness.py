from datetime import date, datetime
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ozon_app import browser_prices as prices
from ozon_app.demand_schedule import Plan, bind, write_json
from ozon_app.demand_worker import refresh_manual, tick
from ozon_app.models import Product
from ozon_app.price_freshness import (
    MAX_DIFFERENCE_SECONDS, begin_cycle, cycle_summary, finish_cycle, latest_summary,
)
from ozon_app.seller_prices import SellerCredentials
from ozon_app.seller_sync import OzonSyncResult, refresh_prices_and_orders
from ozon_app.service import AppService
from ozon_app import windows_schedule
from tests.test_seller_sync import SellerStub


class PriceFreshnessSummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.db = AppService(self.temp / 'store').db
        self.db.save_products([Product(article='SKU', name='Горшок')], source='test')
        prices.save_card(self.db, 'SKU', 'https://www.ozon.ru/product/freshness-111111111/', 'competitor', 'Конкурент', 1)

    def set_job(self, job, state, updated):
        with self.db.transaction() as con:
            con.execute('UPDATE browser_price_jobs SET state=?,updated=? WHERE id=?', (state, updated, job))

    def test_pending_running_then_done_with_exact_60_minute_boundary(self):
        job = prices.queue_job(self.db, 'Проверка', now=100)
        cycle = begin_cycle(self.db, '101', 'Проверка по расписанию', job, now=100)
        finish_cycle(self.db, cycle, own_prices_at=1000, finished_at=1001)
        summary = cycle_summary(self.db, cycle)
        self.assertTrue(summary.warning)
        self.assertEqual(summary.job_state, 'pending')
        self.assertIsNone(summary.difference_seconds)
        self.assertIn('ещё не завершена', summary.text)

        self.set_job(job, 'running', 1002)
        self.assertTrue(cycle_summary(self.db, cycle).warning)
        self.set_job(job, 'done', 1000 + 240)
        summary = cycle_summary(self.db, cycle)
        self.assertFalse(summary.warning)
        self.assertEqual(summary.difference_seconds, 240)
        self.assertEqual(summary.text, 'Разница между нашими и конкурентными ценами: 4,0 мин.')

        # Ровно 60 минут — ещё в цели; 60 мин 1 сек — уже предупреждение.
        self.set_job(job, 'done', 1000 + MAX_DIFFERENCE_SECONDS)
        summary = cycle_summary(self.db, cycle)
        self.assertFalse(summary.warning)
        self.assertIn('60,0 мин.', summary.text)
        self.assertNotIn('больше 60', summary.text)
        self.set_job(job, 'done', 1000 + MAX_DIFFERENCE_SECONDS + 1)
        summary = cycle_summary(self.db, cycle)
        self.assertTrue(summary.warning)
        self.assertIn('60,1 мин.', summary.text)
        self.assertIn('больше 60 минут', summary.text)

    def test_partial_failed_missing_own_or_unlinked_are_explained_without_false_success(self):
        job = prices.queue_job(self.db, 'Проверка', now=100)
        cycle = begin_cycle(self.db, '101', 'Тест', job, now=100)
        finish_cycle(self.db, cycle, own_prices_at=1000, finished_at=1001)
        for state, word in (('partial', 'неполная'), ('failed', 'ошибка')):
            self.set_job(job, state, 1000 + 100)
            summary = cycle_summary(self.db, cycle)
            self.assertTrue(summary.warning)
            self.assertIn(word, summary.text)
            self.assertNotIn('Разница между', summary.text)

        self.set_job(job, 'done', 1000 + 100)
        no_own = begin_cycle(self.db, '101', 'Ошибка наших цен', job, now=2000)
        finish_cycle(self.db, no_own, own_prices_at=None, finished_at=2001)
        summary = cycle_summary(self.db, no_own)
        self.assertTrue(summary.warning)
        self.assertIsNone(summary.difference_seconds)
        self.assertIn('наши цены не обновились', summary.text)

        pending_job = prices.queue_job(self.db, 'Повтор после ошибки', now=2500)
        failed_own_pending = begin_cycle(self.db, '101', 'Ошибка цен при идущем Chrome', pending_job, now=2500)
        finish_cycle(self.db, failed_own_pending, own_prices_at=None, finished_at=2501)
        summary = cycle_summary(self.db, failed_own_pending)
        self.assertTrue(summary.warning)
        self.assertIn('наши цены не обновились', summary.text)
        self.assertIn('ещё не завершена', summary.text)
        self.assertNotIn('после обновления наших цен', summary.text)

        unlinked = begin_cycle(self.db, '101', 'Автосбор отключён', None, now=3000)
        finish_cycle(self.db, unlinked, own_prices_at=3000, finished_at=3001)
        summary = cycle_summary(self.db, unlinked)
        self.assertFalse(summary.warning)
        self.assertIn('задание Chrome не создано', summary.text)

    def test_latest_is_scoped_to_account_and_still_running_cycle_is_not_final(self):
        job = prices.queue_job(self.db, 'Проверка', now=100)
        first = begin_cycle(self.db, '101', 'Первый', job, now=100)
        finish_cycle(self.db, first, own_prices_at=1000, finished_at=1001)
        self.assertIsNone(latest_summary(self.db, '202'))
        active = begin_cycle(self.db, '101', 'Идёт обновление', None, now=2000)
        summary = latest_summary(self.db, '101')
        self.assertEqual(summary.cycle_id, active)
        self.assertFalse(summary.warning)
        self.assertIn('обход Chrome ещё не запускался', summary.text)
        # Для другого кабинета создана своя независимая запись.
        other = begin_cycle(self.db, '202', 'Другой кабинет', None, now=2100)
        finish_cycle(self.db, other, own_prices_at=None, finished_at=2200)
        self.assertEqual(latest_summary(self.db, '101').cycle_id, active)
        self.assertEqual(latest_summary(self.db, '202').cycle_id, other)

    def test_seller_price_refresh_sets_observation_timestamp_for_comparison(self):
        service = AppService(self.temp / 'sync-store')
        service.db.save_products([Product(article='POT', name='Горшок')], source='test')
        credentials = SimpleNamespace(client_id='100')
        with patch('ozon_app.seller_sync.sync_orders') as orders:
            result = refresh_prices_and_orders(service, credentials, date(2026, 12, 1), lambda _msg: None,
                                               client=SellerStub())
        orders.assert_called_once()
        self.assertFalse(result.errors)
        expected = datetime.fromisoformat('2026-12-02T12:00:00+00:00').timestamp()
        self.assertEqual(result.our_prices_at, expected)

    def test_worker_links_cycle_to_one_browser_job_and_reuses_it_on_repeat(self):
        home = self.temp / 'timer'
        service = AppService(self.temp / 'worker-store')
        service.db.set_setting(prices.ENABLED, '1')
        service.db.save_products([Product(article='SKU', name='Горшок')], source='test')
        prices.save_card(service.db, 'SKU', 'https://www.ozon.ru/product/freshness-worker-222222222/',
                         'competitor', 'Конкурент', 1)
        creds = SellerCredentials('101', 'test-key')
        stamp = time.time()
        profile = bind(Plan(minutes=180), '101', service.paths['root'], windows_schedule.command_id(), now=stamp)
        write_json(home / 'schedule.json', profile)
        own_at = stamp - 10
        with patch('ozon_app.api_key_expiry.notify_windows', return_value=True):
            tick(home, background=True, credentials=creds, service=service, session='logged-in',
                 clock=lambda: stamp, refresh=lambda *a, **k: OzonSyncResult(our_prices_at=own_at))
        with service.db.read() as con:
            jobs_first = con.execute('SELECT id,state FROM browser_price_jobs').fetchall()
            cycles_first = con.execute('SELECT * FROM price_sync_cycles').fetchall()
        self.assertEqual(len(jobs_first), 1)
        self.assertEqual(jobs_first[0]['state'], 'pending')
        self.assertEqual(len(cycles_first), 1)
        self.assertEqual(cycles_first[0]['job_id'], jobs_first[0]['id'])
        self.assertEqual(cycles_first[0]['own_prices_at'], own_at)
        self.assertEqual(cycles_first[0]['finished_at'], stamp)
        summary = latest_summary(service.db, '101')
        self.assertTrue(summary.warning)
        self.assertIn('ещё не завершена', summary.text)

        # Ручной повтор, пока задание ещё pending: нового задания не появляется,
        # оба цикла ссылаются на тот же Chrome job — очередь задержек не копится.
        latest_own = stamp + 20
        with patch('ozon_app.seller_sync.refresh_prices_and_orders',
                   return_value=OzonSyncResult(our_prices_at=latest_own)), \
                patch('ozon_app.demand_worker.time.time', return_value=stamp + 25):
            refresh_manual(home, service, creds, date(2026, 12, 18), lambda _msg: None,
                           cancelled=lambda: False, prices_ready=lambda _s: None)
        with service.db.read() as con:
            jobs_after = con.execute('SELECT id,state FROM browser_price_jobs').fetchall()
            cycles_after = con.execute('SELECT * FROM price_sync_cycles ORDER BY id').fetchall()
        self.assertEqual(len(jobs_after), 1)
        self.assertEqual(len(cycles_after), 2)
        self.assertEqual({row['job_id'] for row in cycles_after}, {jobs_after[0]['id']})
        self.assertEqual(latest_summary(service.db, '101').own_prices_at, latest_own)
        self.assertTrue(latest_summary(service.db, '101').warning)

    def test_failed_own_prices_do_not_start_chrome_and_have_no_false_difference(self):
        home = self.temp / 'timer-sequential'
        service = AppService(self.temp / 'worker-sequential')
        service.db.set_setting(prices.ENABLED, '1')
        service.db.save_products([Product(article='SKU', name='Горшок')], source='test')
        prices.save_card(service.db, 'SKU', 'https://www.ozon.ru/product/sequential-333333333/',
                         'competitor', 'Конкурент', 1)
        creds = SellerCredentials('101', 'test-key')
        stamp = time.time()
        write_json(home / 'schedule.json',
                   bind(Plan(minutes=180), '101', service.paths['root'], windows_schedule.command_id(), now=stamp))
        with patch('ozon_app.api_key_expiry.notify_windows', return_value=True):
            tick(home, background=True, credentials=creds, service=service, session='logged-in',
                 clock=lambda: stamp, refresh=lambda *a, **k: OzonSyncResult(errors=['HTTP timeout']))
        with service.db.read() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM browser_price_jobs').fetchone()[0], 0)
            cycle = con.execute('SELECT * FROM price_sync_cycles').fetchone()
        self.assertIsNone(cycle['job_id'])
        self.assertIsNone(cycle['own_prices_at'])
        summary = latest_summary(service.db, '101')
        self.assertTrue(summary.warning)
        self.assertIn('наши цены через Ozon Seller API не обновились', summary.text)
        self.assertIn('Chrome не запускался', summary.text)
        self.assertNotIn('Разница между', summary.text)

        # После успешного получения наших цен Chrome ставится и привязывается.
        recovered_at = stamp + 300
        with patch('ozon_app.api_key_expiry.notify_windows', return_value=True):
            tick(home, background=True, credentials=creds, service=service, session='logged-in',
                 clock=lambda: recovered_at,
                 refresh=lambda *a, **k: OzonSyncResult(our_prices_at=recovered_at - 1))
        with service.db.read() as con:
            jobs = con.execute('SELECT id,state FROM browser_price_jobs').fetchall()
            latest = con.execute('SELECT * FROM price_sync_cycles ORDER BY id DESC LIMIT 1').fetchone()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['state'], 'pending')
        self.assertEqual(latest['job_id'], jobs[0]['id'])
        self.assertEqual(latest['own_prices_at'], recovered_at - 1)
