# -*- coding: utf-8 -*-
"""
Серверная версия бота передачи в магазин (позиции «(МГ)»).
Веб-страница: передача товара + управление ботом (обновить, перезапустить, журнал).
Логика (OData, документы, цены) — та же, что в move_bot.py.

Запуск — server_run.bat (в цикле: обновление с GitHub -> web.py; при выходе — снова).
"""
import base64
import datetime
import socket
import subprocess
import sys
import urllib.parse
import functools
import json
import os
import secrets
import threading
import time
import traceback

from flask import Flask, Response, jsonify, request

import config
import move_bot as mb

HERE = mb.HERE
VERSION_FILE = os.path.join(HERE, "version.txt")
PORT = int(getattr(config, "WEB_PORT", 8090))
PASSWORD = str(getattr(config, "WEB_PASSWORD", "") or "")
WEB_USER = str(getattr(config, "WEB_USER", "") or "").strip()

# --- сессии входа -------------------------------------------------------
# Показываем свою форму входа (web_login.html). «Запомнить логин и пароль»
# — постоянная cookie на REMEMBER_DAYS дней; без галочки сессия живёт
# SESSION_HOURS часов и до закрытия браузера. Сессии хранятся в файле,
# чтобы переживать перезапуски сервера после обновлений.
SESSION_FILE = os.path.join(HERE, "web_sessions.json")
SESSION_COOKIE = "movebot_session"
REMEMBER_DAYS = 30
SESSION_HOURS = 12

_sessions = {}              # токен -> срок действия (unix-время)
_sess_lock = threading.Lock()


def _load_sessions():
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            data = json.load(f)
        now = time.time()
        with _sess_lock:
            for tok, exp in data.items():
                if exp and exp > now:
                    _sessions[tok] = float(exp)
                elif exp:
                    _sessions[tok] = float(exp)   # протухшие вычистит _new_session
    except Exception:
        pass


def _save_sessions():
    try:
        tmp = SESSION_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_sessions, f)
        os.replace(tmp, SESSION_FILE)
    except Exception:
        pass


def _new_session(remember):
    token = secrets.token_urlsafe(32)
    exp = time.time() + (REMEMBER_DAYS * 86400 if remember else SESSION_HOURS * 3600)
    now = time.time()
    with _sess_lock:
        for t in [t for t, e in _sessions.items() if e <= now]:
            del _sessions[t]
        _sessions[token] = exp
        _save_sessions()
    return token


def _drop_session(token):
    if not token:
        return
    with _sess_lock:
        if _sessions.pop(token, None) is not None:
            _save_sessions()


def _session_ok(token):
    if not token:
        return False
    with _sess_lock:
        return _sessions.get(token, 0) > time.time()


