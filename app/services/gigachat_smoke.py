"""Явная проверка GigaChat на одном синтетическом обращении."""

import argparse
import asyncio
import json
from dataclasses import asdict
from typing import get_args

from pydantic import ValidationError

from nlp_config import NLPSettings
from schemas.nlp import ServiceType
from services.gigachat import GigaChatNLPAdapter, SMOKE_TEXT
from services.gigachat_prompt import ISSUE_TYPES
from services.gigachat_response import GigaChatEvidenceMissing
from services.nlp import NLPAdapterError, NLPConfigurationError, NLPInvalidResult, NLPSensitiveData
from services.nlp_factory import create_nlp_adapter
from services.nlp_text import minimize_nlp_text, sensitive_nlp_text_category

SERVICE_TYPES = get_args(ServiceType)


def _categorical_report(value: str | None, expected: str, allowed: tuple[str, ...]) -> dict[str, str | None]:
    if value is None:
        return {"status": "missing", "value": None}
    return {"status": "match" if value == expected else "mismatch", "value": value if value in allowed else "other"}


async def main(*, diagnose: bool = False) -> int:
    try:
        settings = NLPSettings()
        if settings.NLP_PROVIDER != "gigachat":
            raise NLPConfigurationError
        async with create_nlp_adapter(settings) as adapter:
            if diagnose and isinstance(adapter, GigaChatNLPAdapter):
                result = await adapter.extract_smoke()
            else:
                result = await adapter.extract(SMOKE_TEXT, input_revision=1)
    except ValidationError:
        print("nlp_configuration_error")
        return 1
    except NLPAdapterError as exc:
        print(exc.code)
        if exc.diagnostic is not None:
            print(f"diagnostic={exc.diagnostic}")
        if exc.http_status is not None:
            print(f"http_status={exc.http_status}")
        if diagnose:
            if isinstance(exc, GigaChatEvidenceMissing):
                print(json.dumps(asdict(exc.report)))
            elif isinstance(exc, NLPSensitiveData):
                report = asdict(exc.finding)
                report["input_minimized"] = minimize_nlp_text(SMOKE_TEXT) != SMOKE_TEXT
                if category := sensitive_nlp_text_category(SMOKE_TEXT):
                    report["input"] = {"stage": "input", "path": "raw_text", "category": category}
                print(json.dumps(report))
            if isinstance(exc, NLPInvalidResult) and exc.evidence_match is not None:
                print(json.dumps(asdict(exc.evidence_match)))
        return 1
    print("provider_result=ok")
    metadata = {
        "provider_match": result.provider == "gigachat",
        "schema_version_match": result.schema_version == 1,
        "input_revision_match": result.input_revision == 1,
    }
    conditions = result.fields.execution_conditions
    wheels_locked = conditions.wheels_locked if conditions is not None else None
    if (
        not all(metadata.values())
        or result.fields.service_type != "towing" or result.fields.issue_type != "accident"
        or wheels_locked is not False
    ):
        print("smoke_extraction_mismatch")
        if diagnose:
            print(json.dumps({
                **metadata,
                "service_type": _categorical_report(result.fields.service_type, "towing", SERVICE_TYPES),
                "issue_type": _categorical_report(result.fields.issue_type, "accident", ISSUE_TYPES),
                "execution_conditions.wheels_locked": wheels_locked,
            }))
        return 2
    print("extraction=ok service_type=towing issue_type=accident wheels_locked=false")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--diagnose", "--diagnose-evidence", action="store_true", help="Показать безопасную сводку ошибки.",
    )
    raise SystemExit(asyncio.run(main(diagnose=parser.parse_args().diagnose)))
