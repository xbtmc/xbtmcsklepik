"""
Lekki backend API dla pluginu Minecraft (bez obsługi płatności).
Udostępnia pobieranie oczekujących komend oraz potwierdzanie ich wykonania.
"""

import os
from flask import Flask, request, jsonify

app = Flask(__name__)

# Opcjonalny token autoryzacji pluginu (ustawiany w zmiennej środowiskowej MC_PLUGIN_API_TOKEN)
MC_PLUGIN_API_TOKEN = os.environ.get("MC_PLUGIN_API_TOKEN", "")

# Kolejka oczekujących zadań w pamięci (orderId -> słownik zadania)
PENDING_ORDERS: dict[str, dict] = {}


def _is_authorized() -> bool:
    """Sprawdza nagłówek Authorization: Bearer <token>, jeśli skonfigurowano token."""
    if not MC_PLUGIN_API_TOKEN:
        return True
    auth_header = request.headers.get("Authorization", "")
    return auth_header == f"Bearer {MC_PLUGIN_API_TOKEN}"


@app.get("/")
def healthcheck():
    """Prosty endpoint sprawdzający, czy serwer działa."""
    return jsonify({"status": "ok", "service": "xbtmc-mc-plugin-api"})


@app.post("/api/mc/enqueue")
def mc_enqueue():
    """Dodaje zadanie do kolejki pluginu (opcjonalne narzędzie pomocnicze)."""
    if not _is_authorized():
        return jsonify({"error": "Brak autoryzacji pluginu MC."}), 401

    body = request.get_json(silent=True) or {}
    order_id = str(body.get("orderId", "")).strip()
    nickname = str(body.get("nickname", "")).strip()
    mode = str(body.get("mode", "Anarchia FFA")).strip()
    commands = body.get("commands") or []

    if not order_id or not nickname or not isinstance(commands, list):
        return jsonify({"error": "Wymagane pola: orderId, nickname, commands."}), 400

    PENDING_ORDERS[order_id] = {
        "orderId": order_id,
        "nickname": nickname,
        "mode": mode,
        "commands": [str(cmd).lstrip("/") for cmd in commands if str(cmd).strip()],
    }
    return jsonify({"ok": True, "orderId": order_id}), 201


@app.get("/api/mc/pending-commands")
def mc_pending_commands():
    """Zwraca listę zadań oczekujących na wykonanie przez plugin Minecraft."""
    if not _is_authorized():
        return jsonify({"error": "Brak autoryzacji pluginu MC."}), 401

    return jsonify({"orders": list(PENDING_ORDERS.values())})


@app.post("/api/mc/ack/<order_id>")
def mc_ack(order_id: str):
    """Usuwa potwierdzone zadanie z kolejki po wykonaniu komend przez plugin."""
    if not _is_authorized():
        return jsonify({"error": "Brak autoryzacji pluginu MC."}), 401

    if order_id not in PENDING_ORDERS:
        return jsonify({"error": "Nie znaleziono zadania w kolejce."}), 404

    del PENDING_ORDERS[order_id]
    return jsonify({"ok": True, "orderId": order_id, "acknowledged": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=False)