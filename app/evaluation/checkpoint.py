"""Durable local progress for a single sequential external experiment."""

import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from evaluation.admission import ExternalError, json_sha256, read_json


CHECKPOINT = "checkpoint.json"
STATE_VERSION = 1
IDENTITY_FIELDS = (
    "implementation_version", "corpus_version", "corpus_sha256", "method_version", "method_sha256",
    "git_head", "source_sha256", "python_version", "provider_model", "provider_implementation",
    "provider_implementation_sha256", "provider_configuration", "prompt", "transport_schema_sha256",
    "admission_manifest_sha256", "preparation_sha256", "external_policy",
)


def identity(metadata):
    return json_sha256({**{name: metadata[name] for name in IDENTITY_FIELDS},
                        "split": metadata["run_parameters"]["split"]})


def atomic_text(path: Path, text: str):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_json(path, data):
    atomic_text(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def write_checkpoint(path, state):
    atomic_json(path, {**state, "state_sha256": json_sha256(state)})


@contextmanager
def locked_directory(path: Path, *, resume: bool):
    import fcntl

    if not resume:
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    with os.fdopen(os.open(path / ".checkpoint.lock", flags, 0o600), "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ExternalError("checkpoint_locked") from None
        yield


def read_checkpoint(directory):
    try:
        state, _ = read_json(directory / CHECKPOINT)
        if state.pop("state_sha256") != json_sha256(state):
            raise ExternalError("invalid_checkpoint")
        plan = state["case_ids"]
        entries = state["entries"]
        if (state["version"] != STATE_VERSION or not plan or len(plan) != len(set(plan))
                or not isinstance(entries, dict) or set(entries) - set(plan)
                or state["identity"] != identity(state["metadata"])
                or state["metadata"]["run_parameters"]["provider"] != "gigachat"
                or state["metadata"]["scope"]["included_case_ids"] != plan
                or set(state["readiness_case_ids"]) - set(plan)
                or type(state["max_calls"]) is not int or len(plan) > state["max_calls"]):
            raise ExternalError("invalid_checkpoint")
        for case_id, entry in entries.items():
            if entry["state"] == "started" and set(entry) == {"state"}:
                continue
            if (entry["state"] != "completed" or entry["row"]["case_id"] != case_id
                    or entry["row"]["split"] != state["metadata"]["run_parameters"]["split"]
                    or entry["row"]["input_kind"] != "provider"
                    or any(item["case_id"] != case_id for item in entry["review"])):
                raise ExternalError("invalid_checkpoint")
        return state
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        raise ExternalError("invalid_checkpoint") from None
