# -*- coding: utf-8 -*-
"""
Регрессионные тесты «заказ поставщику ↔ поступление» — без 1С и без сети.

Проверяется то, что бот отдаёт в OData:
  * КодСтроки заполняется всегда, когда количество легло в строку заказа (иначе 1С считает всё
    «Сверх заказа» и заказ не исполняется);
  * код строки из образца (pattern) в документ не протекает (LINE_DROP_PARTS), ставится только код заказа;
  * остатки по заказу считаются по коду строки И по историческим поступлениям с КодСтроки='0';
  * реальный излишек остаётся без КодСтроки — 1С сама покажет «Сверх заказа»;
  * повторная обработка накладной не зачитывает количество второй раз.

Запуск:  python -m pytest prihod_po_foto/test_orders_regression.py -q
     или: python prihod_po_foto/test_orders_regression.py
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import onec_odata as od_mod  # noqa: E402
from onec_odata import DOC, ORDER_DOC, OneC  # noqa: E402

SUP = "11111111-1111-1111-1111-111111111111"
O1 = "aaaaaaaa-0000-0000-0000-000000000001"
O2 = "aaaaaaaa-0000-0000-0000-000000000002"
ITEM_A = "bbbbbbbb-0000-0000-0000-00000000000a"
ITEM_B = "bbbbbbbb-0000-0000-0000-00000000000b"
R1 = "cccccccc-0000-0000-0000-000000000001"
TPL_KEY = "dddddddd-0000-0000-0000-000000000001"
ORG = "eeeeeeee-0000-0000-0000-000000000001"
SKLAD = "ffffffff-0000-0000-0000-000000000001"
EMPTY_KEY = "00000000-0000-0000-0000-000000000000"
GUID = r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"


# --------------------------------------------------------------- заглушка OData
class FakeOData:
    """Отдаёт ровно то, что запросил бы бот: открытые заказы и строки проведённых поступлений."""

    def __init__(self, orders, receipts=None):
        self.orders = orders
        self.receipts = receipts or {}      # {Ref_Key: {'Posted': bool, 'Number': str, 'Товары': [...]}}

    def _posted(self, key):
        return bool((self.receipts.get(key) or {}).get("Posted", True))

    def get(self, path, **params):
        flt = params.get("$filter", "")
        if path == ORDER_DOC:
            return [o for o in self.orders if "закрыт" not in str(o.get("Статус", "")).lower()]
        if path == DOC + "_Товары":
            keys = set(re.findall(r"guid'" + GUID + "'", flt))
            out = []
            for dk, d in self.receipts.items():
                if not self._posted(dk):
                    continue
                for ln in d.get("Товары") or []:
                    if ln.get("ЗаказПоставщику_Key") in keys:
                        out.append(dict(ln, Ref_Key=dk))
            return out
        if path == DOC:
            if "НомерВходящегоДокумента eq" in flt:     # поиск дубликата по номеру накладной
                m = re.search(r"НомерВходящегоДокумента eq '([^']*)'", flt)
                num = m.group(1) if m else None
                return [{"Ref_Key": k, "Number": str(self.receipts[k].get("Number") or ""),
                         "Date": "2026-11-24T12:00:00", "Posted": self._posted(k)}
                        for k in self.receipts
                        if num and str(self.receipts[k].get("Number") or "") == num]
            ids = set(re.findall(r"Ref_Key eq guid'" + GUID + "'", flt))
            return [{"Ref_Key": i} for i in ids if self._posted(i)]
        return []

    def post(self, *a, **kw):      # запись в 1С в тестах запрещена
        raise AssertionError("тесты не должны писать в 1С")


class Cfg:
    DATE_MODE = "today"
    ORGANIZATION = ""
    WAREHOUSE = ""
    CACHE_DAYS = 7


def make_onec(fake):
    c = object.__new__(OneC)
    c.cfg = Cfg()
    c.log = lambda *a, **kw: None
    c.od = fake
    c._refs = {}
    c._tpl_cache = {}
    return c
# --------------------------------------------------------------- построители данных
def order_line(item, qty, code, price=100.0):
    return {"Номенклатура_Key": item, "Количество": qty, "КодСтроки": code, "Цена": price,
            "Сумма": round(qty * price, 2), "СуммаСНДС": round(qty * price, 2), "СуммаНДС": 0.0,
            "Отменено": False, "LineNumber": code}


def order(key, number, lines, date="2026-11-20T10:00:00"):
    return {"Ref_Key": key, "Number": number, "Date": date, "Статус": "В работе",
            "ЦенаВключаетНДС": True, "Posted": True, "DeletionMark": False, "Товары": lines}


def rec_line(order_key, item, qty, code, price=100.0):
    return {"ЗаказПоставщику_Key": order_key, "Номенклатура_Key": item, "Количество": qty,
            "КодСтроки": code, "Цена": price, "Сумма": round(qty * price, 2),
            "СуммаНДС": 0.0, "СуммаСНДС": round(qty * price, 2)}


def receipt(key, lines, number="", posted=True):
    return key, {"Posted": posted, "Number": number, "Товары": lines}


def tpl_doc():
    """Образец шапки: реальное поступление, в строке которого стоит «чужой» КодСтроки='99'."""
    return {
        "Ref_Key": TPL_KEY, "Date": "2026-11-24T12:00:00", "Number": "00ЦБ-000961",
        "Posted": True, "DeletionMark": False, "Контрагент_Key": SUP, "Партнер_Key": "",
        "Организация_Key": ORG, "Склад_Key": SKLAD, "ЦенаВключаетНДС": True,
        "ЗаказПоставщику_Type": "StandardODATA.Document_ЗаказПоставщику",
        "Товары": [{"Номенклатура_Key": ITEM_A, "Количество": 5, "КодСтроки": "99", "LineNumber": "1",
                    "ЗаказПоставщику_Key": O1, "Цена": 100.0, "Сумма": 500.0, "СуммаНДС": 0.0,
                    "СуммаСНДС": 500.0, "Склад_Key": SKLAD,
                    "@odata.type": "#StandardODATA.Document_ПриобретениеТоваровУслуг_Товары"}],
    }


def mk_lines(*pairs):
    """[(товар, количество), ...] -> строки накладной поставщика для allocate/build."""
    return [{"line": {"line": i, "n": i, "name": f"товар {i}", "qty": float(q), "sum": float(q) * 100.0,
                      "vat_sum": 0.0, "price": 100.0}, "key": item}
            for i, (item, q) in enumerate(pairs, 1)]


def post_doc(c, orders_ctx, lines, rec=None, tpl=None):
    """allocate + build: ровно то, что бот собирает перед записью в OData."""
    alloc = OneC.allocate(orders_ctx, lines)
    rec = rec or {"date": "24.11.2026", "number": "УПД-1", "doc_type": "УПД"}
    doc = c.build({"Ref_Key": SUP, "Партнер_Key": ""}, rec, lines, tpl or tpl_doc(), True, orders_ctx)
    return doc, alloc


def codes(doc):
    """Коды строк документа как строки (None = не заполнен, т.е. «сверх заказа»)."""
    return [None if ln.get("КодСтроки") is None else str(ln["КодСтроки"]) for ln in doc["Товары"]]


def qtys(doc):
    return [ln["Количество"] for ln in doc["Товары"]]


def links(doc):
    return [ln.get("ЗаказПоставщику_Key") for ln in doc["Товары"]]

# --------------------------------------------------------------- тесты
class TestOrdersFulfillment(unittest.TestCase):
    def ctx(self, orders, receipts=None, tpl=None):
        c = make_onec(FakeOData(orders, receipts))
        return c, c.orders_context({"Ref_Key": SUP}, tpl)

    def test_1_full_receipt_gets_order_line_code(self):
        """Полное поступление по заказу: код строки заказа обязателен (раньше не писался вовсе)."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 100, "1")])])
        self.assertEqual([(r["code"], r["left"]) for r in ctx["rem"]], [("1", 100.0)])
        self.assertFalse(ctx["use_code"])      # истории с кодом нет — на запись кода это не влияет
        doc, alloc = post_doc(c, ctx, mk_lines((ITEM_A, 100)))
        self.assertEqual(len(alloc[0]), 1)
        self.assertEqual(codes(doc), ["1"])
        self.assertEqual(qtys(doc), [100.0])
        self.assertEqual(links(doc), [O1])
        self.assertEqual(doc["ЗаказПоставщику_Key"], O1)
        self.assertEqual(doc["СуммаДокумента"], 10000.0)

    def test_2_partial_receipt_and_remainder(self):
        """Частичное поступление: остаток уменьшается, следующая часть тоже получает код строки."""
        o = [order(O1, "00ЦБ-000032", [order_line(ITEM_A, 100, "1")])]
        c, ctx = self.ctx(o, dict([receipt(R1, [rec_line(O1, ITEM_A, 40, "1")], "УПД-1")]))
        self.assertEqual([r["left"] for r in ctx["rem"]], [60.0])
        self.assertTrue(ctx["use_code"])
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 60)))
        self.assertEqual(codes(doc), ["1"])
        self.assertEqual(qtys(doc), [60.0])

    def test_3_receipt_for_several_orders(self):
        """Одна накладная закрывает несколько заказов — в каждой строке свой заказ и его код строки."""
        orders = [order(O1, "00ЦБ-000032", [order_line(ITEM_A, 30, "1")], "2026-11-10T10:00:00"),
                  order(O2, "00ЦБ-000033", [order_line(ITEM_A, 20, "1")], "2026-11-15T10:00:00")]
        c, ctx = self.ctx(orders)
        doc, alloc = post_doc(c, ctx, mk_lines((ITEM_A, 50)))
        self.assertEqual(len(alloc[0]), 2)
        self.assertEqual(links(doc), [O1, O2])
        self.assertEqual(codes(doc), ["1", "1"])
        self.assertEqual(qtys(doc), [30.0, 20.0])
        self.assertEqual(doc["ЗаказПоставщику_Key"], EMPTY_KEY)     # несколько заказов — заказы в строках

    def test_4_same_item_in_two_order_lines(self):
        """Одинаковая номенклатура в двух строках заказа: раскладка по строкам, у каждой свой код."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032",
                                 [order_line(ITEM_A, 30, "1"), order_line(ITEM_A, 30, "2")])])
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 50)))
        self.assertEqual(codes(doc), ["1", "2"])
        self.assertEqual(qtys(doc), [30.0, 20.0])

    def test_5_above_order_keeps_no_code(self):
        """Излишек сверх заказанного: остаётся без КодСтроки — 1С покажет «Сверх заказа»."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 30, "1")])])
        doc, alloc = post_doc(c, ctx, mk_lines((ITEM_A, 50)))
        self.assertEqual(qtys(doc), [30.0, 20.0])
        self.assertEqual(codes(doc), ["1", None])
        self.assertEqual(links(doc), [O1, O1])
        self.assertTrue(alloc[0][1][0].get("extra"))

    def test_6_history_with_zero_code_is_counted_once(self):
        """Историческое поступление с КодСтроки='0' учитывается по товару, а не теряется."""
        o = [order(O1, "00ЦБ-000032", [order_line(ITEM_A, 100, "1")])]
        old = dict([receipt(R1, [rec_line(O1, ITEM_A, 40, "0")], "УПД-старое")])
        c, ctx = self.ctx(o, old)
        self.assertEqual([r["left"] for r in ctx["rem"]], [60.0])   # 40 уже пришло — второй раз не зачитываем
        self.assertFalse(ctx["use_code"])
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 100)))
        self.assertEqual(qtys(doc), [60.0, 40.0])
        self.assertEqual(codes(doc), ["1", None])                   # 40 — реальный излишек
        self.assertEqual(links(doc), [O1, O1])

