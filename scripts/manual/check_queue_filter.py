"""Проверка очереди оператора: OPEN-ожидание заказчика скрыто до эскалации.

Шаги: чистая база -> заявка без полей -> пока идёт ожидание очередь пуста,
явный ?state=open показывает случай (отладка) -> после дедлайна случай
эскалирует, появляется в очереди одновременно с пушем -> закрывается.
"""

import time

import httpx

API = "http://127.0.0.1:8000"
client = httpx.Client(base_url=API, timeout=30)

payload = {
    "raw_text": "тест очереди уточнений",
    "client_name": "Тест Тестов",
    "client_phone": "+79990000001",
    "service_type": "towing",
    "vehicle_category": "sedan",
    "city": "Москва",
    "location_address": "МКАД 32 км",
    "source_channel": "chat",
}
request_id = client.post("/api/v1/requests", json=payload).json()["id"]
parsed = client.post(f"/api/v1/requests/{request_id}/parse").json()
assert parsed.get("status") == "needs_clarification", parsed
time.sleep(8)  # вотчер успел открыть случай ожидания

queue = client.get("/api/v1/escalations").json()
open_debug = client.get("/api/v1/escalations?state=open").json()
print("заявка:", request_id, "| статус: needs_clarification")
print("очередь оператора во время ожидания:", queue.get("count"))
print("open для отладки:", open_debug.get("count"))
assert queue.get("count") == 0, "ожидание заказчика светится в очереди оператора"
assert open_debug.get("count") == 1, "случай ожидания не создан или скрыт от отладки"
print("OK: до эскалации очередь пуста, отладка видит случай")

case = None
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    for candidate in client.get("/api/v1/escalations").json().get("cases", []):
        if candidate.get("violation_reason") == "needs_clarification" and candidate.get(
            "state"
        ) == "escalated":
            case = candidate
            break
    if case:
        break
    time.sleep(2)
assert case is not None, "эскалация не случилась"
print("эскалация:", case["id"], "— случай в очереди одновременно с пушем")
response = client.post(f"/api/v1/escalations/{case['id']}/resolve")
assert response.status_code == 200, response.text
time.sleep(12)
remaining = client.get("/api/v1/escalations").json().get("cases", [])
assert not remaining, f"случай пересоздался: {remaining}"
print("OK: закрыт и не пересоздаётся")
