import tkinter as tk
from tkinter import ttk, messagebox
import threading, queue, re, json, datetime, pathlib
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

DATA = pathlib.Path.home() / "OzonPriceParserTest"
DATA.mkdir(exist_ok=True)
events = queue.Queue()
stop = threading.Event()

def valid(url):
    p = urlparse(url)
    return p.scheme == "https" and p.hostname in ("www.ozon.ru", "ozon.ru") and p.path.startswith("/product/")

def run(urls, region, headless):
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(DATA / "browser"), headless=headless, locale="ru-RU")
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for url in urls:
                if stop.is_set(): break
                row = dict(url=url, requested_region=region, observed_region=None, timestamp=datetime.datetime.now().astimezone().isoformat(), status="unverified", candidates=[])
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    if response and response.status >= 400:
                        raise RuntimeError("HTTP " + str(response.status))
                    page.wait_for_timeout(3000)
                    body = page.locator("body").inner_text(timeout=10000)
                    if re.search(r"captcha|подтвердите, что вы не робот|доступ ограничен|access denied", body, re.I):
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
                with (DATA / "history.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                events.put(json.dumps(row, ensure_ascii=False, indent=2))
                if stop.wait(5): break
            ctx.close()
    except Exception as exc:
        events.put(str(exc))
    finally:
        events.put(None)

root = tk.Tk()
root.title("Ozon Price Parser — diagnostic v0.1")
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
out = tk.Text(root)
def start():
    links = [s.strip() for s in urls.get("1.0", "end").splitlines() if s.strip()]
    if not links or len(links)>10 or not all(map(valid, links)):
        messagebox.showerror("Ссылки", "Введите от 1 до 10 полных HTTPS-ссылок на карточки ozon.ru")
        return
    stop.clear()
    button.config(state="disabled")
    threading.Thread(target=run,args=(links,region.get(),headless.get()),daemon=True).start()
button = ttk.Button(root,text="Проверить",command=start)
button.pack(anchor="w")
ttk.Button(root,text="Остановить",command=stop.set).pack(anchor="w")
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
root.mainloop()
