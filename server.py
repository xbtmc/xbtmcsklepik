import os
import json
import uuid
import smtplib
import urllib.request
import urllib.error
from email.message import EmailMessage
from datetime import datetime, timezone
from flask import Flask, request, jsonify, make_response

app = Flask(__name__)


@app.after_request
def add_cors_headers(response):
    """Pozwala stronie HTML łączyć się z backendem w Pythonie (np. gdy otwarta jest z innego portu lub pliku)."""
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Webhook-Secret"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


@app.route("/api/<path:_subpath>", methods=["OPTIONS"])
def handle_options(_subpath):
    """Obsługuje zapytania preflight OPTIONS dla przeglądarek."""
    return make_response("", 204)

# ==============================================================================
# WPISZ TUTAJ SWOJE DANE (wystarczy zmienić tekst w cudzysłowie):
# 1. TWOJ_EMAIL_PAYPAL — Twój adres e-mail PayPal, na który przychodzi kasa
# 2. TWOJ_EMAIL_POWIADOMIEN — adres e-mail, na który ma przychodzić info (kto, co, kiedy)
# ==============================================================================
TWOJ_EMAIL_PAYPAL = "twoj-email@paypal.com"
TWOJ_EMAIL_POWIADOMIEN = "twoj-email@domena.pl"

# Ścieżka do pliku przechowującego zamówienia, statusy płatności oraz kolejki komend MC
ORDERS_FILE = os.environ.get("XBTMC_ORDERS_FILE", "orders_store.json")

# Sekrety / konfiguracja przez zmienne środowiskowe (nigdy nie trzymaj kluczy na frontendzie HTML)
PAYMENT_WEBHOOK_SECRET = os.environ.get("PAYMENT_WEBHOOK_SECRET", "zmien-ten-sekret-webhooka")
MC_PLUGIN_WEBHOOK_URL = os.environ.get("MC_PLUGIN_WEBHOOK_URL", "")
MC_PLUGIN_API_TOKEN = os.environ.get("MC_PLUGIN_API_TOKEN", "")
DEFAULT_BEDROCK_AMOUNT = int(os.environ.get("XBTMC_BEDROCK_AMOUNT", "64"))
SHOP_CURRENCY = "PLN"

# Konfiguracja PayPal po stronie serwera (adres e-mail konta PayPal odbiorcy lub opcjonalne PayPal API)
PAYPAL_RECEIVER_EMAIL = os.environ.get("PAYPAL_RECEIVER_EMAIL", "")
PAYPAL_CLIENT_ID = os.environ.get("PAYPAL_CLIENT_ID", "")
# Konfiguracja PayPal po stronie serwera — wystarczy sam Twój e-mail PayPal jak w vishopie
PAYPAL_RECEIVER_EMAIL = os.environ.get("PAYPAL_RECEIVER_EMAIL", TWOJ_EMAIL_PAYPAL)
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
PAYPAL_SANDBOX = os.environ.get("PAYPAL_SANDBOX", "false").lower() == "true"

# Konfiguracja wysyłki powiadomień e-mail o zakupie (kto, co, kiedy)
NOTIFY_EMAIL_TO = os.environ.get("NOTIFY_EMAIL_TO", TWOJ_EMAIL_POWIADOMIEN)
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER or "noreply@xbtmc.local")
SMTP_USE_SSL = os.environ.get("SMTP_USE_SSL", "false").lower() == "true"

# Kod rabatowy po stronie serwera: kod "xbtmc" daje -5% od kwoty zamówienia
PROMO_CODES = {
    "xbtmc": 0.05,
}

# Sztywno zdefiniowane ceny rang po stronie serwera (odpowiadające cenom na stronie)
RANK_PRICES = {
    "vip": 14.99,
    "svip": 29.99,
    "mvip": 49.99,
}

# Lista prawidłowych 24-cyfrowych kodów voucherów (lub wygenerowanych) -> ilość użyć dla /voucheris create <użycia> <produkt>
VALID_VOUCHER_CODES = {
    "123456789012345678901234": 1,
}


