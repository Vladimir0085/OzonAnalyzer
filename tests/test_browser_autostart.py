import tempfile
import unittest
from pathlib import Path

from ozon_app import browser_prices as prices
from ozon_app.browser_autostart import LAUNCH_RETRY_SECONDS, close_finished_chrome, launch_pending_chrome
from ozon_app.chrome_links import ChromeLinkError
from ozon_app.models import Product
from ozon_app.service import AppService


class BrowserAutostartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db = AppService(Path(tmp.name) / 'store').db
        self.db.set_setting(prices.ENABLED, '1')
        self.db.save_product(Product(article='A', name='Горшок'), source='test')
        self.url = 'https://www.ozon.ru/product/test-333333333/'
        prices.save_card(self.db, 'A', self.url, 'competitor', 'Конкурент', 1)

    def test_pending_job_opens_chrome_once_then_cools_down(self):
        job = prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        calls = []
        def launcher(url):
            calls.append(url); return object()
        self.assertEqual(launch_pending_chrome(self.db, now=100, launcher=launcher), 'started')
        self.assertEqual(calls, [self.url])
        self.assertEqual(launch_pending_chrome(self.db, now=101, launcher=launcher), 'cooldown')
        self.assertEqual(len(calls), 1)
        self.assertEqual(launch_pending_chrome(self.db, now=100 + LAUNCH_RETRY_SECONDS, launcher=launcher), 'started')
        self.assertEqual(len(calls), 2)
        prices.claim(self.db, 'c' * 32, now=200)
        self.assertEqual(launch_pending_chrome(self.db, now=1000, launcher=launcher), 'none')
        self.assertEqual(len(calls), 2)

    def test_launch_error_is_recorded_and_retried_after_cooldown(self):
        prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        def bad(_url): raise ChromeLinkError('Google Chrome не найден.')
        self.assertEqual(launch_pending_chrome(self.db, now=100, launcher=bad), 'error')
        with self.db.read() as con:
            row = con.execute('SELECT outcome,detail FROM browser_price_launches').fetchone()
        self.assertEqual(row['outcome'], 'error'); self.assertIn('не найден', row['detail'])
        calls = []
        self.assertEqual(launch_pending_chrome(self.db, now=100 + LAUNCH_RETRY_SECONDS, launcher=lambda u: calls.append(u) or object()), 'started')
        self.assertEqual(len(calls), 1)

    def test_recent_done_job_is_reused_instead_of_second_chrome_check(self):
        first = prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=?,message=? WHERE id=?",
                        (1100, 'Подтверждённых московских цен: 1 из 1.', first))
        # Повтор API в пределах часа получает тот же уже успешно проверенный job:
        # новое уведомление и новый обход Chrome не создаются.
        again = prices.queue_job(self.db, 'Повтор после ошибки', automatic=True, now=1200, prices_at=1050)
        self.assertEqual(again, first)
        with self.db.read() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM browser_price_jobs').fetchone()[0], 1)
        # После допустимого часа расхождение уже большое — нужна новая проверка.
        new = prices.queue_job(self.db, 'Повтор после ошибки', automatic=True, now=5000, prices_at=5000)
        self.assertNotEqual(new, first)
        # Ручной запрос не подменяется старым завершённым заданием.
        prices.cancel_pending(self.db)
        manual = prices.queue_job(self.db, 'Ручная проверка', automatic=False, now=5100)
        self.assertNotEqual(manual, new); self.assertNotEqual(manual, first)

    def test_new_card_or_incomplete_done_job_is_not_covered_by_old_result(self):
        first = prices.queue_job(self.db, 'Проверка', automatic=True, now=100, prices_at=100)
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=1100 WHERE id=?", (first,))
        prices.save_card(self.db, 'A', 'https://www.ozon.ru/product/test-444444444/', 'competitor', 'Новый', 1)
        new = prices.queue_job(self.db, 'Повтор', automatic=True, now=1200, prices_at=1200)
        self.assertNotEqual(new, first)

    def test_chrome_launched_by_oa_is_closed_only_after_terminal_job(self):
        class Process:
            pid = 4242
            def poll(self):
                return None
        job = prices.queue_job(self.db, 'Проверка', now=100)
        self.assertEqual(launch_pending_chrome(
            self.db, now=100, launcher=lambda _url: Process(), chrome_probe=lambda: set(),
        ), 'started')
        with self.db.read() as con:
            launch = con.execute('SELECT owner_pid,closed_at FROM browser_price_launches WHERE job_id=?', (job,)).fetchone()
        self.assertEqual(launch['owner_pid'], 4242); self.assertIsNone(launch['closed_at'])
        called = []
        # Пока задание не завершено, Chrome не закрывается.
        self.assertEqual(close_finished_chrome(self.db, closer=lambda pid: called.append(pid) or (True, 'ok')), [])
        self.assertEqual(called, [])
        with self.db.transaction() as con:
            con.execute("UPDATE browser_price_jobs SET state='done',updated=200,message='Готово' WHERE id=?", (job,))
        result = close_finished_chrome(self.db, now=250, closer=lambda pid: called.append(pid) or (True, 'Chrome закрыт после завершения задания.'))
        self.assertEqual(called, [4242]); self.assertEqual(len(result), 1); self.assertTrue(result[0][1])
        with self.db.read() as con:
            launch = con.execute('SELECT closed_at,close_detail FROM browser_price_launches WHERE job_id=?', (job,)).fetchone()
        self.assertEqual(launch['closed_at'], 250); self.assertIn('закрыт', launch['close_detail'])
        # Повторный тик не убивает уже закрытый/переиспользованный PID.
        self.assertEqual(close_finished_chrome(self.db, now=300, closer=lambda pid: called.append(pid) or (True, 'ok')), [])
        self.assertEqual(called, [4242])

    def test_existing_user_chrome_and_unknown_probe_are_never_claimed(self):
        class Process:
            pid = 7777
            def poll(self):
                return None
        for label, probe in (('existing', lambda: {1234}), ('unknown', lambda: None)):
            with self.subTest(label=label):
                prices.cancel_pending(self.db)
                job = prices.queue_job(self.db, 'Ручная проверка', now=100)
                self.assertEqual(launch_pending_chrome(self.db, now=100, launcher=lambda _url: Process(), chrome_probe=probe), 'started')
                with self.db.read() as con:
                    row = con.execute('SELECT owner_pid FROM browser_price_launches WHERE job_id=?', (job,)).fetchone()
                self.assertIsNone(row['owner_pid'])
                with self.db.transaction() as con:
                    con.execute("UPDATE browser_price_jobs SET state='done',updated=200 WHERE id=?", (job,))
                self.assertEqual(close_finished_chrome(self.db, closer=lambda _pid: (_ for _ in ()).throw(AssertionError('нельзя закрывать чужой Chrome'))), [])

    def test_failed_or_partial_job_also_closes_owned_chrome_and_old_schema_migrates(self):
        # Проверяем миграцию старой таблицы запусков без новых столбцов.
        with self.db.transaction() as con:
            con.execute('DROP TABLE browser_price_launches')
            con.execute('CREATE TABLE browser_price_launches (job_id TEXT PRIMARY KEY REFERENCES browser_price_jobs(id), attempted_at REAL NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL DEFAULT \'\')')
        self.db._initialize()
        with self.db.read() as con:
            columns = {row[1] for row in con.execute('PRAGMA table_info(browser_price_launches)')}
        self.assertTrue({'owner_pid', 'closed_at', 'close_detail'} <= columns)
        class Process:
            pid = 5555
            def poll(self):
                return None
        job = prices.queue_job(self.db, 'Проверка', now=100)
        launch_pending_chrome(self.db, now=100, launcher=lambda _url: Process(), chrome_probe=lambda: set())
        # Ошибка до claim: задача ещё pending, затем её отменяют -> failed.
        prices.cancel_pending(self.db)
        closed = []
        out = close_finished_chrome(self.db, now=400, closer=lambda pid: closed.append(pid) or (False, 'нет доступа'))
        self.assertEqual(closed, [5555]); self.assertFalse(out[0][1]); self.assertIn('нет доступа', out[0][2])
        self.assertEqual(close_finished_chrome(self.db, now=500, closer=lambda pid: closed.append(pid) or (True, 'ok')), [])
