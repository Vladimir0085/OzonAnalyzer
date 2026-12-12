import os
import sys
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from ozon_app import windows_schedule as windows
from ozon_app.demand_schedule import Plan, ScheduleBusy, State, bind, lock, parse_times, write_json
from ozon_app.demand_worker import refresh_manual, tick, worker_main
from ozon_app.seller_prices import SellerCredentials
from ozon_app.seller_sync import OzonSyncResult
from ozon_app.service import AppService


def at(h, m=0, day=6):
    return datetime(2026, 12, day, h, m).timestamp()


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "таймер с пробелами"
        self.service = AppService(self.root / "store")
        self.creds = SellerCredentials("101", "not-a-live-key")
        self.checks = []

    def config(self, plan, stamp):
        self.p = bind(plan, self.creds.client_id, self.service.paths["root"], windows.command_id(), now=stamp)
        write_json(self.home / "schedule.json", self.p)
        return self.p

    def step(self, stamp, session="logged-in", *, fail=False, bg=True):
        def sync(svc, cred, day, notify, *, cancelled):
            self.assertFalse(cancelled())
            self.checks.append((stamp, cred.client_id))
            return OzonSyncResult(errors=["Ozon недоступен"] if fail else [], prices="Цена продавца и сайта проверена.")
        return tick(self.home, background=bg, credentials=self.creds, service=self.service,
                    session=session, clock=lambda: stamp, refresh=sync)

    def test_interval_boot_catchup_duplicate_and_fresh_timestamps(self):
        self.config(Plan(), at(20, day=5))
        self.step(at(21, day=5), "yesterday")
        self.step(at(21,1,day=5), "yesterday")
        self.step(at(8), "today")
        self.step(at(8), "today")
        self.assertEqual(len(self.checks), 2)
        state = State.read(self.home, self.p)
        self.assertEqual((state.success, state.next), (at(8), at(11)))
        self.step(at(10,59), "today")
        self.step(at(11), "today")
        self.assertEqual(len(self.checks), 3)
        self.assertEqual(self.service.db.list_runs(), [])

    def test_fixed_slots_independent_startup_and_catchup(self):
        for catch, startup, expected in ((True,False,1),(False,False,0),(False,True,1)):
            with self.subTest(catch=catch,startup=startup):
                p = self.config(Plan(mode="clock", startup=startup, catch_up=catch), at(21, day=5))
                state = State(session="yesterday")
                state.arm(p, Plan(**p["plan"]))
                state.save(self.home,p)
                self.checks.clear()
                self.step(at(9,10), "today")
                self.assertEqual(len(self.checks),expected)
                self.assertEqual(State.read(self.home,p).next,at(14))
                self.step(at(14),"today")
                self.step(at(14),"today")
                self.assertEqual(len(self.checks),expected+1)

    def test_partial_or_offline_retries_without_claiming_success_and_no_burst(self):
        self.config(Plan(), at(7))
        self.step(at(8))
        self.step(at(11), fail=True)
        s = State.read(self.home,self.p)
        self.assertEqual((s.success,s.retry), (at(8),at(11,5)))
        self.step(at(11,3))
        self.step(at(11,5),fail=True)
        self.step(at(11,15))
        s=State.read(self.home,self.p)
        self.assertEqual((s.success,s.next,s.retry),(at(11,15),at(14,15),0))
        self.assertEqual(len(self.checks),4)

    def test_manual_collision_and_account_storage_isolation(self):
        self.config(Plan(), at(7))
        with lock(self.home/"activity.lock"):
            self.assertEqual(self.step(at(8)),3)
        self.assertFalse(self.checks)
        with patch("ozon_app.seller_sync.refresh_prices_and_orders",return_value=OzonSyncResult()), \
             patch("ozon_app.demand_worker.time.time",return_value=at(8)), \
             patch("ozon_app.demand_worker.login_session",return_value="logged-in"):
            refresh_manual(self.home,self.service,self.creds,None,lambda _:None,cancelled=lambda:False,prices_ready=lambda _:None)
        self.step(at(8))
        self.assertEqual(self.checks,[])
        with patch("ozon_app.seller_credentials.load_credentials",return_value=SellerCredentials("202","test")):
            tick(self.home,background=True,clock=lambda:at(11),session="logged-in")
        s=State.read(self.home,self.p)
        self.assertEqual(s.success,at(8))
        self.assertIn("ключа",s.message)
        self.assertFalse(self.service.db.list_runs())

    def test_config_units_clock_format_disabled_and_foreground_only(self):
        self.assertEqual(parse_times("20:00;8:00, 08:00 14:15"),("08:00","14:15","20:00"))
        for text in ("", "25:00", "12:64", "9", "8:no"):
            with self.assertRaises(ValueError):
                parse_times(text)
        for minutes in (0,-1,10081):
            with self.assertRaises(ValueError):
                Plan(minutes=minutes)
        p=self.config(Plan(background=False,minutes=35),at(7))
        self.assertIsNone(self.step(at(8)))
        self.step(at(8),bg=False)
        self.assertEqual(State.read(self.home,p).next,at(8,35))
        self.config(Plan(enabled=False),at(8,2))
        self.assertIsNone(self.step(at(12)))
        self.assertEqual(len(self.checks),1)
        self.assertEqual(worker_main(self.root/"missing"),0)
        self.assertFalse((self.root/"missing").exists())

    def test_new_build_and_missing_disk_never_create_or_touch_another_store(self):
        p=self.config(Plan(),at(7))
        p["executable"]="another portable build"
        write_json(self.home/"schedule.json",p)
        self.assertIsNone(self.step(at(8)))
        self.assertFalse(self.checks)
        p["executable"]=windows.command_id()
        p["target"][1]=str(self.root/"disconnected-drive")
        write_json(self.home/"schedule.json",p)
        with patch("ozon_app.seller_credentials.load_credentials",return_value=self.creds):
            tick(self.home,background=True,session="today",clock=lambda:at(8))
        self.assertFalse(Path(p["target"][1]).exists())
        self.assertEqual(State.read(self.home,p).success,0)
        self.assertIn("недоступно",State.read(self.home,p).message)

    def test_schedule_xml_roundtrip_binds_local_user_and_quoted_executable(self):
        import xml.etree.ElementTree as ET
        xml=windows.task_xml("S-1-5-21-7",r"C:\ОА & test\ОА.exe",[],self.home,datetime.now())
        root=ET.fromstring(xml)
        self.assertEqual(root.findtext(".//{*}LogonTrigger/{*}UserId"),"S-1-5-21-7")
        self.assertEqual(root.findtext(".//{*}LogonType"),"InteractiveToken")
        self.assertTrue(windows._matching_task(xml,r"C:\ОА & test\ОА.exe",[],self.home))
        self.assertNotIn(self.creds.api_key,xml.decode("utf-16"))


