# -*- coding: utf-8 -*-
"""Регрессия инкрементального кэша цен move_bot (без 1С: OData подменяется фейком).

Запуск:  python tests/test_price_cache.py
Файл не входит в manifest.txt — на сервер не выгружается.
"""
import importlib.util
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# настоящий config.py не нужен и не должен читаться — подменяем заглушкой
sys.modules["config"] = types.SimpleNamespace(
    SUFFIX="(МГ)", ODATA_URL="http://x", ONEC_USER="", ONEC_PASSWORD="",
    ORGANIZATION_FROM="a", ORGANIZATION_TO="b", PRICE_TYPE="Закупочная", CACHE_DAYS=30,
    TRANSFER_OPERATION="commission", MOVE_STATUS=None, PERESORT_STATUS=None,
    SORT_EXPENSE_ITEM="", SORT_INCOME_ITEM="", GITHUB_TOKEN="")
spec = importlib.util.spec_from_file_location("mb", os.path.join(HERE, "move_bot.py"))
mb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mb)

mb.PRICE_CACHE = os.path.join(tempfile.mkdtemp(), "prices.json")
PT = "PT-KEY"


class FakeOD:
    """Минимальная замена OData: шапки документов, их ТЧ и счётчики обращений."""

    def __init__(self, heads, rows):
        self.heads = heads        # {ref: {"Date":…, "Posted":…, "DeletionMark":…}}
        self.rows = rows          # {ref: [строки ТЧ]}
        self.row_calls = []       # запросы ТЧ по одному документу
        self.header_calls = 0

    def _head_list(self):
        return [dict(Ref_Key=k, **v) for k, v in self.heads.items()]

    def get_all(self, path, params=None, page=500, label=None, order=None):
        if path != "Document_УстановкаЦенНоменклатуры":
            raise AssertionError("неожиданный get_all: " + path)
        if params and "$filter" in params:
            raise AssertionError("отбор по дате не должен использоваться")
        if params and "$select" in params and "Товары" in params["$select"]:
            out = []
            for h in self._head_list():
                h["Товары"] = [dict(r) for r in self.rows.get(h["Ref_Key"], [])]
                out.append(h)
            return out
        self.header_calls += 1
        return self._head_list()

    def get(self, path, params=None, tries=3):
        assert "/Товары" in path, path
        ref = path.split("guid'")[1].split("'")[0]
        self.row_calls.append(ref)
        return [dict(r) for r in self.rows.get(ref, [])]


class Core:
    PRICE_DB_VERSION = mb.App.PRICE_DB_VERSION


def make_core(od):
    c = Core()
    c.od = od
    c.price_type = PT
    for name in ("load_price_db", "save_price_db", "fetch_price_docs", "fetch_price_headers",
                 "fetch_doc_rows", "update_price_db", "update_price_db_fast",
                 "_take_price_rows", "_empty_price_db", "get_prices"):
        setattr(c, name, mb.App.__dict__[name].__get__(c, Core))
    return c


def rows(nom, price):
    return [{"ВидЦены_Key": PT, "Номенклатура_Key": nom, "Цена": price}]


