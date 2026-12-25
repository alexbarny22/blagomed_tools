# -*- coding: utf-8 -*-
"""
Бот передачи товара в магазин (позиции «… (МГ)»). Работает через OData публикации ut12.

Цепочка (все документы проводятся):
 1) «Пересортица товаров» на общем складе (у отправителя): Товар -> Товар (МГ);
 2) «Передача товаров между организациями» позиций (МГ)  ИП-отправитель -> ИП-магазин,
    по закупочной цене исходного товара; шапка копируется из последней такой передачи;
 3) «Перемещение товаров» (МГ) на склад магазина (у ИП-магазина) — только если в передаче
    нет склада-получателя.
 На складе магазина появляются только позиции (МГ); позиции (МГ) на общем складе в списке не показываются.
Перед созданием всё проверяется; при любой проблеме ничего не создаётся.
"""
import base64
import datetime
import json
import os
import re
import threading
import time
import traceback
import urllib.parse
import xml.etree.ElementTree as ET
import tkinter as tk
from tkinter import ttk, messagebox

import requests

import config

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(HERE, "settings.json")
LOG_FILE = os.path.join(HERE, "move_bot.log")
CACHE_FILE = os.path.join(HERE, "cache_1c.json")   # сохранённые номенклатура и описание базы
TEMPLATE_FILE = os.path.join(HERE, "transfer_template.json")  # образец шапки передачи
PRICE_CACHE = os.path.join(HERE, "prices_cache.json")  # закупочные цены, обновляются раз в день
CACHE_DAYS = getattr(config, "CACHE_DAYS", 30)
CACHE_VERSION = 3                                   # старые (неполные) файлы перезагружаются       # полная перезагрузка не чаще раза в N дней
EMPTY = "00000000-0000-0000-0000-000000000000"

DOC_TRANSFER = "Document_ПередачаТоваровМеждуОрганизациями"
DOC_MOVE = "Document_ПеремещениеТоваров"
DOC_SORT = "Document_ПересортицаТоваров"
DOC_PRICE = "Document_УстановкаЦенНоменклатуры"
REQUIRED = ["Catalog_Склады", "Catalog_Номенклатура", "Catalog_Организации", "Catalog_ВидыЦен",
            DOC_TRANSFER, DOC_MOVE, DOC_SORT]
STOCK_REGS = ["AccumulationRegister_СвободныеОстатки", "AccumulationRegister_ТоварыНаСкладах"]
PRICE_REGS = ["InformationRegister_ЦеныНоменклатуры25", "InformationRegister_ЦеныНоменклатуры"]
MG_SELECT = "Ref_Key,Description,IsFolder,DeletionMark,Артикул,Code,ТипНоменклатуры"

# поля шапки образца, которые не копируем
TPL_SKIP = {"Ref_Key", "DataVersion", "DeletionMark", "Number", "Date", "Posted",
            "Комментарий", "Товары", "ВидЦены_Key", "Склад_Key", "СкладПолучатель_Key",
            "Организация_Key", "ОрганизацияПолучатель_Key"}
# поля строки образца, которые копируем
ROW_COPY = {"СтавкаНДС_Key", "СтавкаНДС", "НалогообложениеНДС"}


# ---------------------------------------------------------------- утилиты
def norm(s):
    s = (s or "").replace("ё", "е").replace("Ё", "Е").lower()
    return re.sub(r"\s+", " ", s).strip()


_suffix_core = re.escape(norm(config.SUFFIX).strip("() "))
SUFFIX_RE = re.compile(r"\s*\(\s*" + _suffix_core + r"\s*\)\s*", re.IGNORECASE)


MAPPING_FILE = os.path.join(HERE, "mapping.csv")


def load_mapping():
    """Ручное сопоставление: {норм. имя на общем складе: норм. имя карточки (МГ)}.
    Файл mapping.csv: «Общий склад;Магазин (МГ)», по строке на пару."""
    res = {}
    try:
        with open(MAPPING_FILE, encoding="utf-8-sig") as f:
            for i, line in enumerate(f):
                parts = line.rstrip("\r\n").split(";")
                if len(parts) < 2 or not parts[0].strip() or not parts[1].strip():
                    continue
                if i == 0 and norm(parts[0]).startswith("общий"):
                    continue          # заголовок
                res[norm_key(parts[0].strip('"'))] = norm_key(parts[1].strip('"'))
    except FileNotFoundError:
        pass
    except Exception as e:
        log("mapping.csv не прочитан: " + str(e))
    return res


def mg_base(nn):
    """Нормализованное имя без «(МГ)» (где бы суффикс ни стоял) — для поиска пары."""
    return norm(SUFFIX_RE.sub(" ", nn))


# ---------------------------------------------------------------- сопоставление (МГ)
# Одно и то же сравнение используют и окно (App), и серверная версия (web.py→Core).
_HOMO = str.maketrans({"a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х",
                       "y": "у", "k": "к", "m": "м", "t": "т", "h": "н"})
_PUNCT_RE = re.compile(r"\s*([,;:/().])\s*")


def norm_key(s):
    """Нормализация для сравнения названий: регистр, ё, латиница-двойники,
    лишние пробелы и запятые, знаки препинания с пробелами вокруг."""
    s = norm(s).translate(_HOMO)
    s = re.sub(r"[«»\"']", "", s)
    s = _PUNCT_RE.sub(r"\1", s)
    return re.sub(r"\s+", " ", s).strip(" ,;")


# хвостовые слова цвета: «… (синтепух) черный» и «… серый» — одна и та же карточка (МГ)
COLOR_TAILS = ("черный", "черная", "черное", "черн", "серый", "серая", "серое", "сер",
               "бежевый", "бежевая", "беж", "хаки", "синий", "синяя", "синее", "син",
               "белый", "белая", "белое", "бел", "красный", "красная", "красное", "красн",
               "розовый", "розовая", "розов", "голубой", "голубая", "голуб",
               "фиолетовый", "фиолетовая", "фиол", "бирюзовый", "бирюзовая", "бирюз",
               "коричневый", "коричневая", "корич", "желтый", "желтая", "желт",
               "зеленый", "зеленая", "зелен")
_COLOR_RE = re.compile(r"[ ,;\-]*(" + "|".join(COLOR_TAILS) + r")$")


def strip_color(nn):
    """Снимает у нормализованного названия хвостовое слово цвета (один раз)."""
    return _COLOR_RE.sub("", nn).strip(" ,;-")


class Matcher:
    """Сопоставление позиции общего склада с карточкой «… (МГ)».

    Приоритет: mapping.csv → точное совпадение названия без «(МГ)» → совпадение
    после снятия хвостового слова цвета (только если такая карточка (МГ) ровно одна).
    """

    def __init__(self, mapping=None, pairs_multi=None, mg_by_name=None):
        self.mapping = mapping or {}
        self.multi = pairs_multi or {}
        self.by_name = mg_by_name or {}
        self.pairs = {b: ks[0] for b, ks in self.multi.items() if len(ks) == 1}

    def pair(self, name):
        """(ключ карточки (МГ) или None, как нашли: mapping/exact/color/none)."""
        nn = norm_key(name)
        target = self.mapping.get(nn)
        if target:
            key = self.by_name.get(target)
            if key:
                return key, "mapping"
        base = mg_base(nn)
        key = self.pairs.get(base)
        if key:
            return key, "exact"
        core = strip_color(base)
        if core and core != base:
            keys = self.multi.get(core) or []
            if len(keys) == 1:
                return keys[0], "color"
        return None, "none"

    def explain(self, reason):
        return {"mapping": "пара из mapping.csv", "exact": "совпало название",
                "color": "совпало название без цвета", "none": "нет карточки"}.get(reason, reason)


def split_nomenclature(cards):
    """Делит карточки номенклатуры на позиции и карточки «(МГ)».

    Возвращает (noms {ключ: название}, mg_cards {ключ: название},
    pairs_multi {база: [ключи (МГ)]}, mg_by_name {норм. название: ключ}, mg_keys)."""
    noms, mg_cards, multi, by_name, mg_keys = {}, {}, {}, {}, set()
    for n in cards:
        if n.get("IsFolder") or n.get("DeletionMark"):
            continue
        name = n.get("Description") or ""
        nn = norm_key(name)
        if SUFFIX_RE.search(nn):
            multi.setdefault(mg_base(nn), []).append(n["Ref_Key"])
            by_name[nn] = n["Ref_Key"]
            mg_cards[n["Ref_Key"]] = name
            mg_keys.add(n["Ref_Key"])
        else:
            noms[n["Ref_Key"]] = name
    return noms, mg_cards, multi, by_name, mg_keys


def card_meta(card):
    """Тип и артикул карточки — для фильтра «только Товары» и диагностики."""
    return {"type": card.get("ТипНоменклатуры") or "",
            "article": card.get("Артикул") or "", "code": card.get("Code") or ""}


def is_product(meta):
    """Товар ли это (услуги и работы в передаче не участвуют)."""
    return (meta or {}).get("type") in ("", "Товар")


def fetch_mg_cards(od):
    """Карточки «(МГ)» из 1С — один лёгкий запрос (только шапки, ~0,1 с).

    Отбор по названию делает 1С (substringof), поэтому полная перезагрузка
    номенклатуры не нужна: карточка, заведённая только что, видна сразу."""
    return od.get_all("Catalog_Номенклатура",
                      {"$filter": "substringof('%s',Description)" % config.SUFFIX,
                       "$select": MG_SELECT},
                      page=2000, label="Карточки " + config.SUFFIX)


def diff_mg_cards(rows, mg_cards, noms):
    """Какие карточки из ответа 1С надо дописать в память: новые и переименованные."""
    out = []
    for n in rows:
        key, name = n.get("Ref_Key"), n.get("Description") or ""
        if not key or n.get("IsFolder") or n.get("DeletionMark"):
            continue
        if not SUFFIX_RE.search(norm_key(name)):
            continue                      # «(МГ)» не хвостовой суффикс — не пара
        old = mg_cards.get(key) or noms.get(key)
        if old is None or norm_key(old) != norm_key(name):
            out.append(n)
    return out


