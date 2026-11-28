"""Асинхронный адаптер GigaChat REST v1."""

import asyncio
import json
import math
import re
import ssl
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import httpx

from nlp_config import GIGACHAT_AUTH_URL, GIGACHAT_BASE_URL, NLPSettings
from schemas.nlp import NLPResult, PRIVATE_NLP_FIELDS
from services.gigachat_prompt import SYSTEM_PROMPT
from services.gigachat_response import response_format as _response_format, unpack_response
from services.nlp import (
    NLPConfigurationError, NLPDiagnostic, NLPInvalidResult, NLPProviderUnavailable, NLPTimeout,
    check_sensitive_nlp_value, validate_nlp_result,
)
from services.nlp_text import minimize_nlp_text

SCOPES = frozenset({"GIGACHAT_API_PERS", "GIGACHAT_API_B2B", "GIGACHAT_API_CORP"})
MAX_TEXT_CHARS = 8_000
MAX_AUTH_BYTES = 8 * 1024
MAX_CHAT_BYTES = 64 * 1024
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~+/=-]+")
SMOKE_TEXT = "После ДТП нужен эвакуатор. Колёса не заблокированы."


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _reject_nonfinite(_: str) -> None:
    raise ValueError


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _decode_object(data: bytes | str, diagnostic: NLPDiagnostic = NLPDiagnostic.INVALID_JSON) -> dict[str, Any]:
    try:
        obj = json.loads(
            data.decode("utf-8") if isinstance(data, bytes) else data,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_nonfinite,
            parse_float=_finite_float,
        )
    except (ValueError, RecursionError):
        pass
    else:
        if isinstance(obj, dict):
            return obj
    raise NLPInvalidResult(diagnostic)


def _is_tls_error(exc: BaseException) -> bool:
    while exc is not None:
        if isinstance(exc, ssl.SSLError):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


@dataclass(frozen=True)
class _AccessToken:
    value: str = field(repr=False)
    refresh_at: float


