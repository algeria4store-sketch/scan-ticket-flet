"""منطق خالص (بدون واجهة ولا شبكة): تحويل الأرقام، مطابقة الأسماء، ومقارنة القسيمة بالجدول.

الحساب كله هنا بالكود وليس بالذكاء الاصطناعي، لأن النموذج قد يخطئ في الجمع والضرب.
"""

import difflib
import re
import unicodedata

MONEY_TOL = 0.51   # فروقات أقل من 0.51 دج تُعتبر تقريباً
QTY_TOL = 0.0005
MATCH_THRESHOLD = 0.6


# ---------------------------------------------------------------------------
# الأرقام
# ---------------------------------------------------------------------------
def parse_number(text, default=0.0) -> float:
    """يحوّل نصاً مثل '250' أو '250,5' أو '1 250.50 DA' أو '0,06x' إلى رقم."""
    cleaned = re.sub(r"[^\d,.\-]", "", str(text if text is not None else "")).replace(",", ".")
    if cleaned.count(".") > 1:  # 1.250.50 -> 1250.50
        head, _, tail = cleaned.rpartition(".")
        cleaned = head.replace(".", "") + "." + tail
    try:
        return float(cleaned)
    except ValueError:
        return default


def num_or_none(value):
    """None إذا كانت القيمة فارغة أو بلا أرقام، وإلا الرقم."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not re.search(r"\d", text):
        return None
    return parse_number(text)


def fmt_money(value: float) -> str:
    """1250 -> '1 250' ؛ 1250.5 -> '1 250,50'"""
    value = round(float(value), 2)
    s = f"{int(value):,}" if value == int(value) else f"{value:,.2f}"
    return s.replace(",", " ").replace(".", ",")


def fmt_qty(value: float) -> str:
    """2.0 -> '2' ؛ 0.06 -> '0,06' ؛ 1.5 -> '1,5'"""
    value = round(float(value), 3)
    if value == int(value):
        return str(int(value))
    return f"{value:.3f}".rstrip("0").replace(".", ",")


# ---------------------------------------------------------------------------
# تنظيف ما قرأه النموذج من القسيمة
# ---------------------------------------------------------------------------
def normalize_receipt(data: dict) -> dict:
    """يعيد {'lines': [{name, qty, pu, mt}], 'total': float|None} بأرقام سليمة."""
    lines = []
    for raw in (data or {}).get("lines") or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        qty, pu, mt = num_or_none(raw.get("qty")), num_or_none(raw.get("pu")), num_or_none(raw.get("mt"))
        if not name and pu is None and mt is None:
            continue
        if qty is None:
            qty = (mt / pu) if (mt is not None and pu) else 1.0
        if pu is None and mt is not None and qty:
            pu = mt / qty
        if mt is None and pu is not None:
            mt = qty * pu
        lines.append({"name": name or "؟", "qty": qty, "pu": pu or 0.0, "mt": mt if mt is not None else 0.0})
    return {"lines": lines, "total": num_or_none((data or {}).get("total"))}


def merge_receipts(base: dict, new: dict) -> dict:
    """يدمج قراءة صورة جديدة في القراءة الحالية (أجزاء قسيمة طويلة أو عدة قسائم).

    المجموعان المطبوعان: إن وُجد في الاثنين فهما قسيمتان منفصلتان فيُجمعان،
    وإلا يُؤخذ الموجود منهما. (المستخدم يستطيع تعديل المجموع في شاشة المراجعة.)
    """
    t1, t2 = base.get("total"), new.get("total")
    if t1 is not None and t2 is not None:
        total = t1 + t2
    else:
        total = t1 if t1 is not None else t2
    return {"lines": list(base.get("lines", [])) + list(new.get("lines", [])), "total": total}


# ---------------------------------------------------------------------------
# مطابقة الأسماء
# ---------------------------------------------------------------------------
def _tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", str(text)).lower()
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9\u0600-\u06FF]+", " ", text).split()


def similarity(a: str, b: str) -> float:
    """تشابه بين اسمين (0..1) يتحمل الاختصارات مثل COUSC = couscous."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    ratio = difflib.SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()
    used, hits = set(), 0
    for x in ta:
        for j, y in enumerate(tb):
            if j in used:
                continue
            if x == y or (min(len(x), len(y)) >= 3 and (x.startswith(y) or y.startswith(x))):
                hits += 1
                used.add(j)
                break
    return max(ratio, 2 * hits / (len(ta) + len(tb)))


def match_local(table_lines: list[dict], receipt_lines: list[dict]):
    """مطابقة محلية سريعة. تعيد (pairs[(ti, ri)], left_table[ti], left_receipt[ri])."""
    scored = []
    for ti, t in enumerate(table_lines):
        for ri, r in enumerate(receipt_lines):
            sc = similarity(t["name"], r["name"])
            if sc >= MATCH_THRESHOLD:
                scored.append((sc, ti, ri))
    scored.sort(reverse=True)
    pairs, used_t, used_r = [], set(), set()
    for _sc, ti, ri in scored:
        if ti in used_t or ri in used_r:
            continue
        pairs.append((ti, ri))
        used_t.add(ti)
        used_r.add(ri)
    left_t = [i for i in range(len(table_lines)) if i not in used_t]
    left_r = [i for i in range(len(receipt_lines)) if i not in used_r]
    return pairs, left_t, left_r


