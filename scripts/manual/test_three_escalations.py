"""Прогон трёх видов эскалации оператору с проверкой закрытия.

Для каждого вида: создаём ситуацию, ждём пуша (появления активного случая),
закрываем случай через тот же эндпоинт, что кнопка бота, затем проверяем,
что случай не пересоздаётся.

Запуск из корня: python scripts/manual/test_three_escalations.py
Сценарий пишет в БД из DATABASE_URL. Используйте только тестовый стенд.
"""

import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app"))

API = "http://127.0.0.1:8000"
FULL_PAYLOAD = {
    "raw_text": "Эвакуатор нужен: Kia Rio заглохла на МКАД",
    "client_name": "Иван Тестовый",
    "client_phone": "+79990000000",
    "service_type": "towing",
    "vehicle_category": "sedan",
    "vehicle_brand": "Kia",
    "vehicle_model": "Rio",
    "city": "Москва",
    "location_address": "МКАД 32 км, внешняя сторона",
    "destination_address": "Северное шоссе, 12",
    "issue_type": "tow",
    "issue_description": "Не заводится, требуется эвакуация",
    "source_channel": "chat",
}


def active_cases(client: httpx.Client) -> list[dict]:
    data = client.get(f"{API}/api/v1/escalations").json()
    return data.get("cases", [])


def wait_case(client: httpx.Client, reason: str, timeout: float = 90.0) -> dict:
    """Ждём случай с зафиксированным нарушением: пуш уходит именно тогда.

    Случай уточнения создаётся сразу с причиной needs_clarification
    (открытое ожидание ответа), поэтому по одной причине ждать нельзя:
    эскалация и пуш происходят по дедлайну, когда случай переходит
    в escalated/violated.
    """
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for case in active_cases(client):
            if case.get("violation_reason") == reason and case.get("state") in (
                "escalated",
                "violated",
            ):
                return case
        time.sleep(2)
    raise SystemExit(f"не дождались случая {reason}")


def close_case(client: httpx.Client, case_id: str) -> int:
    response = client.post(f"{API}/api/v1/escalations/{case_id}/resolve")
    return response.status_code


def check_stays_closed(client: httpx.Client, quiet_seconds: float = 15.0) -> list[dict]:
    import time

    time.sleep(quiet_seconds)
    return active_cases(client)


def make_ready_request(client: httpx.Client) -> str:
    """Полная заявка, доведённая до parsed (условия дозаполнены до подбора)."""
    response = client.post(f"{API}/api/v1/requests", json=FULL_PAYLOAD)
    response.raise_for_status()
    request_id = response.json()["id"]
    client.post(f"{API}/api/v1/requests/{request_id}/parse")
    current = client.get(f"{API}/api/v1/requests/{request_id}").json()
    if current.get("missing_fields"):
        response = client.patch(
            f"{API}/api/v1/requests/{request_id}",
            json={
                "expected_revision": current.get("revision"),
                "execution_conditions": {
                    "access_restricted": False,
                    "wheels_locked": False,
                },
            },
        )
        response.raise_for_status()
        client.post(f"{API}/api/v1/requests/{request_id}/parse")
    return request_id


def test_no_candidates(client: httpx.Client) -> None:
    print("=== Тест 1: no_eligible_contractors (подбор не нашёл кандидатов)")
    request_id = make_ready_request(client)
    response = client.post(f"{API}/api/v1/requests/{request_id}/assign")
    assert response.status_code == 200, response.text
    case = wait_case(client, "no_eligible_contractors")
    print("   пуш:", case["id"], "заявка:", request_id)
    status = close_case(client, case["id"])
    print("   закрытие:", status)
    assert status == 200, "случай не закрылся"
    remaining = check_stays_closed(client)
    assert not remaining, f"случай пересоздался: {remaining}"
    print("   OK: закрыт и не пересоздаётся")


def test_needs_clarification(client: httpx.Client) -> None:
    print("=== Тест 2: needs_clarification (заказчик не дозаполнил поля)")
    response = client.post(f"{API}/api/v1/requests", json=FULL_PAYLOAD)
    response.raise_for_status()
    request_id = response.json()["id"]
    client.post(f"{API}/api/v1/requests/{request_id}/parse")
    case = wait_case(client, "needs_clarification", timeout=60.0)
    print("   пуш:", case["id"], "заявка:", request_id)
    status = close_case(client, case["id"])
    print("   закрытие:", status)
    assert status == 200, "случай не закрылся"
    remaining = check_stays_closed(client)
    assert not remaining, f"случай пересоздался: {remaining}"
    print("   OK: закрыт и не пересоздаётся")


def test_execution_overdue(client: httpx.Client) -> None:
    print("=== Тест 3: execution_overdue (исполнитель просрочил заказ)")
    request_id = make_ready_request(client)
    current = client.get(f"{API}/api/v1/requests/{request_id}").json()

    import database
    from models.assignment import Assignment, AssignmentStatus
    from models.contractor import Contractor
    from models.request import RequestStatus, ServiceRequest
    from models.sla_case import SlaCase, SlaCaseState, SlaStage

    async def seed() -> None:
        async with database.async_session.begin() as db:
            contractor = await db.scalar(
                __import__("sqlalchemy").select(Contractor).limit(1)
            )
            assert contractor is not None, "в базе нет подрядчиков"
            now = datetime.now(timezone.utc)
            assignment = Assignment(
                id=uuid.uuid4(),
                request_id=uuid.UUID(request_id),
                request_revision=current["revision"],
                recommendation_id=None,
                status=AssignmentStatus.ASSIGNED,
                assigned_contractor_id=contractor.id,
                current_attempt_order=1,
                window_started_at=now - timedelta(minutes=30),
                window_expires_at=now + timedelta(minutes=30),
                created_at=now,
            )
            db.add(assignment)
            request = await db.get(ServiceRequest, uuid.UUID(request_id))
            request.status = RequestStatus.ASSIGNED
            request.assigned_contractor_id = uuid.UUID(contractor.id)
            db.add(
                SlaCase(
                    request_id=uuid.UUID(request_id),
                    stage=SlaStage.EXECUTION,
                    state=SlaCaseState.OPEN,
                    deadline=now - timedelta(minutes=2),
                    violation_reason=None,
                    details={"source_reason": "contractor_accepted"},
                )
            )

    asyncio.run(seed())
    print("   назначение и просроченный контроль исполнения созданы")
    case = wait_case(client, "execution_overdue", timeout=30.0)
    print("   пуш:", case["id"], "заявка:", request_id)
    status = close_case(client, case["id"])
    print("   закрытие:", status)
    assert status == 200, "случай не закрылся"
    remaining = check_stays_closed(client)
    assert not remaining, f"случай пересоздался: {remaining}"
    print("   OK: закрыт и не пересоздаётся")


def main() -> None:
    client = httpx.Client(base_url=API, timeout=30.0)
    test_no_candidates(client)
    test_needs_clarification(client)
    test_execution_overdue(client)
    print("=== Все три эскалации прошли: пуш пришёл, случай закрылся, не пересоздаётся")


if __name__ == "__main__":
    main()