def calculate_server_total(items: list, promo_code: str = "") -> tuple[float, float, str | None, list[dict]]:
    """
    Wylicza kwotę zamówienia wyłącznie na podstawie sztywnych cen na serwerze,
    poprawnych pozycji z koszyka oraz opcjonalnego kodu rabatowego (np. 'xbtmc' -> -5%).
    Zwraca: (kwota_po_rabacie, kwota_przed_rabatem, zastosowany_kod_lub_None, znormalizowane_pozycje).
    """
    subtotal = 0.0
    normalized_items = []

    for item in items or []:
        if not isinstance(item, dict):
            continue
        rank_id = str(item.get("id", "")).strip().lower()
        if rank_id not in RANK_PRICES:
            continue

        raw_qty = item.get("quantity", 1)
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError):
            qty = 0

        if qty <= 0:
            continue

        unit_price = RANK_PRICES[rank_id]
        subtotal += unit_price * qty
        normalized_items.append({
            "id": rank_id,
            "tag": rank_id.upper(),
            "name": f"Ranga {rank_id.upper()}",
            "quantity": qty,
            "unitPrice": unit_price
        })

    subtotal = round(subtotal, 2)
    normalized_code = str(promo_code or "").strip().lower()
    applied_code = None
    discount_rate = 0.0

    if normalized_code in PROMO_CODES and subtotal > 0:
        applied_code = normalized_code
        discount_rate = PROMO_CODES[normalized_code]

    final_total = round(subtotal * (1.0 - discount_rate), 2)
    return final_total, subtotal, applied_code, normalized_items


def load_orders() -> dict:
    """Wczytuje zapisane zamówienia i komendy z pliku JSON na serwerze."""
    if not os.path.exists(ORDERS_FILE):
        return {"orders": []}
    try:
        with open(ORDERS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("orders"), list):
                return data
    except Exception as exc:
        app.logger.error("Błąd odczytu pliku zamówień: %s", exc)
    return {"orders": []}


def save_orders(data: dict) -> None:
    """Zapisuje stan zamówień oraz komend na dysku serwera."""
    with open(ORDERS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def find_order(data: dict, order_id: str) -> dict | None:
    """Wyszukuje zamówienie po jego identyfikatorze."""
    for order in data.get("orders", []):
        if order.get("orderId") == order_id:
            return order
    return None


def get_paypal_api_base() -> str:
    """Zwraca bazowy adres PayPal (bez potrzeby używania zakładki Live ani kluczy API)."""
    return "https://www.sandbox.paypal.com/cgi-bin/webscr" if PAYPAL_SANDBOX else "https://www.paypal.com/cgi-bin/webscr"


def get_paypal_access_token() -> str | None:
    """Nie wymagamy kluczy REST API — płatność działa bezpośrednio na e-mail odbiorcy PayPal."""
    return None


def create_paypal_order_api(order_id: str, amount: float, currency: str, nickname: str) -> tuple[str | None, str | None]:
    """
    Buduje prosty, kompatybilny link płatności PayPal na Twój e-mail (jak w vishopie)
    bez parametrów powodujących błąd "Coś nie zadziałało prawidłowo" po stronie PayPal.
    """
    from urllib.parse import urlencode

    receiver = (PAYPAL_RECEIVER_EMAIL or "").strip()
    if not receiver:
        return None, None

    query = urlencode({
        "cmd": "_xclick",
        "business": receiver,
        "item_name": f"XBTMC Anarchia FFA - {nickname}",
        "amount": f"{amount:.2f}",
        "currency_code": currency or "PLN",
        "no_shipping": "1",
    })
    return None, f"{get_paypal_api_base()}?{query}"


def capture_paypal_order_api(paypal_order_id: str) -> tuple[bool, float | None, str | None]:
    """Przy prostym linku PayPal na e-mail potwierdzenie przychodzi z return/webhook/potwierdzenia."""
    return False, None, None


def send_purchase_notification_email(order: dict) -> None:
    """Wysyła prostą wiadomość e-mail z informacją: kto kupił, co kupił i kiedy."""
    if not NOTIFY_EMAIL_TO or not SMTP_HOST:
        return

    nickname = order.get("nickname", "-")
    items = order.get("items") or []
    what_bought = ", ".join(
        f"{item.get('name', item.get('tag', 'Ranga'))} x{item.get('quantity', 1)}"
        for item in items
    ) or "-"
    when_bought = order.get("paidAt") or datetime.now(timezone.utc).isoformat()

    msg = EmailMessage()
    msg["Subject"] = f"XBTMC: zakup — {nickname}"
    msg["From"] = SMTP_FROM
    msg["To"] = NOTIFY_EMAIL_TO
    msg.set_content(
        f"Kto: {nickname}\n"
        f"Co: {what_bought}\n"
        f"Kiedy: {when_bought}\n"
    )

    try:
        if SMTP_USE_SSL:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=8) as server:
                if SMTP_USER and SMTP_PASSWORD:
                    server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=8) as server:
                server.starttls()
                if SMTP_USER and SMTP_PASSWORD:
                    server.login(SMTP_USER, SMTP_PASSWORD)
                server.send_message(msg)
    except Exception as exc:
        app.logger.error("Nie udało się wysłać maila o zakupie: %s", exc)