class GigaChatNLPAdapter:
    """Хранит токен и HTTP-клиент в пределах одного жизненного цикла."""

    def __init__(self, settings: NLPSettings, *, transport: httpx.MockTransport | None = None) -> None:
        key = settings.GIGACHAT_AUTH_KEY
        base_url = settings.GIGACHAT_BASE_URL.rstrip("/")
        auth_url = settings.GIGACHAT_AUTH_URL
        self._model = settings.GIGACHAT_MODEL.strip()
        self._deadline = settings.GIGACHAT_TIMEOUT_SECONDS
        if (
            key is None or not TOKEN_PATTERN.fullmatch(key.get_secret_value())
            or settings.GIGACHAT_SCOPE not in SCOPES or not self._model
            or base_url not in {GIGACHAT_BASE_URL, GIGACHAT_BASE_URL + "/v1"}
            or auth_url != GIGACHAT_AUTH_URL or not 0 < self._deadline <= 120
            or (transport is not None and not isinstance(transport, httpx.MockTransport))
        ):
            raise NLPConfigurationError
        self._key = key
        self._scope = settings.GIGACHAT_SCOPE
        self._auth_url = auth_url
        self._chat_url = base_url.removesuffix("/v1") + "/v1/chat/completions"
        self._token: _AccessToken | None = None
        self._token_lock = asyncio.Lock()

        try:
            context = ssl.create_default_context()
            if settings.GIGACHAT_CA_BUNDLE:
                context.load_verify_locations(cafile=settings.GIGACHAT_CA_BUNDLE)
        except (OSError, ValueError):
            pass
        else:
            self._client = httpx.AsyncClient(
                verify=context,
                timeout=httpx.Timeout(self._deadline, connect=min(5, self._deadline)),
                follow_redirects=False,
                trust_env=False,
                transport=transport,
                headers={"Accept": "application/json", "Accept-Encoding": "identity"},
            )
            return
        raise NLPConfigurationError

    async def aclose(self) -> None:
        self._token = None
        await self._client.aclose()

    async def _post(
        self,
        url: str,
        limit: int,
        *,
        headers: dict[str, str],
        data: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, bytes]:
        try:
            async with self._client.stream("POST", url, headers=headers, data=data, json=payload) as response:
                if response.status_code != 200:
                    return response.status_code, b""
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise NLPInvalidResult(NLPDiagnostic.UNSUPPORTED_CONTENT_ENCODING)
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > limit:
                        raise NLPInvalidResult(NLPDiagnostic.RESPONSE_TOO_LARGE)
                    content.extend(chunk)
                return response.status_code, bytes(content)
        except httpx.TimeoutException:
            error = NLPTimeout
        except (httpx.TransportError, OSError) as exc:
            error = NLPConfigurationError if _is_tls_error(exc) else NLPProviderUnavailable
        raise error

    async def _access_token(self, rejected: _AccessToken | None = None) -> _AccessToken:
        async with self._token_lock:
            cached = self._token
            if cached is not None and cached is not rejected and time.monotonic() < cached.refresh_at:
                return cached
            self._token = None
            status, raw = await self._post(
                self._auth_url, MAX_AUTH_BYTES,
                headers={"Authorization": f"Basic {self._key.get_secret_value()}", "RqUID": str(uuid4())},
                data={"scope": self._scope},
            )
            if status in {400, 401, 402, 403, 404, 422}:
                raise NLPConfigurationError(NLPDiagnostic.OAUTH_HTTP_ERROR, http_status=status)
            if status != 200:
                raise NLPProviderUnavailable(NLPDiagnostic.OAUTH_HTTP_ERROR, http_status=status)

            response = _decode_object(raw, NLPDiagnostic.INVALID_OAUTH_RESPONSE)
            token, expires = response.get("access_token"), response.get("expires_at")
            if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token):
                raise NLPInvalidResult(NLPDiagnostic.INVALID_OAUTH_RESPONSE)
            if type(expires) is not int or not 0 < expires < 10**15:
                raise NLPInvalidResult(NLPDiagnostic.INVALID_TOKEN_EXPIRY)
            # OAuth и SDK поддерживают Unix timestamp в секундах и миллисекундах.
            expires_seconds = expires / 1000 if expires >= 10_000_000_000 else expires
            lifetime = min(expires_seconds - time.time(), 30 * 60)
            if lifetime <= 0:
                raise NLPInvalidResult(NLPDiagnostic.INVALID_TOKEN_EXPIRY)
            access_token = _AccessToken(token, time.monotonic() + lifetime - min(15, lifetime / 10))
            self._token = access_token
            return access_token

    async def _complete(self, text: str) -> bytes:
        payload = {
            "model": self._model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": text}],
            "response_format": _response_format(),
            "stream": False,
            "max_tokens": 2048,
        }
        token = await self._access_token()
        for attempt in range(2):
            status, raw = await self._post(
                self._chat_url, MAX_CHAT_BYTES, headers={"Authorization": f"Bearer {token.value}"}, payload=payload,
            )
            if status != 401:
                break
            if attempt == 0:
                token = await self._access_token(rejected=token)
            else:
                async with self._token_lock:
                    if self._token is token:
                        self._token = None
        if status in {401, 402, 403, 404}:
            raise NLPConfigurationError(NLPDiagnostic.GENERATION_HTTP_ERROR, http_status=status)
        if status in {400, 413, 422}:
            raise NLPInvalidResult(NLPDiagnostic.GENERATION_HTTP_ERROR, http_status=status)
        if status != 200:
            raise NLPProviderUnavailable(NLPDiagnostic.GENERATION_HTTP_ERROR, http_status=status)
        return raw

    async def extract(self, prepared_text: str, input_revision: int) -> NLPResult:
        return await self._extract(prepared_text, input_revision)

    async def extract_smoke(self) -> NLPResult:
        """Включает структурированную диагностику только для встроенного примера."""
        return await self._extract(SMOKE_TEXT, 1, report_missing=True)

    async def _extract(self, prepared_text: str, input_revision: int, *, report_missing: bool = False) -> NLPResult:
        if not prepared_text.strip() or len(prepared_text) > MAX_TEXT_CHARS:
            raise NLPInvalidResult(NLPDiagnostic.INVALID_INPUT)
        if type(input_revision) is not int or input_revision <= 0:
            raise NLPInvalidResult(NLPDiagnostic.INVALID_INPUT)
        sent_text = minimize_nlp_text(prepared_text)
        try:
            sent_text.encode("utf-8")
        except UnicodeError:
            text_is_valid = False
        else:
            text_is_valid = True
        if not text_is_valid:
            raise NLPInvalidResult(NLPDiagnostic.INVALID_INPUT)
        try:
            async with asyncio.timeout(self._deadline):
                raw = await self._complete(sent_text)
        except TimeoutError:
            pass
        else:
            return self._result(raw, sent_text, input_revision, report_missing=report_missing)
        raise NLPTimeout

    @staticmethod
    def _result(raw: bytes, sent_text: str, input_revision: int, *, report_missing: bool = False) -> NLPResult:
        choices = _decode_object(raw).get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise NLPInvalidResult(NLPDiagnostic.INVALID_CHOICES)
        choice = choices[0]
        if choice.get("finish_reason") != "stop":
            raise NLPInvalidResult(NLPDiagnostic.GENERATION_INCOMPLETE)
        message = choice.get("message")
        if (
            not isinstance(message, dict)
            or message.get("role") != "assistant" or not isinstance(message.get("content"), str)
            or message.get("function_call") or message.get("tool_calls")
        ):
            raise NLPInvalidResult(NLPDiagnostic.INVALID_CHOICES)
        content = _decode_object(message["content"])
        fields, evidence = unpack_response(content, report_missing=report_missing)
        result = validate_nlp_result(
            {"schema_version": 1, "provider": "gigachat", "input_revision": input_revision,
             "ai_confidence_score": None, "fields": fields, "evidence": evidence},
            sent_text,
            recover_quotes=True,
        )
        fields = result.fields.model_dump(exclude_none=True)
        if PRIVATE_NLP_FIELDS & fields.keys():
            raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)
        conditions = fields.pop("execution_conditions", {})
        fields.update({f"execution_conditions.{name}": value for name, value in conditions.items()})
        for path, value in fields.items():
            check_sensitive_nlp_value(value, path, "fields")
        for path, quote in result.evidence.items():
            check_sensitive_nlp_value(quote, path, "evidence")
        try:
            result.fields.model_dump_json()
        except ValueError:
            pass
        else:
            return result
        raise NLPInvalidResult(NLPDiagnostic.INVALID_JSON)