def apply_cards(state, cards):
    """Дописывает карточки в наборы номенклатуры (окно move_bot.App или web.Core).

    Работает и с новыми, и с переименованными карточками: старое название
    убирается, Matcher пересобирается. Возвращает число применённых карточек."""
    if not cards:
        return 0
    for n in cards:                       # переименованные — сначала убрать старое
        key = n["Ref_Key"]
        old = state.mg_cards.get(key) or state.noms.get(key)
        if not old:
            continue
        old_nn = norm_key(old)
        state.mg_by_name.pop(old_nn, None)
        state.noms.pop(key, None)
        base = mg_base(old_nn)
        rest = [k for k in state.pairs_multi.get(base, []) if k != key]
        if rest:
            state.pairs_multi[base] = rest
        else:
            state.pairs_multi.pop(base, None)
    noms_add, mg_add, multi_add, by_name_add, keys_add = split_nomenclature(cards)
    for n in cards:
        state.meta[n["Ref_Key"]] = card_meta(n)
    state.noms.update(noms_add)
    state.mg_cards.update(mg_add)
    for base, keys in multi_add.items():
        state.pairs_multi[base] = list(dict.fromkeys(state.pairs_multi.get(base, []) + keys))
    state.mg_by_name.update(by_name_add)
    state.mg_keys |= keys_add
    state.matcher = Matcher(state.mapping, state.pairs_multi, state.mg_by_name)
    state.pairs = state.matcher.pairs
    return len(cards)


def cache_add_cards(od, cards):
    """Дописывает карточки в файл кэша и сверяет число карточек с 1С.

    Без этого число карточек в файле разойдётся с базой, и при следующем запуске
    номенклатура будет загружена заново целиком (несколько минут)."""
    cards = [n for n in cards if n.get("Ref_Key")]
    if not cards:
        return
    cache = load_cache()
    if not cache.get("noms"):
        return
    by_key = {n.get("Ref_Key"): n for n in cache["noms"]}
    for n in cards:
        key = n["Ref_Key"]
        old = by_key.get(key)
        if old is not None:
            old["Description"] = n.get("Description") or old.get("Description")
            continue
        by_key[key] = {k: n.get(k) for k in ("Ref_Key", "Description", "IsFolder",
                                             "DeletionMark", "Артикул", "Code",
                                             "ТипНоменклатуры")}
    cache["noms"] = list(by_key.values())
    try:
        cache["count"] = od.count("Catalog_Номенклатура")
    except Exception as e:
        log("Кэш номенклатуры: не удалось сверить число карточек — " + str(e)[:200])
        cache["count"] = len(cache["noms"])
    cache["saved"] = datetime.datetime.now().replace(microsecond=0).isoformat()
    save_cache(cache)


def collect_items(noms, meta, mg_cards, stock, prices, src, dst, matcher):
    """Список к передаче + диагностика «без пары (МГ)».

    Возвращает (items {ключ: словарь}, no_pair [словари], stats {счётчики})."""
    items, no_pair, mg_on_src = {}, [], []
    for key, name in noms.items():
        st = stock.get((key, src))
        if not st or st[0] <= 0:
            continue
        m = meta.get(key) or {}
        if not is_product(m):
            continue                       # услуга/работа — не товар, в списке не нужна
        pair, reason = matcher.pair(name)
        if not pair:
            no_pair.append({"key": key, "name": name, "article": m.get("article") or "",
                            "free": st[1], "reason": reason})
            continue
        items[key] = {"key": key, "name": name, "pair": pair, "price": prices.get(key),
                      "free": st[1], "store": stock.get((pair, dst), [0.0, 0.0])[0],
                      "match": reason}
    # карточки «(МГ)», у которых есть остаток на общем складе: переносить нечего
    # (пересортица делается из обычной позиции), но такие остатки надо видеть
    for key, name in mg_cards.items():
        st = stock.get((key, src))
        if st and st[0] > 0:
            m = meta.get(key) or {}
            mg_on_src.append({"key": key, "name": name, "article": m.get("article") or "",
                              "free": st[1], "reason": "already_mg"})
    stats = {"services": sum(1 for k, _ in noms.items()
                             if (meta.get(k) or {}).get("type") == "Услуга"),
             "no_pair": len(no_pair), "mg_on_src": len(mg_on_src)}
    no_pair.sort(key=lambda x: norm(x["name"]))
    mg_on_src.sort(key=lambda x: norm(x["name"]))
    return items, no_pair + mg_on_src, stats


def fmt(v):
    if v is None:
        return "—"
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return ("%.3f" % v).rstrip("0").rstrip(".")


def money(v):
    if v is None:
        return "—"
    return f"{v:,.2f}".replace(",", " ").replace(".", ",")


def log(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cache(d):
    try:
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, CACHE_FILE)
    except Exception as e:
        log("Не удалось сохранить кэш: " + str(e))


