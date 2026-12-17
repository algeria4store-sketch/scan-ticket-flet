import asyncio
import json
import re
import urllib.error
import urllib.request

import flet as ft

from logic import (
    build_report,
    fmt_money,
    fmt_qty,
    match_local,
    merge_receipts,
    normalize_receipt,
    num_or_none,
    parse_number,
)

try:
    # يُنشأ هذا الملف تلقائياً أثناء البناء في GitHub Actions من الـ Secret، ولا يوجد في المستودع
    from secret_key import GEMINI_API_KEY as DEFAULT_API_KEY
except Exception:
    DEFAULT_API_KEY = ""

try:
    from flet_webview_all import FletWebviewAll
except Exception:
    FletWebviewAll = None

try:
    import flet_permission_handler as fph
except Exception:
    fph = None


APP_NAME = "ScanTicket"
SCANNER_URL = "https://algeria4store-sketch.github.io/qr-scanner-page/scanner.html"
CAPTURE_URL = "https://algeria4store-sketch.github.io/qr-scanner-page/capture.html"
API_BASE = "https://generativelanguage.googleapis.com/v1beta/models/"
AI_MODELS = ["gemini-3.5-flash-lite", "gemini-2.5-flash"]  # يجرّب الثاني إذا لم يوجد الأول
PREF_KEY = "gemini_api_key"
KEYS_URL = "https://aistudio.google.com/api-keys"
MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
CURRENCY = "DA"

PRIMARY = "#0F4C81"
TEXT = "#0F172A"
MUTED = "#64748B"
BORDER = "#CBD5E1"

COL_QTE, COL_PU, COL_MT, COL_DEL = 54, 72, 76, 36  # عرض الأعمدة الثابتة (الأول article يأخذ الباقي)


# ---------------------------------------------------------------------------
# منطق خالص (بدون واجهة) لسهولة الاختبار
# ---------------------------------------------------------------------------
def parse_product(raw: str):
    """يستخرج (اسم المنتوج، السعر أو None) من نص رمز QR.

    الصيغ المدعومة:
      - نص عادي:            mama couscous fin 500g
      - اسم ثم سعر:          mama couscous fin 500g;120   أو   ...|120
      - JSON:               {"name": "mama couscous fin 500g", "price": 120}
    """
    text = (raw or "").strip()
    if not text:
        return "", None

    if text.startswith("{"):
        try:
            data = json.loads(text)
            low = {str(k).lower(): v for k, v in data.items()}
            name = next((low[k] for k in ("name", "article", "nom", "product", "produit", "designation") if k in low), "")
            price = next((low[k] for k in ("price", "pu", "prix") if k in low), None)
            if name:
                return str(name).strip(), (parse_number(price) if price not in (None, "") else None)
        except Exception:
            pass

    parts = [p.strip() for p in re.split(r"[;|\t\n]", text) if p.strip()]
    if len(parts) >= 2 and re.fullmatch(r"[\d\s.,]+(DA|DZD|da)?", parts[-1].strip()):
        return " ".join(parts[:-1]), parse_number(parts[-1])
    return " ".join(parts), None


def clean_key(text: str) -> str:
    """ينظّف ما لصقه المستخدم: يحذف المسافات والأسطر وعلامات الاقتباس ويأخذ أول كلمة."""
    parts = str(text or "").strip().strip("\"'`").split()
    return parts[0].strip("\"'`") if parts else ""


