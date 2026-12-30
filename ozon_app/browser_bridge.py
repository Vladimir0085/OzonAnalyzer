"""Authenticated loopback bridge. The browser never receives Seller credentials or the database path."""
from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import browser_prices, price_update_notifications
from .database import Database
from .chrome_links import monitoring_start_url
from .demand_schedule import read_json, write_json, lock

PORT = 17863
MAX_BODY = 4 * 1024 * 1024
PAIRING_FILE = 'browser-bridge.json'


def pairing(home):
    return read_json(Path(home) / PAIRING_FILE)


def pair(home, root):
    root = str(Path(root).resolve())
    with lock(Path(home) / 'browser-pairing.lock'):
        old = pairing(home)
        if old.get('root') == root and re.fullmatch(r'[0-9a-f]{64}', str(old.get('token',''))):
            return old['token']
        token = secrets.token_hex(32)
        write_json(Path(home)/PAIRING_FILE, dict(root=root,token=token))
        return token


class Bridge:
    def __init__(self, home, root_getter, *, port=PORT):
        self.home, self.root_getter, self.port = Path(home), root_getter, port
        self.server = self.thread = None
        self._db = None
        self._db_lock = threading.Lock()
        self._retry_at = 0.
        self.error = ''

    def _database(self, authorization):
        config=pairing(self.home)
        token=config.get('token','')
        if not token or not hmac.compare_digest(authorization,'Bearer '+token):
            raise PermissionError
        root=Path(self.root_getter()).resolve()
        if str(root)!=config.get('root') or not (root/'ozpriceanalyzer.sqlite3').is_file():
            raise PermissionError
        with self._db_lock:
            path=root/'ozpriceanalyzer.sqlite3'
            if self._db is None or self._db.path!=path:
                self._db=Database(path)
            return self._db

    def ensure(self):
        if self.server is not None or time.monotonic()<self._retry_at:
            return
        try:
            if not pairing(self.home).get('token'):
                return
        except (OSError, ValueError, AttributeError):
            self.error='Не удалось прочитать настройки связи с Chrome.'
            self._retry_at=time.monotonic()+5
            return
        bridge=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass
            def reply(self, code, body):
                data=json.dumps(body, ensure_ascii=False, separators=(',',':')).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type','application/json; charset=utf-8')
                self.send_header('Cache-Control','no-store')
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def do_GET(self):
                if (self.headers.get('Host') != '127.0.0.1:'+str(bridge.server.server_port)
                        or not re.fullmatch(r'/monitoring/[0-9a-f]{32}', self.path)):
                    self.reply(404, {'error': 'Страница не найдена.'})
                    return
                data = ('<!doctype html><html lang="ru"><meta charset="utf-8">'
                        '<title>ОА — проверка цен Ozon</title>'
                        '<h1>Проверка цен Ozon</h1><p>ОА ожидает подключённое расширение Ozon Price Monitor.</p>'
                        '<p>Если расширение не запустилось, проверьте его подключение в Chrome.</p></html>').encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(data)
            def do_POST(self):
                try:
                    if self.headers.get('Host') != '127.0.0.1:'+str(bridge.server.server_port):
                        self.reply(403,{'error':'Недопустимый адрес соединения.'});return
                    # No CORS or access from arbitrary web pages; only the paired extension knows the secret.
                    origin=self.headers.get('Origin','')
                    if origin and not re.fullmatch(r'chrome-extension://[a-p]{32}',origin):
                        self.reply(403,{'error':'Подключение только из расширения.'});return
                    if self.path not in ('/v1/claim','/v1/finish','/v1/ping','/v1/status'):
                        self.reply(404,{'error':'Неизвестная команда.'});return
                    db=bridge._database(self.headers.get('Authorization',''))
                    length=int(self.headers.get('Content-Length','0'))
                    if length<=0 or length>MAX_BODY or self.headers.get('Content-Type','').split(';')[0]!='application/json':
                        self.reply(400,{'error':'Некорректный запрос.'});return
                    self.connection.settimeout(5)
                    data=json.loads(self.rfile.read(length))
                    if not isinstance(data,dict) or not re.fullmatch(r'[0-9a-f-]{32,36}', str(data.get('client',''))):
                        raise ValueError
                    db.set_setting(browser_prices.LAST_SEEN, str(time.time()))
                    if self.path=='/v1/ping':
                        self.reply(200,{'ok':True});return
                    if self.path=='/v1/status':
                        job_id = str(data.get('job_id',''))
                        if not re.fullmatch(r'[0-9a-f]{32}', job_id):
                            raise ValueError
                        if "card" in data:
                            if not browser_prices.save_progress(db, job_id, data["client"], data["card"]):
                                self.reply(200,{"ok":False,"stop":True})
                                return
                        with db.read() as con:
                            job = con.execute("SELECT state FROM browser_price_jobs WHERE id=?", (job_id,)).fetchone()
                            stop = not job or job["state"] not in ("pending","running")
                        db.set_setting('browser_prices_status_probe', job_id + '|' + ('1' if stop else '0'))
                        self.reply(200,{'ok':True,'stop':stop});return
                    if self.path=='/v1/claim':
                        version = data.get("version")
                        if isinstance(version, str) and re.fullmatch(r"[0-9.]{1,20}", version):
                            db.set_setting(browser_prices.EXT_VERSION, version)
                        full = data.get("progress_enabled") is True
                        if db.get_setting("browser_supports_progress","") != str(int(full)):
                            db.set_setting("browser_supports_progress",str(int(full)))
                        if data.get("can_restart") is True and browser_prices.health.take_restart(db,time.time()):
                            self.reply(200,{"job":None,"reload_extension":True})
                            return
                        if data.get("restarted") is True:
                            from .marketplace_journal import OZON_CHROME, record
                            record(db,OZON_CHROME,"Управление расширением","success",
                                   "Ozon Price Monitor снова на связи после перезапуска.")
                        if browser_prices.health.take_open_extensions(db,time.time()):
                            self.reply(200,{"job":None,"open_extensions_page":True})
                            return
                        ready = data.get("ready") is not False
                        probe = data.get("access_probe") is True
                        if not ready and not probe and not version:
                            db.set_setting(browser_prices.ACCESS_STATE, "extension_paused")
                        job = None
                        manual = data.get("manual_check") is True and db.get_setting("browser_manual_access_checked") == "1"
                        if ready or probe or manual:
                            job = browser_prices.claim(db, data["client"], probe=probe or manual)
                            if job and manual:
                                job["manual_check"] = True
                                db.set_setting("browser_manual_access_checked", "")
                        result = {'job': job}
                        if job is None:
                            result['finished_tabs'] = [
                                monitoring_start_url(job_id, bridge.server.server_port)
                                for job_id in browser_prices.finished_launches(db)
                            ]
                    else:
                        if not re.fullmatch(r'[0-9a-f]{32}', str(data.get('job_id',''))):
                            raise ValueError
                        result=browser_prices.finish_job(db,data['job_id'],data['client'],data.get('report'),data.get('error'))
                        if result['accepted']:
                            result['finished_tabs'] = [monitoring_start_url(data['job_id'], bridge.server.server_port)]
                        notice=result.pop('notification',None)
                        if isinstance(notice,dict) and notice.get('title') and notice.get('message'):
                            price_update_notifications.deliver_async(db,data['job_id'],notice['title'],notice['message'])
                    self.reply(200,result)
                except PermissionError:
                    self.reply(401,{'error':'Код подключения не совпадает или хранилище изменилось.'})
                except (ValueError,TypeError,KeyError,UnicodeError):
                    self.reply(400,{'error':'Некорректный запрос.'})
                except Exception:
                    try:self.reply(503,{'error':'ОА не смогла обработать запрос.'})
                    except OSError:pass
        try:
            self.server=ThreadingHTTPServer(('127.0.0.1',self.port),Handler)
            self.server.daemon_threads=True
            self.thread=threading.Thread(target=self.server.serve_forever,kwargs={'poll_interval':.25},daemon=True)
            self.thread.start()
            self.error=''
        except OSError:
            # The companion OA worker may already own the port. If it exits, the GUI will take over.
            self.server=None
            self.error='Локальный порт занят (возможно, работает фоновая ОА).'
            self._retry_at=time.monotonic()+5

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server=None
