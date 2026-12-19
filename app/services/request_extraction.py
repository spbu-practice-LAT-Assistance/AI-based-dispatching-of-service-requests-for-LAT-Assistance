"""Prepare the request text and verify one extraction outside database transactions."""

from nlp_config import NLPSettings
from schemas.nlp import NLPResult, PRIVATE_NLP_FIELDS
from services.mock_nlp import reconcile_intake_fields
from services.nlp import NLPDiagnostic, NLPInvalidResult, validate_nlp_result
from services.nlp_factory import create_nlp_adapter
from services.nlp_text import REDACTION_MARKER, contains_sensitive_nlp_text, minimize_nlp_text, unmasked_segments


async def extract_request_nlp(raw_text: str | None, *, revision: int, settings: NLPSettings) -> NLPResult | None:
    if not raw_text:
        return None
    prepared = minimize_nlp_text(raw_text)
    if not any(char.isalnum() for segment in unmasked_segments(prepared) for char in segment):
        return None

    async with create_nlp_adapter(settings) as adapter:
        result = validate_nlp_result(await adapter.extract(prepared, revision), prepared)
    if result.input_revision != revision or result.provider != settings.NLP_PROVIDER:
        raise NLPInvalidResult(NLPDiagnostic.SCHEMA_VIOLATION)
    if result.fields.model_fields_set & {"vehicle_vin", "vehicle_license_plate"}:
        raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)
    if any(REDACTION_MARKER.search(quote) for quote in result.evidence.values()):
        raise NLPInvalidResult(NLPDiagnostic.SENSITIVE_DATA)
    if result.provider == "gigachat":
        if result.fields.model_fields_set & PRIVATE_NLP_FIELDS:
            raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)
        if (
            contains_sensitive_nlp_text(result.fields.model_dump(exclude_none=True))
            or contains_sensitive_nlp_text(result.evidence)
        ):
            raise NLPInvalidResult(NLPDiagnostic.SENSITIVE_DATA)
        # Only reconcile a valid provider response. Never rescue failed evidence or invalid JSON.
        data = result.model_dump(exclude_unset=True)
        reconcile_intake_fields(prepared, data["fields"], data["evidence"])
        result = validate_nlp_result(data, prepared)
    return result