def check_api_key(key: str) -> tuple[bool, str]:
    """يتأكد أن المفتاح صالح بطلب خفيف (قائمة النماذج). يعيد (صالح؟، رسالة بالعربية)."""
    if len(key) < 20:
        return False, "المفتاح قصير جداً — تأكد أنك نسخته كاملاً"
    req = urllib.request.Request(MODELS_URL, headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return (True, "✔ المفتاح يعمل") if resp.status == 200 else (False, f"رد غير متوقع ({resp.status})")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:  # المفتاح صالح لكن الحصة مؤقتاً منتهية
            return True, "✔ المفتاح صالح (الحصة منتهية مؤقتاً)"
        if exc.code in (400, 401):
            return False, "المفتاح غير صحيح — ارجع إلى صفحة جوجل وانسخه كاملاً"
        if exc.code == 403:
            return False, "جوجل رفضت المفتاح (قد يكون بلدك أو حسابك غير مدعوم) — جرّب حساب Gmail آخر"
        return False, f"تعذر التحقق (خطأ {exc.code})"
    except Exception:
        return False, "تعذر الاتصال — تأكد من الإنترنت ثم أعد المحاولة"


def is_valid_url(text: str) -> bool:
    return bool(re.match(r"^https?://[^\s/$.?#].[^\s]*$", (text or "").strip(), re.IGNORECASE))


VISION_PROMPT = (
    "You are reading a photo of a retail product (grocery or store item). "
    "Return ONLY a JSON object, no markdown, with exactly these keys: "
    '"name": the full product name as written on the package, including brand, type and size/weight '
    '(example: "mama couscous fin 500g"); '
    '"details": one short line with other useful visible information (flavor, variety, quantity per pack, '
    "origin, etc.) or an empty string. Keep the language and spelling of the package text. "
    'If no product is visible return {"name": "", "details": ""}.'
)


def extract_json(text: str) -> dict:
    """يستخرج أول كائن JSON من ردّ النموذج حتى لو أحاطه بنص أو ```."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("ردّ غير مفهوم من الذكاء الاصطناعي")
    return json.loads(text[start : end + 1])


def _gemini_text(api_key: str, parts: list, temperature: float = 0.1) -> str:
    """يستدعي Gemini ويعيد النص الناتج (JSON). عملية شبكة تُنفَّذ في خيط خلفي."""
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": temperature},
    }
    payload = json.dumps(body).encode("utf-8")
    last_error = "تعذر الاتصال"
    for model in AI_MODELS:
        req = urllib.request.Request(
            f"{API_BASE}{model}:generateContent",
            data=payload,
            headers={"content-type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                msg = json.loads(exc.read().decode("utf-8")).get("error", {}).get("message", "")
            except Exception:
                msg = ""
            if exc.code == 404:  # النموذج غير موجود: جرّب التالي
                last_error = msg or "النموذج غير متاح"
                continue
            if exc.code == 429:
                raise RuntimeError("تجاوزت الحد المجاني حالياً، انتظر قليلاً ثم أعد المحاولة") from exc
            if exc.code in (400, 401, 403) and "key" in msg.lower():
                raise RuntimeError("مفتاح API غير صحيح") from exc
            raise RuntimeError(msg or f"خطأ {exc.code}") from exc
        cand = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in cand)
    raise RuntimeError(last_error)


def analyze_product_image(api_key: str, image_b64: str, media_type: str = "image/jpeg") -> dict:
    """صورة منتوج -> {'name': ..., 'details': ...}"""
    text = _gemini_text(
        api_key, [{"text": VISION_PROMPT}, {"inline_data": {"mime_type": media_type, "data": image_b64}}]
    )
    result = extract_json(text)
    return {"name": str(result.get("name", "")).strip(), "details": str(result.get("details", "")).strip()}


RECEIPT_PROMPT = (
    "You are reading a photo of a store receipt (supermarket ticket). It may be crumpled, blurry, torn or "
    "only partly visible. Return ONLY a JSON object, no markdown: "
    '{"lines":[{"name":string,"qty":number|null,"pu":number|null,"mt":number|null}],"total":number|null}. '
    "Rules: one entry per purchased item, in printed order. name = the product name exactly as printed "
    "(keep abbreviations; join the two printed lines of a wrapped name). qty = the printed quantity as a number "
    '(e.g. "1x" -> 1, "0,06x" -> 0.06, "2.00" -> 2). pu = unit price and mt = line amount, as printed, '
    'numbers only without currency or spaces (e.g. "1 250,00" -> 1250). '
    "total = the final amount to pay (TOTAL A PAYER, A payer, Total TTC), NOT the amounts paid, received or "
    "change (REGLE, RESTE A REGLER, Percu, Monnaie). "
    "Never guess or invent: if a value is illegible or cut off use null. Skip headers, footers, dates, QR codes "
    'and loyalty messages. If no receipt is visible return {"lines":[],"total":null}.'
)


def read_receipt_image(api_key: str, image_b64: str, media_type: str = "image/jpeg") -> dict:
    """صورة قسيمة -> {'lines': [{name, qty, pu, mt}], 'total': float|None} بعد تنظيف الأرقام."""
    text = _gemini_text(
        api_key, [{"text": RECEIPT_PROMPT}, {"inline_data": {"mime_type": media_type, "data": image_b64}}]
    )
    return normalize_receipt(extract_json(text))


def match_names_ai(api_key: str, table_names: list, receipt_names: list) -> list:
    """يطابق الأسماء المتبقية بين الجدول والقسيمة. يعيد [(table_idx, receipt_idx), ...]"""
    prompt = (
        "Two lists of product names from the same shopping trip. List A: names the user typed or read from "
        "product packaging. List B: names printed on a store receipt, often abbreviated or truncated. "
        "Pair the entries that are the same product (same brand, type and size). Be strict: if unsure, do not "
        'pair. Return ONLY JSON {"pairs":[[a_index,b_index],...]} using the indices shown.\n'
        f"A: {json.dumps(dict(enumerate(table_names)), ensure_ascii=False)}\n"
        f"B: {json.dumps(dict(enumerate(receipt_names)), ensure_ascii=False)}"
    )
    result = extract_json(_gemini_text(api_key, [{"text": prompt}], temperature=0.0))
    pairs, used_a, used_b = [], set(), set()
    for item in result.get("pairs") or []:
        try:
            a, b = int(item[0]), int(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if 0 <= a < len(table_names) and 0 <= b < len(receipt_names) and a not in used_a and b not in used_b:
            pairs.append((a, b))
            used_a.add(a)
            used_b.add(b)
    return pairs


# ---------------------------------------------------------------------------
# الواجهة
# ---------------------------------------------------------------------------
def main(page: ft.Page):
    page.title = APP_NAME
    page.rtl = False  # الجدول بأعمدة فرنسية (article / qte / pu / mt) فنتركه من اليسار إلى اليمين
    page.theme_mode = ft.ThemeMode.LIGHT
    page.bgcolor = "#F1F5F9"
    page.padding = 12

    platform_name = str(getattr(page.platform, "value", page.platform)).lower()
    is_mobile = "android" in platform_name or "ios" in platform_name
    use_inapp = is_mobile and FletWebviewAll is not None and fph is not None

    url_launcher = ft.UrlLauncher()
    permission_handler = fph.PermissionHandler() if fph is not None else None
    prefs = ft.SharedPreferences()
    clipboard = ft.Clipboard()
    api_key = DEFAULT_API_KEY
    scan_mode = "qr"
    for service in (url_launcher, permission_handler, prefs, clipboard):
        if service is None:
            continue
        try:
            page.services.append(service)
        except Exception:
            pass

    lines: list[dict] = []          # كل سطر: name, qty, pu, mt_text
    known_prices: dict[str, float] = {}  # يتذكر سعر كل منتوج داخل الجلسة

    status_text = ft.Text("جاهز للمسح", size=13, weight=ft.FontWeight.BOLD, color=PRIMARY)

    total_text = ft.Text(
        f"0 {CURRENCY}", size=22, weight=ft.FontWeight.BOLD, color="#FFFFFF"
    )

    # ---------- الحسابات ----------
    def line_total(line: dict) -> float:
        return line["qty"] * line["pu"]

    def refresh_totals():
        for line in lines:
            line["mt_text"].value = fmt_money(line_total(line))
        total_text.value = f"{fmt_money(sum(line_total(l) for l in lines))} {CURRENCY}"

    # ---------- بناء الجدول ----------
    def header_cell(label: str, width: int | None = None, align=ft.TextAlign.CENTER) -> ft.Control:
        t = ft.Text(label, size=12, weight=ft.FontWeight.BOLD, color="#FFFFFF", text_align=align)
        return ft.Container(content=t, width=width, expand=(width is None), alignment=ft.Alignment.CENTER_LEFT if width is None else ft.Alignment.CENTER)

    header_row = ft.Container(
        bgcolor=PRIMARY,
        border_radius=ft.BorderRadius(top_left=10, top_right=10, bottom_left=0, bottom_right=0),
        padding=ft.Padding(left=8, right=8, top=10, bottom=10),
        content=ft.Row(
            spacing=4,
            controls=[
                header_cell("article"),
                header_cell("qte", COL_QTE),
                header_cell("pu", COL_PU),
                header_cell("mt", COL_MT),
                ft.Container(width=COL_DEL),
            ],
        ),
    )

    def num_field(value: str, width: int, on_change) -> ft.TextField:
        return ft.TextField(
            value=value,
            width=width,
            dense=True,
            text_size=13,
            text_align=ft.TextAlign.CENTER,
            keyboard_type=ft.KeyboardType.NUMBER,
            content_padding=ft.Padding(left=2, right=2, top=6, bottom=6),
            border_color=BORDER,
            on_change=on_change,
        )

    def make_row(line: dict) -> ft.Control:
        def on_qty(e):
            line["qty"] = max(0.0, parse_number(e.control.value))
            refresh_totals()
            page.update()

        def on_pu(e):
            line["pu"] = parse_number(e.control.value)
            known_prices[line["name"].lower()] = line["pu"]
            refresh_totals()
            page.update()

        def on_delete(e):
            if line in lines:
                lines.remove(line)
            rebuild()

        line["mt_text"] = ft.Text(
            fmt_money(line_total(line)), size=13, weight=ft.FontWeight.BOLD,
            color=TEXT, text_align=ft.TextAlign.CENTER,
        )
        return ft.Container(
            padding=ft.Padding(left=8, right=8, top=4, bottom=4),
            border=ft.Border(bottom=ft.BorderSide(1, "#E2E8F0")),
            content=ft.Row(
                spacing=4,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Column(
                        spacing=0,
                        expand=True,
                        controls=[
                            ft.Text(line["name"], size=13, color=TEXT),
                            ft.Text(line.get("details", ""), size=11, color=MUTED, visible=bool(line.get("details"))),
                        ],
                    ),
                    num_field(fmt_qty(line["qty"]), COL_QTE, on_qty),
                    num_field(fmt_money(line["pu"]) if line["pu"] else "", COL_PU, on_pu),
                    ft.Container(content=line["mt_text"], width=COL_MT, alignment=ft.Alignment.CENTER),
                    ft.IconButton(
                        icon=ft.Icons.DELETE_OUTLINE, icon_color="#B91C1C", icon_size=20,
                        width=COL_DEL, on_click=on_delete,
                    ),
                ],
            ),
        )

    rows_column = ft.Column(spacing=0, scroll=ft.ScrollMode.AUTO, expand=True)

    def rebuild():
        if lines:
            rows_column.controls = [make_row(l) for l in lines]
        else:
            rows_column.controls = [
                ft.Container(
                    padding=24,
                    alignment=ft.Alignment.CENTER,
                    content=ft.Text("لا توجد منتوجات بعد — امسح كود QR لإضافة أول منتوج.",
                                    size=13, color=MUTED, text_align=ft.TextAlign.CENTER),
                )
            ]
        refresh_totals()
        page.update()

    # ---------- إضافة منتوج ----------
    def add_product(name: str, price: float | None = None, qty: float = 1.0, details: str = ""):
        name = (name or "").strip()
        if not name:
            return
        # نفس المنتوج موجود: نزيد الكمية فقط
        for line in lines:
            if line["name"].lower() == name.lower():
                line["qty"] += qty
                if price:
                    line["pu"] = price
                    known_prices[name.lower()] = price
                status_text.value = f"تمت زيادة الكمية: {name} (×{fmt_qty(line['qty'])})"
                rebuild()
                return
        pu = price if price is not None else known_prices.get(name.lower(), 0.0)
        if pu:
            known_prices[name.lower()] = pu
        lines.append({"name": name, "qty": qty, "pu": pu, "details": details})
        status_text.value = f"تمت إضافة: {name}" + ("" if pu else " — أدخل سعر الوحدة (pu)")
        rebuild()

    def handle_scanned(raw: str):
        name, price = parse_product(raw)
        if not name:
            status_text.value = "الرمز فارغ"
            page.update()
            return
        add_product(name, price)

    # ---------- التصوير الذكي: تأكيد المنتوج وإدخال الكمية والسعر ----------
    pending_img = ft.Image(src="", height=110, fit=ft.BoxFit.CONTAIN, visible=False)
    name_field = ft.TextField(label="article (اسم المنتوج)", text_size=13, dense=True, border_color=BORDER)
    details_field = ft.TextField(label="تفاصيل (اختياري)", text_size=12, dense=True, border_color=BORDER)
    qty_field = ft.TextField(
        label="qte", value="1", text_size=14, dense=True, border_color=BORDER, expand=True,
        keyboard_type=ft.KeyboardType.NUMBER,
    )
    pu_field = ft.TextField(
        label="pu (سعر الوحدة)", text_size=14, dense=True, border_color=BORDER, expand=True,
        keyboard_type=ft.KeyboardType.NUMBER,
    )

    def hide_pending(e=None):
        pending_card.visible = False
        pending_img.visible = False
        page.update()

    def confirm_pending(e=None):
        name = (name_field.value or "").strip()
        if not name:
            status_text.value = "اكتب اسم المنتوج أولاً"
            page.update()
            return
        qty = parse_number(qty_field.value, 1.0)
        if qty <= 0:
            qty = 1.0
        price = parse_number(pu_field.value) or None
        pending_card.visible = False
        pending_img.visible = False
        add_product(name, price, qty, (details_field.value or "").strip())

    pending_card = ft.Container(
        visible=False,
        bgcolor="#FFFFFF",
        border_radius=10,
        padding=12,
        border=ft.Border.all(1.5, "#F59E0B"),
        content=ft.Column(
            spacing=8,
            tight=True,
            controls=[
                ft.Text("تم التعرف على المنتوج — أدخل الكمية والسعر", size=13, weight=ft.FontWeight.BOLD, color=TEXT),
                pending_img,
                name_field,
                details_field,
                ft.Row(spacing=8, controls=[qty_field, pu_field]),
                ft.Row(
                    spacing=8,
                    controls=[
                        ft.Button("إضافة إلى الجدول", icon=ft.Icons.ADD_SHOPPING_CART, bgcolor="#15803D",
                                  color="#FFFFFF", expand=True, on_click=confirm_pending),
                        ft.TextButton("إلغاء", on_click=hide_pending),
                    ],
                ),
            ],
        ),
    )

    def show_pending(result: dict, b64: str):
        name_field.value = result.get("name", "")
        details_field.value = result.get("details", "")
        qty_field.value = "1"
        known = known_prices.get(name_field.value.lower())
        pu_field.value = fmt_money(known) if known else ""
        try:
            pending_img.src = b64
            pending_img.visible = True
        except Exception:
            pending_img.visible = False
        pending_card.visible = True
        page.update()

    async def _analyze_photo(raw: str):
        b64 = (raw or "").split(",", 1)[-1].strip()
        if not b64:
            status_text.value = "لم تصل الصورة، أعد المحاولة"
            page.update()
            return
        status_text.value = "جاري قراءة المنتوج بالذكاء الاصطناعي..."
        page.update()
        try:
            result = await asyncio.to_thread(analyze_product_image, api_key, b64)
        except Exception as exc:
            status_text.value = f"تعذر التعرف على المنتوج ({exc})"
            page.update()
            return
        if not result["name"]:
            status_text.value = "لم أجد منتوجاً واضحاً في الصورة — قرّب الكاميرا وأعد المحاولة"
            page.update()
            return
        status_text.value = "تأكد من الاسم ثم أدخل الكمية والسعر"
        show_pending(result, b64)

    # ---------- الإعدادات: مفتاح API ----------
    key_field = ft.TextField(
        label="مفتاح Gemini API (مجاني)", password=True, can_reveal_password=True,
        text_size=13, dense=True, border_color=BORDER,
    )

    async def _store_key(value: str):
        nonlocal api_key
        api_key = value or DEFAULT_API_KEY
        try:
            await prefs.set(PREF_KEY, value)
        except Exception:
            pass

    async def _verify_and_save(candidate: str, from_onboard: bool):
        """يتحقق من المفتاح ثم يحفظه. عند النجاح يعود التطبيق إلى الشاشة الرئيسية."""
        def say(msg: str):
            onboard_msg.value = msg
            status_text.value = msg
            page.update()

        say("جاري التحقق من المفتاح...")
        ok, msg = await asyncio.to_thread(check_api_key, candidate)
        if not ok:
            say(msg)
            return
        await _store_key(candidate)
        key_field.value = candidate
        key_input.value = ""
        settings_card.visible = False
        status_text.value = msg + " — يمكنك الآن تصوير المنتوجات"
        show_view("main")

    async def _save_key(e=None):
        candidate = clean_key(key_field.value)
        if not candidate:
            await _store_key("")
            status_text.value = "تم حذف المفتاح"
            settings_card.visible = False
            page.update()
            return
        await _verify_and_save(candidate, from_onboard=False)

    async def _paste_key(e=None):
        try:
            text = await clipboard.get()
        except Exception:
            text = ""
        candidate = clean_key(text)
        if not candidate:
            onboard_msg.value = "الحافظة فارغة — اضغط Copy بجانب المفتاح في صفحة جوجل ثم عد إلى هنا"
            page.update()
            return
        key_input.value = candidate
        await _verify_and_save(candidate, from_onboard=True)

    async def _submit_typed_key(e=None):
        candidate = clean_key(key_input.value)
        if not candidate:
            onboard_msg.value = "الصق المفتاح في الخانة أولاً"
            page.update()
            return
        await _verify_and_save(candidate, from_onboard=True)

    async def _load_key():
        stored = ""
        try:
            stored = (await prefs.get(PREF_KEY)) or ""
        except Exception:
            pass
        await _store_key(stored)
        key_field.value = stored   # لا نعرض المفتاح المدمج في الخانة
        if not api_key:
            show_view("onboard")   # لا مفتاح: اعرض شاشة الترحيب
        else:
            page.update()

    def toggle_settings(e=None):
        settings_card.visible = not settings_card.visible
        page.update()

    settings_card = ft.Container(
        visible=False,
        bgcolor="#FFFFFF",
        border_radius=10,
        padding=12,
        border=ft.Border.all(1.5, BORDER),
        content=ft.Column(
            spacing=8,
            tight=True,
            controls=[
                ft.Text("يُحفظ المفتاح على هذا الهاتف فقط ولا يُرفع إلى GitHub.", size=12, color=MUTED),
                key_field,
                ft.Button("تحقق وحفظ", bgcolor=PRIMARY, color="#FFFFFF", on_click=lambda e: page.run_task(_save_key)),
                ft.Text("اترك الخانة فارغة ثم اضغط «تحقق وحفظ» لحذف المفتاح.", size=11, color=MUTED),
            ],
        ),
    )

    # ---------- التحقق من القسيمة ----------
    receipt: dict = {"lines": [], "total": None}
    receipt_rows = ft.Column(spacing=0, scroll=ft.ScrollMode.AUTO, expand=True)
    receipt_info = ft.Text("", size=12, color=MUTED)
    receipt_total_field = ft.TextField(
        label="المجموع المطبوع في القسيمة (total a payer)", dense=True, text_size=13, border_color=BORDER,
        keyboard_type=ft.KeyboardType.NUMBER, expand=True,
    )
    report_col = ft.Column(spacing=8, scroll=ft.ScrollMode.AUTO, expand=True)
    RECEIPT_URL = CAPTURE_URL + "?kind=receipt&max=2200&q=0.9"

    def notify(msg: str):
        status_text.value = msg
        receipt_info.value = msg
        page.update()

    def show_view(name: str):
        main_view.visible = name == "main"
        receipt_view.visible = name == "receipt"
        report_view.visible = name == "report"
        onboard_view.visible = name == "onboard"
        scanner_holder.visible = False
        page.update()

    def refresh_receipt_sum():
        n = len(receipt["lines"])
        s_lines = sum(l["mt"] for l in receipt["lines"])
        receipt_info.value = f"{n} سطر مقروء — مجموع الأسطر: {fmt_money(s_lines)} {CURRENCY}"

    def make_receipt_row(line: dict) -> ft.Control:
        def field(key, value, width, numeric=True):
            def on_change(e):
                line[key] = parse_number(e.control.value, 0.0) if numeric else e.control.value
                refresh_receipt_sum()
                page.update()
            return ft.TextField(
                value=value, width=width, dense=True, text_size=12, border_color=BORDER,
                text_align=ft.TextAlign.CENTER if numeric else ft.TextAlign.START,
                keyboard_type=ft.KeyboardType.NUMBER if numeric else ft.KeyboardType.TEXT,
                content_padding=ft.Padding(left=3, right=3, top=6, bottom=6), on_change=on_change,
                expand=not numeric,
            )

        def on_delete(e):
            if line in receipt["lines"]:
                receipt["lines"].remove(line)
            rebuild_receipt()

        return ft.Container(
            padding=ft.Padding(left=6, right=6, top=3, bottom=3),
            border=ft.Border(bottom=ft.BorderSide(1, "#E2E8F0")),
            content=ft.Row(
                spacing=3,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    field("name", line["name"], None, numeric=False),
                    field("qty", fmt_qty(line["qty"]), 46),
                    field("pu", fmt_money(line["pu"]), 62),
                    field("mt", fmt_money(line["mt"]), 66),
                    ft.IconButton(icon=ft.Icons.DELETE_OUTLINE, icon_color="#B91C1C", icon_size=18, width=34,
                                  on_click=on_delete),
                ],
            ),
        )

    def rebuild_receipt():
        receipt_rows.controls = [make_receipt_row(l) for l in receipt["lines"]]
        total = receipt["total"]
        receipt_total_field.value = fmt_money(total) if total is not None else ""
        refresh_receipt_sum()
        page.update()

    async def _read_receipt(raw: str):
        b64 = (raw or "").split(",", 1)[-1].strip()
        if not b64:
            notify("لم تصل الصورة، أعد المحاولة")
            return
        notify("جاري قراءة القسيمة... (قد تستغرق عدة ثوانٍ)")
        try:
            data = await asyncio.to_thread(read_receipt_image, api_key, b64)
        except Exception as exc:
            notify(f"تعذرت قراءة القسيمة ({exc})")
            return
        if not data["lines"]:
            notify("لم أستطع قراءة أسطر القسيمة — صوّرها من الأعلى وفي إضاءة أفضل")
            return
        merged = merge_receipts(receipt, data)
        receipt["lines"], receipt["total"] = merged["lines"], merged["total"]
        rebuild_receipt()
        receipt_info.value = "راجع الأرقام وصحّح أي قراءة خاطئة قبل المقارنة. " + receipt_info.value
        show_view("receipt")

    KIND_META = {
        "total": ("فرق في المجموع النهائي", "#B91C1C", ft.Icons.ERROR_OUTLINE),
        "receipt_total": ("مجموع القسيمة غير متسق", "#B45309", ft.Icons.WARNING_AMBER),
        "price": ("فرق في السعر", "#EA580C", ft.Icons.WARNING_AMBER),
        "qty": ("فرق في الكمية", "#2563EB", ft.Icons.WARNING_AMBER),
        "missing": ("في جدولك وليس في القسيمة", "#B91C1C", ft.Icons.REMOVE_CIRCLE_OUTLINE),
        "extra": ("في القسيمة وليس في جدولك", "#7C3AED", ft.Icons.ADD_CIRCLE_OUTLINE),
        "receipt_math": ("خطأ حسابي في القسيمة", "#B45309", ft.Icons.CALCULATE),
    }

    def render_report(rep: dict, ai_note: str = ""):
        cards: list[ft.Control] = []
        if rep["ok"]:
            head_color, head_text = "#15803D", "القسيمة مطابقة لجدولك ✔"
        else:
            n = len(rep["issues"])
            head_color, head_text = "#B91C1C", f"تم العثور على {n} ملاحظة"
        delta = rep["total_delta"]
        cards.append(ft.Container(
            bgcolor=head_color, border_radius=10, padding=12,
            content=ft.Column(spacing=4, tight=True, controls=[
                ft.Text(head_text, size=16, weight=ft.FontWeight.BOLD, color="#FFFFFF"),
                ft.Text(f"جدولك: {fmt_money(rep['table_total'])} {CURRENCY}", size=13, color="#FFFFFF"),
                ft.Text(f"القسيمة: {fmt_money(rep['receipt_total'])} {CURRENCY}", size=13, color="#FFFFFF"),
                ft.Text(f"الفرق: {'+' if delta > 0 else ''}{fmt_money(delta)} {CURRENCY}", size=13,
                        weight=ft.FontWeight.BOLD, color="#FFFFFF"),
            ]),
        ))
        for issue in rep["issues"]:
            title, color, icon = KIND_META.get(issue["kind"], ("ملاحظة", "#475569", ft.Icons.INFO_OUTLINE))
            cards.append(ft.Container(
                bgcolor="#FFFFFF", border_radius=10, padding=10,
                border=ft.Border(left=ft.BorderSide(5, color), top=ft.BorderSide(1, BORDER),
                                 right=ft.BorderSide(1, BORDER), bottom=ft.BorderSide(1, BORDER)),
                content=ft.Row(vertical_alignment=ft.CrossAxisAlignment.START, spacing=8, controls=[
                    ft.Icon(icon, color=color, size=20),
                    ft.Column(spacing=2, expand=True, tight=True, controls=[
                        ft.Text(title, size=12, weight=ft.FontWeight.BOLD, color=color),
                        ft.Text(issue["name"], size=13, weight=ft.FontWeight.BOLD, color=TEXT),
                        ft.Text(issue["detail"], size=12, color=MUTED),
                    ]),
                ]),
            ))
        if rep["explain"] and abs(delta) > 0.51:
            rows = [ft.Text("تفسير فرق المجموع", size=13, weight=ft.FontWeight.BOLD, color=TEXT)]
            for e in rep["explain"]:
                sign = "+" if e["delta"] > 0 else ""
                rows.append(ft.Text(f"• {e['name']}: {sign}{fmt_money(e['delta'])}", size=12, color=MUTED))
            if rep["unexplained"]:
                rows.append(ft.Text(
                    f"• غير مفسَّر بالأسطر: {fmt_money(rep['unexplained'])} (خصم أو رسم أو سطر لم يُقرأ؟)",
                    size=12, color="#B45309"))
            cards.append(ft.Container(bgcolor="#FFFFFF", border_radius=10, padding=10,
                                      border=ft.Border.all(1, BORDER),
                                      content=ft.Column(spacing=3, tight=True, controls=rows)))
        if ai_note:
            cards.append(ft.Text(ai_note, size=12, color="#B45309"))
        report_col.controls = cards

    async def _compare():
        receipt["total"] = num_or_none(receipt_total_field.value)
        if not receipt["lines"]:
            notify("لا توجد أسطر للمقارنة")
            return
        table_lines = [{"name": l["name"], "qty": l["qty"], "pu": l["pu"]} for l in lines]
        pairs, left_t, left_r = match_local(table_lines, receipt["lines"])
        ai_note = ""
        if left_t and left_r:
            notify("جاري مطابقة الأسماء المتبقية...")
            try:
                extra = await asyncio.to_thread(
                    match_names_ai, api_key,
                    [table_lines[i]["name"] for i in left_t],
                    [receipt["lines"][i]["name"] for i in left_r],
                )
                pairs += [(left_t[a], left_r[b]) for a, b in extra]
            except Exception as exc:
                ai_note = f"تعذرت المطابقة الذكية للأسماء المتبقية ({exc}) — ظهرت كعناصر غير متطابقة."
        rep = build_report(table_lines, receipt, pairs)
        render_report(rep, ai_note)
        show_view("report")

    def on_compare(e):
        page.run_task(_compare)

    def on_receipt_more(e):
        page.run_task(_open_webview, RECEIPT_URL, "receipt")

    def on_receipt_cancel(e=None):
        receipt["lines"], receipt["total"] = [], None
        show_view("main")

    def on_back_to_review(e):
        show_view("receipt")

    def on_verify_click(e):
        if not lines:
            status_text.value = "أضف منتوجات إلى الجدول أولاً ثم تحقق من القسيمة"
            page.update()
            return
        if not api_key:
            status_text.value = "أدخل مفتاح API أولاً من أيقونة الإعدادات ⚙"
            settings_card.visible = True
            page.update()
            return
        if not use_inapp:
            status_text.value = "قراءة القسيمة متاحة داخل تطبيق الهاتف فقط"
            page.update()
            return
        receipt["lines"], receipt["total"] = [], None
        page.run_task(_open_webview, RECEIPT_URL, "receipt")

    def view_header(title: str, hint: ft.Control | None = None) -> list:
        items: list[ft.Control] = [ft.Text(title, size=16, weight=ft.FontWeight.BOLD, color=TEXT)]
        if hint is not None:
            items.append(hint)
        return items

    receipt_head = ft.Container(
        bgcolor=PRIMARY,
        border_radius=ft.BorderRadius(top_left=10, top_right=10, bottom_left=0, bottom_right=0),
        padding=ft.Padding(left=6, right=6, top=8, bottom=8),
        content=ft.Row(spacing=3, controls=[
            ft.Text("article", size=12, weight=ft.FontWeight.BOLD, color="#FFFFFF", expand=True),
            ft.Text("qte", size=12, weight=ft.FontWeight.BOLD, color="#FFFFFF", width=46, text_align=ft.TextAlign.CENTER),
            ft.Text("pu", size=12, weight=ft.FontWeight.BOLD, color="#FFFFFF", width=62, text_align=ft.TextAlign.CENTER),
            ft.Text("mt", size=12, weight=ft.FontWeight.BOLD, color="#FFFFFF", width=66, text_align=ft.TextAlign.CENTER),
            ft.Container(width=34),
        ]),
    )

    receipt_view = ft.Column(
        visible=False, expand=True, spacing=8,
        controls=view_header("مراجعة قراءة القسيمة", receipt_info) + [
            ft.Container(
                expand=True, bgcolor="#FFFFFF", border_radius=10, border=ft.Border.all(1.5, BORDER),
                content=ft.Column(spacing=0, expand=True, controls=[receipt_head, receipt_rows]),
            ),
            ft.Row(controls=[receipt_total_field]),
            ft.Row(spacing=8, controls=[
                ft.Button("قارن بجدولي", icon=ft.Icons.COMPARE_ARROWS, bgcolor="#15803D", color="#FFFFFF",
                          expand=True, height=48, on_click=on_compare),
            ]),
            ft.Row(spacing=8, controls=[
                ft.OutlinedButton("إضافة صورة أخرى", icon=ft.Icons.ADD_A_PHOTO, expand=True, on_click=on_receipt_more),
                ft.TextButton("إلغاء", on_click=on_receipt_cancel),
            ]),
        ],
    )

    report_view = ft.Column(
        visible=False, expand=True, spacing=8,
        controls=view_header("نتيجة المقارنة") + [
            report_col,
            ft.Row(spacing=8, controls=[
                ft.OutlinedButton("رجوع للمراجعة", icon=ft.Icons.EDIT, expand=True, on_click=on_back_to_review),
                ft.Button("إغلاق", bgcolor=PRIMARY, color="#FFFFFF", on_click=on_receipt_cancel),
            ]),
        ],
    )

    # ---------- الماسح / الكاميرا داخل التطبيق ----------
    async def _open_url_async(target: str):
        try:
            await url_launcher.launch_url(target, mode=ft.LaunchMode.EXTERNAL_APPLICATION)
        except Exception as exc:
            status_text.value = f"تعذر الفتح ({exc})"
            page.update()

    def close_scanner(e=None):
        scanner_holder.controls = []
        scanner_holder.visible = False
        if scan_mode == "receipt" and receipt["lines"]:
            receipt_view.visible = True
        else:
            main_view.visible = True
        page.update()

    def on_js_message(e):
        raw = getattr(e, "message_body", "")
        close_scanner()
        if scan_mode == "photo":
            page.run_task(_analyze_photo, raw)
        elif scan_mode == "receipt":
            page.run_task(_read_receipt, raw)
        else:
            handle_scanned(raw)

    async def _open_webview(url: str, mode: str):
        nonlocal scan_mode
        try:
            status = await permission_handler.request(fph.Permission.CAMERA)
        except Exception as exc:
            status_text.value = f"تعذر طلب إذن الكاميرا ({exc})"
            page.update()
            return
        if not (bool(status) and status.name.lower() == "granted"):
            status_text.value = "لم يُمنح إذن الكاميرا — فعّله من إعدادات التطبيق ثم أعد المحاولة"
            page.update()
            return

        scan_mode = mode
        webview = FletWebviewAll(
            url=url,
            expand=True,
            allow_webview_permissions=True,
            javascript_channels=["FletBridge"],
            on_javascript_message=on_js_message,
            ad_block_enabled=False,
        )
        scanner_holder.controls = [
            ft.TextButton("إغلاق الكاميرا", icon=ft.Icons.CLOSE, on_click=close_scanner),
            webview,
        ]
        scanner_holder.visible = True
        main_view.visible = False
        receipt_view.visible = False
        report_view.visible = False
        status_text.value = {
            "photo": "وجّه الكاميرا نحو المنتوج",
            "receipt": "صوّر القسيمة كاملة بإضاءة جيدة",
        }.get(mode, "وجّه الكاميرا نحو الرمز")
        page.update()

    def on_scan_click(e):
        status_text.value = "جاري تشغيل الكاميرا..."
        page.update()
        if use_inapp:
            page.run_task(_open_webview, SCANNER_URL, "qr")
        else:
            page.run_task(_open_url_async, SCANNER_URL)

    def on_photo_click(e):
        if not api_key:
            status_text.value = "أدخل مفتاح API أولاً من أيقونة الإعدادات ⚙"
            settings_card.visible = True
            page.update()
            return
        if not use_inapp:
            status_text.value = "التصوير الذكي متاح داخل تطبيق الهاتف فقط"
            page.update()
            return
        page.run_task(_open_webview, CAPTURE_URL, "photo")

    def on_clear(e):
        lines.clear()
        status_text.value = "تم مسح التذكرة"
        rebuild()

    def big_button(icon, label: str, color: str, on_click) -> ft.Button:
        return ft.Button(
            content=ft.Row(
                alignment=ft.MainAxisAlignment.CENTER,
                spacing=6,
                controls=[
                    ft.Icon(icon, color="#FFFFFF", size=20),
                    ft.Text(label, color="#FFFFFF", size=14, weight=ft.FontWeight.BOLD),
                ],
            ),
            expand=True,
            height=52,
            bgcolor=color,
            style=ft.ButtonStyle(shape=ft.RoundedRectangleBorder(radius=10)),
            on_click=on_click,
        )

    buttons_row = ft.Row(
        spacing=8,
        controls=[
            big_button(ft.Icons.CAMERA_ALT, "تصوير منتوج", "#C2410C", on_photo_click),
            big_button(ft.Icons.QR_CODE_SCANNER, "مسح QR", PRIMARY, on_scan_click),
        ],
    )

    # إضافة يدوية (أو لاختبار الصيغ بدون كاميرا): اكتب الاسم أو "الاسم;السعر" ثم Enter
    manual_input = ft.TextField(
        label="إضافة يدوية (اسم أو اسم;سعر)",
        hint_text="mama couscous fin 500g;120",
        text_size=13,
        dense=True,
        border_color=BORDER,
        expand=True,
    )

    def on_manual_add(e=None):
        value = manual_input.value or ""
        manual_input.value = ""
        handle_scanned(value)

    manual_input.on_submit = on_manual_add
    manual_row = ft.Row(
        spacing=6,
        controls=[
            manual_input,
            ft.IconButton(icon=ft.Icons.ADD_CIRCLE, icon_color=PRIMARY, icon_size=32, on_click=on_manual_add),
        ],
    )

    bottom_row = ft.Row(
        spacing=6,
        controls=[
            big_button(ft.Icons.RECEIPT_LONG, "تحقق من القسيمة", "#334155", on_verify_click),
            ft.IconButton(icon=ft.Icons.DELETE_SWEEP, icon_color="#B91C1C", tooltip="مسح التذكرة", on_click=on_clear),
        ],
    )

    table_card = ft.Container(
        expand=True,
        bgcolor="#FFFFFF",
        border_radius=10,
        border=ft.Border.all(1.5, BORDER),
        content=ft.Column(spacing=0, expand=True, controls=[header_row, rows_column]),
    )

    total_bar = ft.Container(
        bgcolor="#15803D",
        border_radius=10,
        padding=ft.Padding(left=14, right=14, top=12, bottom=12),
        content=ft.Row(
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            controls=[
                ft.Text("total a payer", size=15, weight=ft.FontWeight.BOLD, color="#FFFFFF"),
                total_text,
            ],
        ),
    )

    main_view = ft.Column(
        spacing=10,
        expand=True,
        controls=[
            buttons_row,
            manual_row,
            status_text,
            settings_card,
            pending_card,
            table_card,
            total_bar,
            bottom_row,
        ],
    )

    scanner_holder = ft.Column(spacing=8, expand=True, visible=False)

    # ---------- شاشة الترحيب: الحصول على المفتاح المجاني ----------
    onboard_msg = ft.Text("", size=13, weight=ft.FontWeight.BOLD, color="#B91C1C")
    key_input = ft.TextField(
        label="أو الصق المفتاح هنا", dense=True, text_size=13, border_color=BORDER,
        on_submit=lambda e: page.run_task(_submit_typed_key),
    )

    def step_card(number: str, title: str, subtitle: str = "", action: ft.Control | None = None) -> ft.Control:
        text_col = [ft.Text(title, size=14, weight=ft.FontWeight.BOLD, color=TEXT)]
        if subtitle:
            text_col.append(ft.Text(subtitle, size=12, color=MUTED))
        if action is not None:
            text_col.append(action)
        return ft.Container(
            bgcolor="#FFFFFF", border_radius=12, padding=12, border=ft.Border.all(1.5, BORDER),
            content=ft.Row(
                vertical_alignment=ft.CrossAxisAlignment.START, spacing=10,
                controls=[
                    ft.Container(
                        width=30, height=30, border_radius=15, bgcolor=PRIMARY, alignment=ft.Alignment.CENTER,
                        content=ft.Text(number, color="#FFFFFF", weight=ft.FontWeight.BOLD),
                    ),
                    ft.Column(spacing=6, expand=True, tight=True, controls=text_col),
                ],
            ),
        )

    onboard_view = ft.Column(
        visible=False, expand=True, spacing=10, scroll=ft.ScrollMode.AUTO,
        controls=[
            ft.Text("مرحباً بك في ScanTicket 👋", size=20, weight=ft.FontWeight.BOLD, color=TEXT),
            ft.Text(
                "لقراءة المنتوجات والقسائم بالكاميرا يحتاج التطبيق إلى مفتاح Google مجاني. "
                "تحصل عليه مرة واحدة فقط في أقل من دقيقتين.",
                size=13, color=MUTED,
            ),
            step_card(
                "1", "افتح صفحة المفاتيح وسجّل الدخول بحساب Gmail",
                action=ft.Button(
                    "فتح صفحة جوجل", icon=ft.Icons.OPEN_IN_NEW, bgcolor=PRIMARY, color="#FFFFFF",
                    on_click=lambda e: page.run_task(_open_url_async, KEYS_URL),
                ),
            ),
            step_card(
                "2", "أنشئ المفتاح ثم انسخه",
                "اضغط Create API key (أو «Créer une clé API»)، وبعدها اضغط أيقونة النسخ Copy بجانب المفتاح.",
            ),
            step_card(
                "3", "ارجع إلى هنا والصقه بلمسة واحدة",
                action=ft.Button(
                    "لصق المفتاح من الحافظة", icon=ft.Icons.CONTENT_PASTE, bgcolor="#15803D", color="#FFFFFF",
                    on_click=lambda e: page.run_task(_paste_key),
                ),
            ),
            key_input,
            onboard_msg,
            ft.Text(
                "الخصوصية: الصور التي تصوّرها تُرسل إلى Google لقراءتها باستعمال مفتاحك أنت. "
                "لا تصوّر ما فيه بيانات شخصية. المفتاح يبقى على هاتفك فقط.",
                size=11, color=MUTED,
            ),
            ft.TextButton(
                "ابدأ بدون مفتاح (مسح QR والإضافة اليدوية فقط)", on_click=lambda e: show_view("main"),
            ),
        ],
    )

    page.add(
        ft.AppBar(
            title=ft.Text(APP_NAME, color="#FFFFFF", weight=ft.FontWeight.BOLD),
            bgcolor=PRIMARY,
            center_title=True,
            actions=[ft.IconButton(icon=ft.Icons.SETTINGS, icon_color="#FFFFFF", on_click=toggle_settings)],
        ),
        main_view,
        onboard_view,
        receipt_view,
        report_view,
        scanner_holder,
    )
    rebuild()
    page.run_task(_load_key)


if __name__ == "__main__":
    ft.run(main)