def finalize_paid_order(data: dict, order: dict, paid_amount: float | None = None, paid_currency: str | None = None) -> tuple[bool, str]:
    """Weryfikuje kwotę/walutę, oznacza zamówienie jako opłacone i wysyła komendy do pluginu MC."""
    expected_amount = round(float(order.get("amount", 0.0)), 2)
    expected_currency = str(order.get("currency", SHOP_CURRENCY)).upper()

    if paid_amount is not None and round(float(paid_amount), 2) < expected_amount:
        return False, "Kwota płatności jest niższa niż kwota zamówienia."

    if paid_currency and str(paid_currency).upper() != expected_currency:
        return False, "Nieprawidłowa waluta płatności."

    if not order.get("paid"):
        order["paid"] = True
        order["status"] = "PAID"
        order["paidAt"] = datetime.now(timezone.utc).isoformat()
        dispatch_info = send_commands_to_plugin(order)
        order["pluginDispatch"] = dispatch_info
        order["executedOnServer"] = bool(dispatch_info.get("sent"))
        save_orders(data)
        send_purchase_notification_email(order)

    return True, "OK"


def build_mc_commands(nickname: str, items: list) -> list[str]:
    """Buduje listę komend dla pluginu Minecraft (rangi + opcjonalny /give <nick> bedrock 64)."""
    clean_nick = (nickname or "").strip()
    commands: list[str] = []

    for item in items or []:
        rank_id = str(item.get("id", "")).strip().lower()
        qty = max(1, int(item.get("quantity", 1)))
        if rank_id in {"vip", "svip", "mvip"}:
            for _ in range(qty):
                commands.append(f"lp user {clean_nick} parent addtemp {rank_id} 30d server=anarchia-ffa")

    if DEFAULT_BEDROCK_AMOUNT > 0:
        commands.append(f"give {clean_nick} bedrock {DEFAULT_BEDROCK_AMOUNT}")

    return commands


@app.get("/api/shop/config")
def shop_config():
    """Udostępnia publiczną konfigurację sklepu, ceny rang oraz informacje o kodzie rabatowym."""
    return jsonify({
        "server": "XBTMC",
        "mode": "Anarchia FFA",
        "currency": SHOP_CURRENCY,
        "bedrockAmount": DEFAULT_BEDROCK_AMOUNT,
        "prices": RANK_PRICES,
        "promoCode": "xbtmc",
        "promoDiscountPercent": 5,
        "paypalConfigured": bool(PAYPAL_RECEIVER_EMAIL or (PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET)),
        "paypalSandbox": PAYPAL_SANDBOX
    })