def version():
    try:
        with open(VERSION_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return "?"


# ====================================================================== ядро без окна
class Core:
    """Те же методы, что у окна move_bot.App, но без интерфейса."""

    BORROW = ["PRICE_DB_VERSION", "store_names", "find_pair", "load_stock_and_prices",
              "get_prices", "load_price_db", "save_price_db", "fetch_price_docs",
              "fetch_price_headers", "fetch_doc_rows", "update_price_db",
              "update_price_db_fast", "_take_price_rows", "_empty_price_db",
              "pick_article", "sort_articles", "find_template",
              "vat_fields", "move_work"]

    def __init__(self):
        self.od = mb.OData()
        self.od.progress = self.progress
        self.settings = mb.load_settings()
        self.warehouses, self.noms, self.pairs = {}, {}, {}
        self.mg_keys, self.mg_by_name, self.mapping = set(), {}, {}
        self.pairs_multi, self.meta, self.mg_cards = {}, {}, {}
        self.matcher = mb.Matcher()
        self.no_pair, self.stats = [], {}
        self.org_from = self.org_to = self.price_type = None
        self.items, self.ready, self.error = [], False, ""
        self.lock = threading.Lock()
        self.busy, self.status = False, "Запуск…"
        self.updated_at = ""        # время последнего обновления остатков (ЧЧ:ММ)
        self.result = None          # итог последней передачи
        self._last_progress = 0.0

    # --- журнал: всё уходит в move_bot.log, на страницу — только сводка
    def say(self, msg):
        mb.log(msg)

    def progress(self, msg):
        now = time.time()
        self.status = msg
        if now - self._last_progress >= 3:
            self._last_progress = now
            self.say(msg)

    # --- фоновые задачи (по одной за раз)
    def run(self, title, fn):
        if not self.lock.acquire(blocking=False):
            return False

        def worker():
            self.busy, self.status = True, title
            self.say(title)
            try:
                fn()
                self.status = "Готово"
            except Exception as e:
                self.error = str(e)
                self.status = "Ошибка"
                self.say("ОШИБКА: " + str(e).replace("\n", " "))
                mb.log(traceback.format_exc())
            finally:
                self.busy = False
                self.lock.release()

        threading.Thread(target=worker, daemon=True).start()
        return True

    # --- справочники
    def init(self, force=False):
        od = self.od
        cache = {} if force else mb.load_cache()
        fresh = False
        if cache.get("saved"):
            age = datetime.datetime.now() - datetime.datetime.fromisoformat(cache["saved"])
            fresh = age.days < mb.CACHE_DAYS

        def missing():
            m = [x for x in mb.REQUIRED if x not in od.sets]
            if not any(r in od.sets for r in mb.STOCK_REGS):
                m.append("регистр остатков")
            return m

        cached_meta = False
        if fresh and cache.get("meta"):
            od.props = {k: set(v) for k, v in cache["meta"]["props"].items()}
            od.sets = set(cache["meta"]["sets"])
            cached_meta = not missing()
        if not cached_meta:
            od.props, od.sets = {}, set()
            od.load_meta()
            cache.pop("noms", None)
        if missing():
            raise RuntimeError("В OData-публикации 1С не включены: " + ", ".join(missing()))

        whs = od.get("Catalog_Склады", {"$select": "Ref_Key,Description,IsFolder,DeletionMark"})
        orgs = od.get("Catalog_Организации", {"$select": "Ref_Key,Description,DeletionMark"})
        pts = od.get("Catalog_ВидыЦен", {"$select": "Ref_Key,Description,DeletionMark"})

        noms, source = None, ""
        if fresh and cache.get("noms") is not None and cache.get("v") == mb.CACHE_VERSION:
            try:
                if od.count("Catalog_Номенклатура") == cache.get("count"):
                    noms, source = cache["noms"], "из сохранённого файла"
            except Exception:
                noms, source = cache["noms"], "из сохранённого файла"
        if noms is None:
            noms = od.get_all("Catalog_Номенклатура",
                              {"$select": "Ref_Key,Description,IsFolder,DeletionMark,"
                                          "Артикул,Code,ТипНоменклатуры"},
                              label="Номенклатура", order="Ref_Key")
            source = "загружена из 1С"
            mb.save_cache({"saved": datetime.datetime.now().replace(microsecond=0).isoformat(),
                           "v": mb.CACHE_VERSION, "count": len(noms), "noms": noms,
                           "meta": {"props": {k: sorted(v) for k, v in od.props.items()},
                                    "sets": sorted(od.sets)}})

        self.warehouses = {w["Description"]: w["Ref_Key"] for w in whs
                           if not w.get("IsFolder") and not w.get("DeletionMark")}
        orgs = [o for o in orgs if not o.get("DeletionMark")]
        f = [o for o in orgs if mb.norm(o["Description"]) == mb.norm(config.ORGANIZATION_FROM)]
        t = [o for o in orgs if mb.norm(config.ORGANIZATION_TO) in mb.norm(o["Description"])]
        pt = [p for p in pts if not p.get("DeletionMark")
              and mb.norm(p["Description"]) == mb.norm(config.PRICE_TYPE)]
        if len(f) != 1 or len(t) != 1 or not pt:
            raise RuntimeError("Проверьте ORGANIZATION_FROM / ORGANIZATION_TO / PRICE_TYPE в config.py")
        self.org_from = (f[0]["Ref_Key"], f[0]["Description"])
        self.org_to = (t[0]["Ref_Key"], t[0]["Description"])
        self.price_type = pt[0]["Ref_Key"]

        self.noms, self.pairs, self.mg_keys, self.mg_by_name = {}, {}, set(), {}
        self.mapping = mb.load_mapping()
        self.pairs_multi, self.meta, self.mg_cards = {}, {}, {}
        (self.noms, self.mg_cards, self.pairs_multi,
         self.mg_by_name, self.mg_keys) = mb.split_nomenclature(noms)
        for n in noms:
            if not n.get("IsFolder") and not n.get("DeletionMark"):
                self.meta[n["Ref_Key"]] = mb.card_meta(n)
        self.matcher = mb.Matcher(self.mapping, self.pairs_multi, self.mg_by_name)
        self.pairs = self.matcher.pairs
        self.ready, self.error = True, ""
        self.say(f"Номенклатура {source}: карточек {config.SUFFIX} — {len(self.mg_keys)}, "
                 f"Товаров/услуг: {sum(1 for m in self.meta.values() if m['type'] == 'Товар')}/"
                 f"{sum(1 for m in self.meta.values() if m['type'] == 'Услуга')}.")

        s = self.settings
        if s.get("src_key") not in self.warehouses.values():
            src = next((n for n in sorted(self.warehouses) if "общ" in mb.norm(n)), None)
            if src:
                s["src_name"], s["src_key"] = src, self.warehouses[src]
        if s.get("dst_key") not in self.warehouses.values():
            stores = self.store_names()
            dst = next((n for n in stores if "ленин" in mb.norm(n)), stores[0] if stores else None)
            if dst:
                s["dst_name"], s["dst_key"] = dst, self.warehouses[dst]
        mb.save_settings(s)
        self.ready, self.error = True, ""
        self.say(f"Номенклатура {source}: карточек {config.SUFFIX} — {len(self.mg_keys)}.")

    # --- остатки и цены
    def refresh(self, rebuild_prices=False, reason=None):
        """Обычное обновление всегда инкрементально: цены — только шапки документов.

        Полный пересбор базы цен (около 30 с) включается лишь явной кнопкой
        «Пересобрать цены» либо автоматически при изменении учтённых документов в 1С.
        """
        self._force_prices = bool(rebuild_prices)
        self._prices_reason = (reason or ("кнопка «Пересобрать цены»" if rebuild_prices else None))
        res = self.load_stock_and_prices()
        stock, prices, extra = res[0], res[1], res[2]
        mg_new = res[3] if len(res) > 3 else []
        extra_added = mb.apply_cards(self, extra)
        if extra_added:
            self.say(f"Догружено карточек, которых не было в сохранённом списке: {extra_added}.")
        if mg_new:
            self.say(f"Новые карточки {config.SUFFIX} из 1С: {len(mg_new)} — уже в списке пар.")
        self.last = (stock, prices)
        self.updated_at = datetime.datetime.now().strftime("%H:%M")
        self.build_items()
        if getattr(self, "price_src", ""):
            self.say(self.price_src)
        msg = f"Остатки обновлены: доступно к передаче {len(self.items)} позиций"
        if self.no_pair:
            msg += f"; без пары {config.SUFFIX}: {len(self.no_pair)} (вкладка «Без пары»)"
        self.say(msg + ".")

    def build_items(self):
        stock, prices = self.last
        src, dst = self.settings["src_key"], self.settings["dst_key"]
        found, no_pair, stats = mb.collect_items(self.noms, self.meta, self.mg_cards,
                                                stock, prices, src, dst, self.matcher)
        self.items = sorted(found.values(), key=lambda x: mb.norm(x["name"]))
        # сводка для строки статуса на странице: поз. к передаче, цены «есть/всего»
        stats["to_transfer"] = len(self.items)
        stats["priced"] = sum(1 for i in self.items if i.get("price"))
        stats["updated"] = self.updated_at
        self.no_pair, self.stats = no_pair, stats

    def set_dst(self, key):
        name = next((n for n, k in self.warehouses.items() if k == key), None)
        if name and key != self.settings.get("dst_key"):
            self.settings["dst_name"], self.settings["dst_key"] = name, key
            mb.save_settings(self.settings)
            if getattr(self, "last", None):
                self.build_items()

    def move(self, lines_in):
        by_key = {i["key"]: i for i in self.items}
        lines = []
        for l in lines_in:
            it = by_key.get(l.get("key"))
            qty = float(l.get("qty") or 0)
            if it and qty > 0:
                lines.append((it["key"], it["pair"], qty, it["name"]))
        if not lines:
            raise RuntimeError("Ничего не выбрано.")
        self.result = None
        res = self.move_work(lines)
        # время итога: без него итог вчерашней передачи выглядит как сегодняшний
        at = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
        if res.get("problems"):
            self.result = {"ok": False, "at": at,
                           "text": "Ничего не создано:\n" + "\n".join(res["problems"])}
        else:
            self.result = {"ok": True, "at": at,
                           "count": res["count"], "total": res["total"],
                           "docs": [{"title": t, "number": n} for t, n in res["done"]],
                           "text": f"Готово: {res['count']} поз. на "
                           f"{mb.money(res['total'])} ₽\n" +
                           "\n".join(f"{t} № {n} — проведён" for t, n in res["done"])}
        self.say(self.result["text"].replace("\n", "; "))
        self.refresh()


for _n in Core.BORROW:
    setattr(Core, _n, mb.App.__dict__[_n])

core = Core()

# ====================================================================== веб
app = Flask(__name__)


def check_auth():
    """Принимает сессию из cookie или Basic-авторизацию (совместимость со старыми
    закладками и проверками install_server.ps1 / setup_iis_proxy.ps1)."""
    if _session_ok(request.cookies.get(SESSION_COOKIE)):
        return True
    h = request.headers.get("Authorization", "")
    if h.startswith("Basic "):
        try:
            raw = base64.b64decode(h[6:]).decode("utf-8")
        except Exception:
            return False
        user, _, pwd = raw.partition(":")
        if pwd != PASSWORD:
            return False
        return not WEB_USER or user == WEB_USER
    return False


def auth(fn):
    @functools.wraps(fn)
    def wrap(*a, **kw):
        if not PASSWORD:
            return Response("В config.py не задан WEB_PASSWORD — страница закрыта.", 503)
        if not check_auth():
            # без WWW-Authenticate, чтобы браузер не показывал своё окно,
            # а открыл нашу форму входа (web_login.html)
            return Response("Нужен пароль", 401)
        return fn(*a, **kw)
    return wrap


def login_page():
    try:
        with open(os.path.join(HERE, "web_login.html"), encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ("<!doctype html><meta charset='utf-8'><title>Вход</title>"
                "<p>Нет файла web_login.html</p>")


@app.get("/")
def index():
    if not PASSWORD:
        return Response("В config.py не задан WEB_PASSWORD — страница закрыта.", 503)
    if not check_auth():
        return Response(login_page(), 401, {"Content-Type": "text/html; charset=utf-8"})
    with open(os.path.join(HERE, "web_page.html"), encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html")


@app.post("/api/login")
def api_login():
    """Вход по форме. Тело — JSON или form-urlencoded:
    {'login': …, 'password': …, 'remember': true}."""
    if not PASSWORD:
        return jsonify({"ok": False, "msg": "В config.py не задан WEB_PASSWORD — вход закрыт."}), 503
    d = dict(request.form)
    d.update(request.get_json(silent=True) or {})
    user = str(d.get("login") or "").strip()
    pwd = str(d.get("password") or "")
    if pwd != PASSWORD or (WEB_USER and user != WEB_USER):
        return jsonify({"ok": False, "msg": "Неверный логин или пароль"}), 401
    remember = bool(d.get("remember"))
    resp = jsonify({"ok": True, "remember": remember})
    resp.set_cookie(SESSION_COOKIE, _new_session(remember),
                    max_age=(REMEMBER_DAYS * 86400 if remember else None),
                    httponly=True, samesite="Lax")
    return resp


@app.post("/api/logout")
def api_logout():
    _drop_session(request.cookies.get(SESSION_COOKIE))
    resp = jsonify({"ok": True})
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.get("/api/state")
@auth
def state():
    s = core.settings
    stores = [{"key": core.warehouses[n], "name": n} for n in core.store_names()
              if n in core.warehouses] if core.ready else []
    return jsonify({
        "version": version(), "ready": core.ready, "busy": core.busy, "status": core.status,
        "error": core.error, "result": core.result,
        "src": s.get("src_name"), "dst": s.get("dst_key"), "stores": stores,
        "org": f"{core.org_from[1]} → {core.org_to[1]}" if core.org_from else "",
        "items": core.items,
        "no_pair": core.no_pair,
        "stats": core.stats,
        "updated": core.updated_at,
    })


@app.post("/api/refresh")
@auth
def api_refresh():
    d = request.get_json(silent=True) or {}
    if d.get("dst"):
        core.set_dst(d["dst"])
    if d.get("force_prices") and not d.get("rebuild_prices"):
        core.say("Внимание: устаревший запрос с force_prices — цены обновляются обычным "
                 "путём, полный пересбор только кнопкой «Пересобрать цены».")
    rebuild = bool(d.get("rebuild_prices"))
    title = ("Пересобираю базу цен из 1С (все документы, около 30 с)…" if rebuild
             else "Загружаю остатки и цены…")
    ok = core.run(title, lambda: core.refresh(rebuild_prices=rebuild,
                                              reason="веб-сервер"))
    return jsonify({"started": ok})


@app.post("/api/dst")
@auth
def api_dst():
    d = request.get_json(silent=True) or {}
    if core.busy:
        return jsonify({"ok": False, "msg": "Подождите окончания загрузки"})
    core.set_dst(d.get("dst"))
    return jsonify({"ok": True})


@app.post("/api/move")
@auth
def api_move():
    d = request.get_json(silent=True) or {}
    if d.get("dst") and not core.busy:
        core.set_dst(d["dst"])
    ok = core.run("Проверяю остатки и создаю документы…", lambda: core.move(d.get("lines") or []))
    return jsonify({"started": ok})


@app.post("/api/reload_noms")
@auth
def api_reload_noms():
    ok = core.run("Загружаю номенклатуру из 1С заново…", lambda: (core.init(force=True), core.refresh()))
    return jsonify({"started": ok})


@app.get("/api/log")
@auth
def api_log():
    try:
        with open(mb.LOG_FILE, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-400:]
    except Exception:
        lines = []
    return Response("".join(lines), mimetype="text/plain; charset=utf-8")


def _exit_later(code):
    def go():
        time.sleep(1.5)
        os._exit(code)
    threading.Thread(target=go, daemon=True).start()


@app.post("/api/restart")
@auth
def api_restart():
    """Перезапуск: server_run.bat сам проверит обновления на GitHub и запустит бота снова."""
    if core.busy:
        return jsonify({"ok": False, "msg": "Бот занят — дождитесь окончания операции"})
    mb.log("Перезапуск со страницы управления")
    _exit_later(0)
    return jsonify({"ok": True})


@app.post("/api/reinstall")
@auth
def api_reinstall():
    """Переустановка: заново скачать все файлы с GitHub (настройки и кэш сохраняются)."""
    if core.busy:
        return jsonify({"ok": False, "msg": "Бот занят — дождитесь окончания операции"})
    with open(VERSION_FILE, "w", encoding="utf-8") as f:
        f.write("0")
    mb.log("Переустановка со страницы управления")
    _exit_later(0)
    return jsonify({"ok": True})


def find_odata_url():
    """IIS может быть привязан к конкретному адресу сервера, и 127.0.0.1 тогда отвечает 404.
    Пробуем адрес из config.py, затем имя и все адреса этого компьютера."""
    base = config.ODATA_URL.rstrip("/")
    u = urllib.parse.urlsplit(base)
    hosts = [u.hostname]
    try:
        name = socket.gethostname()
        hosts += [name] + socket.gethostbyname_ex(name)[2]
    except Exception:
        pass
    for h in ["server1c"] + hosts:
        if h not in hosts:
            hosts.append(h)
    seen = []
    for h in hosts:
        if not h or h in seen:
            continue
        seen.append(h)
        url = f"{u.scheme}://{h}{':' + str(u.port) if u.port else ''}{u.path}"
        try:
            r = core.od.s.get(url + "/odata/standard.odata/", timeout=15)
            if r.status_code in (200, 401):
                if url != base:
                    mb.log(f"1С отвечает по адресу {url} (адрес из config.py {base} не подошёл)")
                return url
            mb.log(f"Адрес {url}: HTTP {r.status_code}")
        except Exception as e:
            mb.log(f"Адрес {url}: нет ответа ({e})")
    return base


def fix_task():
    """Снимает ограничение «останавливать задачу через 3 дня» с задачи автозапуска."""
    if os.name != "nt":
        return
    ps = ("$t=Get-ScheduledTask -TaskName 'move_bot_web' -ErrorAction SilentlyContinue; "
          "if($t -and $t.Settings.ExecutionTimeLimit -ne 'PT0S'){"
          "$t.Settings.ExecutionTimeLimit='PT0S'; Set-ScheduledTask -InputObject $t | Out-Null}")
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=60,
                       capture_output=True)
    except Exception as e:
        mb.log("Настройка задачи автозапуска не изменена: " + str(e))


def boot():
    def go():
        url = find_odata_url()
        core.od.base = url.rstrip("/") + "/odata/standard.odata/"
        core.init()
        core.refresh()
    core.run("Подключаюсь к 1С и загружаю справочники…", go)


def ensure_port_free(port):
    """Защита от второго инстанса. На Windows SO_REUSEADDR (его ставят waitress
    и werkzeug) позволяет двум процессам слушать один порт — отсюда дубли.
    Пробуем занять порт эксклюзивно: занят — выходим, дубль не нужен."""
    if not hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        return
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind(("0.0.0.0", port))
    except OSError as e:
        mb.log(f"Порт {port} уже занят ({e}) — второй инстанс не запускаю, выход")
        sys.exit(0)
    finally:
        probe.close()


def self_update():
    """Проверка обновлений при каждом запуске (нужно, если бот запускает панель ботов,
    а не server_run.bat). Если что-то обновилось — перезапускаемся уже с новыми файлами."""
    if os.environ.get("MOVE_BOT_UPDATED"):
        return
    before = version()
    try:
        import update
        update.main()
    except Exception as e:
        mb.log("Проверка обновлений не удалась: " + str(e))
        return
    if version() != before:
        mb.log(f"Установлено обновление {before} -> {version()}, перезапуск")
        os.environ["MOVE_BOT_UPDATED"] = "1"
        import sys
        os.execv(sys.executable, [sys.executable] + sys.argv)


if __name__ == "__main__":
    _load_sessions()
    ensure_port_free(PORT)
    self_update()
    mb.log(f"Веб-бот запущен, версия {version()}, порт {PORT}")
    threading.Thread(target=fix_task, daemon=True).start()
    boot()
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=PORT, threads=8)
    except ImportError:
        app.run(host="0.0.0.0", port=PORT, threaded=True)
