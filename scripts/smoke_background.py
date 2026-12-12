"""Run the packaged background entry point on Windows without a real shop or API call."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ozon_app.demand_schedule import Plan, State, bind, write_json


def verify(exe):
    exe = str(Path(exe).resolve())
    identity = os.path.normcase(subprocess.list2cmdline([exe]))
    with tempfile.TemporaryDirectory(prefix="Ozon Timer Smoke ") as temp:
        home = Path(temp)
        store = home / "absent database"
        profile = bind(Plan(), "000000000000", store, identity)
        write_json(home / "schedule.json", profile)
        worker = subprocess.Popen([exe, "--ozon-schedule-worker", str(home)])
        try:
            until = time.monotonic() + 30
            while time.monotonic() < until and worker.poll() is None:
                if State.read(home, profile).finished:
                    break
                time.sleep(.2)
            result = State.read(home, profile)
            assert result.finished and not result.success and result.failures, "Headless worker did not report its result"
            assert not store.exists(), "Worker created a new store"
            write_json(home / "schedule.json", bind(Plan(enabled=False), "000000000000", store, identity))
            assert worker.wait(timeout=20) == 0, "Worker failed to stop after disabling"
            print("Packaged scheduled worker recorded the unavailable source and stopped without opening the GUI.")
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait()


if __name__ == "__main__":
    verify(sys.argv[1])
