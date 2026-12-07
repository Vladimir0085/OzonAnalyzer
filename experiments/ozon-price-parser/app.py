import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import os
import threading, queue, re, json, datetime, pathlib
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

DATA = pathlib.Path.home() / "OzonPriceParserTest"
DATA.mkdir(exist_ok=True)
events = queue.Queue()
stop = threading.Event()
release_browser = threading.Event()

def valid(url):
    p = urlparse(url)
    return p.scheme == "https" and p.hostname in ("www.ozon.ru", "ozon.ru") and p.path.startswith("/product/")

def run(urls, region, headless, chrome):
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(DATA / "browser"), headless=headless, executable_path=chrome, locale="ru-RU")
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            hold = False
            for url in urls:
                if stop.is_set(): break
                row = dict(url=url, requested_region=region, observed_region=None, timestamp=datetime.datetime.now().astimezone().isoformat(), status="unverified", candidates=[])
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    row['http_status'] = response.status if response else None
                    if response:
                        row['response_headers'] = {k: v for k, v in response.headers.items() if k.lower() in ('content-type', 'date', 'server', 'retry-after', 'x-request-id')}
                    if response and response.status >= 400:
                        raise RuntimeError("HTTP " + str(response.status))
                    page.wait_for_timeout(3000)
                    body = page.locator("body").inner_text(timeout=10000)
                    if re.search(r"antibot|captcha|подтвердите, что вы не робот|доступ ограничен|access denied", page.title() + '\n' + body, re.I):
                        raise RuntimeError("Access challenge: stopped")
                    if not valid(page.url):
                        raise RuntimeError("Unexpected destination")
                    row["title"] = page.title()
                    for widget in page.locator('[data-widget="webPrice"]').all():
                        if widget.is_visible():
                            row["candidates"].append(widget.inner_text())
                    row["status"] = "candidate only; verify region and price labels manually" if row["candidates"] else "price widget not found"
                    if not row["candidates"]:
                        page.screenshot(path=str(DATA / ("missing-" + str(datetime.datetime.now().timestamp()) + ".png")))
                except Exception as exc:
                    row["status"] = str(exc)
                    stop.set()
                    hold = not headless
                    try:
                        row["final_url"] = page.url
                        row["title"] = page.title()
                        if "antibot" in row["title"].lower():
                            row["reason"] = "Antibot challenge: automatic requests stopped"
                        shot = DATA / ("error-" + str(datetime.datetime.now().timestamp()) + ".png")
                        page.screenshot(path=str(shot), timeout=5000)
                        row["screenshot"] = str(shot)
                    except Exception as diagnostic_error:
                        row["diagnostic_error"] = str(diagnostic_error)
                with (DATA / "history.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                events.put(json.dumps(row, ensure_ascii=False, indent=2))
                if stop.wait(5): break
            if hold:
                events.put("Запросы остановлены. Chrome оставлен для осмотра. Нажмите «Закрыть браузер» для завершения.")
                while not release_browser.is_set() and ctx.pages:
                    try:
                        ctx.pages[0].wait_for_timeout(250)
                    except Exception:
                        break
            ctx.close()
    except Exception as exc:
        events.put(str(exc))
    finally:
        events.put(None)

root = tk.Tk()
root.title("Ozon Price Parser — diagnostic v0.3")
root.geometry("850x650")
ttk.Label(root, text="Ссылки на карточки (по одной на строку)").pack(anchor="w")
urls = tk.Text(root, height=6)
urls.pack(fill="x")
region = tk.StringVar(value="Москва")
ttk.Label(root, text="Целевой регион (устанавливается вручную в браузере)").pack(anchor="w")
ttk.Entry(root, textvariable=region).pack(fill="x")
headless = tk.BooleanVar(value=False)
ttk.Checkbutton(root, text="Фоновый браузер", variable=headless).pack(anchor="w")
ttk.Label(root, text="Диагностика: найденные цены не считаются подтвержденными до проверки региона и подписей.").pack(anchor="w")
SETTINGS = DATA / "settings.json"
def detect_chrome():
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(key)
        if base:
            p = pathlib.Path(base) / "Google/Chrome/Application/chrome.exe"
            if p.is_file():
                return str(p)
    return ""

try:
    saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
except (OSError, ValueError):
    saved = {}
chrome = tk.StringVar(value=saved.get("chrome", "") or detect_chrome())

def settings():
    win = tk.Toplevel(root)
    win.title("Настройки Google Chrome")
    value = tk.StringVar(value=chrome.get())
    ttk.Label(win, text="Путь к Google Chrome").pack(anchor="w")
    ttk.Entry(win, textvariable=value, width=85).pack(fill="x")
    def browse():
        p = filedialog.askopenfilename(parent=win, filetypes=[("Chrome", "chrome.exe"), ("EXE", "*.exe")])
        if p: value.set(p)
    def save():
        p = pathlib.Path(value.get().strip().strip('"'))
        if not p.is_file() or p.name.lower() != "chrome.exe":
            messagebox.showerror("Chrome", "Укажите существующий chrome.exe", parent=win)
            return
        try:
            SETTINGS.write_text(json.dumps({"chrome": str(p)}, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Настройки", str(exc), parent=win)
            return
        chrome.set(str(p))
        win.destroy()
    ttk.Button(win, text="Обзор", command=browse).pack(anchor="w")
    ttk.Button(win, text="Сохранить", command=save).pack(anchor="w")

def paste(event):
    if event.keycode == 86 and event.state & 4 and isinstance(event.widget, (tk.Text, tk.Entry, ttk.Entry)):
        event.widget.event_generate("<<Paste>>")
        return "break"

# Bind before widget-class handlers to avoid duplicate insertion.
root.bind_all("<Map>", lambda e: install_paste_once(e.widget), add="+")
def install_paste_once(widget):
    if isinstance(widget, (tk.Text, tk.Entry, ttk.Entry)) and not getattr(widget, "_paste_bound", False):
        widget._paste_bound = True
        widget.bind("<Control-KeyPress>", paste, add="+")

ttk.Button(root, text="Настройки", command=settings).pack(anchor="w")
out = tk.Text(root)
def start():
    links = [s.strip() for s in urls.get("1.0", "end").splitlines() if s.strip()]
    if not links or len(links)>10 or not all(map(valid, links)):
        messagebox.showerror("Ссылки", "Введите от 1 до 10 полных HTTPS-ссылок на карточки ozon.ru")
        return
    p = pathlib.Path(chrome.get())
    if not p.is_file() or p.name.lower() != "chrome.exe":
        messagebox.showerror("Chrome", "Укажите путь к Google Chrome в настройках")
        settings()
        return
    stop.clear()
    release_browser.clear()
    button.config(state="disabled")
    threading.Thread(target=run,args=(links,region.get(),headless.get(),str(p)),daemon=True).start()
button = ttk.Button(root,text="Проверить",command=start)
button.pack(anchor="w")
ttk.Button(root,text="Остановить",command=stop.set).pack(anchor="w")
ttk.Button(root,text="Закрыть браузер",command=lambda: (stop.set(), release_browser.set())).pack(anchor="w")
out.pack(fill="both",expand=True)
def poll():
    try:
        while True:
            item = events.get_nowait()
            if item is None: button.config(state="normal")
            else:
                out.insert("end",item+"\n")
                out.see("end")
    except queue.Empty: pass
    root.after(200,poll)
poll()
root.protocol('WM_DELETE_WINDOW', lambda: (stop.set(), release_browser.set(), root.destroy()))
root.mainloop()