def send_commands_to_plugin(order: dict) -> dict:
    """Wysyła wygenerowane komendy do skonfigurowanego webhooka/endpointu pluginu MC."""
    if not MC_PLUGIN_WEBHOOK_URL:
        return {
            "sent": False,
            "mode": "queued-for-plugin-poll",
            "detail": "Brak MC_PLUGIN_WEBHOOK_URL — komendy czekają w kolejce do pobrania przez plugin."
        }

    payload = {
        "orderId": order["orderId"],
        "server": order["server"],
        "mode": order["mode"],
        "nickname": order["nickname"],
        "commands": order["commands"],
        "paidAt": order.get("paidAt")
    }

    req = urllib.request.Request(
        MC_PLUGIN_WEBHOOK_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {MC_PLUGIN_API_TOKEN}" if MC_PLUGIN_API_TOKEN else ""
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {
                "sent": True,
                "mode": "webhook-pushed",
                "httpStatus": resp.status,
                "detail": body[:300]
            }
    except urllib.error.URLError as exc:
        app.logger.error("Nie udało się wysłać komend do pluginu MC: %s", exc)
        return {
            "sent": False,
            "mode": "retry-queued",
            "detail": str(exc)
        }


@app.post("/api/payments/create")
@app.route("/api/payments/create", methods=["OPTIONS"])
def create_payment():
    """Tworzy nowe zamówienie PayPal z ceną i rabatem (-5% dla kodu 'xbtmc') wyliczonymi na serwerze."""
    if request.method == "OPTIONS":
        resp = make_response("", 204)
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Webhook-Secret"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return resp

    try:
        body = request.get_json(silent=True) or {}
        nickname = str(body.get("nickname", "")).strip()
        promo_code = str(body.get("promoCode", "")).strip()
        items = body.get("items") or []

        if not nickname:
            return jsonify({"error": "Brak nicku gracza Minecraft."}), 400
        if not isinstance(items, list) or len(items) == 0:
            return jsonify({"error": "Koszyk jest pusty."}), 400

        server_amount, subtotal_amount, applied_code, normalized_items = calculate_server_total(items, promo_code)
        if len(normalized_items) == 0 or server_amount <= 0:
            return jsonify({"error": "Koszyk zawiera nieprawidłowe lub puste pozycje."}), 400

        order_id = f"XBT-{uuid.uuid4().hex[:10].upper()}"
        commands = build_mc_commands(nickname, normalized_items)

        paypal_order_id, paypal_checkout_url = create_paypal_order_api(
            order_id=order_id,
            amount=server_amount,
            currency=SHOP_CURRENCY,
            nickname=nickname,
        )

        # Fallback na link formularza PayPal jeśli użyto wyłącznie PAYPAL_RECEIVER_EMAIL
        if not paypal_checkout_url and PAYPAL_RECEIVER_EMAIL:
            paypal_base = "https://www.sandbox.paypal.com/cgi-bin/webscr" if PAYPAL_SANDBOX else "https://www.paypal.com/cgi-bin/webscr"
            from urllib.parse import urlencode
            query = urlencode({
                "cmd": "_xclick",
                "business": PAYPAL_RECEIVER_EMAIL,
                "item_name": f"XBTMC Anarchia FFA ({nickname}) - {order_id}",
                "invoice": order_id,
                "amount": f"{server_amount:.2f}",
                "currency_code": SHOP_CURRENCY,
                "no_shipping": "1"
            })
            paypal_checkout_url = f"{paypal_base}?{query}"

        data = load_orders()
        order = {
            "orderId": order_id,
            "paypalOrderId": paypal_order_id,
            "method": "PAYPAL",
            "server": "XBTMC",
            "mode": "Anarchia FFA",
            "nickname": nickname,
            "subtotalAmount": subtotal_amount,
            "promoCode": applied_code,
            "discountPercent": 5 if applied_code else 0,
            "amount": server_amount,
            "currency": SHOP_CURRENCY,
            "items": normalized_items,
            "commands": commands,
            "status": "PENDING_PAYPAL",
            "paid": False,
            "executedOnServer": False,
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "paidAt": None,
            "pluginDispatch": None
        }
        data["orders"].append(order)
        save_orders(data)

        resp = jsonify({
            "orderId": order_id,
            "paypalOrderId": paypal_order_id,
            "method": "PAYPAL",
            "subtotalAmount": subtotal_amount,
            "promoCode": applied_code,
            "discountPercent": 5 if applied_code else 0,
            "amount": server_amount,
            "currency": SHOP_CURRENCY,
            "status": order["status"],
            "paid": False,
            "paypalCheckoutUrl": paypal_checkout_url,
            "paypalConfigured": bool(PAYPAL_RECEIVER_EMAIL or paypal_order_id),
            "commandsPreview": commands
        })
        resp.status_code = 201
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp
    except Exception as exc:
        app.logger.exception("Błąd w /api/payments/create: %s", exc)
        resp = jsonify({"error": str(exc)})
        resp.status_code = 500
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp


@app.get("/api/payments/paypal/return")
def paypal_return():
    """Automatycznie potwierdza zamówienie po powrocie z płatności PayPal."""
    order_id = str(request.args.get("orderId", "")).strip()
    data = load_orders()
    order = find_order(data, order_id) if order_id else None
    if not order:
        return "Nie znaleziono zamowienia.", 404

    finalize_paid_order(data, order)

    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8" />
  <title>XBTMC - Platnosc potwierdzona</title>
  <style>
    body {{ font-family: Arial, sans-serif; background: #090d16; color: #f8fafc; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; text-align: center; }}
    .box {{ background: #111827; border: 1px solid #1f2937; padding: 28px 32px; border-radius: 16px; max-width: 420px; }}
    .ok {{ color: #22c55e; font-size: 20px; font-weight: bold; margin-bottom: 10px; }}
    p {{ color: #cbd5e1; font-size: 14px; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="box">
    <div class="ok">Platnosc potwierdzona automatycznie</div>
    <p>Zamowienie <b>{order_id}</b> dla gracza <b>{order.get("nickname", "")}</b> zostalo oplacone, a komendy przekazane do pluginu na serwerze <b>XBTMC (Anarchia FFA)</b>.</p>
    <p>Mozesz zamknac to okno i wrocic do sklepu.</p>
  </div>
</body>
</html>"""


@app.get("/api/payments/paypal/cancel")
def paypal_cancel():
    """Oznacza zamówienie jako anulowane po powrocie z PayPal."""
    order_id = str(request.args.get("orderId", "")).strip()
    data = load_orders()
    order = find_order(data, order_id) if order_id else None
    if order and not order.get("paid"):
        order["status"] = "CANCELLED"
        save_orders(data)
    return "Platnosc PayPal zostala anulowana. Mozesz zamknac to okno.", 200


@app.post("/api/payments/confirm-manual/<order_id>")
def confirm_manual_payment(order_id: str):
    """Proste potwierdzenie wpłaty PayPal po stronie serwera, gdy kasa wpadła na Twój e-mail."""
    data = load_orders()
    order = find_order(data, order_id)
    if not order:
        return jsonify({"error": "Nie znaleziono zamówienia."}), 404

    ok, err_msg = finalize_paid_order(data, order)
    if not ok:
        return jsonify({"error": err_msg}), 400

    return jsonify({
        "ok": True,
        "orderId": order_id,
        "paid": True,
        "status": "PAID",
        "commands": order["commands"],
        "executedOnServer": order["executedOnServer"]
    })


@app.get("/admin/paypal")
def admin_paypal_panel():
    """Prosty panel HTML do potwierdzania wpłat PayPal na e-mail i wypychania komend do pluginu MC."""
    data = load_orders()
    orders_list = list(reversed(data.get("orders", [])))
    rows_html = []

    for o in orders_list:
        oid = o.get("orderId", "")
        nick = o.get("nickname", "")
        amt = float(o.get("amount", 0.0))
        curr = o.get("currency", SHOP_CURRENCY)
        status = o.get("status", "")
        paid = bool(o.get("paid"))
        cmds_text = "<br>".join(f"<code>/{c}</code>" for c in o.get("commands", []))

        action_btn = (
            '<span style="color:#22c55e;font-weight:bold;">OPLACONE</span>'
            if paid
            else f'<button onclick="confirmOrder(\'{oid}\')" style="background:#22c55e;color:#090d16;border:0;padding:6px 12px;border-radius:6px;font-weight:bold;cursor:pointer;">Potwierdz wplate</button>'
        )

        rows_html.append(
            f"<tr>"
            f"<td><b>{oid}</b></td>"
            f"<td>{nick}</td>"
            f"<td>{amt:.2f} {curr}</td>"
            f"<td>{status}</td>"
            f"<td>{cmds_text}</td>"
            f"<td>{action_btn}</td>"
            f"</tr>"
        )

    table_body = "\n".join(rows_html) if rows_html else '<tr><td colspan="6">Brak zamowien.</td></tr>'

    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"pl\">\n"
        "<head>\n"
        "  <meta charset=\"UTF-8\" />\n"
        "  <title>XBTMC - Potwierdzanie wplat PayPal</title>\n"
        "  <style>\n"
        "    body { font-family: Arial, sans-serif; background: #090d16; color: #f8fafc; padding: 24px; }\n"
        "    table { width: 100%; border-collapse: collapse; margin-top: 16px; background: #111827; }\n"
        "    th, td { border: 1px solid #1f2937; padding: 10px; text-align: left; font-size: 13px; }\n"
        "    th { background: #162033; }\n"
        "  </style>\n"
        "</head>\n"
        "<body>\n"
        f"  <h2>XBTMC (Anarchia FFA) - Potwierdzanie wplat PayPal</h2>\n"
        f"  <p>Odbiorca PayPal: <b>{PAYPAL_RECEIVER_EMAIL}</b></p>\n"
        "  <table>\n"
        "    <thead>\n"
        "      <tr>\n"
        "        <th>Zamowienie</th>\n"
        "        <th>Nick MC</th>\n"
        "        <th>Kwota</th>\n"
        "        <th>Status</th>\n"
        "        <th>Komendy dla pluginu</th>\n"
        "        <th>Akcja</th>\n"
        "      </tr>\n"
        "    </thead>\n"
        "    <tbody>\n"
        f"      {table_body}\n"
        "    </tbody>\n"
        "  </table>\n"
        "  <script>\n"
        "    async function confirmOrder(orderId) {\n"
        "      const res = await fetch('/api/payments/confirm-manual/' + encodeURIComponent(orderId), { method: 'POST' });\n"
        "      if (res.ok) {\n"
        "        window.location.reload();\n"
        "      }\n"
        "    }\n"
        "  </script>\n"
        "</body>\n"
        "</html>"
    )


@app.post("/api/payments/webhook")
def payment_webhook():
    """
    Odbiera potwierdzenie płatności z webhooka PayPal (np. PAYMENT.CAPTURE.COMPLETED)
    lub wewnętrznego webhooka bramki płatności.
    """
    body = request.get_json(silent=True) or {}
    event_type = str(body.get("event_type", "")).upper().strip()

    # Obsługa natywnego webhooka PayPal (np. PAYMENT.CAPTURE.COMPLETED)
    if event_type == "PAYMENT.CAPTURE.COMPLETED":
        resource = body.get("resource") or {}
        custom_id = str(resource.get("custom_id") or "").strip()
        suppl = (resource.get("supplementary_data") or {}).get("related_ids") or {}
        related_pp_order = str(suppl.get("order_id") or "").strip()
        amt_obj = resource.get("amount") or {}
        paid_amount = round(float(amt_obj.get("value", 0.0)), 2) if amt_obj.get("value") is not None else None
        paid_currency = str(amt_obj.get("currency_code", "")).upper() or None

        data = load_orders()
        order = find_order(data, custom_id) if custom_id else None
        if not order and related_pp_order:
            for o in data.get("orders", []):
                if o.get("paypalOrderId") == related_pp_order:
                    order = o
                    break

        if not order:
            return jsonify({"error": "Nie znaleziono zamówienia dla webhooka PayPal."}), 404

        ok, err_msg = finalize_paid_order(data, order, paid_amount=paid_amount, paid_currency=paid_currency)
        if not ok:
            return jsonify({"error": err_msg}), 400

        return jsonify({"ok": True, "orderId": order["orderId"], "paid": True, "status": "PAID"})

    # Standardowy webhook z sekretem nagłówka dla zewnętrznego potwierdzenia
    provided_secret = request.headers.get("X-Webhook-Secret", "")
    if PAYMENT_WEBHOOK_SECRET and provided_secret != PAYMENT_WEBHOOK_SECRET:
        return jsonify({"error": "Nieprawidłowy sekret webhooka."}), 401

    order_id = str(body.get("orderId", "")).strip()
    event_status = str(body.get("status", "")).upper().strip()

    if not order_id:
        return jsonify({"error": "Brak orderId w webhooku."}), 400

    data = load_orders()
    order = find_order(data, order_id)
    if not order:
        return jsonify({"error": "Nie znaleziono zamówienia."}), 404

    if event_status in {"PAID", "COMPLETED", "SUCCEEDED"}:
        paid_amount = None
        if "amount" in body and body["amount"] is not None:
            try:
                paid_amount = round(float(body["amount"]), 2)
            except (TypeError, ValueError):
                return jsonify({"error": "Nieprawidłowy format kwoty w webhooku."}), 400

        ok, err_msg = finalize_paid_order(data, order, paid_amount=paid_amount)
        if not ok:
            return jsonify({"error": err_msg}), 400

        return jsonify({
            "ok": True,
            "orderId": order_id,
            "subtotalAmount": order.get("subtotalAmount", order["amount"]),
            "promoCode": order.get("promoCode"),
            "discountPercent": order.get("discountPercent", 0),
            "amount": order["amount"],
            "currency": order["currency"],
            "paid": True,
            "status": order["status"],
            "commands": order["commands"],
            "pluginDispatch": order.get("pluginDispatch")
        })

    order["status"] = event_status or "FAILED"
    save_orders(data)
    return jsonify({"ok": True, "orderId": order_id, "paid": False, "status": order["status"]})


@app.get("/api/payments/status/<order_id>")
def payment_status(order_id: str):
    """Pozwala stronie sprawdzić, czy płatność PayPal została potwierdzona i wysłana do MC."""
    data = load_orders()
    order = find_order(data, order_id)
    if not order:
        return jsonify({"error": "Nie znaleziono zamówienia."}), 404

    # Jeśli płatność nie jest jeszcze potwierdzona, a mamy paypalOrderId, możemy sprawdzić stan w PayPal API
    if not order.get("paid") and order.get("paypalOrderId") and PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET:
        captured, paid_amount, paid_currency = capture_paypal_order_api(order["paypalOrderId"])
        if captured:
            finalize_paid_order(data, order, paid_amount=paid_amount, paid_currency=paid_currency)

    return jsonify({
        "orderId": order["orderId"],
        "method": order.get("method", "PAYPAL"),
        "subtotalAmount": order.get("subtotalAmount", order.get("amount", 0.0)),
        "promoCode": order.get("promoCode"),
        "discountPercent": order.get("discountPercent", 0),
        "amount": order.get("amount", 0.0),
        "currency": order.get("currency", SHOP_CURRENCY),
        "paid": order["paid"],
        "status": order["status"],
        "nickname": order["nickname"],
        "commands": order["commands"],
        "executedOnServer": order["executedOnServer"]
    })


@app.get("/api/mc/pending-commands")
def mc_pending_commands():
    """
    Endpoint dla pluginu na serwerze Minecraft (np. odpytywanie co kilka sekund),
    który pobiera opłacone komendy jeszcze niewykonane na serwerze.
    """
    auth_header = request.headers.get("Authorization", "")
    if MC_PLUGIN_API_TOKEN and auth_header != f"Bearer {MC_PLUGIN_API_TOKEN}":
        return jsonify({"error": "Brak autoryzacji pluginu MC."}), 401

    data = load_orders()
    pending = []
    for order in data.get("orders", []):
        if order.get("paid") and not order.get("executedOnServer"):
            pending.append({
                "orderId": order["orderId"],
                "nickname": order["nickname"],
                "mode": order["mode"],
                "commands": order["commands"]
            })

    return jsonify({"orders": pending})


@app.post("/api/mc/ack/<order_id>")
def mc_ack(order_id: str):
    """Potwierdzenie przez plugin MC, że komendy zostały wykonane na serwerze."""
    auth_header = request.headers.get("Authorization", "")
    if MC_PLUGIN_API_TOKEN and auth_header != f"Bearer {MC_PLUGIN_API_TOKEN}":
        return jsonify({"error": "Brak autoryzacji pluginu MC."}), 401

    data = load_orders()
    order = find_order(data, order_id)
    if not order:
        return jsonify({"error": "Nie znaleziono zamówienia."}), 404

    order["executedOnServer"] = True
    order["executedAt"] = datetime.now(timezone.utc).isoformat()
    save_orders(data)
    return jsonify({"ok": True, "orderId": order_id, "executedOnServer": True})


@app.post("/api/vouchers/redeem")
def redeem_voucher():
    """
    Sprawdza nick, 24-cyfrowy kod oraz wybrany produkt (vip/svip/mvip),
    a po zgodności kodu tworzy zadanie dla pluginu: /voucheris create <ilość_użyć> <produkt>
    oraz nadaje produkt wskazanemu graczowi.
    """
    body = request.get_json(silent=True) or {}
    nickname = str(body.get("nickname", "")).strip()
    code = "".join(str(body.get("code", "")).split())
    product = str(body.get("product", "")).strip().lower()

    if not nickname:
        return jsonify({"valid": False, "error": "Podaj nick gracza."}), 400
    if not (len(code) == 24 and code.isdigit()):
        return jsonify({"valid": False, "error": "Kod musi mieć dokładnie 24 cyfry."}), 400
    if product not in {"vip", "svip", "mvip"}:
        return jsonify({"valid": False, "error": "Wybierz produkt: vip, svip lub mvip."}), 400

    if code not in VALID_VOUCHER_CODES:
        return jsonify({"valid": False, "error": "Nieprawidłowy 24-cyfrowy kod vouchera."}), 400

    uses_count = int(VALID_VOUCHER_CODES[code])
    voucheris_task = f"voucheris create {uses_count} {product}"
    grant_cmd = f"lp user {nickname} parent addtemp {product} 30d server=anarchia-ffa"

    data = load_orders()
    used_codes = data.setdefault("redeemedVouchers", [])
    if any(entry.get("code") == code for entry in used_codes):
        return jsonify({"valid": False, "error": "Ten kod vouchera został już wykorzystany."}), 400

    order_id = f"VCH-{uuid.uuid4().hex[:10].upper()}"
    commands = [voucheris_task, grant_cmd]

    order = {
        "orderId": order_id,
        "method": "VOUCHER",
        "server": "XBTMC",
        "mode": "Anarchia FFA",
        "nickname": nickname,
        "amount": 0.0,
        "currency": SHOP_CURRENCY,
        "items": [{"id": product, "tag": product.upper(), "name": f"Ranga {product.upper()}", "quantity": 1, "unitPrice": 0.0}],
        "commands": commands,
        "voucherTask": voucheris_task,
        "voucherUses": uses_count,
        "voucherProduct": product,
        "status": "PAID",
        "paid": True,
        "executedOnServer": False,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "paidAt": datetime.now(timezone.utc).isoformat(),
        "pluginDispatch": None,
    }
    dispatch_info = send_commands_to_plugin(order)
    order["pluginDispatch"] = dispatch_info
    order["executedOnServer"] = bool(dispatch_info.get("sent"))

    data["orders"].append(order)
    used_codes.append({
        "code": code,
        "orderId": order_id,
        "nickname": nickname,
        "product": product,
        "uses": uses_count,
        "pluginTask": f"/{voucheris_task}",
        "redeemedAt": order["paidAt"],
    })
    save_orders(data)
    send_purchase_notification_email(order)

    return jsonify({
        "valid": True,
        "orderId": order_id,
        "nickname": nickname,
        "product": product,
        "uses": uses_count,
        "pluginTask": f"/{voucheris_task}",
        "commands": commands,
    })


if __name__ == "__main__":
    # Uruchomienie serwera backendowego (np. python server.py)
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)