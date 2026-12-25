# -*- coding: utf-8 -*-
"""Регрессия автоподгрузки новых карточек «(МГ)» в обычном «Обновить остатки».

Без 1С: OData подменяется фейком. Проверяется, что отбор «(МГ)» делает 1С
(substringof, один лёгкий запрос), новые и переименованные карточки сразу
попадают в пары, а файл кэша остаётся согласованным с числом карточек в базе.
Запуск:  python tests/test_mg_cards.py
Файл не входит в manifest.txt — на сервер не выгружается.
"""
import importlib.util
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.modules["config"] = types.SimpleNamespace(
    SUFFIX="(МГ)", ODATA_URL="http://x", ONEC_USER="", ONEC_PASSWORD="",
    ORGANIZATION_FROM="a", ORGANIZATION_TO="b", PRICE_TYPE="Закупочная", CACHE_DAYS=30,
    TRANSFER_OPERATION="commission", MOVE_STATUS=None, PERESORT_STATUS=None,
    SORT_EXPENSE_ITEM="", SORT_INCOME_ITEM="", GITHUB_TOKEN="")
spec = importlib.util.spec_from_file_location("mb", os.path.join(HERE, "move_bot.py"))
mb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mb)

TMP = tempfile.mkdtemp()
mb.CACHE_FILE = os.path.join(TMP, "cache_1c.json")
mb.LOG_FILE = os.path.join(TMP, "test.log")
SRC, DST = "src-key", "dst-key"
NOM, MG = "Бинт эластичный", "Бинт эластичный (МГ)"


def card(key, name, type_="Товар"):
    return {"Ref_Key": key, "Description": name, "IsFolder": False, "DeletionMark": False,
            "Артикул": "A-" + key, "Code": key, "ТипНоменклатуры": type_}


class FakeOD:
    """Ответы 1С: карточки номенклатуры (get_all с отбором) и остатки."""

    def __init__(self, cards, stock=None):
        self.cards = cards                 # что сейчас есть в 1С
        self.stock_rows = stock or {}      # {(номенклатура, склад): [в наличии, свободно]}
        self.filter_calls = 0              # запросы карточек «(МГ)»
        self.by_keys_calls = 0
        self.stock_mg_keys = set()         # какие (МГ) бот передал в отбор остатков

    def get_all(self, path, params=None, page=500, label=None, order=None):
        assert path == "Catalog_Номенклатура", path
        params = params or {}
        flt = params.get("$filter") or ""
        assert "substringof(" in flt, "отбор «(МГ)» должна делать 1С, а не Python: " + flt
        assert "Ref_Key" in (params.get("$select") or ""), params
        needle = flt.split("substringof('", 1)[1].split("'", 1)[0]
        self.filter_calls += 1
        return [dict(c) for c in self.cards if needle in (c.get("Description") or "")]

    def stock(self, src_key, store_keys=(), mg_keys=()):
        self.stock_mg_keys = set(mg_keys)
        return dict(self.stock_rows)

    def get_by_keys(self, entity, keys, select):
        self.by_keys_calls += 1
        return []

    def count(self, entity):
        return len(self.cards)


class State:
    """Стенд-замена окна move_bot.App и web.Core для остатков и номенклатуры."""

    store_names = mb.App.store_names
    find_pair = mb.App.find_pair
    load_stock_and_prices = mb.App.load_stock_and_prices

    def __init__(self, od, cached_cards):
        self.od = od
        self.settings = {"src_key": SRC, "dst_key": DST,
                         "src_name": "Общий склад", "dst_name": "Магазин Ленина"}
        self.warehouses = {"Общий склад": SRC, "Магазин Ленина": DST}
        (self.noms, self.mg_cards, self.pairs_multi,
         self.mg_by_name, self.mg_keys) = mb.split_nomenclature(cached_cards)
        self.meta = {c["Ref_Key"]: mb.card_meta(c) for c in cached_cards}
        self.mapping = {}
        self.matcher = mb.Matcher(self.mapping, self.pairs_multi, self.mg_by_name)
        self.pairs = self.matcher.pairs
        self.need = None

    def get_prices(self, need, force=False, only_cached=False, reason=None):
        self.need = set(need)
        return {}