class TestOrdersEdgeCases(unittest.TestCase):
    def ctx(self, orders, receipts=None):
        c = make_onec(FakeOData(orders, receipts))
        return c, c.orders_context({"Ref_Key": SUP})

    def test_7_code_not_from_this_order_is_free(self):
        """Код строки, которого нет в заказе, считается поступлением без привязки к строке."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 100, "1")])],
                          dict([receipt(R1, [rec_line(O1, ITEM_A, 25, "77")], "УПД-X")]))
        self.assertEqual([r["left"] for r in ctx["rem"]], [75.0])
        self.assertFalse(ctx["use_code"])

    def test_8_repeat_processing_does_not_close_twice(self):
        """Повторная обработка той же накладной: заказ уже закрыт → количество уходит как излишек."""
        o = [order(O1, "00ЦБ-000032", [order_line(ITEM_A, 100, "1")])]
        hist = dict([receipt(R1, [rec_line(O1, ITEM_A, 100, "1")], "УПД-1")])
        c, ctx = self.ctx(o, hist)
        self.assertEqual(ctx["rem"], [])
        self.assertEqual(c.find_duplicate(SUP, "УПД-1")["Ref_Key"], R1)      # штатная защита от дубля
        doc, alloc = post_doc(c, ctx, mk_lines((ITEM_A, 100)),
                              rec={"date": "24.11.2026", "number": "УПД-1", "doc_type": "УПД"})
        self.assertTrue(alloc[0][0][0].get("extra"))
        self.assertEqual(codes(doc), [None])
        self.assertEqual(qtys(doc), [100.0])

    def test_9_cancelled_order_line_is_skipped(self):
        """Отменённая строка заказа не участвует в раскладке."""
        ln_no = dict(order_line(ITEM_B, 50, "2"), Отменено=True)
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 10, "1"), ln_no])])
        self.assertEqual([r["item"] for r in ctx["rem"]], [ITEM_A])
        self.assertEqual([r["code"] for r in ctx["rem"]], ["1"])

    def test_10_without_orders_document_unchanged(self):
        """Нет открытых заказов — документ как раньше: без КодСтроки и без ссылки на заказ."""
        c = make_onec(FakeOData([]))
        self.assertIsNone(c.orders_context({"Ref_Key": SUP}))
        doc, _ = post_doc(c, None, mk_lines((ITEM_A, 3)))
        self.assertEqual(len(doc["Товары"]), 1)
        self.assertNotIn("КодСтроки", doc["Товары"][0])
        self.assertNotIn("ЗаказПоставщику_Key", doc["Товары"][0])
        self.assertEqual(doc["Товары"][0]["Количество"], 3.0)

    def test_11_pattern_code_does_not_leak(self):
        """LINE_DROP_PARTS убирает КодСтроки образца: в запрос идёт только код строки заказа."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_B, 10, "3")])])
        tpl = tpl_doc()
        self.assertEqual(tpl["Товары"][0]["КодСтроки"], "99")
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_B, 10)), tpl=tpl)
        ln = doc["Товары"][0]
        self.assertEqual(codes(doc), ["3"])
        self.assertNotIn("99", str(doc["Товары"]))
        self.assertEqual(ln["Склад_Key"], SKLAD)        # прочие поля образца сохраняются
        self.assertNotIn("@odata.type", ln)

    def test_12_decimal_quantities(self):
        """Дробное количество: раскладка и остатки без потери точности."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 1.5, "1")])],
                          dict([receipt(R1, [rec_line(O1, ITEM_A, 0.5, "1")], "УПД-1")]))
        self.assertAlmostEqual(ctx["rem"][0]["left"], 1.0, places=4)
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 1.0)))
        self.assertEqual(codes(doc), ["1"])
        self.assertAlmostEqual(qtys(doc)[0], 1.0, places=4)

    def test_13_closed_order_is_not_used(self):
        """Закрытый заказ в раскладку не попадает."""
        closed = dict(order(O1, "00ЦБ-000032", [order_line(ITEM_A, 10, "1")]), Статус="Закрыт")
        c, ctx = self.ctx([closed])
        self.assertIsNone(ctx)
        doc, _ = post_doc(c, None, mk_lines((ITEM_A, 10)))
        self.assertNotIn("КодСтроки", doc["Товары"][0])

    def test_14_code_sent_as_number_for_int64(self):
        """В 1С «КодСтроки» — числовой реквизит (Edm.Int64): передаём число, не строку."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 10, "8")])])
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 10)))
        val = doc["Товары"][0]["КодСтроки"]
        self.assertEqual(val, 8)
        self.assertIsInstance(val, int)
        self.assertEqual(od_mod.line_code_value("08"), 8)
        self.assertEqual(od_mod.line_code_value(" 12 "), 12)
        self.assertEqual(od_mod.line_code_value("0"), "")        # «сверх заказа» кодом не считается
        self.assertEqual(od_mod.line_code_value(None), "")
        self.assertEqual(od_mod.line_code_value("A1"), "A1")     # нечисловой код не ломаем

    def test_15_free_history_same_item_in_two_lines(self):
        """
        Историческое поступление без кода строки при одинаковой номенклатуре в двух строках заказа:
        количество зачитывается построчно (сначала строка 1), общий остаток верный, двойного зачёта нет.
        """
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 10, "1"), order_line(ITEM_A, 20, "2")])],
                          dict([receipt(R1, [rec_line(O1, ITEM_A, 12, "0")], "УПД-старое")]))
        self.assertEqual([(r["code"], r["left"]) for r in ctx["rem"]], [("2", 18.0)])
        self.assertFalse(ctx["use_code"])
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 5)))
        self.assertEqual(codes(doc), ["2"])          # код жив, а не «сверх заказа»
        self.assertEqual(qtys(doc), [5.0])
        self.assertEqual(links(doc), [O1])

    def test_16_order_line_order_is_stable(self):
        """Порядок строк заказа не зависит от того, в каком порядке их отдал OData."""
        a, b = order_line(ITEM_A, 10, "1"), order_line(ITEM_A, 20, "2")
        hist = dict([receipt(R1, [rec_line(O1, ITEM_A, 12, "0")], "УПД-старое")])
        c1, ctx1 = self.ctx([order(O1, "00ЦБ-000032", [b, a])], hist)
        c2, ctx2 = self.ctx([order(O1, "00ЦБ-000032", [a, b])], hist)
        self.assertEqual([(r["code"], r["left"]) for r in ctx1["rem"]], [("2", 18.0)])
        self.assertEqual([(r["code"], r["left"]) for r in ctx2["rem"]], [("2", 18.0)])

    def test_17_surplus_row_has_no_code_key_at_all(self):
        """Излишек: ключа КодСтроки в JSON нет вовсе (не null) — 1С сама покажет «сверх заказа»."""
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 10, "1")])])
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 15)))
        self.assertEqual(codes(doc), ["1", None])
        self.assertNotIn("КодСтроки", doc["Товары"][1])
        payload = json.dumps(doc["Товары"], ensure_ascii=False)
        self.assertNotIn('"КодСтроки": null', payload)
        self.assertIn('"КодСтроки": 1', payload)


    def test_18_payment_stages_are_not_copied_from_template(self):
        """
        ТЧ «ЭтапыГрафикаОплаты» из образца в 1С не передаётся: график строит сама 1С при проведении.
        Скопированные этапы вместе с КодСтроки строк дают отказ проведения
        (00ЦБ-000995…001000 проводились только после очистки этой ТЧ).
        """
        c, ctx = self.ctx([order(O1, "00ЦБ-000032", [order_line(ITEM_A, 10, "1")])])
        tpl = tpl_doc()
        tpl["ЭтапыГрафикаОплаты"] = [
            {"LineNumber": "1", "ПроцентПлатежа": 60, "СуммаПлатежа": 300.0, "Сдвиг": 0,
             "ДатаПлатежа": "2026-11-24T00:00:00",
             "@odata.type": "#StandardODATA.Document_ПриобретениеТоваровУслуг_ЭтапыГрафикаОплаты"},
            {"LineNumber": "2", "ПроцентПлатежа": 40, "СуммаПлатежа": 200.0, "Сдвиг": 5,
             "ДатаПлатежа": "2026-11-24T00:00:00"},
        ]
        doc, _ = post_doc(c, ctx, mk_lines((ITEM_A, 10)), tpl=tpl)
        self.assertNotIn("ЭтапыГрафикаОплаты", doc)
        # привязки заказов при этом сохраняются
        self.assertEqual(codes(doc), ["1"])
        self.assertEqual(links(doc), [O1])


if __name__ == "__main__":
    unittest.main(verbosity=2)



