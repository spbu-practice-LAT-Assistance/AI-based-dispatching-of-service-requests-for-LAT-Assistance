"""Offline tests for the approved GigaChat path, including its real transport adapter."""

import asyncio
import hashlib
import json
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import httpx

from evaluation.__main__ import dispatch, validate_options
from evaluation.admission import ExternalError, approve_plan, approved_corpus, load_admission, preflight
from evaluation.checkpoint import CHECKPOINT, identity, read_checkpoint, write_checkpoint
from evaluation.dataset import CORPUS_SHA256, DEFAULT_DATASET, ROOT, load_dataset
from evaluation.external import MODEL, combine_development, execute_external, open_session
from evaluation.reporting import manifest, write_json
from evaluation.runner import experiment_scope, run, run_case
from services.nlp import NLPConfigurationError


CONTROL = ("m1-001", "m1-027", "m1-062")
TOKEN = "syntheticOAuthOnly"
KEY = "syntheticKeyOnly"


def args_for(path, **updates):
    return SimpleNamespace(**({
        "mode": "provider", "provider": "gigachat", "split": "development", "dataset": DEFAULT_DATASET,
        "sha256": CORPUS_SHA256, "output_dir": path, "allow_external": True, "admission_manifest": None,
        "confirm_admission": None, "max_calls": 3, "case_ids": ",".join(CONTROL), "resume": False,
        "from_run": [], "diagnose_evidence": False,
    } | updates))


def fake_settings(**updates):
    from nlp_config import NLPSettings

    return NLPSettings(_env_file=None, **({
        "NLP_PROVIDER": "gigachat", "GIGACHAT_AUTH_KEY": KEY, "GIGACHAT_SCOPE": "GIGACHAT_API_B2B",
        "GIGACHAT_MODEL": MODEL, "GIGACHAT_CA_BUNDLE": "",
    } | updates))