def save_settings(d):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- OData
class OData:
    def __init__(self):
        self.base = config.ODATA_URL.rstrip("/") + "/odata/standard.odata/"
        token = base64.b64encode(
            f"{config.ONEC_USER}:{config.ONEC_PASSWORD}".encode("utf-8")).decode()
        self.s = requests.Session()
        self.s.headers.update({"Authorization": "Basic " + token,
                               "Accept": "application/json"})
        self.props = {}
        self.sets = set()
        self.progress = None

    @staticmethod
    def _err(r):
        try:
            j = r.json()
            msg = j.get("odata.error", {}).get("message", {}).get("value") or r.text
        except Exception:
            msg = r.text
        return f"HTTP {r.status_code}: {msg[:1500]}"

    def get(self, path, params=None, tries=3):
        p = {"$format": "json"}
        p.update(params or {})
        last = None
        for attempt in range(tries):
            try:
                r = self.s.get(self.base + path, params=p, timeout=600)
            except requests.RequestException as e:
                last = f"{path}: нет ответа от 1С ({e})"
            else:
                if r.status_code == 200:
                    return r.json().get("value", [])
                last = f"{path}: {self._err(r)}"
                if r.status_code not in (500, 502, 503, 504):
                    break
            time.sleep(5 * (attempt + 1))
        raise RuntimeError(last)

    def get_all(self, path, params=None, page=500, label=None, order=None):
        """Загрузка порциями ($top/$skip) — большие таблицы одним запросом 1С не отдаёт.
        Порции идут с сортировкой ($orderby), иначе 1С может отдать страницы внахлёст
        (одни строки дважды, другие ни разу)."""
        res, seen, skip = [], set(), 0
        while True:
            p = dict(params or {})
            p.update({"$top": str(page), "$skip": str(skip)})
            if order:
                p["$orderby"] = order
            try:
                chunk = self.get(path, p)
            except RuntimeError as e:
                if skip == 0 and "HTTP 400" in str(e):
                    if order:
                        log(f"{path}: сортировка не поддерживается — {e}")
                        return self.get_all(path, params, page, label, None)
                    return self.get(path, params)   # таблица не поддерживает порции
                raise
            for row in chunk:
                k = row.get("Ref_Key") or json.dumps(row, sort_keys=True, ensure_ascii=False)
                if k not in seen:
                    seen.add(k)
                    res.append(row)
            if label and self.progress:
                self.progress(f"{label}: загружено {len(res)}…")
            if len(chunk) < page:
                return res
            skip += page

    @staticmethod
    def or_batches(keys, make, limit=1400):
        """Делит ключи на пачки так, чтобы закодированный адрес запроса был короче limit
        (веб-сервер 1С по умолчанию отбрасывает запросы длиннее ~2000 символов,
        а каждая русская буква в адресе занимает 6 символов)."""
        batch = []
        for k in keys:
            trial = batch + [k]
            if batch and len(urllib.parse.quote(make(trial))) > limit:
                yield batch
                batch = [k]
            else:
                batch = trial
        if batch:
            yield batch

    def get_by_keys(self, entity, keys, select):
        """Карточки по списку ключей (небольшими пачками)."""
        res, keys = [], list(keys)
        make = lambda part: " or ".join(f"Ref_Key eq guid'{k}'" for k in part)
        try:
            for part in self.or_batches(keys, make):
                res += self.get(entity, {"$filter": make(part), "$select": select})
            return res
        except RuntimeError as e:
            log(f"{entity}: отбор по ключам не разрешён ({str(e)[:200]}) — читаю по одному")
        # запасной путь: обращение к каждой записи по ключу (без отбора «ГДЕ»)
        res = []
        for k in keys:
            try:
                r = self.s.get(f"{self.base}{entity}(guid'{k}')",
                               params={"$format": "json", "$select": select}, timeout=120)
                if r.status_code == 200:
                    res.append(r.json())
                else:
                    log(f"{entity}({k}): {self._err(r)[:200]}")
            except requests.RequestException as e:
                log(f"{entity}({k}): нет ответа ({e})")
        return res

    def load_meta(self):
        r = self.s.get(self.base + "$metadata", timeout=600,
                       headers={"Accept": "application/xml"})
        if r.status_code != 200:
            raise RuntimeError("Не удалось получить описание базы: " + self._err(r))
        root = ET.fromstring(r.content)
        for el in root.iter():
            tag = el.tag.split("}")[-1]
            if tag in ("EntityType", "ComplexType"):
                self.props[el.get("Name")] = {
                    c.get("Name") for c in el
                    if c.tag.split("}")[-1] in ("Property", "NavigationProperty")}
            elif tag == "EntitySet":
                self.sets.add(el.get("Name"))

    def count(self, entity):
        r = self.s.get(self.base + entity + "/$count", timeout=120)
        if r.status_code != 200:
            raise RuntimeError(self._err(r))
        return int(r.text.strip().lstrip("\ufeff"))

    def has(self, type_name, field):
        return field in self.props.get(type_name, set())

    def only_existing(self, type_name, data):
        known = self.props.get(type_name)
        if not known:
            return data
        return {k: v for k, v in data.items() if k in known}

    def create(self, entity, body):
        r = self.s.post(self.base + entity, params={"$format": "json"},
                        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json;charset=utf-8"},
                        timeout=600)
        if r.status_code not in (200, 201):
            raise RuntimeError(self._err(r))
        return r.json()

    def is_posted(self, entity, key):
        try:
            r = self.s.get(f"{self.base}{entity}(guid'{key}')",
                           params={"$format": "json", "$select": "Posted"}, timeout=120)
            return r.status_code == 200 and bool(r.json().get("Posted"))
        except Exception:
            return False

    def post_doc(self, entity, key):
        """Проведение. Если веб-сервер 1С не дождался ответа (502/503/504 или обрыв),
        проверяем, не провёлся ли документ всё-таки, и при необходимости повторяем."""
        last = None
        for attempt in range(3):
            try:
                r = self.s.post(f"{self.base}{entity}(guid'{key}')/Post",
                                params={"PostingModeOperational": "false", "$format": "json"},
                                timeout=600)
                if r.status_code in (200, 204):
                    return
                last = self._err(r)
                if r.status_code not in (502, 503, 504) or "Не удалось провести" in last:
                    break       # отказ самой 1С (остатки, незаполненные поля…) — повтор не поможет
            except requests.RequestException as e:
                last = f"нет ответа от 1С ({e})"
            time.sleep(10 * (attempt + 1))
            if self.is_posted(entity, key):
                log(f"{entity}: ответ 1С потерялся, но документ проведён")
                return
            log(f"{entity}: проведение не прошло ({last}) — повтор")
        raise RuntimeError(last)

    def _balance(self, reg, condition, label=None):
        """Остатки виртуальной таблицы с условием отбора на стороне 1С.
        Пробует Condition (быстро), затем $filter, затем всё целиком (медленно)."""
        for cond in (condition.replace("'", "''"), condition):   # два варианта записи кавычек
            try:
                return self.get_all(f"{reg}/Balance(Condition='{cond}')", page=2000, label=label)
            except RuntimeError as e:
                log(f"Остатки: Condition не подошёл — {e}")
        try:
            return self.get_all(reg + "/Balance", {"$filter": condition}, page=2000, label=label)
        except RuntimeError as e:
            log(f"Остатки: $filter не подошёл — {e}")
        if self._need_local_filter:      # всё уже загружено предыдущим запросом
            return []
        self._need_local_filter = True
        return self.get_all(reg + "/Balance", page=2000, label=label,
                            order="Номенклатура_Key,Склад_Key")

    def stock(self, src_key, store_keys=(), mg_keys=()):
        """{(номенклатура, склад): [в наличии, свободно]}.
        Общий склад — все позиции; склады магазинов — только позиции (МГ)."""
        reg = next((r for r in STOCK_REGS if r in self.sets), None)
        if not reg:
            raise RuntimeError("В OData нет регистров остатков (запустите setup_odata_move.bat).")
        self._need_local_filter = False
        rows = self._balance(reg, f"Склад_Key eq guid'{src_key}'", label="Остатки общего склада")
        if any(r.get("Склад_Key") not in (src_key, None) for r in rows):
            # 1С приняла запрос, но отбор не применила — вернулись все склады; дальше не дублируем
            log("Остатки: отбор по складу 1С проигнорировала — фильтрую сам")
            self._need_local_filter = True
        store_keys, mg_keys = list(store_keys), list(mg_keys)
        if store_keys and mg_keys and not self._need_local_filter:
            # по одному складу магазина за запрос: адрес короткий (веб-сервер 1С режет длинные),
            # а товаров в магазине немного; лишнее (не МГ) отбрасывается ниже
            for n, wh in enumerate(store_keys, 1):
                part = self._balance(reg, f"Склад_Key eq guid'{wh}'")
                rows += part
                if self._need_local_filter:   # отбор не сработал — уже загружено всё
                    break
                if self.progress:
                    self.progress(f"Остатки магазинов: склад {n} из {len(store_keys)}…")
        allowed_wh = {src_key} | set(store_keys)
        allowed_mg = set(mg_keys)
        res, seen = {}, set()
        for row in rows:
            sig = json.dumps(row, sort_keys=True, ensure_ascii=False)
            if sig in seen:          # одна и та же строка из разных запросов — считаем один раз
                continue
            seen.add(sig)
            nom, wh = row.get("Номенклатура_Key"), row.get("Склад_Key")
            if not nom or not wh:
                continue
            if wh != src_key and (wh not in allowed_wh or nom not in allowed_mg):
                continue
            nal = float(row.get("ВНаличииBalance") or 0)
            rez = sum(float(v or 0) for k, v in row.items()
                      if k.startswith("ВРезерве") and k.endswith("Balance"))
            cur = res.setdefault((nom, wh), [0.0, 0.0])
            cur[0] += nal
            cur[1] += nal - rez
        return res

    def get_by_field(self, entity, field, keys, extra_filter="", select=None, page=20):
        """Строки, где field равно одному из keys (пачками по 20 — короткие запросы)."""
        res, keys, done = [], list(keys), 0

        def make(part):
            flt = "(" + " or ".join(f"{field} eq guid'{k}'" for k in part) + ")"
            return (extra_filter + " and " + flt) if extra_filter else flt

        for part in self.or_batches(keys, make):
            p = {"$filter": make(part)}
            if select:
                p["$select"] = select
            res += self.get(entity, p)
            done += len(part)
            if self.progress:
                self.progress(f"Цены: проверено {done} из {len(keys)} позиций…")
        return res

    def prices(self, price_type_key, keys=None):
        """{номенклатура: цена} — последняя действующая цена указанного вида.
        keys — только для этих позиций (быстро); None — по всей базе (медленно).
        Источники: оба регистра цен + проведённые документы «Установка цен номенклатуры»."""
        pt_flt = f"ВидЦены_Key eq guid'{price_type_key}'"
        keys = list(keys) if keys is not None else None
        if keys is not None and not keys:
            self.price_info = "нет позиций для поиска цен"
            return {}
        all_rows, info = [], []

        # 1. регистры цен
        for reg in PRICE_REGS:
            rt = reg + "_RecordType"
            rows = None
            if keys is not None and rt in self.sets:
                try:
                    rows = self.get_by_field(rt, "Номенклатура_Key", keys, pt_flt)
                except RuntimeError as e:
                    log(f"Цены: {rt} по списку позиций не прочитан — {e}")
            if rows is None and keys is not None and reg in self.sets:
                # регистр доступен только наборами записей — отбираем наборы, где есть наши позиции
                rows = []
                try:
                    make = lambda part: "RecordSet/any(d: " + " or ".join(
                        f"d/Номенклатура_Key eq guid'{k}'" for k in part) + ")"
                    for part in self.or_batches(keys, make):
                        rows += self.get(reg, {"$filter": make(part)})
                except RuntimeError as e:
                    log(f"Цены: отбор наборов {reg} не поддерживается — {e}")
                    rows = None
                if rows is None:
                    info.append(f"{reg.split('_', 1)[1]}: пропущен (только документы)")
                    continue
            if rows is None and keys is None:   # общий способ — вся таблица
                for path, params, page in ((rt, {"$filter": pt_flt}, 2000),
                                           (reg + "/SliceLast", None, 2000),
                                           (reg, None, 200)):
                    if path.split("/")[0] not in self.sets:
                        continue
                    try:
                        rows = self.get_all(path, params, page=page, label="Цены")
                        break
                    except RuntimeError as e:
                        log(f"Цены: {path} не подошёл — {e}")
            if rows is None:
                continue
            info.append(f"{reg.split('_', 1)[1]}: {len(self._latest_prices(rows, price_type_key))}")
            all_rows += rows

        # 2. документы «Установка цен номенклатуры» (проведённые)
        doc = "Document_УстановкаЦенНоменклатуры"
        tab = doc + "_Товары"
        if doc in self.sets and tab in self.sets:
            try:
                has_pt = self.has(tab + "_RowType", "ВидЦены_Key") or not self.props.get(tab + "_RowType")
                if keys is not None:
                    rows = self.get_by_field(tab, "Номенклатура_Key", keys)
                    rows = [r for r in rows if r.get("ВидЦены_Key", price_type_key) == price_type_key]
                    heads = self.get_by_keys(doc, {r.get("Ref_Key") for r in rows if r.get("Ref_Key")},
                                             "Ref_Key,Date,Posted,DeletionMark")
                else:
                    heads = self.get_all(doc, {"$select": "Ref_Key,Date,Posted,DeletionMark"},
                                         page=2000, label="Установки цен", order="Ref_Key")
                    rows = self.get_all(tab, {"$filter": pt_flt} if has_pt else None,
                                        page=2000, label="Строки установок цен")
                dates = {d["Ref_Key"]: d.get("Date") for d in heads
                         if d.get("Posted") and not d.get("DeletionMark")}
                conv = [{"ВидЦены_Key": r.get("ВидЦены_Key", price_type_key),
                         "Номенклатура_Key": r.get("Номенклатура_Key"),
                         "Характеристика_Key": r.get("Характеристика_Key"),
                         "Цена": r.get("Цена"), "Period": dates[r["Ref_Key"]]}
                        for r in rows if dates.get(r.get("Ref_Key"))]
                info.append(f"документы установки цен: {len(self._latest_prices(conv, price_type_key))}")
                all_rows += conv
            except RuntimeError as e:
                log("Цены из документов не прочитаны — " + str(e)[:500])
                info.append("документы установки цен: ошибка чтения")
        else:
            info.append("документы установки цен: не опубликованы в OData")

        res = self._latest_prices(all_rows, price_type_key)
        if keys is not None:
            left = [k for k in keys if k not in res]
            if left:
                got = self.slice_last_prices(price_type_key, left)
                if got:
                    info.append(f"срез последних по позициям: {len(got)}")
                    res.update(got)
        if keys is not None and not res:
            sample = all_rows[:3]
            log(f"Цены: ничего не найдено. Ключ вида цены {price_type_key}; строк получено {len(all_rows)}; "
                f"пример: {json.dumps(sample, ensure_ascii=False)[:1500]}")
            for name in (PRICE_REGS + ["Document_УстановкаЦенНоменклатуры_Товары"]):
                for t in (name + "_RecordType", name + "_RowType", name):
                    if t in self.props:
                        log(f"Поля {t}: {', '.join(sorted(self.props[t]))}")
                        break
        if keys is not None:
            info.append(f"цена найдена у {len(res)} из {len(keys)} позиций")
        self.price_info = "; ".join(info)
        log("Источники закупочных цен — " + self.price_info)
        return res

    def slice_last_prices(self, price_type_key, keys):
        """Последняя цена по каждой позиции отдельным коротким запросом к срезу последних."""
        res = {}
        for reg in PRICE_REGS:
            if reg not in self.sets:
                continue
            todo = [k for k in keys if k not in res]
            if not todo:
                break
            for n, k in enumerate(todo, 1):
                cond = f"ВидЦены_Key eq guid'{price_type_key}' and Номенклатура_Key eq guid'{k}'"
                rows = None
                for c in (cond, cond.replace("'", "''")):
                    try:
                        rows = self.get(f"{reg}/SliceLast(Condition='{c}')")
                        break
                    except RuntimeError as e:
                        err = e
                if rows is None:
                    log(f"Цены: срез последних {reg} недоступен — {str(err)[:300]}")
                    break
                got = self._latest_prices(rows, price_type_key)
                if got.get(k):
                    res[k] = got[k]
                if self.progress:
                    self.progress(f"Цены (срез): {n} из {len(todo)} позиций…")
        return res

    @staticmethod
    def _latest_prices(rows, price_type_key):
        now = datetime.datetime.now().isoformat()
        best = {}   # ном -> (без характеристики?, период, цена)
        def take(r):
            if r.get("ВидЦены_Key") != price_type_key or r.get("Active") is False:
                return
            nom = r.get("Номенклатура_Key")
            price = float(r.get("Цена") or 0)
            period = r.get("Period") or ""
            if not nom or price <= 0 or period > now:
                return
            plain = (r.get("Характеристика_Key") or EMPTY) == EMPTY
            cand = (plain, period, price)
            if nom not in best or cand[:2] > best[nom][:2]:
                best[nom] = cand
        for r in rows:
            if isinstance(r.get("RecordSet"), list):
                for rr in r["RecordSet"]:
                    take(rr)
            else:
                take(r)
        return {k: v[2] for k, v in best.items()}