def main():
    # в кэше есть товар с парой и товар без пары, в 1С — пока то же самое
    cached = [card("n1", NOM), card("m1", MG), card("n2", "Пластырь")]
    stock = {("n1", SRC): [5.0, 5.0], ("n2", SRC): [3.0, 3.0]}
    od = FakeOD([dict(c) for c in cached], stock)
    st = State(od, cached)

    res = st.load_stock_and_prices()
    assert len(res) == 4, "load_stock_and_prices должен вернуть признак новых карточек"
    assert res[3] == [], res[3]
    assert st.need == {"n1"}, st.need                 # у «Пластыря» пары ещё нет
    assert od.filter_calls == 1, od.filter_calls
    print("A без изменений: 1 лёгкий запрос отбора, новых карточек нет")

    # в 1С завели карточку «Пластырь (МГ)» — пара должна появиться сразу
    od.cards.append(card("m2", "Пластырь (МГ)"))
    res = st.load_stock_and_prices()
    assert [n["Ref_Key"] for n in res[3]] == ["m2"], res[3]
    assert st.matcher.pair("Пластырь") == ("m2", "exact"), st.matcher.pair("Пластырь")
    assert "m2" in st.mg_keys and "m2" in od.stock_mg_keys
    assert st.need == {"n1", "n2"}, st.need           # цена запрошена и для новой пары
    print("B новая карточка (МГ): сразу в парах, цена запрошена, отбор остатков — с ней")

    # карточку переименовали — старое название не должно остаться в парах
    for n in od.cards:
        if n["Ref_Key"] == "m1":
            n["Description"] = "Бинт эластичный 10 см (МГ)"
    res = st.load_stock_and_prices()
    assert [n["Ref_Key"] for n in res[3]] == ["m1"], res[3]
    assert st.matcher.pair("Бинт эластичный 10 см")[0] == "m1"
    assert st.matcher.pair("Бинт эластичный")[0] is None
    assert st.mg_cards["m1"] == "Бинт эластичный 10 см (МГ)"
    print("C переименование: пара обновилась, старое название убрано")

    # повторное обновление ничего не догружает и не делает лишних запросов
    od.filter_calls = 0
    res = st.load_stock_and_prices()
    assert res[3] == [], res[3]
    assert od.filter_calls == 1, od.filter_calls
    print("D повторное обновление: снова один запрос, новых карточек нет")

    # «(МГ)» в названии (не только в конце) — тоже карточка-пара, как в split_nomenclature
    odd = card("x1", "Шприц (МГ) 5 мл")
    assert [n["Ref_Key"] for n in mb.diff_mg_cards([odd], {}, {})] == ["x1"]
    st2 = State(od, [odd])
    assert "x1" in st2.mg_keys and st2.find_pair("Шприц 5 мл") == "x1"
    print("E «(МГ)» в названии не в конце — карточка тоже распознаётся как пара")

    # файл кэша: догруженные карточки сохраняются, число карточек сверяется с 1С
    mb.save_cache({"saved": "2026-12-12T10:00:00", "v": mb.CACHE_VERSION,
                   "count": len(cached), "noms": [dict(c) for c in cached],
                   "meta": {"props": {}, "sets": []}})
    mb.cache_add_cards(od, [card("m1", "Бинт эластичный 10 см (МГ)"), card("m2", "Пластырь (МГ)")])
    saved = mb.load_cache()
    keys = [n["Ref_Key"] for n in saved["noms"]]
    assert keys.count("m2") == 1 and len(keys) == len(cached) + 1, keys
    assert saved["count"] == len(od.cards), (saved["count"], len(od.cards))
    renamed = next(n for n in saved["noms"] if n["Ref_Key"] == "m1")
    assert renamed["Description"] == "Бинт эластичный 10 см (МГ)", renamed
    mb.cache_add_cards(od, [card("m2", "Пластырь (МГ)")])      # повтор — без дублей
    assert len(mb.load_cache()["noms"]) == len(cached) + 1
    print("F кэш: новые карточки и переименование записаны, число согласовано с 1С")

    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")


if __name__ == "__main__":
    main()
