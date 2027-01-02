import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from ozon_app import browser_prices as prices, monitor_health as health, monitor_status as status
from ozon_app.browser_autostart import launch_pending_chrome
from ozon_app.service import AppService
from tests import test_browser_prices as base


class MonitorTests(unittest.TestCase):
    setUp = base.BrowserPricesTests.setUp

    def test_first_http_error_and_final_status_survive_in_journal(self):
        job = prices.queue_job(self.db, "test")
        prices.claim(self.db, base.CLIENT)
        report = base.report(job)
        report["rows"][0]["diagnostics"] = dict(
            first_403_ms=0, after_403_ms=3500, http=200, interactive_read=True, cookie="secret")
        prices.finish_job(self.db, job, base.CLIENT, report)
        with self.db.read() as con:
            event = con.execute("SELECT status,details FROM marketplace_events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(event[0], "success")
        self.assertIn("HTTP 403", event[1])
        self.assertIn("3.5 с", event[1])
        self.assertIn("HTTP 200", event[1])
        self.assertIn("до завершения загрузки", event[1])
        self.assertNotIn("secret", event[1])

    def test_watchdog_offline_crash_and_retry_limit(self):
        job = prices.queue_job(self.db, "test", now=100)
        with patch.object(health, "online", return_value=False):
            self.assertEqual(launch_pending_chrome(self.db, now=101), "offline")
        def launch(t):
            return launch_pending_chrome(self.db, now=t, launcher=lambda job:SimpleNamespace(pid=1234),chrome_probe=set)
        for i in range(4):
            self.assertEqual(launch(102+i*200), "started")
        self.assertEqual(launch(1000), "paused")
        self.assertEqual(self.db.get_setting(health.HOLD), job)
        self.assertIsNone(prices.queue_job(self.db, "another job",now=5000))

    def test_open_extensions_command_is_one_shot_and_only_when_idle(self):
        now = time.time()
        self.assertTrue(health.request_open_extensions(self.db, now))
        self.assertTrue(health.take_open_extensions(self.db, now + 1))
        self.assertFalse(health.take_open_extensions(self.db, now + 2))
        self.assertFalse(health.take_open_extensions(self.db, now + 1))
        self.assertTrue(health.request_open_extensions(self.db, now + 10))
        self.assertFalse(health.take_open_extensions(self.db, now + 131))
        self.assertTrue(health.request_open_extensions(self.db, now + 200))
        prices.queue_job(self.db, "test", now=now + 201)
        self.assertFalse(health.take_open_extensions(self.db, now + 202))
        self.assertFalse(health.request_open_extensions(self.db, now + 203))

    def test_user_intervention_and_server_errors(self):
        for reason in ("access_challenge","login_required","pickup_unverified","pickup_changed"):
            self.assertIsNone(health.policy(reason, "", None, 1)[1])
        self.assertIsNone(health.policy("http_denied", "http_denied:401", None, 1)[1])
        for code in range(500,505):
            self.assertEqual(health.policy("network_error",f"http_error:{code}",None,1)[1],600)
        self.assertEqual(health.policy("network_error","load_timeout",None,1)[1],300)

    def test_server_deadline_reopen_and_limit(self):
        from ozon_app.competitor_checks import WB_SETTING
        self.db.set_setting(WB_SETTING,"0")
        now = time.time()
        job = prices.queue_job(self.db,"test",now=now)
        for i,delay in enumerate([5200,3600,7200,None]):
            self.assertEqual(prices.claim(self.db,base.CLIENT,now=now)["job_id"], job)
            data = base.report(job)
            data.update(run_id=job, completed=False, stop_reason="http_denied",retry_after_seconds=5200 if not i else 0,
                        rows=[dict(product_id="307873918",status="http_denied:429" if not i else "http_denied:403")])
            result = prices.finish_job(self.db, job,base.CLIENT,data,now=now)
            self.db = AppService(self.root).db
            if delay:
                self.assertIsNone(result["notification"])
                self.assertIsNone(prices.queue_access_retry(self.db,now=now+delay-1))
                now += delay
                job = prices.queue_access_retry(self.db,now=now)
                self.assertTrue(job)
            else:
                self.assertTrue(result["notification"])
                self.assertIsNone(prices.queue_access_retry(self.db,now=now+86400))
                self.assertEqual(self.db.get_setting(health.HOLD),job)

    def test_progress_restart_idempotence_export_and_sleep(self):
        job = prices.queue_job(self.db, "test")
        prices.claim(self.db,base.CLIENT)
        now=time.time()
        row=base.report(job)["rows"][0]
        row["pickup_confirmed_at"]=row["read_at"]=datetime.now(timezone.utc).isoformat()
        row["diagnostics"]=dict(opened_ms=int(now*1000),duration_ms=1200,requests=17,
                                pickup="428-651",http=200,cookie="secret-text")
        for _ in range(2):
            self.assertTrue(prices.save_progress(self.db,job,base.CLIENT,row))
        self.db=AppService(self.root).db
        self.assertEqual(prices.claim(self.db,base.CLIENT,now=now+28800)["job_id"],job)
        self.assertFalse(prices.save_progress(self.db,job,"other",row))
        prices.request_stop(self.db)
        prices.request_stop(self.db)
        with self.db.read() as con:
            self.assertEqual(con.execute("select count(*) from browser_price_observations").fetchone()[0],1)
            self.assertIn("30 дней",status.success_rates(con,time.time()))
        path = self.root/"result.json"
        status.export_log(self.db,path)
        data=path.read_text(encoding="utf8")
        self.assertNotIn("secret-text",data)
        doc=json.loads(data)
        self.assertEqual(len(doc["cards"]),1)
        self.assertEqual(doc["cards"][0]["price"],44200)
        self.assertEqual(doc["jobs"][0]["remaining"],[])

    def test_daily_availability(self):
        job=prices.queue_job(self.db,"test")
        prices.claim(self.db,base.CLIENT)
        prices.finish_job(self.db,job,base.CLIENT,base.report(job))
        with self.db.read() as con:
            self.assertIn("100.0%",status.success_rates(con,time.time()))
            self.assertTrue(status.observation(con,time.time())["days"][0]["target_met"])

    def test_restart_only_once_idle_preserves_denial(self):
        self.db.set_setting(health.PAUSE,"2000")
        self.assertTrue(health.request_restart(self.db,100))
        self.assertTrue(health.take_restart(self.db,150))
        self.assertFalse(health.take_restart(self.db,151))
        self.assertEqual(self.db.get_setting(health.PAUSE),"2000")
        self.assertTrue(health.request_restart(self.db,180))
        self.assertFalse(health.take_restart(self.db,350))
        self.assertTrue(health.request_restart(self.db,380))
        prices.queue_job(self.db,"test",now=390)
        self.assertFalse(health.take_restart(self.db,400))
        self.assertFalse(health.request_restart(self.db,410))
