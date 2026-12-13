"""Synthetic OAuth and chat responses for STAB-06F."""
from contextlib import contextmanager
import json
import time
from unittest.mock import patch

import httpx

from nlp_config import NLPSettings
from services.nlp_factory import create_nlp_adapter


SETTINGS = NLPSettings(_env_file=None, NLP_PROVIDER="gigachat", GIGACHAT_AUTH_KEY="synthetic_stab06f")
ERROR_MARKER = "SYNTHETIC_06F_PROVIDER_ERROR"


def observe(case, **data):
    print("STAB06F_OBSERVATION " + json.dumps(dict(case=case, **data), ensure_ascii=False, default=str), flush=True)


def fact(value, evidence):
    return {"value": value, "evidence": evidence}


def facts(path, value, quote):
    parent, dot, leaf = path.partition(".")
    return {parent: {leaf: fact(value, quote)} if dot else fact(value, quote)}


class Provider:
    def __init__(self, fields=None, *, content=None, oauth=None, generation=None, barrier=None):
        self.content = content if content is not None else json.dumps({"fields": fields or {}}, ensure_ascii=False)
        self.oauth = oauth
        self.generation = generation
        self.barrier = barrier
        self.events = []

    async def handle(self, request):
        if request.method != "POST":
            raise AssertionError("Unexpected method in synthetic transport")
        if request.url.path == "/api/v2/oauth":
            self.events.append(dict(path=request.url.path, body=request.content.decode(),
                                    basic=request.headers["authorization"].startswith("Basic "),
                                    rquid=bool(request.headers["rquid"])))
            return self.oauth if self.oauth is not None else httpx.Response(200, json={
                "access_token": "synthetic_access_stab06f", "expires_at": int(time.time()) + 600,
            })
        if request.url.path != "/v1/chat/completions":
            raise AssertionError("Unexpected endpoint in synthetic transport")
        self.events.append(dict(path=request.url.path, body=json.loads(request.content),
                                bearer=request.headers["authorization"].startswith("Bearer "),
                                timeout=request.extensions.get("timeout")))
        if self.barrier is not None:
            await self.barrier()
        if isinstance(self.generation, type) and issubclass(self.generation, httpx.TransportError):
            raise self.generation(ERROR_MARKER, request=request)
        if self.generation is not None:
            return self.generation
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"role": "assistant", "content": self.content},
        }]})

    def adapter(self, settings=SETTINGS):
        return create_nlp_adapter(settings, transport=httpx.MockTransport(self.handle))

    @contextmanager
    def public(self):
        with patch("routers.requests.settings", SETTINGS), patch(
            "services.request_extraction.create_nlp_adapter", side_effect=self.adapter
        ):
            yield

    @property
    def chat(self):
        return [event["body"] for event in self.events if event["path"] == "/v1/chat/completions"]
