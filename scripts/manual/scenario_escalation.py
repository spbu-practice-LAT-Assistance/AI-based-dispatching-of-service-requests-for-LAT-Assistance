"""Сценарий: заявка -> подбор -> все отказали -> эскалация -> пуш оператору."""

import sys
import time

import httpx

API = "http://127.0.0.1:8000"
CITY = sys.argv[1] if len(sys.argv) > 1 else "Москва"


def main() -> None:
    client = httpx.Client(base_url=API, timeout=30)

    # 1. Создаём полную заявку (все поля на месте, parse пройдёт чисто)
    payload = {
        "raw_text": "Эвакуатор нужен: Kia Rio заглохла на МКАД",
        "client_name": "Иван Тестовый",
        "client_phone": "+79990000000",
        "service_type": "towing",
        "vehicle_category": "sedan",
        "vehicle_brand": "Kia",
        "vehicle_model": "Rio",
        "city": CITY,
        "location_address": "МКАД 32 км, внешняя сторона",
        "destination_address": "Северное шоссе, 12",
        "issue_type": "tow",
        "issue_description": "Не заводится, требуется эвакуация",
        "source_channel": "chat",
    }
    r = client.post("/api/v1/requests", json=payload)
    r.raise_for_status()
    request_id = r.json()["id"]
    print("1. заявка создана:", request_id, "статус:", r.json()["status"])

    # 2. Парсинг
    r = client.post(f"/api/v1/requests/{request_id}/parse")
    r.raise_for_status()
    print("2. parse:", r.json().get("status"))

    # 2а. Доуточнение: парсеру не хватило условий исполнения
    current = client.get(f"/api/v1/requests/{request_id}").json()
    missing = current.get("missing_fields") or []
    if current.get("status") == "needs_clarification" and missing:
        print("   не хватает полей:", missing)
        r = client.patch(
            f"/api/v1/requests/{request_id}",
            json={
                "expected_revision": current.get("revision"),
                "execution_conditions": {
                    "access_restricted": False,
                    "wheels_locked": False,
                },
            },
        )
        r.raise_for_status()
        print("   доуточнено, ревизия:", r.json().get("revision"))
        r = client.post(f"/api/v1/requests/{request_id}/parse")
        r.raise_for_status()
        print("   повторный parse:", r.json().get("status"))

    # 3. Подбор
    r = client.post(f"/api/v1/requests/{request_id}/assign")
    r.raise_for_status()
    print("3. assign запущен")

    # 4. Отклоняем каждую попытку, пока не будет эскалации
    deadline = time.time() + 120
    attempt_no = 0
    while time.time() < deadline:
        r = client.get(f"/api/v1/requests/{request_id}/assignment")
        if r.status_code != 200:
            print("assignment ещё не готов, ждём...")
            time.sleep(2)
            continue
        assignment = r.json()
        status = assignment["status"]
        print(f"   подбор: {status}, попыток: {len(assignment.get('attempts', []))}")
        if status == "escalated":
            print("4. ЭСКАЛАЦИЯ: все кандидаты исчерпаны")
            break
        if status in ("assigned", "completed"):
            print("4. НЕОЖИДАННО: назначен исполнитель, сценарий прерван")
            return
        current = assignment["current_attempt_order"]
        current_attempt = next(
            (a for a in assignment["attempts"] if a["attempt_order"] == current), None
        )
        if current_attempt and current_attempt["status"] == "offered":
            attempt_no += 1
            r = client.post(
                f"/api/v1/assignments/{assignment['id']}/attempts/{current_attempt['id']}/reject",
                json={"reason": "тест: все отказывают"},
            )
            print(f"   отклонена попытка {current} ({current_attempt['contractor_id']}): {r.status_code}")
        time.sleep(1)

    # 5. Очередь оператора
    r = client.get("/api/v1/escalations")
    cases = r.json().get("cases", [])
    print(f"5. очередь оператора: {len(cases)} активных случаев")
    for case in cases[:3]:
        print("   случай:", case["id"], case["violation_reason"], "заявка:", case["request_id"])


if __name__ == "__main__":
    main()
