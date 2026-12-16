import asyncio
import json
import re
import urllib.error
import urllib.request

import flet as ft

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
CURRENCY = "DA"

PRIMARY = "#0F4C81"
TEXT = "#0F172A"
MUTED = "#64748B"
BORDER = "#CBD5E1"

COL_QTE, COL_PU, COL_MT, COL_DEL = 54, 72, 76, 36  # عرض الأعمدة الثابتة (الأول article يأخذ الباقي)


# ---------------------------------------------------------------------------
# منطق خالص (بدون واجهة) لسهولة الاختبار
# ---------------------------------------------------------------------------
def parse_number(text, default=0.0) -> float:
    """يحوّل نصاً مثل '250' أو '250,5' أو '1 250.50 DA' إلى رقم."""
    cleaned = re.sub(r"[^\d,.\-]", "", str(text or "")).replace(",", ".")
    if cleaned.count(".") > 1:  # 1.250.50 -> 1250.50
        head, _, tail = cleaned.rpartition(".")
        cleaned = head.replace(".", "") + "." + tail
    try:
        return float(cleaned)
    except ValueError:
        return default


def fmt_money(value: float) -> str:
    """1250 -> '1 250' ؛ 1250.5 -> '1 250,50'"""
    value = round(float(value), 2)
    if value == int(value):
        s = f"{int(value):,}"
    else:
        s = f"{value:,.2f}"
    return s.replace(",", " ").replace(".", ",")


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


def analyze_product_image(api_key: str, image_b64: str, media_type: str = "image/jpeg") -> dict:
    """يرسل صورة المنتوج إلى Gemini ويعيد {'name': ..., 'details': ...}. عملية شبكة (تُنفَّذ في خيط خلفي)."""
    body = {
        "contents": [
            {
                "parts": [
                    {"text": VISION_PROMPT},
                    {"inline_data": {"mime_type": media_type, "data": image_b64}},
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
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
            with urllib.request.urlopen(req, timeout=60) as resp:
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

        parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts)
        result = extract_json(text)
        return {"name": str(result.get("name", "")).strip(), "details": str(result.get("details", "")).strip()}
    raise RuntimeError(last_error)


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
    api_key = ""
    scan_mode = "qr"
    for service in (url_launcher, permission_handler, prefs):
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
            line["qty"] = max(0, int(parse_number(e.control.value)))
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
                    num_field(str(line["qty"]), COL_QTE, on_qty),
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
    def add_product(name: str, price: float | None = None, qty: int = 1, details: str = ""):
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
                status_text.value = f"تمت زيادة الكمية: {name} (×{line['qty']})"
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
        qty = max(1, int(parse_number(qty_field.value, 1)))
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

    async def _save_key(e=None):
        nonlocal api_key
        api_key = (key_field.value or "").strip()
        try:
            await prefs.set(PREF_KEY, api_key)
        except Exception:
            pass
        settings_card.visible = False
        status_text.value = "تم حفظ المفتاح" if api_key else "تم حذف المفتاح"
        page.update()

    async def _load_key():
        nonlocal api_key
        try:
            api_key = (await prefs.get(PREF_KEY)) or ""
        except Exception:
            api_key = ""
        key_field.value = api_key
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
                ft.Button("حفظ", bgcolor=PRIMARY, color="#FFFFFF", on_click=lambda e: page.run_task(_save_key)),
            ],
        ),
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
        main_view.visible = True
        page.update()

    def on_js_message(e):
        raw = getattr(e, "message_body", "")
        close_scanner()
        if scan_mode == "photo":
            page.run_task(_analyze_photo, raw)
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
        status_text.value = "وجّه الكاميرا نحو المنتوج" if mode == "photo" else "وجّه الكاميرا نحو الرمز"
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
            ft.TextButton("مسح التذكرة", icon=ft.Icons.DELETE_SWEEP, on_click=on_clear),
        ],
    )

    scanner_holder = ft.Column(spacing=8, expand=True, visible=False)

    page.add(
        ft.AppBar(
            title=ft.Text(APP_NAME, color="#FFFFFF", weight=ft.FontWeight.BOLD),
            bgcolor=PRIMARY,
            center_title=True,
            actions=[ft.IconButton(icon=ft.Icons.SETTINGS, icon_color="#FFFFFF", on_click=toggle_settings)],
        ),
        main_view,
        scanner_holder,
    )
    rebuild()
    page.run_task(_load_key)


if __name__ == "__main__":
    ft.run(main)