# ---------------------------------------------------------------------------
# تقرير الفروقات
# ---------------------------------------------------------------------------
def build_report(table_lines: list[dict], receipt: dict, pairs: list[tuple[int, int]]) -> dict:
    """يقارن الجدول بالقسيمة بعد المطابقة.

    كل فرق عنصر في issues: {kind, name, detail}. وexplain يشرح فرق المجموع سطراً سطراً.
    """
    r_lines = receipt["lines"]
    issues, explain = [], []
    matched_t = {ti for ti, _ in pairs}
    matched_r = {ri for _, ri in pairs}

    table_total = sum(l["qty"] * l["pu"] for l in table_lines)
    sum_receipt = sum(l["mt"] for l in r_lines)

    for ti, ri in pairs:
        t, r = table_lines[ti], r_lines[ri]
        t_mt = t["qty"] * t["pu"]
        label = t["name"] if t["name"].strip().lower() == r["name"].strip().lower() else f"{t['name']}  ⇄  {r['name']}"
        price_diff = abs(t["pu"] - r["pu"]) > 0.005
        qty_diff = abs(t["qty"] - r["qty"]) > QTY_TOL
        if price_diff:
            issues.append({
                "kind": "price", "name": label,
                "detail": f"سعر الوحدة عندك {fmt_money(t['pu'])} وفي القسيمة {fmt_money(r['pu'])} "
                          f"(فرق {fmt_money(r['pu'] - t['pu'])} للوحدة)",
            })
        if qty_diff:
            issues.append({
                "kind": "qty", "name": label,
                "detail": f"الكمية عندك {fmt_qty(t['qty'])} وفي القسيمة {fmt_qty(r['qty'])}",
            })
        delta = r["mt"] - t_mt
        if abs(delta) > MONEY_TOL:
            explain.append({"name": t["name"], "delta": delta})

    for ti, t in enumerate(table_lines):
        if ti in matched_t:
            continue
        t_mt = t["qty"] * t["pu"]
        issues.append({
            "kind": "missing", "name": t["name"],
            "detail": f"عندك {fmt_qty(t['qty'])} × {fmt_money(t['pu'])} = {fmt_money(t_mt)} ولا يوجد في القسيمة "
                      "(قد لا يكون محسوباً عليك، أو أن جزءاً من القسيمة لم يُصوَّر)",
        })
        if abs(t_mt) > MONEY_TOL:
            explain.append({"name": t["name"], "delta": -t_mt})

    for ri, r in enumerate(r_lines):
        if ri in matched_r:
            continue
        issues.append({
            "kind": "extra", "name": r["name"],
            "detail": f"في القسيمة {fmt_qty(r['qty'])} × {fmt_money(r['pu'])} = {fmt_money(r['mt'])} "
                      "ولا يوجد في جدولك",
        })
        explain.append({"name": r["name"], "delta": r["mt"]})

    for r in r_lines:
        if r["qty"] and abs(r["qty"] * r["pu"] - r["mt"]) > MONEY_TOL:
            issues.append({
                "kind": "receipt_math", "name": r["name"],
                "detail": f"في القسيمة {fmt_qty(r['qty'])} × {fmt_money(r['pu'])} = "
                          f"{fmt_money(r['qty'] * r['pu'])} لكن المكتوب {fmt_money(r['mt'])} "
                          "(إما خطأ في القسيمة أو خطأ في قراءة السطر)",
            })

    printed = receipt.get("total")
    if printed is not None and abs(printed - sum_receipt) > MONEY_TOL:
        issues.append({
            "kind": "receipt_total", "name": "مجموع القسيمة",
            "detail": f"مجموع أسطر القسيمة {fmt_money(sum_receipt)} والمجموع المطبوع {fmt_money(printed)} "
                      f"(فرق {fmt_money(printed - sum_receipt)}). قد يكون سببه خصم أو رسم أو سطر لم يُقرأ",
        })

    receipt_total = printed if printed is not None else sum_receipt
    total_delta = receipt_total - table_total
    explained = sum(e["delta"] for e in explain)
    unexplained = total_delta - explained
    if abs(total_delta) > MONEY_TOL:
        issues.append({
            "kind": "total", "name": "المجموع النهائي",
            "detail": f"جدولك {fmt_money(table_total)} والقسيمة {fmt_money(receipt_total)} "
                      f"(فرق {fmt_money(total_delta)})",
        })

    order = {"total": 0, "receipt_total": 1, "price": 2, "qty": 3, "missing": 4, "extra": 5, "receipt_math": 6}
    issues.sort(key=lambda i: order.get(i["kind"], 9))
    return {
        "issues": issues,
        "explain": explain,
        "table_total": table_total,
        "receipt_total": receipt_total,
        "sum_receipt_lines": sum_receipt,
        "total_delta": total_delta,
        "unexplained": unexplained if abs(unexplained) > MONEY_TOL else 0.0,
        "ok": not issues,
    }