class AdmissionTest(TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.dataset, self.digest = load_dataset(DEFAULT_DATASET)
        self.admission_path = self.directory / "admission.json"
        self.data, _ = preflight(self.dataset, self.digest, "development")
        write_json(self.admission_path, self.data)
        self.confirmation = hashlib.sha256(self.admission_path.read_bytes()).hexdigest()

    def test_preflight_counts_exclusions_and_no_configuration(self):
        with patch("evaluation.external.load_settings", side_effect=AssertionError), patch(
            "evaluation.__main__.execute_external", side_effect=AssertionError,
        ):
            for split, admitted, exclusions in (
                ("development", 23, {"no_text": 6, "offline_only": 1}),
                ("evaluation", 58, {"no_text": 8, "offline_only": 4}),
            ):
                target = self.directory / split
                dispatch(args_for(target, mode="preflight", provider="mock", allow_external=False,
                                  max_calls=None, case_ids=None, split=split))
                data = json.loads((target / "admission.json").read_text())
                self.assertEqual(len(data["admitted"]), admitted)
                self.assertEqual(Counter(data["excluded"].values()), exclusions)
                self.assertTrue(all(len(value) == 64 for value in data["admitted"].values()))
                self.assertNotIn("raw_text", data)
                saved = ROOT / f"docs/module1/evaluation-preflight/{split}/admission.json"
                self.assertEqual(load_admission(self.dataset, self.digest, split, target / "admission.json")[0], data)
                historical = json.loads(saved.read_text())
                self.assertNotEqual(data["preparation_sha256"], historical["preparation_sha256"])
                self.assertEqual(data, historical | {"preparation_sha256": data["preparation_sha256"]})
                with self.assertRaisesRegex(ExternalError, "^admission_mismatch$"):
                    load_admission(self.dataset, self.digest, split, saved)
        self.assertTrue(set(CONTROL) <= self.data["admitted"].keys())

    def test_offline_mock_does_not_load_external_settings(self):
        with patch("evaluation.external.load_settings", side_effect=AssertionError):
            dispatch(args_for(self.directory / "mock", provider="mock", allow_external=False,
                              max_calls=None, case_ids=None))

    def test_cli_rejects_flags_and_scopes_before_settings(self):
        for updates, code in (
            ({"allow_external": False}, "external_permission_required"),
            ({"admission_manifest": None}, "admission_manifest_required"),
            ({"max_calls": None}, "invalid_max_calls"),
            ({"confirm_admission": None}, "admission_not_confirmed"),
            ({"split": "all"}, "invalid_external_scope"),
            ({"mode": "oracle"}, "invalid_external_scope"),
            ({"mode": "privacy"}, "invalid_external_scope"),
        ):
            with self.subTest(updates=updates):
                options = {"admission_manifest": self.admission_path, "confirm_admission": self.confirmation} | updates
                with self.assertRaisesRegex(ExternalError, "^" + code + "$"):
                    validate_options(args_for(self.directory / "out", **options))

    def test_manifest_identity_selection_and_limit(self):
        for split, ids, maximum, confirmation, code in (
            ("evaluation", CONTROL, 3, self.confirmation, "admission_split_mismatch"),
            ("development", CONTROL, 2, self.confirmation, "max_calls_exceeded"),
            ("development", ["m1-098"], 1, self.confirmation, "invalid_case_selection"),
            ("development", [CONTROL[0]] * 2, 3, self.confirmation, "invalid_case_selection"),
            ("development", CONTROL, 3, "0" * 64, "admission_not_confirmed"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(ExternalError, "^" + code + "$"):
                approve_plan(split, self.admission_path, confirmation, ids, maximum)

    def test_tampered_hashes_and_custom_corpus_are_rejected(self):
        for key in ("preparation_sha256", "method_sha256", "corpus_sha256", "admitted"):
            with self.subTest(key=key):
                record = dict(self.data)
                record[key] = "0" * 64 if key != "admitted" else self.data["admitted"] | {CONTROL[0]: "0" * 64}
                candidate = self.directory / (key + ".json")
                write_json(candidate, record)
                with self.assertRaisesRegex(ExternalError, "^admission_mismatch$"):
                    approve_plan("development", candidate, hashlib.sha256(candidate.read_bytes()).hexdigest(), CONTROL, 3)
        with self.assertRaisesRegex(ExternalError, "^unapproved_corpus$"):
            approved_corpus(self.admission_path, CORPUS_SHA256)
        with self.assertRaisesRegex(ExternalError, "^unapproved_corpus$"):
            approved_corpus(DEFAULT_DATASET, "0" * 64)

    def test_mock_objective_baseline_and_method_are_frozen(self):
        from evaluation.dataset import ROOT
        from evaluation.reporting import method_sha256

        for name, counts in (("development", (25, 0, 32, 173)), ("evaluation", (49, 1, 115, 413))):
            path = ROOT / f"docs/module1/evaluation-results/mock-{name}/report.json"
            baseline = json.loads(path.read_text())
            self.assertEqual(method_sha256(), baseline["metadata"]["method_sha256"])
            metrics = baseline["by_split"][name]["text"]["extraction"]
            self.assertEqual(tuple(metrics[key] for key in ("tp", "fp", "fn", "tn")), counts)


class SimulatedTransport(httpx.MockTransport):
    def __init__(self, planned, responses=()):
        self.requests = []
        self.sent = []
        self.closed = False
        self.planned = planned
        self.responses = iter(responses)
        super().__init__(self.respond)

    async def respond(self, request):
        from services.gigachat_prompt import SYSTEM_PROMPT

        if request.url.path.endswith("/oauth"):
            self.requests.append("oauth")
            return httpx.Response(200, json={"access_token": TOKEN, "expires_at": int(time.time()) + 1500})
        body = json.loads(request.content)
        assert body["model"] == MODEL
        message = body["messages"][1]
        assert body["messages"] == [{"role": "system", "content": SYSTEM_PROMPT}, message]
        assert set(message) == {"role", "content"} and message["role"] == "user"
        source = message["content"]
        assert source in self.planned
        self.sent.append(source)
        self.requests.append("chat")
        action = next(self.responses, "ok")
        if isinstance(action, BaseException):
            raise action
        if isinstance(action, int):
            return httpx.Response(action, text="synthetic-provider-private-body")
        if action == "invalid":
            return httpx.Response(200, json={"invalid": "synthetic-provider-private-body"})
        fields = action if isinstance(action, dict) else (
            {"service_type": {"value": "towing", "evidence": "Нужен эвакуатор"}}
            if "Нужен эвакуатор" in source else {}
        )
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps({"fields": fields})},
        }]})

    async def aclose(self):
        self.closed = True
        await super().aclose()


