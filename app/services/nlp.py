"""Интерфейс извлечения без зависимостей от транспорта и хранилища."""

from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Literal, Protocol

from pydantic import ValidationError

from schemas.nlp import EVIDENCE_PATHS, NLPResult
from services.nlp_text import (
    REDACTION_MARKER, normalized_evidence, sensitive_nlp_text_category, unmasked_segments,
)


class NLPDiagnostic(StrEnum):
    OAUTH_HTTP_ERROR = "oauth_http_error"
    INVALID_OAUTH_RESPONSE = "invalid_oauth_response"
    INVALID_TOKEN_EXPIRY = "invalid_token_expiry"
    GENERATION_HTTP_ERROR = "generation_http_error"
    UNSUPPORTED_CONTENT_ENCODING = "unsupported_content_encoding"
    RESPONSE_TOO_LARGE = "response_too_large"
    INVALID_CHOICES = "invalid_choices"
    GENERATION_INCOMPLETE = "generation_incomplete"
    INVALID_JSON = "invalid_json"
    SCHEMA_VIOLATION = "schema_violation"
    INVALID_EVIDENCE = "invalid_evidence"
    EVIDENCE_MISSING = "evidence_missing"
    EVIDENCE_EXTRA_PATH = "evidence_extra_path"
    EVIDENCE_UNKNOWN_PATH = "evidence_unknown_path"
    EVIDENCE_INVALID_PATH_STRUCTURE = "evidence_invalid_path_structure"
    EVIDENCE_EMPTY_QUOTE = "evidence_empty_quote"
    EVIDENCE_QUOTE_NOT_FOUND = "evidence_quote_not_found"
    EVIDENCE_QUOTE_AMBIGUOUS = "evidence_quote_ambiguous"
    FORBIDDEN_FIELDS = "forbidden_fields"
    SENSITIVE_DATA = "sensitive_data"
    INVALID_INPUT = "invalid_input"


class NLPAdapterError(Exception):
    code: ClassVar[str] = "nlp_error"

    def __init__(self, diagnostic: NLPDiagnostic | None = None, *, http_status: int | None = None) -> None:
        super().__init__(self.code)
        self.diagnostic = diagnostic
        self.http_status = http_status


class NLPProviderUnavailable(NLPAdapterError):
    code = "provider_unavailable"


class NLPTimeout(NLPAdapterError):
    code = "provider_timeout"


@dataclass(frozen=True)
class EvidenceMatchFinding:
    """Only canonical paths and match outcomes, without text or offsets."""

    path: str | None
    reason: NLPDiagnostic
    exact_found: bool | None
    normalized_found: bool | None
    ambiguous: bool | None
    contains_redaction_marker: bool


class NLPInvalidResult(NLPAdapterError):
    code = "invalid_nlp_result"

    def __init__(
        self, diagnostic: NLPDiagnostic | None = None, *, http_status: int | None = None,
        evidence_match: EvidenceMatchFinding | None = None,
    ) -> None:
        super().__init__(diagnostic, http_status=http_status)
        self.evidence_match = evidence_match


@dataclass(frozen=True)
class SensitiveDataFinding:
    stage: Literal["evidence", "restored_evidence", "fields"]
    path: str | None
    category: str


class NLPSensitiveData(NLPInvalidResult):
    def __init__(self, finding: SensitiveDataFinding, *, evidence_match: EvidenceMatchFinding | None = None) -> None:
        super().__init__(NLPDiagnostic.SENSITIVE_DATA, evidence_match=evidence_match)
        self.finding = finding


def check_sensitive_nlp_value(
    value: object, path: str, stage: Literal["evidence", "restored_evidence", "fields"],
) -> None:
    if category := sensitive_nlp_text_category(value):
        canonical_path = path if path in EVIDENCE_PATHS else None
        match = None
        if stage in {"evidence", "restored_evidence"}:
            restored = stage == "restored_evidence"
            match = EvidenceMatchFinding(
                canonical_path, NLPDiagnostic.SENSITIVE_DATA,
                exact_found=False if restored else None,
                normalized_found=True if restored else None,
                ambiguous=False if restored else None,
                contains_redaction_marker=category == "redaction_marker",
            )
        raise NLPSensitiveData(SensitiveDataFinding(stage, canonical_path, category), evidence_match=match)


