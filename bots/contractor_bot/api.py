"""Клиент МС2 и МС5. Идентификаторы для действий берём из текущей очереди чата."""

from typing import Any

import httpx


class ApiError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ContractorAPI:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        try:
            response = await self.client.request(method, f"/api/v1/{path}", **kwargs)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise ApiError("service_unavailable") from None
        if not isinstance(data, dict) or response.status_code >= 500:
            raise ApiError("service_unavailable")
        if not response.is_success:
            if response.status_code == 409 and path.endswith("/complete"):
                raise ApiError("completion_conflict")
            detail = data.get("detail")
            raise ApiError(detail if isinstance(detail, str) else "invalid_input")
        return data

    async def bind(self, chat: int, *, phone: str) -> dict:
        return await self._request("POST", "contractors/bind", json={"telegram_chat_id": chat, "phone": phone})

    async def availability(self, chat: int, available: bool) -> dict:
        return await self._request("POST", "contractors/availability", json={
            "telegram_chat_id": chat, "is_available": available,
        })

    async def active(self, chat: int) -> dict:
        return await self._request("GET", "contractors/me/active", params={"telegram_chat_id": chat})

    async def respond(self, chat: int, attempt_id: str, *, accept: bool) -> dict:
        state = await self.active(chat)
        offer = next((o for o in state["offers"] if o["attempt_id"] == attempt_id), None)
        if not offer:
            raise ApiError("attempt_not_active")
        action = "accept" if accept else "reject"
        path = f"assignments/{offer['assignment_id']}/attempts/{attempt_id}/{action}"
        return await self._request("POST", path)

    async def complete(self, chat: int, assignment_id: str) -> None:
        state = await self.active(chat)
        for job in state["active_assignments"]:
            if job["assignment_id"] == assignment_id:
                await self._request("POST", f"requests/{job['request_id']}/complete")
                return
        raise ApiError("assignment_not_active")