def main():
    heads = {
        "d1": {"Date": "2026-01-01T10:00:00", "Posted": True, "DeletionMark": False},
        "d2": {"Date": "2026-02-01T10:00:00", "Posted": True, "DeletionMark": False},
        "d3": {"Date": "2026-03-01T10:00:00", "Posted": False, "DeletionMark": False},
    }
    data = {"d1": rows("n1", 100), "d2": rows("n2", 200), "d3": rows("n3", 300)}
    od = FakeOD({k: dict(v) for k, v in heads.items()}, {k: list(v) for k, v in data.items()})
    c = make_core(od)

    db, src = c.update_price_db(force=True)
    assert db["items"] == {"n1": ["2026-01-01T10:00:00", 100.0],
                           "n2": ["2026-02-01T10:00:00", 200.0]}, db["items"]
    assert db["docs_full"] and len(db["docs"]) == 3
    assert od.row_calls == [], "полное чтение не должно ходить в ТЧ по одному документу"
    print("A полный прогон: ок (", src, ")")

    db, src = c.update_price_db()
    assert od.row_calls == [] and od.header_calls == 1, (od.row_calls, od.header_calls)
    assert db["items"]["n1"] == ["2026-01-01T10:00:00", 100.0]
    print("B быстрый прогон без изменений: ок (", src, ")")

    od.heads["d4"] = {"Date": "2026-04-01T09:00:00", "Posted": True, "DeletionMark": False}
    od.rows["d4"] = rows("n4", 400)
    db, src = c.update_price_db()
    assert od.row_calls == ["d4"], od.row_calls
    assert db["items"]["n4"] == ["2026-04-01T09:00:00", 400.0]
    print("C новый документ: ок (", src, ")")

    od.heads["d3"] = {"Date": "2026-03-01T10:00:00", "Posted": True, "DeletionMark": False}
    od.row_calls.clear()
    db, src = c.update_price_db()
    assert od.row_calls == ["d3"] and db["items"]["n3"][1] == 300.0
    print("D черновик провели: ок (", src, ")")

    od.heads["d1"] = {"Date": "2026-01-01T10:00:00", "Posted": False, "DeletionMark": False}
    od.row_calls.clear()
    db, src = c.update_price_db()
    assert "n1" not in db["items"] and db["items"]["n2"][1] == 200.0
    assert od.row_calls == [], "пересбор идёт массовым путём, без поштучных запросов"
    print("E снят с проведения -> пересбор: ок (", src, ")")

    od.heads["d2"] = {"Date": "2026-02-05T10:00:00", "Posted": True, "DeletionMark": False}
    db, src = c.update_price_db()
    assert od.row_calls == [], od.row_calls
    assert db["items"]["n2"] == ["2026-02-05T10:00:00", 200.0]
    print("F дата документа изменилась -> пересбор: ок (", src, ")")
    assert "пересбор" in src and db["rebuild_reason"].startswith("изменились данные")
    assert "дата=" in db["rebuild_reason"], db["rebuild_reason"]

    od.heads.pop("d4")
    od.rows.pop("d4")
    db, src = c.update_price_db()
    assert "n4" not in db["items"]
    print("G документ исчез -> пересбор: ок (", src, ")")

    c.price_type = "OTHER"
    db, src = c.update_price_db()
    assert db["items"] == {} and db["v"] == c.PRICE_DB_VERSION
    assert "кэша цен ещё нет" in db["rebuild_reason"], db["rebuild_reason"]
    print("H смена вида цены -> полный прогон: ок")
    c.price_type = PT
    db, src = c.update_price_db()          # кэш от другого вида цены — ещё один полный прогон
    assert "пересбор" in src, src

    # I: два подряд обычных обновления (как два нажатия кнопки) — оба только шапки
    od.header_calls, od.row_calls = 0, []
    db, src1 = c.update_price_db()
    db, src2 = c.update_price_db()
    assert od.row_calls == [], od.row_calls
    assert od.header_calls == 2, od.header_calls
    assert "только шапки" in src1 and "только шапки" in src2, (src1, src2)
    assert "пересбор" not in src1 and "пересбор" not in src2
    print("I два нажатия подряд: оба по шапкам, полного чтения нет")

    # J: явный пересбор — только по кнопке и с причиной в сообщении и в кэше
    db, src = c.update_price_db(force=True, reason="кнопка «Пересобрать цены»")
    assert "пересбор: принудительный пересбор по кнопке" in src, src
    assert "кнопка «Пересобрать цены»" in src, src
    assert db["rebuild_at"] and db["rebuild_reason"]
    db, src = c.update_price_db()
    assert "только шапки" in src, src
    print("J пересбор по кнопке: причина в сообщении и в кэше; следующий прогон — по шапкам")
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")


if __name__ == "__main__":
    main()