class ExternalRunTest(IsolatedAsyncioTestCase):
    def setUp(self):
        for name in ("getaddrinfo", "socket.connect", "socket.connect_ex", "socket.sendto"):
            self.enterContext(patch(f"socket.{name}", side_effect=AssertionError("network is forbidden")))
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.dataset, self.digest = load_dataset(DEFAULT_DATASET)
        self.admission_path = self.directory / "admission.json"
        self.admission, _ = preflight(self.dataset, self.digest, "development")
        write_json(self.admission_path, self.admission)
        self.confirmation = hashlib.sha256(self.admission_path.read_bytes()).hexdigest()

    def planned(self, ids=CONTROL):
        plan, selected, items = approve_plan("development", self.admission_path, self.confirmation, ids, len(ids))
        metadata = manifest(self.dataset, self.digest, selected, items, args_for(self.directory / "unused"))
        return plan, items, metadata

    async def launch(self, name, *, ids=CONTROL, responses=(), resume=False, settings=None):
        plan, items, metadata = self.planned(ids)
        transport = SimulatedTransport([item.prepared for item in items], responses)
        result = await execute_external(plan, items, metadata, self.directory / name, resume=resume,
                                        settings=settings or fake_settings(), transport=transport)
        return result, transport

    async def test_transport_response_lifecycle_and_secret_free_reports(self):
        from services.gigachat_prompt import PROMPT_VERSION, SYSTEM_PROMPT

        result, transport = await self.launch("success")
        self.assertEqual(transport.requests, ["oauth", "chat", "chat", "chat"])
        self.assertTrue(transport.closed)
        self.assertEqual(result["metadata"]["provider_model"], MODEL)
        self.assertEqual(PROMPT_VERSION, "gigachat_nlp_v3")
        self.assertEqual(result["metadata"]["prompt"], {
            "version": PROMPT_VERSION, "sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
        })
        self.assertIsNone(result["metadata"]["usage"])
        self.assertEqual(result["metadata"]["completeness"], "complete")
        self.assertEqual(result["execution"]["valid_responses"], 3)
        self.assertEqual(result["cases"][0]["extraction"]["service_type"]["outcome"], "correct_fact")
        self.assertEqual(result["metadata"]["admission_manifest_sha256"], self.confirmation)
        completed = read_checkpoint(self.directory / "success")
        self.assertTrue(all(entry["state"] == "completed" for entry in completed["entries"].values()))
        for file in (self.directory / "success").glob("*.json"):
            text = file.read_text()
            for marker in (KEY, TOKEN, "Authorization", "raw_text", "internal_card", "synthetic-provider-private-body"):
                self.assertNotIn(marker, text)

    async def test_invalid_response_is_error_no_fallback_then_stops(self):
        result, transport = await self.launch("invalid", responses=["invalid", "invalid"])
        self.assertEqual(transport.requests, ["oauth", "chat", "chat"])
        self.assertEqual(result["metadata"]["stop_reason"], "consecutive_technical_errors")
        self.assertEqual(result["execution"]["technical_errors"], 2)
        self.assertEqual(result["execution"]["valid_responses"], 0)
        self.assertEqual(result["execution"]["not_executed"], 1)
        self.assertEqual(result["by_split"]["development"]["text"]["extraction"]["tn"], 0)
        self.assertTrue(all(row["extraction_error"] == "invalid_nlp_result" for row in result["cases"]))

    async def test_system_errors_stop_immediately(self):
        for code, reason in ((403, "authorization_rejected"), (402, "payment_required"), (429, "rate_limited")):
            with self.subTest(code=code):
                result, transport = await self.launch(str(code), responses=[code])
                self.assertEqual(transport.requests, ["oauth", "chat"])
                self.assertEqual(result["metadata"]["stop_reason"], reason)
                self.assertEqual(result["execution"]["completed"], 1)
                self.assertTrue(transport.closed)

    async def test_shared_adapter_retries_a_401_without_spending_another_logical_call(self):
        result, transport = await self.launch("refresh", responses=[401, "ok"])
        self.assertEqual(transport.requests, ["oauth", "chat", "oauth", "chat", "chat", "chat"])
        self.assertEqual(result["execution"]["started"], 3)
        self.assertEqual(result["execution"]["valid_responses"], 3)

    async def test_model_and_urls_rejected_before_transport(self):
        plan, items, metadata = self.planned()
        for changes, code in (
            ({"GIGACHAT_MODEL": "GigaChat-2"}, "unsupported_gigachat_model"),
            ({"GIGACHAT_BASE_URL": "https://example.invalid"}, "nlp_configuration_error"),
        ):
            with self.subTest(changes=changes):
                transport = SimulatedTransport([])
                with self.assertRaisesRegex(ExternalError, "^" + code + "$"):
                    await execute_external(plan, items, metadata, self.directory / code,
                                           settings=fake_settings(**changes), transport=transport)
                self.assertEqual(transport.requests, [])

    async def test_real_path_without_explicit_permission_never_loads_settings(self):
        plan, items, metadata = self.planned()
        with patch("evaluation.external.load_settings", side_effect=AssertionError):
            with self.assertRaisesRegex(ExternalError, "^external_permission_required$"):
                await execute_external(plan, items, metadata, self.directory / "permission")

    async def test_interruption_and_resume_do_not_repeat_completed_or_uncertain(self):
        partial, first = await self.launch("resume", responses=["ok", asyncio.CancelledError()])
        self.assertEqual(partial["metadata"]["stop_reason"], "interrupted")
        self.assertEqual(partial["execution"]["completed"], 1)
        self.assertEqual(partial["execution"]["uncertain_case_ids"], [CONTROL[1]])
        self.assertEqual(partial["execution"]["not_executed"], 1)
        resumed, second = await self.launch("resume", resume=True)
        self.assertEqual(resumed["metadata"]["completeness"], "partial")
        self.assertEqual(resumed["metadata"]["stop_reason"], "uncertain_call")
        self.assertEqual(resumed["execution"]["completed"], 2)
        self.assertEqual(resumed["execution"]["uncertain"], 1)
        self.assertEqual(len(second.sent), 1)
        self.assertTrue(set(first.sent).isdisjoint(second.sent))
        self.assertTrue(first.closed and second.closed)

    async def test_resume_rejects_changed_configuration_and_plan(self):
        await self.launch("partial", responses=[429])
        with self.assertRaisesRegex(ExternalError, "^checkpoint_configuration_mismatch$"):
            await self.launch("partial", resume=True, settings=fake_settings(GIGACHAT_TIMEOUT_SECONDS=18))
        with self.assertRaisesRegex(ExternalError, "^checkpoint_plan_mismatch$"):
            await self.launch("partial", ids=CONTROL[:2], resume=True)

    async def test_resume_detects_modified_checkpoint(self):
        await self.launch("modified", responses=[429])
        checkpoint = self.directory / "modified" / CHECKPOINT
        state = json.loads(checkpoint.read_text())
        state["entries"].clear()
        checkpoint.write_text(json.dumps(state))
        with self.assertRaisesRegex(ExternalError, "^invalid_checkpoint$"):
            await self.launch("modified", resume=True)

    async def test_direct_calls_cannot_bypass_adapter_binding_or_text_hash(self):
        from services.gigachat import GigaChatNLPAdapter

        plan, items, _ = self.planned()
        transport = SimulatedTransport([item.prepared for item in items])
        async with open_session(plan, fake_settings(), CONTROL, transport) as session:
            row, _ = await run_case(replace(items[0], prepared="другой текст"), "provider", "gigachat", session)
            self.assertEqual(row["exclusion"], "input_not_admitted")
            row, _ = await run_case(items[0], "provider", "mock", session)
            self.assertEqual(row["exclusion"], "provider_adapter_mismatch")
            with self.assertRaises(NLPConfigurationError):
                await run(items, mode="provider", provider="gigachat", adapter=session)
        raw = GigaChatNLPAdapter(fake_settings(), transport=transport)
        try:
            with self.assertRaises(NLPConfigurationError):
                await run(items, mode="provider", provider="mock", adapter=SimpleNamespace(extract=raw.extract))
            row, _ = await run_case(items[0], "provider", "mock", raw)
            self.assertEqual(row["exclusion"], "provider_adapter_mismatch")
        finally:
            await raw.aclose()
        adapter = SimpleNamespace(extract=AsyncMock())
        row, _ = await run_case(items[0], "provider", "gigachat", adapter, admitted_case_ids=CONTROL)
        self.assertEqual(row["exclusion"], "provider_adapter_mismatch")
        adapter.extract.assert_not_awaited()
        self.assertEqual(transport.requests, [])

    async def test_combine_only_disjoint_complete_compatible_development_results(self):
        rest = tuple(case_id for case_id in self.admission["admitted"] if case_id not in CONTROL)
        await self.launch("control")
        await self.launch("rest", ids=rest)
        await self.launch("incompatible", ids=rest, settings=fake_settings(GIGACHAT_TIMEOUT_SECONDS=18))
        # Recreate a compatible-shaped fixture with the historical prompt identity.
        historical = read_checkpoint(self.directory / "rest")
        historical["metadata"]["prompt"] = {
            "version": "gigachat_nlp_v1",
            "sha256": "f8ac531ab157ecc601f1f49bc00a2e27c7e39e602414c6f278645a126e1aeaf1",
        }
        historical["identity"] = identity(historical["metadata"])
        historical_dir = self.directory / "historical"
        historical_dir.mkdir()
        write_checkpoint(historical_dir / CHECKPOINT, historical)

        def combine(names, destination):
            return combine_development([self.directory / name for name in names], self.directory / destination,
                                       self.admission["admitted"], self.confirmation,
                                       self.admission["method_sha256"], self.digest)

        with self.assertRaisesRegex(ExternalError, "^incompatible_checkpoints$"):
            combine(("control", "incompatible"), "bad")
        with self.assertRaisesRegex(ExternalError, "^incompatible_checkpoints$"):
            combine(("control", "historical"), "mixed_prompts")
        with self.assertRaisesRegex(ExternalError, "^overlapping_or_incomplete_checkpoints$"):
            combine(("control", "control"), "overlap")
        with self.assertRaisesRegex(ExternalError, "^incomplete_development$"):
            combine(("control",), "short")
        result = combine(("control", "rest"), "combined")
        self.assertEqual(result["execution"]["valid_responses"], 23)
        self.assertEqual(result["metadata"]["completeness"], "complete")

    async def test_current_mock_preserves_correct_facts_and_matches_updated_snapshots(self):
        from evaluation.dataset import ROOT

        def stable(value):
            if isinstance(value, dict):
                return {key: stable(item) for key, item in value.items()
                        if key != "latency_ms" and not key.endswith("_ms")}
            if isinstance(value, list):
                return [stable(item) for item in value]
            return value

        for split in ("development", "evaluation"):
            _, included = experiment_scope(self.dataset.cases, "provider", split)
            actual, review = await run(included, mode="provider")
            baseline = ROOT / f"docs/module1/evaluation-results/mock-{split}"
            old = json.loads((baseline / "report.json").read_text())
            del old["metadata"]
            # Keep the published experiments immutable. Compare every previously correct
            # decision and pin the new complete reports without committing runtime artifacts.
            for previous, current in zip(old["cases"], actual["cases"], strict=True):
                self.assertEqual(previous["case_id"], current["case_id"])
                for path, score in previous.get("extraction", {}).items():
                    if score["outcome"] in {"correct_fact", "correct_absence"}:
                        self.assertEqual(current["extraction"][path], score, (current["case_id"], path))

            counts, report_hash, review_hash = {
                "development": (
                    (35, 0, 22, 173),
                    "fb3ed2ba02c8e4d662367cb65ff7340f3166cf0bfda7461f788655cb933c04bc",
                    "e39cf8006972ae459cd9d0fc8e873fe8481e3ce457fac3562c1cb922d97a0ff7",
                ),
                "evaluation": (
                    (88, 0, 76, 414),
                    "fc664b667a726685ca8a87994b7011dd7d91691283275718e2cfad63206eebc7",
                    "523e8304c2a06ff7bf957a33a6ff26c9114939ff5e1cde445daaf3ba16aa4776",
                ),
            }[split]
            metrics = actual["by_split"][split]["text"]
            self.assertEqual(tuple(metrics["extraction"][k] for k in ("tp", "fp", "fn", "tn")), counts)
            self.assertEqual(metrics["pipeline"]["false_ready"], 0)
            for data, expected in ((stable(actual), report_hash), (review, review_hash)):
                self.assertEqual(hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest(), expected)