@unittest.skipUnless(sys.platform=="win32", "Windows Task Scheduler integration")
class NativeSchedulerTest(unittest.TestCase):
    def test_register_query_run_and_remove_isolated_current_user_task(self):
        import ctypes
        from ctypes import wintypes
        session=wintypes.DWORD()
        self.assertTrue(ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(session)))
        with tempfile.TemporaryDirectory(prefix="ОА timer ") as directory:
            home=Path(directory)
            # No real DB: network access is impossible even if credentials are configured.
            p=bind(Plan(), "000000000000", home/"absent store",windows.command_id())
            write_json(home/"schedule.json",p)
            try:
                windows.install(home,start=bool(session.value))
                r=windows._system("schtasks",["/Query","/TN",windows.task_name(home),"/XML"])
                self.assertEqual(r.returncode,0)
                exe,args=windows.command()
                info=windows.inspect_task(windows.task_name(home))
                self.assertTrue(windows.matches_registered(info,exe,args,home),
                                (info, exe, subprocess.list2cmdline([*args,"--ozon-schedule-worker",str(home)])))
                with patch.object(windows,"_task",wraps=windows._task) as task_command:
                    windows.install(home,start=False)
                    task_command.assert_not_called()
                if session.value:
                    deadline=time.monotonic()+35
                    while time.monotonic()<deadline and not State.read(home,p).finished:
                        time.sleep(.2)
                    self.assertGreater(State.read(home,p).finished,0)
                self.assertFalse((home/"absent store").exists())
            finally:
                write_json(home/"schedule.json",bind(Plan(enabled=False),"000000000000",home/"absent store",windows.command_id()))
                windows.remove(home)
                # Deleting a Windows task does not terminate a process that is already running.
                for _ in range(40):
                    try:
                        for path in home.glob("worker-*.lock"):
                            with lock(path):
                                pass
                        break
                    except ScheduleBusy:
                        time.sleep(.1)
            r=windows._system("schtasks",["/Query","/TN",windows.task_name(home)])
            self.assertNotEqual(r.returncode,0)