# ---------------------------------------------------------------- окно
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Передача в магазин (МГ)")
        self.geometry("1150x700")
        self.minsize(850, 500)
        self.od = OData()
        self.settings = load_settings()
        self.warehouses = {}
        self.org_from = self.org_to = None      # (ключ, название)
        self.price_type = None                  # ключ вида цены
        self.noms, self.pairs, self.items, self.mg_keys = {}, {}, {}, set()
        self.mg_by_name, self.mapping = {}, {}
        self.pairs_multi, self.meta, self.mg_cards = {}, {}, {}
        self.matcher = Matcher()
        self.no_pair, self.stats = [], {}
        self.busy = False
        self._last_progress = 0.0
        self.od.progress = self.progress_from_thread
        self._build()
        self.after(100, self.startup)

    # ---------- интерфейс
    def _build(self):
        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        self.lbl_wh = ttk.Label(top, text="Склады: —", font=("Segoe UI", 10, "bold"))
        self.lbl_wh.pack(side="left")
        self.var_dst = tk.StringVar()
        self.cb_dst = ttk.Combobox(top, textvariable=self.var_dst, state="readonly", width=34,
                                   font=("Segoe UI", 10, "bold"))
        self.cb_dst.pack(side="left", padx=(4, 0))
        self.cb_dst.bind("<<ComboboxSelected>>", self.on_dst_change)
        ttk.Button(top, text="Склады…", command=self.choose_warehouses).pack(side="right")
        self.lbl_org = ttk.Label(self, padding=(10, 0), foreground="#444", text="")
        self.lbl_org.pack(fill="x")

        sf = ttk.Frame(self, padding=(10, 4))
        sf.pack(fill="x")
        ttk.Label(sf, text="Поиск:").pack(side="left")
        self.var_search = tk.StringVar()
        self.var_search.trace_add("write", lambda *a: self.render())
        ttk.Entry(sf, textvariable=self.var_search).pack(side="left", fill="x", expand=True, padx=6)
        self.var_only_checked = tk.BooleanVar(value=False)
        ttk.Checkbutton(sf, text="Только отмеченные", variable=self.var_only_checked,
                        command=self.render).pack(side="left")

        mid = ttk.Frame(self, padding=(10, 6))
        mid.pack(fill="both", expand=True)
        cols = ("chk", "name", "free", "store", "price", "qty")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="browse")
        heads = {"chk": "✓", "name": "Номенклатура (общий склад)", "free": "Свободно на общем",
                 "store": "В магазине (МГ)", "price": "Закуп. цена", "qty": "Передать"}
        widths = {"chk": 40, "name": 560, "free": 125, "store": 120, "price": 110, "qty": 100}
        for c in cols:
            self.tree.heading(c, text=heads[c])
            self.tree.column(c, width=widths[c], anchor="w" if c == "name" else "center",
                             stretch=(c == "name"))
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("off", foreground="#9a9a9a")
        self.tree.tag_configure("checked", background="#e3f3e6")
        self.tree.tag_configure("over", background="#ffd8d8")
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<Double-1>", self.on_double)
        self.tree.bind("<space>", self.on_space)

        ttk.Label(self, padding=(10, 0), foreground="#666",
                  text="Клик по ✓ — отметить. Двойной клик по строке — ввести количество. "
                       "Серые позиции нельзя передать: нет карточки «… (МГ)» или закупочной цены."
                  ).pack(fill="x")

        bot = ttk.Frame(self, padding=(10, 8))
        bot.pack(fill="x")
        self.btn_refresh = ttk.Button(
            bot, text="Обновить остатки",
            command=lambda: self.refresh(reason="кнопка «Обновить остатки»"))
        self.btn_refresh.pack(side="left")
        ttk.Button(bot, text="Снять отметки", command=self.clear_checks).pack(side="left", padx=6)
        # обычное обновление цен — только шапки документов (1–2 с), без пересбора базы
        self.btn_prices = ttk.Button(
            bot, text="Обновить цены",
            command=lambda: self.refresh(reason="кнопка «Обновить цены»"))
        self.btn_prices.pack(side="left", padx=(0, 6))
        self.btn_rebuild = ttk.Button(bot, text="Пересобрать цены…", command=self.rebuild_prices)
        self.btn_rebuild.pack(side="left", padx=(0, 6))
        self.btn_noms = ttk.Button(bot, text="Обновить номенклатуру", command=self.reload_noms)
        self.btn_noms.pack(side="left")
        self.lbl_sum = ttk.Label(bot, text="")
        self.lbl_sum.pack(side="left", padx=12)
        self.btn_move = ttk.Button(bot, text="Передать отмеченное", command=self.do_move)
        self.btn_move.pack(side="right")

        self.txt = tk.Text(self, height=7, wrap="word", font=("Consolas", 9))
        self.txt.pack(fill="x", padx=10, pady=(0, 10))
        self.txt.configure(state="disabled")

    def say(self, msg):
        log(msg)
        self.txt.configure(state="normal")
        self.txt.insert("end", datetime.datetime.now().strftime("%H:%M:%S  ") + msg + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def set_busy(self, on, msg=None):
        self.busy = on
        st = "disabled" if on else "normal"
        self.btn_move.configure(state=st)
        self.btn_refresh.configure(state=st)
        self.btn_noms.configure(state=st)
        self.btn_prices.configure(state=st)
        self.configure(cursor="watch" if on else "")
        if msg:
            self.say(msg)

    def progress_from_thread(self, msg):
        now = time.time()
        if now - self._last_progress < 3:      # не чаще раза в 3 сек
            return
        self._last_progress = now
        self.after(0, lambda: self.say(msg))

    def run_bg(self, fn, done, msg):
        self.set_busy(True, msg)

        def worker():
            try:
                res, err = fn(), None
            except Exception as e:
                res, err = None, str(e)
                log(traceback.format_exc())
            self.after(0, lambda: self._finish(res, err, done))

        threading.Thread(target=worker, daemon=True).start()

    def _finish(self, res, err, done):
        self.set_busy(False)
        if err:
            self.say("ОШИБКА: " + err.replace("\n", " "))
            messagebox.showerror("Ошибка", err[:2500])
            return
        done(res)

    # ---------- старт
    def startup(self, force=False):
        def check_missing(od):
            missing = [x for x in REQUIRED if x not in od.sets]
            if not any(r in od.sets for r in STOCK_REGS):
                missing.append("регистр остатков (СвободныеОстатки / ТоварыНаСкладах)")
            if not any(r in od.sets for r in PRICE_REGS):
                missing.append("регистр цен (ЦеныНоменклатуры25 / ЦеныНоменклатуры)")
            return missing

        def work():
            od = self.od
            cache = {} if force else load_cache()
            fresh = False
            if cache.get("saved"):
                age = datetime.datetime.now() - datetime.datetime.fromisoformat(cache["saved"])
                fresh = age.days < CACHE_DAYS

            # описание базы: из файла, если он свежий и в нём есть всё нужное
            used_cached_meta = False
            if fresh and cache.get("meta"):
                od.props = {k: set(v) for k, v in cache["meta"]["props"].items()}
                od.sets = set(cache["meta"]["sets"])
                used_cached_meta = not check_missing(od)
            if not used_cached_meta:
                od.props, od.sets = {}, set()
                od.load_meta()
                cache.pop("noms", None)        # вместе с описанием обновим и номенклатуру
            missing = check_missing(od)
            if missing:
                return {"missing": missing}

            whs = od.get("Catalog_Склады", {"$select": "Ref_Key,Description,IsFolder,DeletionMark"})
            orgs = od.get("Catalog_Организации", {"$select": "Ref_Key,Description,DeletionMark"})
            pts = od.get("Catalog_ВидыЦен", {"$select": "Ref_Key,Description,DeletionMark"})

            # номенклатура: из файла, если число карточек в 1С не изменилось
            noms, source = None, ""
            if fresh and cache.get("noms") is not None and cache.get("v") == CACHE_VERSION:
                try:
                    if od.count("Catalog_Номенклатура") == cache.get("count"):
                        noms, source = cache["noms"], "из сохранённого файла"
                    else:
                        source = "в 1С появились новые карточки — загружаю заново"
                except Exception as e:
                    log("Не удалось сверить число карточек: " + str(e))
                    noms, source = cache["noms"], "из сохранённого файла"
            if noms is None:
                if self.od.progress and source:
                    self.od.progress(source)
                noms = od.get_all("Catalog_Номенклатура",
                                  {"$select": "Ref_Key,Description,IsFolder,DeletionMark,"
                                              "Артикул,Code,ТипНоменклатуры"},
                                  label="Номенклатура", order="Ref_Key")
                source = "загружена из 1С и сохранена"
                save_cache({
                    "saved": datetime.datetime.now().replace(microsecond=0).isoformat(),
                    "v": CACHE_VERSION,
                    "count": len(noms),
                    "noms": noms,
                    "meta": {"props": {k: sorted(v) for k, v in od.props.items()},
                             "sets": sorted(od.sets)},
                })
            return {"whs": whs, "orgs": orgs, "pts": pts, "noms": noms, "source": source}

        self.run_bg(work, self.startup_done, "Подключаюсь к 1С и загружаю справочники…")

    def startup_done(self, res):
        if res.get("missing"):
            msg = ("В OData-публикации 1С не включены объекты:\n\n  • " +
                   "\n  • ".join(res["missing"]) +
                   "\n\nЗакройте окно, один раз запустите setup_odata_move.bat "
                   "(это займёт несколько минут), затем снова start.bat.")
            self.say(msg.replace("\n", " "))
            messagebox.showwarning("Нужна настройка", msg)
            return

        self.warehouses = {w["Description"]: w["Ref_Key"] for w in res["whs"]
                           if not w.get("IsFolder") and not w.get("DeletionMark")}
        orgs = [o for o in res["orgs"] if not o.get("DeletionMark")]
        f = [o for o in orgs if norm(o["Description"]) == norm(config.ORGANIZATION_FROM)]
        t = [o for o in orgs if norm(config.ORGANIZATION_TO) in norm(o["Description"])]
        pt = [p for p in res["pts"] if not p.get("DeletionMark")
              and norm(p["Description"]) == norm(config.PRICE_TYPE)]
        errs = []
        if len(f) != 1:
            errs.append(f"Организация-отправитель «{config.ORGANIZATION_FROM}» не найдена.")
        if len(t) != 1:
            errs.append(f"Организация-получатель «{config.ORGANIZATION_TO}»: найдено {len(t)} "
                        f"(должна быть ровно одна) — уточните ORGANIZATION_TO в config.py.")
        if not pt:
            errs.append(f"Вид цены «{config.PRICE_TYPE}» не найден. Есть: " +
                        ", ".join(sorted(p["Description"] for p in res["pts"])))
        if errs:
            messagebox.showerror("Ошибка настроек", "\n\n".join(errs))
            self.say(" ".join(errs))
            return
        self.org_from = (f[0]["Ref_Key"], f[0]["Description"])
        self.org_to = (t[0]["Ref_Key"], t[0]["Description"])
        self.price_type = pt[0]["Ref_Key"]
        self.lbl_org.configure(text=f"Передача: {self.org_from[1]}  →  {self.org_to[1]}, "
                                    f"по цене «{config.PRICE_TYPE}»")

        self.noms, self.pairs, self.mg_keys, self.mg_by_name = {}, {}, set(), {}
        self.mapping = load_mapping()
        self.pairs_multi, self.meta, self.mg_cards = {}, {}, {}
        (self.noms, self.mg_cards, self.pairs_multi,
         self.mg_by_name, self.mg_keys) = split_nomenclature(res["noms"])
        for n in res["noms"]:
            if not n.get("IsFolder") and not n.get("DeletionMark"):
                self.meta[n["Ref_Key"]] = card_meta(n)
        self.matcher = Matcher(self.mapping, self.pairs_multi, self.mg_by_name)
        self.pairs = self.matcher.pairs
        n_mg = len(self.mg_keys)
        self.say(f"Номенклатура {res.get('source', 'загружена')}: карточек {config.SUFFIX} — {n_mg}.")

        s = self.settings
        if s.get("src_key") in self.warehouses.values() and s.get("dst_key") in self.warehouses.values():
            self.show_wh()
            self.refresh()
        else:
            self.choose_warehouses()

    def reload_prices(self):
        """Обычное обновление цен: инкрементально, новые документы дочитываются по шапкам."""
        self.refresh(reason="кнопка «Обновить цены»")

    def rebuild_prices(self):
        """Принудительный пересбор базы цен — только по явному подтверждению."""
        if self.busy:
            return
        if messagebox.askyesno(
                "Пересобрать цены",
                "Перечитать из 1С ВСЕ документы «Установка цен номенклатуры»?\n\n"
                "Обычно это не нужно: новые документы подхватываются за 1–2 секунды.\n"
                "Полное чтение занимает около 30 секунд."):
            self._force_prices = True
            self._prices_reason = "кнопка «Пересобрать цены»"
            self.refresh()

    # ---------- кэш закупочных цен (раз в день; при «Передать» цены всё равно сверяются с 1С)
    # ---------- закупочные цены: своя база цен из документов «Установка цен номенклатуры»
    # Первый раз (по кнопке «Обновить цены») читаются все проведённые документы; дальше —
    # только шапки документов (лёгкий запрос) и табличные части новых проведённых документов.
    # Результат хранится в prices_cache.json: по каждой позиции последняя цена «Закупочная».
    PRICE_DB_VERSION = 3

    def load_price_db(self):
        try:
            with open(PRICE_CACHE, encoding="utf-8") as f:
                db = json.load(f)
            if db.get("v") == self.PRICE_DB_VERSION and db.get("price_type") == self.price_type:
                return db
        except Exception:
            pass
        return {"v": self.PRICE_DB_VERSION, "price_type": self.price_type,
                "last": None, "day": None, "items": {}}

    def save_price_db(self, db):
        try:
            tmp = PRICE_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(db, f, ensure_ascii=False)
            os.replace(tmp, PRICE_CACHE)
        except Exception as e:
            log("Не удалось сохранить цены: " + str(e))

    def fetch_price_docs(self, since):
        """Проведённые документы установки цен (с табличной частью) с даты since или все."""
        od, doc = self.od, "Document_УстановкаЦенНоменклатуры"
        flt = {"$filter": f"Date ge datetime'{since}'"} if since else {}
        variants = [
            (dict(flt, **{"$select": "Ref_Key,Date,Posted,DeletionMark,Товары"}), "Date"),
            (dict(flt), "Date"),
            (dict(flt), None),
        ]
        last_err = None
        for params, order in variants:
            try:
                return od.get_all(doc, params, page=100, label="Документы установки цен", order=order)
            except RuntimeError as e:
                last_err = e
                log(f"Цены: документы не прочитаны ({params}, {order}) — {str(e)[:300]}")
        raise RuntimeError(f"Документы установки цен не читаются: {last_err}")

    def fetch_price_headers(self):
        """Шапки всех документов «Установка цен номенклатуры» — лёгкий запрос (без табличных частей)."""
        return self.od.get_all(DOC_PRICE, {"$select": "Ref_Key,Date,Posted,DeletionMark"},
                               page=2000, label="Документы цен (шапки)", order="Ref_Key")

    def fetch_doc_rows(self, ref, page=1000, max_pages=50):
        """Строки табличной части одного документа установки цен (с пагинацией).

        Если 1С не поддерживает $skip и отдаёт одну и ту же страницу, цикл
        останавливается по отсутствию новых строк (а не крутится бесконечно)."""
        rows, seen, skip = [], set(), 0
        for _ in range(max_pages):
            part = self.od.get(f"{DOC_PRICE}(guid'{ref}')/Товары",
                               {"$top": str(page), "$skip": str(skip)})
            fresh = 0
            for r in part:
                key = r.get("LineNumber")
                if key is None:
                    key = json.dumps(r, sort_keys=True, ensure_ascii=False)
                if key not in seen:
                    seen.add(key)
                    rows.append(r)
                    fresh += 1
            if len(part) < page or not fresh:
                return rows
            skip += page
        log(f"Цены: в документе {ref} больше {page * max_pages} строк — взяты первые {len(rows)}")
        return rows

    def _take_price_rows(self, items, date, rows):
        """Обновляет базу цен строками одного документа; возвращает число изменённых позиций."""
        changed = 0
        for r in rows:
            if r.get("ВидЦены_Key") != self.price_type:
                continue
            nom, price = r.get("Номенклатура_Key"), float(r.get("Цена") or 0)
            if not nom or price <= 0:
                continue
            old = items.get(nom)
            if not old or date >= old[0]:
                items[nom] = [date, price]
                changed += 1
        return changed

    def _empty_price_db(self):
        return {"v": self.PRICE_DB_VERSION, "price_type": self.price_type,
                "last": None, "day": None, "items": {}}

    def update_price_db(self, force=False, only_cached=False, reason=None):
        """База закупочных цен: обычный путь — только шапки документов (инкрементально).

        Полное чтение всех документов бывает только по трём причинам:
        первый запуск / кэш без списка документов, изменился уже учтённый документ
        (снят с проведения, перепроведён другой датой, удалён) или явная кнопка
        «Пересобрать цены». Причина всегда пишется в журнал и в строку источника цен.
        """
        db = self._empty_price_db() if force else self.load_price_db()
        today = datetime.date.today().isoformat()
        docs_full = bool(db.get("docs_full")) and isinstance(db.get("docs"), dict)
        if not docs_full and db.get("last") and (db.get("no_date_filter") or only_cached) \
                and db.get("day") == today:
            return db, "сохранённые за сегодня"
        why = None
        if docs_full:
            try:
                return self.update_price_db_fast(db)
            except RuntimeError as e:
                why = "изменились данные в 1С — " + str(e)[:400]
        elif force:
            why = "принудительный пересбор по кнопке"
        elif not db.get("last"):
            why = "кэша цен ещё нет (первый запуск)"
        else:
            why = "в кэше нет списка документов цен (кэш прежней версии)"
        if reason and reason not in why:
            why += f" [{reason}]"
        log("Цены: полный пересбор — " + why)
        # Полное чтение всех документов: первый запуск или безопасная пересборка после
        # изменения/удаления учтённого документа. Отбор по дате в этой публикации 1С
        # запрещён, поэтому фильтр не используется — иначе тратим полминуты на отказы.
        docs = self.fetch_price_docs(None)
        now = datetime.datetime.now().replace(microsecond=0).isoformat()
        items, n_docs, docs_map = {}, 0, {}
        for d in docs:
            docs_map[d["Ref_Key"]] = {"date": d.get("Date") or "",
                                      "posted": bool(d.get("Posted")),
                                      "deleted": bool(d.get("DeletionMark"))}
            if not d.get("Posted") or d.get("DeletionMark"):
                continue
            date = d.get("Date") or ""
            if date > now:
                continue
            n_docs += 1
            self._take_price_rows(items, date, d.get("Товары") or [])
        db["docs"] = docs_map
        db["items"] = items
        db["docs_full"] = True                      # прочитаны ВСЕ документы — дальше по новым
        db["last"] = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
        db["day"] = today
        db["rebuild_reason"] = why
        db["rebuild_at"] = datetime.datetime.now().replace(microsecond=0).isoformat()
        self.save_price_db(db)
        return db, f"из 1С прочитаны все документы установки цен: {n_docs} шт. (пересбор: {why})"

    def update_price_db_fast(self, db):
        """Инкрементальное обновление базы цен: шапки документов + ТЧ только новых проведённых.

        Кэш хранит по каждому документу дату/проведение/пометку удаления. Если учтённый
        документ изменился (снят с проведения, помечен на удаление, перепроведён другой
        датой) или исчез — поднимается RuntimeError с точным перечнем документов, и база
        цен пересобирается полностью."""
        docs = db["docs"]
        heads = self.fetch_price_headers()
        seen, todo, changed = set(), [], []
        for h in heads:
            key = h["Ref_Key"]
            seen.add(key)
            rec = {"date": h.get("Date") or "", "posted": bool(h.get("Posted")),
                   "deleted": bool(h.get("DeletionMark"))}
            old = docs.get(key)
            if old is None:
                todo.append((key, rec))                 # новый документ
                continue
            if old == rec:
                continue
            if not old.get("posted") and rec["posted"] and not rec["deleted"]:
                todo.append((key, rec))                 # черновик провели — читаем как новый
                continue
            changed.append(f"{key} (было: проведён={old.get('posted')}, "
                           f"дата={old.get('date')}, удалён={old.get('deleted')}; стало: "
                           f"проведён={rec['posted']}, дата={rec['date']}, "
                           f"удалён={rec['deleted']})")
        if changed:
            more = f" и ещё {len(changed) - 3}" if len(changed) > 3 else ""
            raise RuntimeError("изменились уже учтённые документы установки цен: "
                               + "; ".join(changed[:3]) + more)
        gone = set(docs) - seen
        if gone:
            raise RuntimeError(f"из 1С исчезло документов установки цен: {len(gone)} ("
                               + ", ".join(sorted(gone)[:3]) + ")")
        items, n_docs, n_rows = db["items"], 0, 0
        now = datetime.datetime.now().replace(microsecond=0).isoformat()
        for key, rec in todo:
            docs[key] = rec
            if not rec["posted"] or rec["deleted"] or rec["date"] > now:
                continue
            n_docs += 1
            n_rows += self._take_price_rows(items, rec["date"], self.fetch_doc_rows(key))
        db["day"] = datetime.date.today().isoformat()
        db["last"] = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
        self.save_price_db(db)
        if not todo:
            return db, f"из 1С прочитаны только шапки: {len(heads)} док., новых нет"
        return db, (f"из 1С прочитаны шапки {len(heads)} док. и табличные части "
                    f"{n_docs} новых ({n_rows} строк цен)")

    def get_prices(self, need, force=False, only_cached=False, reason=None):
        db, src = self.update_price_db(force, only_cached, reason=reason)
        res = {k: db["items"][k][1] for k in need if k in db["items"]}
        self.price_src = (f"Закупочные цены: {src}; в базе цен {len(db['items'])} поз.; "
                          f"цена есть у {len(res)} из {len(need)} передаваемых позиций.")
        return res

    def reload_noms(self):
        if self.busy:
            return
        if messagebox.askyesno("Номенклатура", "Загрузить номенклатуру из 1С заново?\n"
                                               "Это займёт пару минут."):
            self.startup(force=True)

    # ---------- склады
    def store_names(self):
        """Склады магазинов для выпадающего списка «Куда» — все склады 1С со словом «магазин»."""
        names = [n for n in self.warehouses if "магазин" in norm(n)
                 and n != self.settings.get("src_name")]
        cur = self.settings.get("dst_name")
        if cur and cur not in names:
            names.append(cur)
        return sorted(names)

    def show_wh(self):
        self.lbl_wh.configure(text=f"Откуда: {self.settings['src_name']}   →   Куда:")
        self.cb_dst.configure(values=self.store_names())
        self.var_dst.set(self.settings["dst_name"])

    def on_dst_change(self, _=None):
        name = self.var_dst.get()
        if self.busy:
            self.var_dst.set(self.settings["dst_name"])
            self.say("Подождите окончания загрузки, затем выберите магазин.")
            return
        if name == self.settings.get("dst_name") or name not in self.warehouses:
            return
        self.settings["dst_name"], self.settings["dst_key"] = name, self.warehouses[name]
        save_settings(self.settings)
        self.say(f"Склад-получатель: {name}.")
        if getattr(self, "last_res", None):
            self.refresh_done(self.last_res)     # остатки уже загружены — только пересчёт
        else:
            self.refresh()

    def choose_warehouses(self):
        if not self.warehouses:
            return
        d = tk.Toplevel(self)
        d.title("Выбор складов")
        d.transient(self)
        d.grab_set()
        names = sorted(self.warehouses)
        frm = ttk.Frame(d, padding=14)
        frm.pack(fill="both", expand=True)

        def guess(key_name, word):
            cur = self.settings.get(key_name)
            if cur in names:
                return cur
            return next((n for n in names if word in norm(n)), names[0])

        ttk.Label(frm, text="Откуда (общий склад):").grid(row=0, column=0, sticky="w")
        cb1 = ttk.Combobox(frm, values=names, state="readonly", width=50)
        cb1.set(guess("src_name", "общ"))
        cb1.grid(row=1, column=0, pady=(0, 10))
        ttk.Label(frm, text="Куда (склад магазина):").grid(row=2, column=0, sticky="w")
        cb2 = ttk.Combobox(frm, values=names, state="readonly", width=50)
        cb2.set(guess("dst_name", "ленин"))
        cb2.grid(row=3, column=0, pady=(0, 12))

        def ok():
            if cb1.get() == cb2.get():
                messagebox.showwarning("Склады", "Склады должны быть разными.", parent=d)
                return
            self.settings = {"src_name": cb1.get(), "src_key": self.warehouses[cb1.get()],
                             "dst_name": cb2.get(), "dst_key": self.warehouses[cb2.get()]}
            save_settings(self.settings)
            d.destroy()
            self.items = {}
            self.show_wh()
            self.refresh()

        ttk.Button(frm, text="Сохранить", command=ok).grid(row=4, column=0, sticky="e")

    # ---------- остатки и список
    def refresh(self, reason=None):
        if self.busy or not self.settings.get("src_key") or not self.price_type:
            return
        if reason:
            self._prices_reason = reason
        self.run_bg(self.load_stock_and_prices,
                    self.refresh_done, "Загружаю остатки и закупочные цены…")

    def find_pair(self, name):
        """Ключ карточки (МГ) для позиции общего склада: mapping.csv, затем название."""
        return self.matcher.pair(name)[0]

    def load_stock_and_prices(self):
        stores = {self.settings["dst_key"]}
        stores |= {self.warehouses[n] for n in self.store_names() if n in self.warehouses}
        stores.discard(self.settings["src_key"])
        # новые карточки «(МГ)»: один лёгкий запрос (только шапки, ~0,1 с) — чтобы
        # карточка, заведённая в 1С только что, сразу попала в список без перезагрузки
        try:
            mg_new = diff_mg_cards(fetch_mg_cards(self.od), self.mg_cards, self.noms)
        except RuntimeError as e:
            log("Проверка карточек " + config.SUFFIX + " не удалась — " + str(e)[:300])
            mg_new = []
        if mg_new:                       # сразу в пары: иначе позиция будет «без пары»
            apply_cards(self, mg_new)
        mg_keys = set(self.mg_keys) | {n["Ref_Key"] for n in mg_new}
        stock = self.od.stock(self.settings["src_key"], stores, mg_keys)
        unknown = {k for (k, wh), v in stock.items()
                   if k not in self.noms and k not in mg_keys}
        extra = []
        if unknown:
            log(f"Позиций с остатком нет в сохранённой номенклатуре: {len(unknown)} — догружаю")
            extra = self.od.get_by_keys("Catalog_Номенклатура", unknown, MG_SELECT)
        if extra or mg_new:
            cache_add_cards(self.od, extra + mg_new)
        # цены нужны только для позиций, которые реально можно передать:
        # есть на общем складе и у них есть пара (МГ)
        src = self.settings["src_key"]
        extra_names = {n["Ref_Key"]: n.get("Description") or "" for n in extra
                       if not SUFFIX_RE.search(norm(n.get("Description")))}
        need = set()
        for (k, wh), v in stock.items():
            if wh != src or v[0] <= 0:
                continue
            name = self.noms.get(k) or extra_names.get(k)
            if name is not None and self.find_pair(name):
                need.add(k)
        force = getattr(self, "_force_prices", False)
        self._force_prices = False
        reason = getattr(self, "_prices_reason", None)
        self._prices_reason = None
        prices = self.get_prices(need, force, reason=reason)
        return stock, prices, extra, mg_new

    def refresh_done(self, res):
        stock, prices, extra = res[0], res[1], res[2]
        mg_new = res[3] if len(res) > 3 else []
        self.last_res = (stock, prices, [])
        extra_added = apply_cards(self, extra)
        if extra_added:
            self.say(f"Догружено карточек, которых не было в сохранённом списке: {extra_added}.")
        if mg_new:
            self.say(f"Новые карточки {config.SUFFIX} из 1С: {len(mg_new)} — уже в списке пар.")
        src, dst = self.settings["src_key"], self.settings["dst_key"]
        old = self.items
        found, no_pair, stats = collect_items(self.noms, self.meta, self.mg_cards, stock,
                                              prices, src, dst, self.matcher)
        self.items, self.no_pair, self.stats = {}, no_pair, stats
        for key, it in found.items():
            it["ok"] = bool(it["pair"] and it["price"])
            prev = old.get(key, {})
            it["qty"] = prev.get("qty", 0.0) if it["ok"] else 0.0
            it["checked"] = prev.get("checked", False) if it["ok"] else False
            self.items[key] = it
        no_price = sum(1 for i in self.items.values() if i["pair"] and not i["price"])
        if getattr(self.od, "price_info", ""):
            self.say("Источники цен в 1С — " + self.od.price_info + ".")
            self.od.price_info = ""
        if getattr(self, "price_src", ""):
            self.say(self.price_src)
            self.price_src = ""
        msg = f"Остатки обновлены: к передаче доступно {len(self.items)} позиций"
        if self.no_pair:
            msg += f" (ещё {len(self.no_pair)} без карточки {config.SUFFIX} — вкладка «Без пары»)"
        if stats.get("services"):
            msg += f", услуг на складе не учитываем: {stats['services']}"
        if no_price:
            msg += f", без закупочной цены: {no_price}"
        self.say(msg + ".")
        if self.no_pair:
            log("Без пары (МГ): " + "; ".join(
                f"{n['name']} (арт. {n['article'] or '—'}, свободно {fmt(n['free'])})"
                for n in self.no_pair[:80]))
        self.render()

    def row_values(self, it):
        chk = ("☑" if it["checked"] else "☐") if it["ok"] else "—"
        name = it["name"]
        if not it["pair"]:
            name += f"    ⚠ нет {config.SUFFIX}"
        elif not it["price"]:
            name += "    ⚠ нет закуп. цены"
        qty = fmt(it["qty"]) if it["qty"] else ""
        if not it["ok"]:
            tags = ["off"]
        elif it["checked"] and it["qty"] > it["free"] + 1e-9:
            tags = ["over"]
        elif it["checked"]:
            tags = ["checked"]
        else:
            tags = []
        return (chk, name, fmt(it["free"]), fmt(it["store"]), money(it["price"]), qty), tags

    def render(self):
        self.tree.delete(*self.tree.get_children())
        q = norm(self.var_search.get())
        only = self.var_only_checked.get()
        for it in sorted(self.items.values(), key=lambda x: norm(x["name"])):
            if q and q not in norm(it["name"]):
                continue
            if only and not it["checked"]:
                continue
            vals, tags = self.row_values(it)
            self.tree.insert("", "end", iid=it["key"], values=vals, tags=tags)
        self.update_sum()

    def update_row(self, key):
        if self.tree.exists(key):
            vals, tags = self.row_values(self.items[key])
            self.tree.item(key, values=vals, tags=tags)
        self.update_sum()

    def update_sum(self):
        sel = [i for i in self.items.values() if i["checked"]]
        total = sum(i["qty"] * i["price"] for i in sel)
        self.lbl_sum.configure(text=f"Отмечено: {len(sel)} поз., {fmt(sum(i['qty'] for i in sel))} шт., "
                                    f"на {money(total)} ₽")

    def clear_checks(self):
        for it in self.items.values():
            it["checked"], it["qty"] = False, 0.0
        self.render()

    def explain_off(self, it):
        if not it["pair"]:
            self.say(f"Нет карточки «{it['name']} {config.SUFFIX}» в 1С — позицию передать нельзя.")
        else:
            self.say(f"У «{it['name']}» нет цены «{config.PRICE_TYPE}» — позицию передать нельзя.")

    def toggle(self, key):
        it = self.items.get(key)
        if not it:
            return
        if not it["ok"]:
            self.explain_off(it)
            return
        it["checked"] = not it["checked"]
        if it["checked"] and not it["qty"]:
            it["qty"] = 1.0
        self.update_row(key)

    def on_click(self, e):
        if self.tree.identify_region(e.x, e.y) == "cell" and self.tree.identify_column(e.x) == "#1":
            key = self.tree.identify_row(e.y)
            if key:
                self.toggle(key)

    def on_space(self, e):
        key = self.tree.focus()
        if key:
            self.toggle(key)

    def on_double(self, e):
        if self.tree.identify_region(e.x, e.y) != "cell" or self.tree.identify_column(e.x) == "#1":
            return
        key = self.tree.identify_row(e.y)
        if key:
            self.edit_qty(key)

    def edit_qty(self, key):
        it = self.items[key]
        if not it["ok"]:
            self.explain_off(it)
            return
        self.tree.see(key)
        bbox = self.tree.bbox(key, "#6")
        if not bbox:
            return
        x, y, w, h = bbox
        e = ttk.Entry(self.tree, justify="center")
        e.place(x=x, y=y, width=w, height=h)
        e.insert(0, fmt(it["qty"]) if it["qty"] else "")
        e.focus_set()
        e.select_range(0, "end")
        state = {"done": False}

        def commit(_=None):
            if state["done"]:
                return
            state["done"] = True
            txt = e.get().strip().replace(",", ".")
            e.destroy()
            try:
                v = max(0.0, float(txt)) if txt else 0.0
            except ValueError:
                return
            it["qty"] = v
            it["checked"] = v > 0
            self.update_row(key)

        def cancel(_=None):
            state["done"] = True
            e.destroy()

        e.bind("<Return>", commit)
        e.bind("<KP_Enter>", commit)
        e.bind("<FocusOut>", commit)
        e.bind("<Escape>", cancel)

    # ---------- передача
    def do_move(self):
        sel = [i for i in self.items.values() if i["checked"]]
        if not sel:
            messagebox.showinfo("Передача", "Ничего не отмечено.")
            return
        bad = [i for i in sel if i["qty"] <= 0]
        if bad:
            messagebox.showwarning("Передача", "Не указано количество:\n" +
                                   "\n".join(i["name"] for i in bad[:30]))
            return
        total = sum(i["qty"] * i["price"] for i in sel)
        if not messagebox.askyesno(
                "Передача",
                f"Пересортировать {len(sel)} поз. ({fmt(sum(i['qty'] for i in sel))} шт.) "
                f"в позиции {config.SUFFIX} на складе «{self.settings['src_name']}»\n"
                f"и передать их на {money(total)} ₽:\n\n"
                f"{self.org_from[1]}  →  {self.org_to[1]}\n"
                f"{self.settings['src_name']}  →  {self.settings['dst_name']}\n\n"
                "Все документы будут проведены."):
            return
        lines = [(i["key"], i["pair"], i["qty"], i["name"]) for i in sel]
        self.run_bg(lambda: self.move_work(lines), self.move_done,
                    "Проверяю остатки и создаю документы…")

    def pick_article(self, entities, prefer):
        """Первая подходящая статья из справочника (предпочтительно с «Прочие…» в названии)."""
        od = self.od
        for ent in entities:
            if ent not in od.sets:
                continue
            try:
                rows = od.get(ent, {"$select": "Ref_Key,Description,IsFolder,DeletionMark"})
            except RuntimeError as e:
                log(f"Статьи {ent} не прочитаны — {e}")
                continue
            rows = [r for r in rows if not r.get("IsFolder") and not r.get("DeletionMark")]
            want = norm(prefer) if prefer else ""
            for test in ([lambda r: norm(r["Description"]) == want] if want else []) + \
                        [lambda r: "проч" in norm(r["Description"]), lambda r: True]:
                hit = next((r for r in rows if test(r)), None)
                if hit:
                    return hit["Ref_Key"], hit["Description"]
        return None, None

    def sort_articles(self):
        """Статьи доходов/расходов для пересортицы (1С требует их, если стоимость позиций
        различается) + «приходовать по себестоимости списания», если такой реквизит есть."""
        if getattr(self, "_sort_art", None) is not None:
            return self._sort_art
        od, res = self.od, {}
        fields = od.props.get(DOC_SORT, set())
        for f in fields:
            if "Себестоимост" in f and not f.endswith("_Key") and "Списан" in f:
                res[f] = True
        exp_key, exp_name = self.pick_article(
            ["ChartOfCharacteristicTypes_СтатьиРасходов", "Catalog_СтатьиРасходов"],
            getattr(config, "SORT_EXPENSE_ITEM", ""))
        inc_key, inc_name = self.pick_article(
            ["Catalog_СтатьиДоходов", "ChartOfCharacteristicTypes_СтатьиДоходов"],
            getattr(config, "SORT_INCOME_ITEM", ""))
        if exp_key:
            res["СтатьяРасходов_Key"] = exp_key
        if inc_key:
            res["СтатьяДоходов_Key"] = inc_key
        log(f"Пересортица: статья расходов «{exp_name}», статья доходов «{inc_name}», "
            f"доп. реквизиты {[k for k in res if not k.endswith('_Key')]}")
        if not exp_key or not inc_key:
            log("Статьи доходов/расходов не опубликованы в OData — "
                "отметьте «Статьи расходов» и «Статьи доходов» в настройке OData")
        self._sort_art = res
        return res

    def vat_fields(self, row_type, row, key, pair):
        """Ставка НДС строки, если образец её не дал: из карточки товара, иначе «Без НДС»."""
        od, known = self.od, self.od.props.get(row_type, set())
        empty = (None, "", EMPTY)
        res = {}
        if "СтавкаНДС_Key" in known and row.get("СтавкаНДС_Key") in empty:
            cache = self.__dict__.setdefault("_vat_cache", {})
            for nom in (pair, key):
                if nom not in cache:
                    try:
                        r = od.s.get(f"{od.base}Catalog_Номенклатура(guid'{nom}')",
                                     params={"$format": "json", "$select": "СтавкаНДС_Key"}, timeout=60)
                        cache[nom] = r.json().get("СтавкаНДС_Key") if r.status_code == 200 else None
                    except Exception:
                        cache[nom] = None
                if cache[nom] not in empty:
                    res["СтавкаНДС_Key"] = cache[nom]
                    break
            if "СтавкаНДС_Key" not in res:
                no_vat = cache.get("__без_ндс__")
                if no_vat is None and "Catalog_СтавкиНДС" in od.sets:
                    try:
                        rates = od.get("Catalog_СтавкиНДС", {"$select": "Ref_Key,Description,DeletionMark"})
                        no_vat = next((x["Ref_Key"] for x in rates if not x.get("DeletionMark")
                                       and "без" in norm(x.get("Description"))), "")
                    except RuntimeError as e:
                        log("Ставки НДС не прочитаны: " + str(e)[:200])
                        no_vat = ""
                    cache["__без_ндс__"] = no_vat
                if no_vat:
                    res["СтавкаНДС_Key"] = no_vat
                else:
                    log("Ставка НДС для строки не найдена — отметьте «Ставки НДС» в настройке OData")
        if "СтавкаНДС" in known and row.get("СтавкаНДС") in (None, ""):
            res["СтавкаНДС"] = "БезНДС"
        return res

    def find_template(self):
        """Последняя проведённая передача между этими же организациями — образец шапки
        (договор, налогообложение НДС и т.п.). Сначала с отбором в 1С; если 1С отбор
        не разрешает — читаем передачи целиком и выбираем сами; удачный образец
        сохраняется в файл и используется, если 1С недоступна для чтения."""
        od, org_from, org_to = self.od, self.org_from[0], self.org_to[0]
        tpl = None
        flt = (f"Организация_Key eq guid'{org_from}' and Posted eq true "
               f"and DeletionMark eq false")
        if od.has(DOC_TRANSFER, "ОрганизацияПолучатель_Key"):
            flt += f" and ОрганизацияПолучатель_Key eq guid'{org_to}'"
        try:
            rows = od.get(DOC_TRANSFER, {"$filter": flt, "$orderby": "Date desc", "$top": "1"})
            tpl = rows[0] if rows else None
        except Exception as e:
            log("Образец передачи с отбором не получен: " + str(e)[:200])
            try:
                rows = od.get_all(DOC_TRANSFER, page=200)
                rows = [r for r in rows if r.get("Posted") and not r.get("DeletionMark")
                        and r.get("Организация_Key") == org_from
                        and r.get("ОрганизацияПолучатель_Key", org_to) == org_to]
                rows.sort(key=lambda r: r.get("Date") or "")
                tpl = rows[-1] if rows else None
            except Exception as e2:
                log("Образец передачи не получен: " + str(e2)[:200])
        if tpl:
            try:
                with open(TEMPLATE_FILE, "w", encoding="utf-8") as f:
                    json.dump(tpl, f, ensure_ascii=False)
            except Exception:
                pass
            return tpl
        try:
            with open(TEMPLATE_FILE, encoding="utf-8") as f:
                log("Образец передачи взят из сохранённого файла")
                return json.load(f)
        except Exception:
            return None

    def move_work(self, lines):
        od, s = self.od, self.settings
        org_from, org_to = self.org_from[0], self.org_to[0]

        # ---- 1. Проверки до создания чего-либо
        sort_row = DOC_SORT + "_Товары_RowType"
        if od.props.get(sort_row) and not od.has(sort_row, "НоменклатураОприходование_Key"):
            raise RuntimeError("У «Пересортицы товаров» в вашей конфигурации другая структура, "
                               "ничего не создано. Поля строки: " +
                               ", ".join(sorted(od.props[sort_row])))
        stock = od.stock(s["src_key"])
        prices = self.get_prices([l[0] for l in lines], only_cached=True)
        problems = []
        for key, pair, qty, name in lines:
            free = stock.get((key, s["src_key"]), [0.0, 0.0])[1]
            if qty > free + 1e-9:
                problems.append(f"{name}: нужно {fmt(qty)}, свободно {fmt(free)}")
            if not prices.get(key):
                problems.append(f"{name}: нет цены «{config.PRICE_TYPE}»")
        if problems:
            return {"problems": problems}

        now = datetime.datetime.now().replace(microsecond=0).isoformat()
        comment = "Создано ботом передачи в магазин (МГ)"
        done = []

        def step(title, entity, body):
            prefix = ("Уже проведено: " + "; ".join(f"{t} № {n}" for t, n in done) + ".\n\n"
                      if done else "")
            try:
                d = od.create(entity, body)
            except Exception as e:
                raise RuntimeError(f"{prefix}Не удалось создать «{title}». Дальнейшие документы "
                                   f"не создавались — доделайте вручную или пришлите ошибку.\n\n{e}")
            num = (d.get("Number") or "").strip()
            try:
                od.post_doc(entity, d["Ref_Key"])
            except Exception as e:
                raise RuntimeError(f"{prefix}«{title}» № {num} создан, но НЕ проведён. Дальнейшие "
                                   f"документы не создавались.\n\nОткройте его в 1С и нажмите «Провести» — "
                                   f"1С покажет причину. Если исправить нельзя, пометьте его на удаление "
                                   f"и повторите передачу в боте.\n\n{e}")
            done.append((title, num))
            return num

        # ---- 2. Пересортица на общем складе (у отправителя): Товар -> Товар (МГ)
        #         На склад магазина дальше уходят уже только позиции (МГ).
        ps = {"Date": now, "Организация_Key": org_from, "Склад_Key": s["src_key"],
              "ХозяйственнаяОперация": "ПересортицаТоваров",
              "Комментарий": comment}
        if config.PERESORT_STATUS:
            ps["Статус"] = config.PERESORT_STATUS
        ps.update(self.sort_articles())
        ps = od.only_existing(DOC_SORT, ps)
        ps["Товары"] = [od.only_existing(sort_row, {
            "LineNumber": str(n), "Номенклатура_Key": key,
            "Количество": qty, "КоличествоУпаковок": qty,
            "НоменклатураОприходование_Key": pair,
            "КоличествоОприходование": qty, "КоличествоУпаковокОприходование": qty})
            for n, (key, pair, qty, name) in enumerate(lines, 1)]
        n_ps = step("Пересортица товаров", DOC_SORT, ps)

        # ---- 3. Передача позиций (МГ) между организациями, по закупочной цене исходного товара
        tpl = self.find_template()
        want_op = getattr(config, "TRANSFER_OPERATION", "commission")
        ops = (["ПередачаНаКомиссиюВДругуюОрганизацию", "ПередачаНаКомиссию"]
               if want_op == "commission" else [want_op] if want_op else [])
        same_op = bool(tpl) and (not ops or tpl.get("ХозяйственнаяОперация") in ops)
        head = {}
        if tpl:
            for k, v in tpl.items():
                if (k in TPL_SKIP or "@" in k or isinstance(v, list)
                        or "Сумма" in k or "Основание" in k or "Дата" in k):
                    continue
                # образец с другой операцией (продажа): не берём договор и условия оплаты
                if not same_op and any(w in k for w in ("Договор", "Оплат", "Платеж", "Расчет",
                                                        "Соглашение", "ХозяйственнаяОперация")):
                    continue
                head[k] = v
        has_dst = od.has(DOC_TRANSFER, "СкладПолучатель_Key")
        head.update({
            "Date": now,
            "Организация_Key": org_from,
            "ОрганизацияПолучатель_Key": org_to,
            "Склад_Key": s["src_key"],
            "ВидЦены_Key": self.price_type,
            "Комментарий": comment + f" (после пересортицы № {n_ps})",
        })
        # даты из образца не переносим: все даты документа — сегодняшние
        for f in od.props.get(DOC_TRANSFER, set()):
            if f.startswith("Дата") and not f.endswith("_Key") and f not in head:
                head[f] = now
        if has_dst:
            head["СкладПолучатель_Key"] = s["dst_key"]
        if not tpl:
            head.setdefault("ЦенаВключаетНДС", False)
        if not head.get("НалогообложениеНДС"):
            # ИП-отправитель не плательщик НДС (АУСН) — продажа не облагается НДС
            head["НалогообложениеНДС"] = getattr(config, "VAT_TAXATION", "ПродажаНеОблагаетсяНДС")
        row_tpl = {}
        if tpl and tpl.get("Товары"):
            row_tpl = {k: v for k, v in tpl["Товары"][0].items() if k in ROW_COPY}
        rows, total = [], 0.0
        row_type = DOC_TRANSFER + "_Товары_RowType"
        for n, (key, pair, qty, name) in enumerate(lines, 1):
            price = prices[key]
            summ = round(price * qty, 2)
            total += summ
            r = dict(row_tpl)
            r.update({"LineNumber": str(n), "Номенклатура_Key": pair,
                      "Количество": qty, "КоличествоУпаковок": qty,
                      "Цена": price, "Сумма": summ, "СуммаСНДС": summ,
                      "ВидЦены_Key": self.price_type, "Склад_Key": s["src_key"]})
            r.update(self.vat_fields(row_type, r, key, pair))
            rows.append(od.only_existing(row_type, r))
        head["СуммаДокумента"] = round(total, 2)
        head = od.only_existing(DOC_TRANSFER, head)
        head["Товары"] = rows
        n_tr = None
        variants = [op for op in ops if not same_op or op == head.get("ХозяйственнаяОперация")] or [None]
        for i, op in enumerate(variants):
            body = dict(head)
            if op:
                body["ХозяйственнаяОперация"] = op
            try:
                n_tr = step("Передача товаров между организациями", DOC_TRANSFER, body)
                break
            except RuntimeError as e:
                if i < len(variants) - 1 and "создан, но" not in str(e) and \
                        ("Перечисление" in str(e) or "ХозяйственнаяОперация" in str(e)):
                    log(f"Операция «{op}» не подошла — пробую следующую")
                    continue
                raise

        # ---- 4. Перемещение позиций (МГ) на склад магазина — только если передача
        #         сама не переносит товар на склад магазина
        if not has_dst:
            mv = {"Date": now, "Организация_Key": org_to, "ОрганизацияПолучатель_Key": org_to,
                  "СкладОтправитель_Key": s["src_key"], "СкладПолучатель_Key": s["dst_key"],
                  "ХозяйственнаяОперация": "ПеремещениеТоваров",
                  "Комментарий": comment + f" (к передаче № {n_tr})"}
            mv = od.only_existing(DOC_MOVE, dict(mv, Статус=""))
            mv["Товары"] = [od.only_existing(DOC_MOVE + "_Товары_RowType", {
                "LineNumber": str(n), "Номенклатура_Key": pair,
                "Количество": qty, "КоличествоУпаковок": qty})
                for n, (key, pair, qty, name) in enumerate(lines, 1)]
            # статус: из настроек, затем «Принято», затем без статуса (как поставит 1С)
            statuses = []
            for st in (getattr(config, "MOVE_STATUS", None), "Принято", None):
                if st not in statuses:
                    statuses.append(st)
            for i, st in enumerate(statuses):
                body = dict(mv)
                body.pop("Статус", None)
                if st and "Статус" in (od.props.get(DOC_MOVE) or {"Статус"}):
                    body["Статус"] = st
                try:
                    step("Перемещение товаров", DOC_MOVE, body)
                    break
                except RuntimeError as e:
                    if i < len(statuses) - 1 and ("Статус" in str(e) or "Перечисление" in str(e)) \
                            and "создан, но" not in str(e):
                        log(f"Перемещение: статус «{st}» не подошёл — пробую следующий")
                        continue
                    raise

        return {"done": done, "count": len(lines), "total": total, "template": bool(tpl)}

    def move_done(self, res):
        if res.get("problems"):
            msg = "Ничего не создано, есть проблемы:\n\n" + "\n".join(res["problems"])
            self.say(msg.replace("\n\n", " ").replace("\n", "; "))
            messagebox.showwarning("Нельзя передать", msg)
            self.refresh()
            return
        msg = (f"Готово: {res['count']} поз. на {money(res['total'])} ₽\n\n" +
               "\n".join(f"{t} № {n} — проведён" for t, n in res["done"]))
        if not res["template"]:
            msg += ("\n\nПрошлой передачи-образца не нашлось, шапка передачи заполнена "
                    "по умолчанию — проверьте договор и НДС в документе.")
        self.say(msg.replace("\n\n", " ").replace("\n", "; "))
        messagebox.showinfo("Готово", msg)
        for it in self.items.values():
            it["checked"], it["qty"] = False, 0.0
        self.refresh()


if __name__ == "__main__":
    App().mainloop()
