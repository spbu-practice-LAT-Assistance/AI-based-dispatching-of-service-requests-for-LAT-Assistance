"""Public and schema-admissible historical observations, with committed reads."""
import asyncio
import json
from unittest.mock import patch
import uuid
import unittest

import httpx
from pydantic import SecretStr
from sqlalchemy import select

from models.contractor import ContractorOrder, ContractorRating, ContractorServicePrice
from models.request import ServiceRequest
from services.routing import OpenRouteServiceRouter
import stab06c_fixtures as fixtures
from stab06f_transport import ERROR_MARKER, Provider, fact, facts, observe
from test_request_parse import ready_fields
import test_stab06d_geometry_dispatch as geometry
from test_stab06d_routing_contracts import provider_response


PATH = fixtures.REQUESTS
EMAIL = "synthetic-06f@example.invalid"
PHONE = "+1‑202‑555‑0104"
COORDS = dict(location_lat=55.1, location_lon=37.2, destination_lat=55.12, destination_lon=37.23)
TEXT = "Нужен эвакуатор. Колёса свободны. Подъезд открыт."
CONDITIONS = {"wheels_locked": False, "access_restricted": False}


def load_tests(loader, _suite, _pattern):
    # Reuse the accepted tracing/cleanup methods without duplicating accepted tests.
    return unittest.TestSuite(Lifecycle(name) for name in sorted(vars(Lifecycle)) if name.startswith("test_"))