class NLPConfigurationError(NLPAdapterError):
    code = "nlp_configuration_error"


EVIDENCE_SCHEMA_DIAGNOSTICS = {
    diagnostic.value: diagnostic for diagnostic in (
        NLPDiagnostic.EVIDENCE_MISSING, NLPDiagnostic.EVIDENCE_EXTRA_PATH, NLPDiagnostic.EVIDENCE_UNKNOWN_PATH,
        NLPDiagnostic.EVIDENCE_INVALID_PATH_STRUCTURE, NLPDiagnostic.EVIDENCE_EMPTY_QUOTE,
    )
}


def _restore_quote(path: str, quote: str, segments: list[tuple[str, str, dict[int, int]]]) -> str:
    query, _ = normalized_evidence(quote)
    found = None
    for text, normalized, boundaries in segments:
        start = normalized.find(query)
        while start >= 0:
            end = start + len(query)
            if start in boundaries and end in boundaries:
                if found is not None:
                    reason = NLPDiagnostic.EVIDENCE_QUOTE_AMBIGUOUS
                    raise NLPInvalidResult(reason, evidence_match=EvidenceMatchFinding(
                        path, reason, exact_found=False, normalized_found=True, ambiguous=True,
                        contains_redaction_marker=False,
                    ))
                found = text[boundaries[start]:boundaries[end]]
            start = normalized.find(query, start + 1)
    if found is None:
        reason = NLPDiagnostic.EVIDENCE_QUOTE_NOT_FOUND
        raise NLPInvalidResult(reason, evidence_match=EvidenceMatchFinding(
            path, reason, exact_found=False, normalized_found=False, ambiguous=False,
            contains_redaction_marker=False,
        ))
    check_sensitive_nlp_value(found, path, "restored_evidence")
    return found


def validate_nlp_result(payload: object, prepared_text: str, *, recover_quotes: bool = False) -> NLPResult:
    """Проверяет контракт и наличие цитат в тексте конкретного вызова."""
    try:
        result = NLPResult.model_validate(payload)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        if any(error["type"] == "extra_forbidden" for error in errors):
            diagnostic = NLPDiagnostic.FORBIDDEN_FIELDS
        elif any(error["type"] == "missing" and error["loc"] == ("evidence",) for error in errors):
            diagnostic = NLPDiagnostic.EVIDENCE_MISSING
        elif specific := next(
            (EVIDENCE_SCHEMA_DIAGNOSTICS[error["type"]] for error in errors if error["type"] in EVIDENCE_SCHEMA_DIAGNOSTICS),
            None,
        ):
            diagnostic = specific
        elif any(error["loc"][:1] == ("evidence",) for error in errors):
            diagnostic = NLPDiagnostic.INVALID_EVIDENCE
        else:
            diagnostic = NLPDiagnostic.SCHEMA_VIOLATION
    else:
        if recover_quotes:
            for path, quote in result.evidence.items():
                check_sensitive_nlp_value(quote, path, "evidence")
            segments = unmasked_segments(prepared_text)
            exact = {path for path, quote in result.evidence.items() if any(quote in text for text in segments)}
            if len(exact) == len(result.evidence):
                return result
            normalized = [(text, *normalized_evidence(text)) for text in segments]
            evidence = {
                path: quote if path in exact else _restore_quote(path, quote, normalized)
                for path, quote in result.evidence.items()
            }
            return validate_nlp_result({**result.model_dump(exclude_unset=True), "evidence": evidence}, prepared_text)
        for path, quote in result.evidence.items():
            if quote not in prepared_text:
                reason = NLPDiagnostic.EVIDENCE_QUOTE_NOT_FOUND
                raise NLPInvalidResult(reason, evidence_match=EvidenceMatchFinding(
                    path, reason, exact_found=False, normalized_found=None, ambiguous=None,
                    contains_redaction_marker=bool(REDACTION_MARKER.search(quote)),
                ))
        return result
    raise NLPInvalidResult(diagnostic)


class NLPAdapter(Protocol):
    """Извлекает факты из подготовленного текста фиксированной ревизии."""

    async def extract(self, prepared_text: str, input_revision: int) -> NLPResult: ...
