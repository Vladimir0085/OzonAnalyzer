"""Manage our and competitor card mappings and show confirmed public prices."""
from __future__ import annotations

import json
import tkinter as tk
import time
from datetime import datetime
from tkinter import filedialog, messagebox, ttk
from pathlib import Path

from . import browser_prices as prices
from .browser_bridge import Bridge, pair, pairing
from .demand_schedule import schedule_home


def money(value, qty=1):
    return '—' if value is None else f'{value / 100 / qty:,.2f} ₽'.replace(',', ' ').replace('.', ',')


def stamp(value):
    if not value:
        return '—'
    try:
        dt=datetime.fromisoformat(value).astimezone() if isinstance(value,str) else datetime.fromtimestamp(value)
        return dt.strftime('%d.%m.%Y %H:%M')
    except (ValueError,TypeError):
        return '—'


class BrowserPricesTab(ttk.Frame):
    def __init__(self, app):
        super().__init__(app.notebook,padding=10)
        self.app=app
        self.home=schedule_home()
        self.bridge=Bridge(self.home, lambda: app.service.paths['root'])
        self.status=tk.StringVar(self)
        self.access_status = tk.StringVar(self)
        self.access_buttons = []
        self.enabled=tk.BooleanVar(self)
        self.filter=tk.StringVar(self)
        self.rows={}
        self.signature=None
        actions=ttk.Frame(self);actions.pack(fill='x')
        for text,func in [('Подключить расширение…',self.connect),('Добавить карточку…',self.add),('Изменить…',self.edit),('Удалить связь',self.delete),('История…',self.show_history),('Импорт JSON…',self.import_json)]:
            ttk.Button(actions,text=text,command=func).pack(side='left',padx=(0,5),pady=3)
        row=ttk.Frame(self);row.pack(fill='x',pady=(4,6))
        ttk.Button(row,text='Проверить сейчас',style='Accent.TButton',command=self.request).pack(side='left',padx=(0,6))
        ttk.Button(row,text='Проверить оставшиеся',command=self.resume).pack(side='left',padx=(0,6))
        ttk.Button(row,text='Отменить ожидание',command=self.cancel).pack(side='left',padx=(0,10))
        ttk.Checkbutton(row,text='Проверять вместе с ценами и заказами по расписанию ОА',variable=self.enabled,command=self.change_enabled).pack(side='left')
        self.access_controls(self)
        if hasattr(app, "competitor_settings"):
            self.access_controls(app.competitor_settings, inline=True)
        ttk.Label(self,text='Москва · Цена с банками и с другими банками. Цена за штуку учитывает размер упаковки. ПВЗ по умолчанию задаётся в расширении.',wraplength=1000).pack(anchor='w',pady=(2,4))
        ttk.Label(self,textvariable=self.status,wraplength=1000).pack(anchor='w',pady=(1,8))
        filt=ttk.Frame(self);filt.pack(fill='x')
        ttk.Label(filt,text='Артикул / название / номер Ozon').pack(side='left')
        ttk.Entry(filt,textvariable=self.filter,width=35).pack(side='left',padx=6)
        self.filter.trace_add('write',lambda *_:self.render(force=True))
        table=ttk.Frame(self);table.pack(fill='both',expand=True,pady=(6,0))
        cols=('article','role','name','id','qty','card','regular','unit','unit_regular','checked')
        self.tree=ttk.Treeview(table,columns=cols,show='headings',selectmode='browse')
        titles=('Наш артикул','Тип','Карточка','Ozon ID','Шт.','С банками','Другие банки','С банками / шт.','Другие / шт.','Проверено')
        widths=(115,100,250,100,55,95,95,110,110,135)
        for c,t,w in zip(cols,titles,widths):
            self.tree.heading(c,text=t);self.tree.column(c,width=w,minwidth=48,stretch=c=='name')
        scroll=ttk.Scrollbar(table,orient='vertical',command=self.tree.yview);self.tree.configure(yscrollcommand=scroll.set)
        h=ttk.Scrollbar(table,orient='horizontal',command=self.tree.xview);self.tree.configure(xscrollcommand=h.set)
        self.tree.grid(row=0,column=0,sticky='nsew');scroll.grid(row=0,column=1,sticky='ns');h.grid(row=1,column=0,sticky='ew')
        table.rowconfigure(0,weight=1);table.columnconfigure(0,weight=1)
        self.tree.bind('<Double-1>',lambda _:self.show_history())
        self.bind('<Destroy>',self.destroyed,add='+')
        self.job=self.after(600,self.poll)

    def access_controls(self, parent, inline=False):
        bar = ttk.Frame(parent)
        if inline:
            bar.pack(side="left", padx=(12, 0), fill="x", expand=True)
        else:
            bar.pack(fill="x", pady=(0, 4))
        from .monitor_status import MonitorStatus
        ttk.Button(bar, text="Состояние мониторинга…", command=lambda: MonitorStatus(self)).pack(side="left",padx=(0,5))
        button = ttk.Button(bar, text="Проверить доступ и возобновить", command=self.retry_access,
                            state="disabled")
        button.pack(side="left")
        self.access_buttons.append(button)
        ttk.Label(bar, textvariable=self.access_status, wraplength=310).pack(side="left", padx=8)

    def retry_access(self):
        from .browser_autostart import launch_pending_chrome
        from .competitor_stop import active_wb
        import threading
        db = self.app.db
        with db.read() as con:
            if prices.access_pause_until(con, time.time()) or active_wb(con):
                self.render(True)
                return
            pending = con.execute("SELECT 1 FROM browser_price_jobs WHERE state='pending'").fetchone()
        if db.get_setting(prices.health.HOLD, ""):
            if not messagebox.askyesno("Проверка доступа", "Доступ к карточке Ozon и московский ПВЗ проверены в служебном Chrome? Продолжить сбор?", parent=self):
                return
            db.set_setting("browser_manual_access_checked", "1")
            db.set_setting(prices.health.HOLD, "")
        if not pending:
            job = prices.queue_access_retry(db)
            if not job:
                self.resume()
        self.bridge.ensure()
        threading.Thread(target=launch_pending_chrome, args=(db,), daemon=True).start()
        self.render(True)

    def render_access(self, db, connected, row, seen):
        from .competitor_stop import setting, active_wb
        from .competitor_checks import OZON_SETTING
        now = time.time()
        with db.read() as con:
            until = prices.access_pause_until(con, now)
            reason = setting(con, prices.ACCESS_STATE)
            version = setting(con, prices.EXT_VERSION)
            progress = setting(con,"browser_supports_progress")
            retry = setting(con, prices.RETRY_JOB)
            hold = setting(con, prices.health.HOLD)
            wb = active_wb(con)
            enabled = setting(con, OZON_SETTING, "1") != "0"
        state = row["state"] if row else ""
        can_resume = False
        if not connected:
            label = "Расширение не подключено"
        elif not enabled:
            label = "Мониторинг Ozon выключен"
        elif state == "running":
            label = "Идёт проверка цен Ozon"
            if progress=="0":
                label += " · Только итоговый отчёт. После сбора перезагрузите расширение."
        elif hold:
            label = reason or "Требуется проверка Ozon"
            if until:
                label += " · до " + datetime.fromtimestamp(until).strftime("%d.%m %H:%M")
            can_resume = not until and not wb
        elif until:
            label = "Пауза Ozon до " + datetime.fromtimestamp(until).strftime("%H:%M:%S")
            if retry or state == "pending":
                label += ". Затем проверим доступ автоматически."
        elif wb:
            label = "Сейчас проверяется WB"
        elif state == "pending" or retry:
            can_resume = True
            label = "Ожидаем проверки доступа к Ozon"
            if reason == "extension_paused" and not version:
                label = "Расширение на паузе. Для автопроверки нужна версия 0.7.7."
        elif reason and state in ("failed", "partial"):
            can_resume = True
            label = "Доступ к Ozon требует проверки"
        else:
            label = "Расширение на связи" if now-seen < 150 else "Ожидаем подключения Chrome"
        self.access_status.set(("Ozon Price Monitor " + version + " · " if version else "") + label)
        for button in self.access_buttons:
            button.configure(state="normal" if can_resume else "disabled")

    def destroyed(self,event):
        if event.widget is self:
            if self.job:self.after_cancel(self.job)
            self.bridge.close()

    def poll(self):
        try:
            self.bridge.ensure()
            self.render()
            self.foreground_watchdog()
        except Exception:
            self.status.set('Не удалось прочитать данные мониторинга цен. Проверьте хранилище.')
        self.job=self.after(4000,self.poll)

    def foreground_watchdog(self):
        # Manual collection also needs a watchdog if the scheduled worker is off.
        import threading
        from .browser_autostart import launch_pending_chrome
        from .demand_schedule import read_json
        now = time.monotonic()
        if now < getattr(self,"next_watchdog",0):
            return
        self.next_watchdog = now+15
        db = self.app.db
        profile = read_json(Path(self.home)/"schedule.json")
        plan = profile.get("plan",{})
        if plan.get("enabled") and plan.get("background"):
            return
        if pairing(self.home).get("root")!=str(Path(self.app.service.paths["root"]).resolve()):
            return
        row = prices.latest_job(db)
        if (row and row["state"] in ("pending","running")) or db.get_setting(prices.RETRY_JOB,""):
            threading.Thread(target=launch_pending_chrome,args=(db,),daemon=True).start()

    def render(self,force=False):
        db=self.app.db
        self.enabled.set(db.get_setting(prices.ENABLED,'0')=='1')
        config=pairing(self.home)
        connected=config.get('root')==str(Path(self.app.service.paths['root']).resolve())
        row=prices.latest_job(db)
        seen=float(db.get_setting(prices.LAST_SEEN,'0'))
        self.render_access(db, connected, row, seen)
        text=('Chrome на связи.' if time.time()-seen<150 else 'Ожидаем соединения с Chrome; код подключения создан.') if connected else 'Расширение ещё не подключено к этому хранилищу.'
        if row:
            states={'pending':'Ожидаем запуска расширения в Chrome','running':'Расширение проверяет карточки','done':'Проверка завершена','partial':'Проверка неполная','failed':'Проверка не выполнена','cancelled':'Проверка остановлена пользователем'}
            text+=' · '+states.get(row['state'],row['state'])+' · '+stamp(row['updated'])+' '+row['message']
        with db.read() as con:
            paused_until = prices.access_pause_until(con, time.time())
        if paused_until:
            text += ' Следующая проверка Ozon возможна после ' + stamp(paused_until) + '.'
        self.status.set(text)
        data=prices.cards(db)
        sig=(str(db.path),[tuple(r) for r in data],self.filter.get())
        if sig==self.signature and not force:return
        self.signature=sig
        selected=self.selected()
        old_key=(selected['article'],selected['product_id']) if selected else None
        self.tree.delete(*self.tree.get_children());self.rows={}
        query=self.filter.get().strip().casefold()
        for i,r in enumerate(data):
            if query and query not in ' '.join(map(str,(r['article'],r['name'],r['product_id']))).casefold():continue
            rid=str(i);self.rows[rid]=r
            role='Наш товар' if r['role']=='own' else 'Конкурент'
            if not r['active']:role+=' (архив)'
            self.tree.insert('', 'end',iid=rid,values=(r['article'],role,r['name'],r['product_id'],r['pack_qty'],money(r['card_kopecks']),money(r['regular_kopecks']),money(r['card_kopecks'],r['pack_qty']),money(r['regular_kopecks'],r['pack_qty']),stamp(r['checked_at'])))
            if old_key==(r['article'],r['product_id']):self.tree.selection_set(rid)

    def selected(self):
        sel=self.tree.selection()
        return self.rows.get(sel[0]) if sel else None

    def connect(self):
        try:
            token=pair(self.home,self.app.service.paths['root']);self.bridge.ensure()
            if self.app.db.get_setting(prices.ENABLED,'')=='':
                self.app.db.set_setting(prices.ENABLED,'1')
            self.clipboard_clear();self.clipboard_append(token)
            messagebox.showinfo('Подключение Ozon Price Monitor','Код подключения скопирован.\n\nОткройте Ozon Price Monitor 0.7.0 или новее, в разделе «Связь с ОА» вставьте код и нажмите «Подключить». Сохраните московский ПВЗ по умолчанию в расширении. Затем добавьте карточки в ОА.',parent=self)
            self.render(True)
        except Exception as exc:messagebox.showerror('Подключение',str(exc),parent=self)

    def change_enabled(self):
        self.app.db.set_setting(prices.ENABLED,'1' if self.enabled.get() else '0')
        if not self.enabled.get():prices.cancel_pending(self.app.db)
        self.render(True)

    def request(self, product_ids=None, *, reason='Ручная проверка', follow_wb=True):
        try:
            cfg=pairing(self.home)
            if cfg.get('root')!=str(Path(self.app.service.paths['root']).resolve()):
                self.render(True)
                messagebox.showinfo('Мониторинг цен','Сначала подключите расширение.',parent=self);return None
            self.bridge.ensure()
            job=prices.queue_job(self.app.db,reason,product_ids=product_ids,follow_wb=follow_wb)
            if not job and self.app.db.get_setting(prices.health.HOLD, ""):
                messagebox.showinfo("Ожидание", self.access_status.get(), parent=self)
                return None
            if not job:
                messagebox.showinfo('Мониторинг цен','Для проверки нет привязанных карточек активных товаров.',parent=self)
            self.render(True)
            return job
        except Exception as exc:messagebox.showerror('Мониторинг цен',str(exc),parent=self)
        self.render(True)
        return None

    def cancel(self):prices.request_stop(self.app.db);self.render(True)
    def resume(self):
        remaining = prices.unchecked_cards(self.app.db)
        if not remaining:
            messagebox.showinfo('Мониторинг цен', 'В последней проверке нет карточек для продолжения.', parent=self)
            return
        self.request(product_ids=remaining,reason='Повтор проверки оставшихся карточек Ozon')

    def add(self):self.card_dialog(None)
    def edit(self):
        if self.selected():self.card_dialog(self.selected())
    def delete(self):
        r=self.selected()
        if r and messagebox.askyesno('Удаление связи','Удалить связь карточки с артикулом? История полученных цен сохранится.',parent=self):
            prices.delete_card(self.app.db,r['article'],r['product_id']);self.render(True)

    def card_dialog(self,record):
        db=self.app.db
        products=db.list_products(active_only=True)
        if not products:messagebox.showinfo('Карточки','В справочнике нет активных товаров.',parent=self);return
        win=tk.Toplevel(self);win.title('Карточка Ozon');win.transient(self.app);win.resizable(False,False)
        f=ttk.Frame(win,padding=15);f.pack(fill='both')
        labels={p.article+' — '+p.name:p.article for p in products}
        initial=next((k for k,v in labels.items() if record and v==record['article']),next(iter(labels)))
        article=tk.StringVar(win,initial);role=tk.StringVar(win,'Наш товар' if not record or record['role']=='own' else 'Конкурент')
        name=tk.StringVar(win,record['name'] if record else '');url=tk.StringVar(win,record['url'] if record else '');qty=tk.StringVar(win,str(record['pack_qty'] if record else 1))
        for i,(label,widget) in enumerate([('Наш артикул',ttk.Combobox(f,textvariable=article,values=list(labels),state='readonly',width=55)),('Тип',ttk.Combobox(f,textvariable=role,values=('Наш товар','Конкурент'),state='readonly')),('Название / продавец',ttk.Entry(f,textvariable=name,width=60)),('Полная ссылка Ozon',ttk.Entry(f,textvariable=url,width=60)),('Штук в упаковке',ttk.Entry(f,textvariable=qty,width=10))]):
            ttk.Label(f,text=label).grid(row=i,column=0,sticky='w',pady=3);widget.grid(row=i,column=1,sticky='ew',pady=3,padx=6)
        error=tk.StringVar(win);ttk.Label(f,textvariable=error,wraplength=310).grid(row=5,column=0,columnspan=2,sticky='w')
        def save():
            try:
                if db is not self.app.db:raise ValueError('Хранилище изменилось.')
                a=labels[article.get()];pid,_=prices.card_url(url.get())
                prices.save_card(db,a,url.get(),'own' if role.get()=='Наш товар' else 'competitor',name.get(),int(qty.get()))
                if record and (a,pid)!=(record['article'],record['product_id']):prices.delete_card(db,record['article'],record['product_id'])
            except (ValueError,KeyError,OSError) as exc:error.set(str(exc));return
            win.destroy();self.render(True)
        ttk.Button(f,text='Сохранить',command=save,style='Accent.TButton').grid(row=6,column=1,sticky='e',pady=8)

    def show_history(self):
        record=self.selected()
        if not record:return
        win=tk.Toplevel(self);win.title('История цен · '+record['name']);win.geometry('670x460')
        tree=ttk.Treeview(win,columns=('date','card','regular'),show='headings')
        for col,title in [('date','Проверено'),('card','С банками'),('regular','Другие банки')]:tree.heading(col,text=title)
        scroll=ttk.Scrollbar(win,command=tree.yview);tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right',fill='y');tree.pack(side='left',fill='both',expand=True)
        for r in prices.history(self.app.db,record['product_id']):tree.insert('', 'end',values=(stamp(r['checked_at']),money(r['card_kopecks']),money(r['regular_kopecks'])))

    def import_json(self):
        path=filedialog.askopenfilename(parent=self,filetypes=[('JSON отчёт','*.json')])
        if not path:return
        try:
            p=Path(path)
            if p.stat().st_size>4*1024*1024:raise ValueError('Файл слишком большой.')
            msg=prices.import_manual(self.app.db,json.loads(p.read_text(encoding='utf-8-sig')))
            self.render(True);messagebox.showinfo('Импорт цен',msg,parent=self)
        except (ValueError,KeyError,AttributeError,OSError,TypeError) as exc:messagebox.showerror('Импорт цен',str(exc),parent=self)