class Lifecycle(geometry.GeometryDiagnostics):

    async def create(self, *, payload=None, cities=(), tariff=False):
        request_ids, contractor_ids = [], []
        self.addAsyncCleanup(self.remove_fixture, request_ids, contractor_ids)
        for index, city in enumerate(cities):
            contractor = str(uuid.uuid4())
            contractor_ids.append(contractor)
            await self.add_contractor(contractor, city=city, lat=55.1005 + index / 1000)
            if tariff:
                async with self.sessions.begin() as db:
                    db.add(ContractorServicePrice(contractor_id=contractor, service_type="towing",
                                                  base_price=125, price_per_minute=3))
        data = ready_fields(**(COORDS | dict(city="Учебноград") | (payload or {})))
        data = {key: value for key, value in data.items() if value is not None}
        response = await self.client.post(PATH, json=data)
        self.assertEqual(response.status_code, 201, response.text)
        rid = uuid.UUID(response.json()["id"])
        request_ids.append(rid)
        return rid, contractor_ids, response.json()

    async def call(self, rid, method="get", part="", **kwargs):
        return geometry.body(await self.client.request(method, f"{PATH}/{rid}{part}", **kwargs))

    async def parse(self, rid, provider=None):
        if provider is None:
            return await self.call(rid, "post", "/parse")
        with provider.public():
            return await self.call(rid, "post", "/parse")

    async def stored(self, rid):
        row, events = await self.snapshot(rid)
        return dict(row=row, history=events)

    async def history_metrics(self, rid, contractor):
        async with self.sessions() as db:
            order = await db.scalar(select(ContractorOrder).where(
                ContractorOrder.contractor_id == contractor, ContractorOrder.order_id == str(rid)))
            rating = await db.get(ContractorRating, contractor)
            return dict(
                order=fixtures.fields(order, "offered_at", "accepted_at", "completed_at", "response_minutes",
                                      "deadline_met", "successful", "excluded"),
                rating=fixtures.fields(rating, "total_orders", "evidence_orders", "score", "is_neutral"),
            )

    async def test_nl01_nl11_full_lifecycle(self):
        city = "Учебноград-" + uuid.uuid4().hex[:8]
        quote = "Разрядилась батарея"
        text = f"{city}. {TEXT} {quote}."
        rid, ids, created = await self.create(
            payload=dict(city=None, service_type=None, raw_text=text, execution_conditions=None),
            cities=(city,), tariff=True,
        )
        parsed = await self.parse(rid, Provider({
            "service_type": fact("towing", "Нужен эвакуатор"), "city": fact(city, city),
            "issue_type": fact("Разряженный аккумулятор", quote),
            "execution_conditions": {
                "wheels_locked": fact(False, "Колёса свободны"),
                "access_restricted": fact(False, "Подъезд открыт"),
            },
        }))
        read = await self.call(rid)
        checked = await self.stored(rid)
        async with self.trace_dispatch(rid, ids) as trail:
            assigned = await self.call(rid, "post", "/assign")
            self.assertEqual(assigned["status"], 200, (parsed, assigned))
            issued = await self.committed(rid, ids)
            accepted = geometry.body(await self.client.post(self.transition_url(assigned["body"], "accept")))
            reserved = await self.committed(rid, ids)
            completed = await self.call(rid, "post", "/complete")
            final = await self.committed(rid, ids)
        metrics = await self.history_metrics(rid, ids[0])
        observe("NL-11", created=created, parsed=parsed, get=read, checked=checked, trace=trail,
                issued=issued, accepted=accepted, reserved=reserved, completed=completed, final=final,
                historical=metrics)
        self.assertEqual([x["status"] for x in (parsed, read, accepted, completed)], [200] * 4)
        self.assertEqual(read["body"]["issue_type"], "battery")
        self.assertEqual(read["body"]["revision"], read["body"]["validated_revision"])
        self.assertEqual(checked["row"]["field_sources"]["city"]["source"], "nlp")
        self.assertEqual(trail["frozen_snapshots"][0]["city"], city)
        self.assertEqual(issued["recommendations"][0]["rules_version"], "rating-v2")
        self.assertEqual(str(issued["attempts"][0]["base_price"]), "125.00")
        self.assertEqual(reserved["assignments"][0]["reservation_state"], "reserved")
        self.assertEqual(reserved["capacity"][ids[0]], 1)
        self.assertIn("execution", [item["stage"] for item in reserved["sla"]])
        self.assertEqual(final["assignments"][0]["reservation_state"], "released")
        self.assertEqual(final["capacity"][ids[0]], 0)
        self.assertTrue(metrics["order"]["successful"])
        self.assertLessEqual(metrics["order"]["offered_at"], metrics["order"]["accepted_at"])
        self.assertLessEqual(metrics["order"]["accepted_at"], metrics["order"]["completed_at"])
        self.assertEqual(metrics["rating"]["total_orders"], 1)

    async def test_nl08_semantic_mismatch_reaches_selection(self):
        true_city, wrong_city = ("ГородМакет" + uuid.uuid4().hex[:8], "ГородПример" + uuid.uuid4().hex[:8])
        rid, ids, _ = await self.create(payload=dict(city=None, raw_text=f"{true_city}. {TEXT}"),
                                        cities=(true_city, wrong_city))
        parsed = await self.parse(rid, Provider(facts("city", wrong_city, true_city)))
        checked = await self.stored(rid)
        async with self.trace_dispatch(rid, ids) as trail:
            assigned = await self.call(rid, "post", "/assign")
        state = await self.committed(rid, ids)
        observe("NL-08", parsed=parsed, checked=checked, trace=trail, assigned=assigned, committed=state,
                synthetic_city_from_text=true_city, synthetic_city_from_provider=wrong_city,
                contractor_for_text=ids[0], contractor_for_provider=ids[1])
        self.assertEqual(parsed["status"], 200)
        self.assertIsNone(checked["row"]["city"])
        self.assertNotIn("city", checked["row"]["field_sources"])
        self.assertNotIn("city", checked["row"]["parsed_data"]["nlp_result"]["fields"])
        self.assertIn("city", parsed["body"]["missing_fields"])
        self.assertTrue(any("city" in reason["paths"] for reason in parsed["body"]["blocking_reasons"]))
        self.assertFalse(state["request"]["readiness"]["ready"])
        self.assertEqual(state["request"]["geometry"], COORDS)
        self.assertEqual(parsed["body"]["validated_revision"], parsed["body"]["revision"])
        self.assertEqual(assigned, dict(status=409, body={"detail": "request_not_ready"}))
        self.assertIsNone(state["operation"])
        self.assertFalse(trail["frozen_snapshots"])
        self.assertFalse(trail["ranking_input"])
        for table in ("recommendations", "assignments", "attempts", "sla"):
            self.assertFalse(state[table], table)

        revision = parsed["body"]["revision"]
        corrected = await self.call(rid, "patch", json={"city": true_city, "expected_revision": revision})
        self.assertEqual(corrected["status"], 200)
        self.assertEqual(corrected["body"]["revision"], revision + 1)
        reparsed = await self.parse(rid, Provider(facts("city", true_city, true_city)))
        self.assertEqual(reparsed["body"]["validated_revision"], revision + 1)
        async with self.trace_dispatch(rid, ids) as corrected_trail:
            assigned = await self.call(rid, "post", "/assign")
        recovered = await self.committed(rid, ids)
        observe("NL-08", variant="structured correction", corrected=corrected, reparsed=reparsed,
                trace=corrected_trail, assigned=assigned, committed=recovered)
        self.assertEqual(assigned["status"], 200)
        self.assertEqual(corrected_trail["frozen_snapshots"][0]["city"], true_city)
        self.assertEqual(recovered["attempts"][0]["contractor_id"], ids[0])

    async def test_nl02_claim_controls_for_other_fields(self):
        for label, path, value, evidence, ready in (
            ("year", "vehicle_year", 2021, "Авто 2019 года", True),
            ("issue", "issue_type", "battery", "Пробило шину", True),
            ("non-towing", "service_type", "wheel_change", "Нужен эвакуатор", False),
            ("wheels", "execution_conditions.wheels_locked", True, "Колёса не заблокированы", False),
        ):
            with self.subTest(field=path):
                city = "Учебноград-" + uuid.uuid4().hex[:8]
                raw = f"{TEXT} Колёса не заблокированы. Авто 2019 года. Пробило шину."
                initial = dict(city=city, raw_text=raw)
                initial[path.partition(".")[0]] = None
                supplied = facts(path, value, evidence)
                if label == "wheels":
                    supplied["execution_conditions"]["access_restricted"] = fact(False, "Подъезд открыт")
                rid, ids, _ = await self.create(payload=initial, cities=(city,))
                parsed = await self.parse(rid, Provider(supplied))
                checked = await self.stored(rid)
                async with self.trace_dispatch(rid, ids) as trail:
                    assigned = await self.call(rid, "post", "/assign")
                state = await self.committed(rid, ids)
                observe("NL-02", variant=label + " public", path=path, supplied=supplied, parsed=parsed,
                        committed_parse=checked, get=await self.call(rid), assigned=assigned,
                        frozen=trail["frozen_snapshots"], committed=state)
                self.assertEqual(parsed["status"], 200)
                if label == "issue":
                    self.assertEqual(checked["row"]["field_sources"][path]["source"], "nlp")
                else:
                    self.assertNotIn(path, checked["row"]["field_sources"])
                    extracted = checked["row"]["parsed_data"]["nlp_result"]["fields"]
                    parent, dot, child = path.partition(".")
                    self.assertNotIn(child if dot else parent, extracted.get(parent, {}) if dot else extracted)
                    if label == "wheels":
                        self.assertEqual(extracted["execution_conditions"], {"access_restricted": False})
                self.assertEqual(parsed["body"]["status"], "parsed" if ready else "needs_clarification")
                self.assertEqual(assigned["status"], 200 if ready else 409)

    async def test_nl09_structured_correction_and_clear(self):
        city = "ГородУчебный-" + uuid.uuid4().hex[:8]
        rid, ids, _ = await self.create(payload=dict(city=city, raw_text=f"{city}. {TEXT}"), cities=(city,))
        cleared = await self.call(rid, "patch", json={"issue_description": None, "expected_revision": 1})
        expected_revision = cleared["body"]["revision"]
        bad = Provider({"city": fact("ГородДругой", city), "issue_description": fact("Учебное описание", "Нужен эвакуатор")})
        first = await self.parse(rid, bad)
        conflicted = await self.stored(rid)
        refused = await self.call(rid, "post", "/assign")
        correction = await self.call(rid, "patch", json={
            "raw_text": f"{city}. {TEXT} Уточнено оператором.", "expected_revision": expected_revision,
        })
        second = await self.parse(rid, Provider(facts("city", city, city)))
        corrected = await self.stored(rid)
        assigned = await self.call(rid, "post", "/assign")
        observe("NL-09", cleared=cleared, first=first, conflicted=conflicted, refused=refused,
                correction=correction, second=second, corrected=corrected, assigned=assigned)
        self.assertEqual(conflicted["row"]["city"], city)
        self.assertNotIn("city", conflicted["row"]["parsed_data"]["nlp_result"]["fields"])
        self.assertTrue(any(c["field"] == "city" and c["blocking"] for c in conflicted["row"]["conflicts"]))
        self.assertIsNone(conflicted["row"]["issue_description"])
        self.assertEqual(conflicted["row"]["field_sources"]["city"]["source"], "structured")
        self.assertTrue(conflicted["row"]["field_sources"]["issue_description"]["cleared"])
        self.assertEqual(refused["status"], 409)
        self.assertEqual(assigned["status"], 200)

        for source in ("operator_confirmed", "legacy_unknown"):
            with self.subTest(source=source):
                historical, _, _ = await self.create(payload=dict(
                    raw_text=f"{TEXT} Пробило шину.", issue_type="flat_tire",
                ))
                async with self.sessions.begin() as db:
                    row = await db.get(ServiceRequest, historical)
                    row.field_sources = dict(row.field_sources) | {"issue_type": {"source": source, "revision": 1}}
                proposed = "battery" if source == "operator_confirmed" else "flat_tire"
                result = await self.parse(historical, Provider(facts("issue_type", proposed, "Пробило шину")))
                state = await self.stored(historical)
                observe("NL-09", variant=source, parsed=result, checked=state)
                self.assertEqual(state["row"]["issue_type"], "flat_tire")
                self.assertEqual(state["row"]["field_sources"]["issue_type"]["source"], source)

    async def test_pv03_pv04_privacy_sinks(self):
        city = "Учебноград-" + uuid.uuid4().hex[:8]
        text = f"{city}. {TEXT} Контакт {EMAIL}; номер {PHONE}."
        blocked, _, _ = await self.create(payload=dict(raw_text=text, city=city))
        blocked_parse = await self.parse(blocked, Provider({
            "execution_conditions": {"details": fact(PHONE, "Подъезд открыт")},
        }))
        blocked_assign = await self.call(blocked, "post", "/assign")
        observe("PV-04", variant="details blocked", synthetic=True,
                parsed=blocked_parse, assigned=blocked_assign, checked=await self.stored(blocked))
        self.assertEqual(blocked_assign["status"], 409)
        with self.subTest(sink="details"):
            self.assertEqual(blocked_parse, dict(status=502, body={"detail": "invalid_nlp_result"}))

        injected_city = f"{city} {PHONE}"
        rid, ids, _ = await self.create(payload=dict(raw_text=text, city=None), cities=(injected_city,))
        provider = Provider({
            "city": fact(injected_city, city),
            "issue_description": fact(PHONE, "Нужен эвакуатор"),
        })
        parsed = await self.parse(rid, provider)
        read = await self.call(rid)
        checked = await self.stored(rid)
        route_payloads = []

        async def route_response(request):
            route_payloads.append(json.loads(request.content))
            return httpx.Response(200, json=provider_response("openrouteservice"))

        router = OpenRouteServiceRouter(SecretStr("synthetic-stab06f-route"),
                                        httpx.MockTransport(route_response), timeout_seconds=5)
        async with self.trace_dispatch(rid, ids, router=router) as trail:
            assigned = await self.call(rid, "post", "/assign")
        durable = await self.committed(rid, ids)

        def hits(value):
            serial = json.dumps(value, ensure_ascii=False, default=str)
            return {"email": EMAIL in serial, "unicode_phone": PHONE in serial}

        sinks = dict(
            provider=hits(provider.chat), raw_text=hits(checked["row"]["raw_text"]),
            persisted_value=hits([checked["row"]["city"], checked["row"]["issue_description"]]), parsed_data=hits(checked["row"]["parsed_data"]),
            field_sources=hits(checked["row"]["field_sources"]), get=hits(read), history=hits(durable["history"]),
            snapshot=hits(trail["frozen_snapshots"]), routing_payload=hits(route_payloads),
            ranking_input=hits(trail["ranking_input"]), recommendations=hits(durable["recommendations"]),
            assignments=hits(durable["assignments"]), offers=hits(trail["send_offer"]),
        )
        observe("PV-04", variant="city and issue description", synthetic=True, sinks=sinks, routing_payloads=route_payloads,
                parsed_status=parsed["status"], assign_status=assigned["status"])
        self.assertEqual(parsed, dict(status=502, body={"detail": "invalid_nlp_result"}))
        self.assertEqual(assigned, dict(status=409, body={"detail": "request_not_ready"}))
        self.assertTrue(all(sinks["raw_text"].values()))
        self.assertTrue(all(marker in read["body"]["raw_text"] for marker in (EMAIL, PHONE)))
        sinks["get"] = hits({k: v for k, v in read["body"].items() if k != "raw_text"})
        for sink, categories in sinks.items():
            if sink != "raw_text":
                self.assertFalse(any(categories.values()), sink)
        self.assertIsNone(durable["operation"])
        self.assertFalse(durable["attempts"])
        self.assertFalse(trail["frozen_snapshots"])
        self.assertFalse(trail["ranking_input"])
        self.assertFalse(trail["send_offer"])

    async def test_pv05_safe_errors(self):
        for label, provider, status in (
            ("invalid JSON", Provider(content=ERROR_MARKER), 502),
            ("response body", Provider(generation=httpx.Response(500, text=ERROR_MARKER)), 503),
            ("transport exception", Provider(generation=httpx.ReadError), 503),
            ("timeout", Provider(generation=httpx.ReadTimeout), 503),
            ("oauth rejection", Provider(oauth=httpx.Response(403, text=ERROR_MARKER)), 503),
            ("oversized", Provider(generation=httpx.Response(200, content=(ERROR_MARKER * 4096).encode())), 502),
            ("unexpected field", Provider(facts(ERROR_MARKER, ERROR_MARKER, "Нужен эвакуатор")), 502),
            ("invalid evidence", Provider(facts("city", "Учебноград", ERROR_MARKER)), 502),
        ):
            with self.subTest(label=label):
                rid, _, _ = await self.create(payload={"raw_text": TEXT})
                with fixtures.logs() as sink:
                    result = await self.parse(rid, provider)
                state = await self.stored(rid)
                channels = dict(
                    response=ERROR_MARKER in str(result), logs=sink.hits([ERROR_MARKER])[ERROR_MARKER],
                    exc_info=sum(record["exc_info"] for record in sink.records),
                    captured_records=len(sink.records), stdout=ERROR_MARKER in sink.raw_stdout.getvalue(),
                    stderr=ERROR_MARKER in sink.raw_stderr.getvalue(), persisted=ERROR_MARKER in str(state),
                )
                observe("PV-05", variant=label, response=result, channels=channels,
                        persisted=state["row"]["processing_error"])
                self.assertEqual(result["status"], status)
                self.assertFalse(any(channels[key] for key in ("response", "stdout", "stderr", "persisted")))
                self.assertFalse(any(channels["logs"].values()))

    async def test_pr02_pr04_historical_provenance(self):
        for label, entry in (
            ("future structured", {"source": "structured", "revision": 2, "input_path": "issue_description"}),
            ("future operator confirmed", {"source": "operator_confirmed", "revision": 2}),
            ("future NLP", {"source": "nlp", "revision": 2, "evidence_path": "issue_description"}),
            ("future legacy", {"source": "legacy_unknown", "revision": 2}),
            ("absent source entry", None),
            ("unknown source", {"source": "synthetic_unknown", "revision": 1}),
            ("source without name", {"revision": 1}),
            ("revision missing", {"source": "structured"}),
            ("revision wrong type", {"source": "structured", "revision": "1"}),
            ("input_path missing", {"source": "structured", "revision": 1}),
            ("cleared but value present", {"source": "structured", "revision": 1, "cleared": True}),
            ("NLP missing evidence", {"source": "nlp", "revision": 1}),
            ("empty sources", {}),
            ("null sources", {}),
        ):
            with self.subTest(label=label):
                rid, ids, _ = await self.create(payload={"issue_description": "Синтетическое примечание"})
                async with self.sessions.begin() as db:
                    row = await db.get(ServiceRequest, rid)
                    edited = dict(row.field_sources)
                    if entry is None:
                        edited.pop("issue_description")
                    elif label in {"empty sources", "null sources"}:
                        edited = {} if label == "empty sources" else None
                    else:
                        edited["issue_description"] = entry
                    row.field_sources = edited
                before = await self.stored(rid)
                parsed = await self.parse(rid)
                read = await self.call(rid)
                assigned = await self.call(rid, "post", "/assign")
                state = await self.committed(rid, ids)
                observe("PR-02" if label.startswith("future") else "PR-04", variant=label,
                        before=before, parsed=parsed, get=read, assigned=assigned, committed=state,
                        checked=await self.stored(rid))
                if label in {"future structured", "future operator confirmed", "future legacy"}:
                    after = await self.stored(rid)
                    self.assertEqual(parsed, dict(status=502, body={"detail": "result_validation_error"}))
                    self.assertEqual(read["body"]["status"], "processing_error")
                    self.assertIsNone(read["body"]["validated_revision"])
                    self.assertIsNone(read["body"]["parsed_data"])
                    self.assertEqual(after["row"]["processing_error"],
                                     {"code": "result_validation_error", "retryable": False,
                                      "stage": "validation", "paths": ["issue_description"]})
                    for key in ("issue_description", "field_sources"):
                        self.assertEqual(after["row"][key], before["row"][key])
                    self.assertEqual(assigned, dict(status=409, body={"detail": "request_not_ready"}))
                    self.assertIsNone(state["operation"])
                    self.assertFalse(state["attempts"])
                    self.assertFalse(any(row.get("violation_reason") == "no_candidates" for row in state["sla"]))
                    corrected = await self.call(rid, "patch", json={"issue_description": "Уточнение", "expected_revision": 1})
                    if label == "future operator confirmed":
                        self.assertEqual(corrected, dict(status=409, body={"detail": "operator_confirmed_conflict"}))
                        self.assertEqual(await self.stored(rid), after)
                        continue
                    self.assertEqual(corrected["status"], 200)
                    reparsed = await self.parse(rid)
                    self.assertEqual(reparsed["body"]["status"], "parsed")
                    self.assertEqual(reparsed["body"]["validated_revision"], 2)
                    observe("PR-02", variant=label + " correction", corrected=corrected, reparsed=reparsed)

        historic, ids, _ = await self.create(payload={"issue_description": "Сохранённое примечание"})
        self.assertEqual((await self.parse(historic))["body"]["validated_revision"], 1)
        async with self.sessions.begin() as db:
            row = await db.get(ServiceRequest, historic)
            row.field_sources = dict(row.field_sources) | {
                "issue_description": {"source": "structured", "revision": 2, "input_path": "issue_description"},
            }
        original = await self.stored(historic)
        projected = await self.call(historic)
        observed = await self.call(historic, "post", "/assign")
        observe("PR-02", variant="historical GET projection", committed=original, get=projected, claim=observed)
        self.assertIsNone(projected["body"]["validated_revision"])
        self.assertEqual(projected["body"]["blocking_reasons"],
                         [{"code": "untrusted_source", "paths": ["issue_description"]}])
        self.assertEqual(projected["body"]["issue_description"], "Сохранённое примечание")
        self.assertEqual(original, await self.stored(historic))
        self.assertEqual(observed, dict(status=409, body={"detail": "request_not_ready"}))
        self.assertIsNone((await self.committed(historic, ids))["operation"])

    async def test_pr03_pr05_reparse(self):
        city = "Учебноград-" + uuid.uuid4().hex[:8]
        rid, ids, _ = await self.create(payload=dict(raw_text=f"{TEXT} Синтетический прокол.", city=city),
                                        cities=(city,))
        first = await self.parse(rid, Provider(facts("issue_type", "flat_tire", "Синтетический прокол")))
        a = await self.stored(rid)
        patch_out = await self.call(rid, "patch", json={
            "raw_text": f"{TEXT} Синтетическое ДТП.", "city": city, "expected_revision": 1,
            "issue_description": None,
        })
        between = await self.call(rid)
        b = await self.stored(rid)
        second = await self.parse(rid, Provider(facts("issue_type", "accident", "Синтетическое ДТП")))
        c = await self.stored(rid)
        assigned = await self.call(rid, "post", "/assign")
        observe("PR-05", first=first, before=a, patch=patch_out, between=between, after_patch=b, second=second,
                final=c, assigned=assigned, committed=await self.committed(rid, ids))
        self.assertEqual(a["row"]["field_sources"]["issue_type"]["revision"], 1)
        self.assertIsNone(b["row"]["validated_revision"])
        self.assertIsNone(b["row"]["issue_type"])
        self.assertEqual(c["row"]["field_sources"]["issue_type"]["revision"], 2)
        self.assertEqual(c["row"]["field_sources"]["city"]["revision"], 1)
        self.assertTrue(c["row"]["field_sources"]["issue_description"]["cleared"])
        self.assertEqual(assigned["status"], 200)

        repeated, _, _ = await self.create(payload=dict(raw_text=f"{TEXT} Синтетический прокол."))
        await self.parse(repeated, Provider(facts("issue_type", "flat_tire", "Синтетический прокол")))
        repeated_patch = await self.call(repeated, "patch", json={
            "raw_text": f"{TEXT} Явное уточнение.", "issue_type": "flat_tire", "expected_revision": 1,
        })
        repeated_parse = await self.parse(repeated, Provider())
        kept = await self.stored(repeated)
        observe("PR-05", variant="same NLP value explicitly supplied", patch=repeated_patch,
                parsed=repeated_parse, checked=kept)
        self.assertEqual(kept["row"]["field_sources"]["issue_type"]["source"], "structured")
        self.assertEqual(kept["row"]["field_sources"]["issue_type"]["revision"], 2)

    async def test_pr06_stale_rest_response_after_cancel(self):
        for generation in (None, httpx.ReadError):
            with self.subTest(outcome=str(generation)):
                rid, _, _ = await self.create(payload={"raw_text": TEXT})
                started, release = asyncio.Event(), asyncio.Event()

                async def pause():
                    started.set()
                    await release.wait()

                provider = Provider(facts("issue_type", "battery", "Нужен эвакуатор"),
                                    generation=generation, barrier=pause)
                with provider.public():
                    task = asyncio.create_task(self.call(rid, "post", "/parse"))
                    try:
                        await asyncio.wait_for(started.wait(), 5)
                        active = await self.stored(rid)
                        attempted_revision = await self.call(rid, "patch", json={"raw_text": "Другой текст."})
                        cancelled = await self.call(rid, "delete")
                        before = await self.stored(rid)
                        release.set()
                        late = await asyncio.wait_for(task, 5)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                after = await self.stored(rid)
                observe("PR-06", variant="late failure" if generation else "late success",
                        active=active, patch=attempted_revision, cancelled=cancelled,
                        before_late=before, late=late, after_late=after)
                self.assertEqual(attempted_revision["status"], 409)
                self.assertEqual(late, dict(status=409, body={"detail": "attempt_not_current"}))
                self.assertEqual(before, after)

    async def test_dc04_dc05_public_dictionaries(self):
        for label, path, value in (
            ("service", "service_type", "учебная услуга"),
            ("issue", "issue_type", "учебная причина"),
            ("category", "vehicle_category", "учебная категория"),
            ("equipment", "equipment_requirements", ["учебное оборудование"]),
            ("alias", "equipment_requirements", ["подкатные тележки"]),
            ("conflicting conditions", "execution_conditions", {"wheels_locked": True, "access_restricted": False}),
        ):
            for mode in ("POST", "PATCH", "NLP"):
                with self.subTest(label=label, mode=mode):
                    payload = {"raw_text": TEXT}
                    if mode == "POST":
                        payload[path] = value
                    if mode == "NLP" and path != "execution_conditions":
                        payload[path] = None
                    rid, ids, created = await self.create(payload=payload)
                    patched = None
                    if mode == "PATCH":
                        patched = await self.call(rid, "patch", json={path: value})
                    provider = None
                    if mode == "NLP":
                        provider = Provider({path: {k: fact(v, "Колёса свободны") for k, v in value.items()}}
                                            if path == "execution_conditions" else facts(path, value, "Нужен эвакуатор"))
                    parsed = await self.parse(rid, provider)
                    read = await self.call(rid)
                    assigned = await self.call(rid, "post", "/assign")
                    observe("DC-05", variant=label, mode=mode, create=created, patch=patched, parsed=parsed,
                            get=read, assigned=assigned, checked=await self.stored(rid),
                            committed=await self.committed(rid, ids))
