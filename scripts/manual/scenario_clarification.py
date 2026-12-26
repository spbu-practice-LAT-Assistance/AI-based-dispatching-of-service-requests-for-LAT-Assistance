"""Сценарий: неполная заявка -> уточнение -> заказчик молчит -> эскалация оператору."""

import time

import httpx

API = "http://127.0.0.1:8000"


def main() -> None:
    client = httpx.Client(base_url=API, timeout=30)

    payload = {
        "raw_text": "Эвакуатор нужен: Kia Rio заглохла на Невском",
        "client_name": "Иван Тестовый",
        "client_phone": "+79990000000",
        "service_type": "towing",
        "vehicle_category": "sedan",
        "vehicle_brand": "Kia",
        "vehicle_model": "Rio",
        "city": "Санкт-Петербург",
        "location_address": "Невский пр., 1",
        "destination_address": "Лиговский пр., 10",
        "issue_type": "tow",
        "issue_description": "Не заводится, требуется эвакуация",
        "source_channel": "chat",
    }
    r = client.post("/api/v1/requests", json=payload)
    r.raise_for_status()
    request_id = r.json()["id"]
    print("1. заявка создана:", request_id)

    r = client.post(f"/api/v1/requests/{request_id}/parse")
    r.raise_for_status()
    print("2. parse:", r.json().get("status"), "(ожидаем needs_clarification)")

    print("3. ждём эскалацию уточнений (заказчик молчит)...")
    deadline = time.time() + 150
    while time.time() < deadline:
        r = client.get("/api/v1/escalations", params={"limit": 500})
        for case in r.json().get("cases", []):
            if (
                case["request_id"] == request_id
                and case.get("violation_reason") == "needs_clarification"
                and case["state"] == "escalated"
            ):
                print("4. ЭСКАЛАЦИЯ ОПЕРАТОРУ:", case["id"])
                print("   пуш ушёл оператору, в нём кнопки: Заявка / Закрыть")
                return
        time.sleep(5)
    print("таймаут: эскалация не наступила за 150 секунд")


if __name__ == "__main__":
    main()
