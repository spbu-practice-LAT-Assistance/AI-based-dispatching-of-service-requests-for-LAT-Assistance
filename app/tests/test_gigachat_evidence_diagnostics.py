"""Hypothetical offline responses for the two rejected Development inputs."""

import json
from contextlib import asynccontextmanager, redirect_stdout
from dataclasses import asdict
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from evaluation.__main__ import validate_options
from evaluation.admission import ExternalError, approve_plan, preflight, sha256
from evaluation.dataset import DEFAULT_DATASET, load_dataset, prepare_case
from evaluation.external import execute_external
from evaluation.reporting import manifest, write_json
from services.gigachat import GigaChatNLPAdapter, SMOKE_TEXT
from services.gigachat_response import response_format
from services.gigachat_smoke import main as smoke_main
from services.nlp import NLPDiagnostic, NLPInvalidResult
from test_evaluation_external import SimulatedTransport, args_for, fake_settings


M001 = "m1-001"
M027 = "m1-027"
SERVICE = "Нужен эвакуатор"
TIRE = "Пробило шину на правом заднем"
WHEELS = "Колёса свободно крутятся"


def fact(value, quote):
    return {"value": value, "evidence": quote}


class EvidenceDiagnosticsTest(IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("getaddrinfo", "socket.connect", "socket.connect_ex", "socket.sendto"):
            self.enterContext(patch(f"socket.{name}", side_effect=AssertionError("network is forbidden")))
        self.dataset, self.digest = load_dataset(DEFAULT_DATASET)
        self.inputs = {
            case.case_id: prepare_case(case).prepared
            for case in self.dataset.cases if case.case_id in {M001, M027}
        }

    async def extract(self, text, fields):
        transport = SimulatedTransport([text], [fields])
        adapter = GigaChatNLPAdapter(fake_settings(), transport=transport)
        try:
            return await adapter.extract(text, 1)
        finally:
            await adapter.aclose()

    async def test_accepts_literal_quotes_in_both_inputs(self):
        first = await self.extract(self.inputs[M001], {"service_type": fact("towing", SERVICE)})
        second = await self.extract(self.inputs[M027], {"issue_type": fact("flat_tire", TIRE)})
        self.assertEqual(first.evidence, {"service_type": SERVICE})
        self.assertEqual(second.evidence, {"issue_type": TIRE})

    def test_transport_schema_requires_only_fields_and_pairs_have_no_defaults(self):
        envelope = response_format()
        root = envelope["schema"]
        fields = root["properties"]["fields"]
        conditions = fields["properties"]["execution_conditions"]
        self.assertEqual(root["required"], ["fields"])
        self.assertNotIn("required", fields)
        self.assertNotIn("required", conditions)
        self.assertNotIn("strict", envelope)
        self.assertNotIn('"default":', json.dumps(envelope))
        for path, wrapper in fields["properties"].items():
            if path != "execution_conditions":
                self.assertEqual(wrapper["required"], ["value", "evidence"])
        for wrapper in conditions["properties"].values():
            self.assertEqual(wrapper["required"], ["value", "evidence"])

    async def test_accepts_empty_fields_and_explicit_false_without_city(self):
        empty = await self.extract(self.inputs[M001], {})
        self.assertEqual(empty.fields.model_dump(exclude_unset=True), {})
        self.assertEqual(empty.evidence, {})
        self.assertEqual(empty.schema_version, 1)
        result = await self.extract(self.inputs[M001], {
            "service_type": fact("towing", SERVICE),
            "execution_conditions": {
                "wheels_locked": fact(False, WHEELS),
                "access_restricted": fact(False, "подъезд свободен"),
            },
        })
        self.assertNotIn("city", result.fields.model_fields_set)
        self.assertIs(result.fields.execution_conditions.wheels_locked, False)
        self.assertIs(result.fields.execution_conditions.access_restricted, False)

    async def test_rejects_groundless_city_and_null_in_either_pair_member(self):
        # These are hypothetical transport values, not fields observed in the real response.
        with self.assertRaises(NLPInvalidResult) as failure:
            await self.extract(self.inputs[M001], {
                "service_type": fact("towing", SERVICE), "city": fact("Тестоград", "Тестоград"),
            })
        self.assertEqual(failure.exception.diagnostic, NLPDiagnostic.EVIDENCE_QUOTE_NOT_FOUND)
        self.assertEqual(failure.exception.evidence_match.path, "city")
        for wrapper, diagnostic in (
            (fact(None, SERVICE), NLPDiagnostic.SCHEMA_VIOLATION),
            (fact("towing", None), NLPDiagnostic.INVALID_EVIDENCE),
        ):
            with self.subTest(wrapper=wrapper), self.assertRaises(NLPInvalidResult) as failure:
                await self.extract(self.inputs[M001], {"service_type": wrapper})
            self.assertEqual(failure.exception.diagnostic, diagnostic)

    async def test_rejects_paraphrase_inflection_absent_text_and_disjoint_quote(self):
        for case_id, path, value, quote in (
            (M001, "service_type", "towing", "Требуется эвакуация"),
            (M027, "issue_type", "flat_tire", "Пробитую шину на правом заднем"),
            (M001, "service_type", "towing", "Машина стоит вдоль тротуара"),
            (M027, "issue_type", "flat_tire", "Пробило шину, сообщу позже"),
        ):
            with self.subTest(case_id=case_id, path=path, variant=quote):
                with self.assertRaises(NLPInvalidResult) as failure:
                    await self.extract(self.inputs[case_id], {path: fact(value, quote)})
                error = failure.exception
                self.assertEqual(error.diagnostic, NLPDiagnostic.EVIDENCE_QUOTE_NOT_FOUND)
                self.assertEqual(asdict(error.evidence_match), {
                    "path": path, "reason": NLPDiagnostic.EVIDENCE_QUOTE_NOT_FOUND, "exact_found": False,
                    "normalized_found": False, "ambiguous": False, "contains_redaction_marker": False,
                })
                self.assertNotIn(quote, str(error))
                self.assertNotIn(quote, repr(error.evidence_match))

    async def test_existing_case_nfc_yo_and_whitespace_recover_original_citation(self):
        for quote in ("КОЛЁСА\t\nСВОБОДНО   КРУТЯТСЯ", "колеса  свободно крутятся"):
            with self.subTest(quote=quote):
                result = await self.extract(self.inputs[M001], {
                    "execution_conditions": {"wheels_locked": fact(False, quote)},
                })
                self.assertEqual(result.evidence, {"execution_conditions.wheels_locked": WHEELS})

    async def test_ambiguous_normalized_match_and_exact_precedence(self):
        text = f"{self.inputs[M001]} {WHEELS}."
        with self.assertRaises(NLPInvalidResult) as failure:
            await self.extract(text, {"execution_conditions": {"wheels_locked": fact(False, WHEELS.upper())}})
        finding = failure.exception.evidence_match
        self.assertEqual(finding.path, "execution_conditions.wheels_locked")
        self.assertEqual(finding.reason, NLPDiagnostic.EVIDENCE_QUOTE_AMBIGUOUS)
        self.assertFalse(finding.exact_found)
        self.assertTrue(finding.normalized_found)
        self.assertTrue(finding.ambiguous)
        result = await self.extract(text, {"execution_conditions": {"wheels_locked": fact(False, WHEELS)}})
        self.assertEqual(result.evidence["execution_conditions.wheels_locked"], WHEELS)

    async def test_masking_marker_and_sensitive_quote_refused_before_matching(self):
        for quote, has_marker in (("[сКрЫтО]", True), ("fixture-only@example.invalid", False)):
            with self.subTest(redaction_marker=has_marker), self.assertRaises(NLPInvalidResult) as failure:
                await self.extract(self.inputs[M001], {"issue_description": fact("пример", quote)})
            finding = failure.exception.evidence_match
            self.assertEqual(finding.path, "issue_description")
            self.assertEqual(finding.reason, NLPDiagnostic.SENSITIVE_DATA)
            self.assertEqual(finding.contains_redaction_marker, has_marker)
            self.assertIsNone(finding.exact_found)
            self.assertIsNone(finding.normalized_found)
            self.assertIsNone(finding.ambiguous)
            self.assertNotIn(quote, str(failure.exception))

    async def test_unknown_field_never_included_in_evidence_diagnostics(self):
        path = "fixture-unknown-field"
        with self.assertRaises(NLPInvalidResult) as failure:
            await self.extract(self.inputs[M001], {path: fact("пример", SERVICE)})
        self.assertEqual(failure.exception.diagnostic, NLPDiagnostic.FORBIDDEN_FIELDS)
        self.assertIsNone(failure.exception.evidence_match)
        self.assertNotIn(path, str(failure.exception))

    async def test_smoke_diagnose_prints_structured_match_without_quote(self):
        candidate = "Требуется эвакуация"

        @asynccontextmanager
        async def factory(settings):
            transport = SimulatedTransport([SMOKE_TEXT], [{"service_type": fact("towing", candidate)}])
            adapter = GigaChatNLPAdapter(settings, transport=transport)
            try:
                yield adapter
            finally:
                await adapter.aclose()

        output = StringIO()
        with (patch("services.gigachat_smoke.NLPSettings", return_value=fake_settings()),
              patch("services.gigachat_smoke.create_nlp_adapter", factory),
              redirect_stdout(output)):
            self.assertEqual(await smoke_main(diagnose=True), 1)
        lines = output.getvalue().splitlines()
        self.assertNotIn(candidate, output.getvalue())
        self.assertEqual(json.loads(lines[-1])["path"], "service_type")

    async def test_benchmark_diagnostic_is_opt_in_and_rejects_entire_response(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            admission = root / "admission.json"
            record, _ = preflight(self.dataset, self.digest, "development")
            write_json(admission, record)
            plan, selected, items = approve_plan(
                "development", admission, sha256(admission.read_bytes()), [M001, M027], 2,
            )
            secret_phrase = "Уточнение, которого не было"
            for diagnose in (False, True):
                output = root / str(diagnose)
                metadata = manifest(self.dataset, self.digest, selected, items, args_for(output))
                transport = SimulatedTransport(list(self.inputs.values()), [
                    {"service_type": fact("towing", SERVICE),
                     "execution_conditions": {"wheels_locked": fact(False, secret_phrase)}},
                    {"issue_type": fact("flat_tire", "Пробитую шину")},
                ])
                report = await execute_external(plan, items, metadata, output, settings=fake_settings(),
                                                transport=transport, diagnose_evidence=diagnose)
                self.assertEqual(report["execution"]["valid_responses"], 0)
                self.assertEqual(report["execution"]["technical_errors"], 2)
                self.assertEqual(report["execution"]["without_decision"], 2)
                self.assertEqual(report["metadata"]["stop_reason"], "consecutive_technical_errors")
                row = report["cases"][0]
                self.assertEqual(row["extraction"]["service_type"]["outcome"], "no_response")
                self.assertEqual(row["provider_diagnostic"], "evidence_quote_not_found")
                self.assertIsNone(row["pipeline"]["ready"]["actual"])
                self.assertEqual("evidence_diagnostic" in row, diagnose)
                if diagnose:
                    self.assertEqual(row["evidence_diagnostic"]["path"], "execution_conditions.wheels_locked")
                self.assertEqual(json.loads((output / "manual-review.json").read_text()), [])
                for file in output.glob("*.json"):
                    self.assertNotIn(secret_phrase, file.read_text())

    def test_benchmark_diagnostics_scope(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "new"
            options = {"diagnose_evidence": True, "case_ids": M001, "max_calls": 1,
                       "admission_manifest": Path("admission.json"), "confirm_admission": "0" * 64}
            validate_options(args_for(output, **options))
            for invalid in ({"split": "evaluation"}, {"case_ids": "m1-062"}, {"case_ids": None},
                            {"max_calls": 3}, {"resume": True}, {"provider": "mock"}):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(
                    ExternalError, "^invalid_evidence_diagnostic_scope$",
                ):
                    validate_options(args_for(output, **(options | invalid)))

    async def test_direct_diagnostics_refuses_other_case_before_loading_settings(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            admission = root / "admission.json"
            record, _ = preflight(self.dataset, self.digest, "development")
            write_json(admission, record)
            plan, selected, items = approve_plan(
                "development", admission, sha256(admission.read_bytes()), ["m1-062"], 1,
            )
            output = root / "run"
            metadata = manifest(self.dataset, self.digest, selected, items, args_for(output))
            with (patch("evaluation.external.load_settings", side_effect=AssertionError),
                  self.assertRaisesRegex(ExternalError, "^invalid_evidence_diagnostic_scope$")):
                await execute_external(plan, items, metadata, output, allow_external=True, diagnose_evidence=True)
            self.assertFalse(output.exists())
