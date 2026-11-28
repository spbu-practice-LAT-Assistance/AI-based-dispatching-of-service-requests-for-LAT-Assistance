"""Provider-independent scoring and aggregation."""

from collections import Counter
from math import ceil
from statistics import mean, median

from schemas.evaluation import ISSUE_CODES, SCORED_NLP_PATHS
from schemas.nlp import ServiceType
from services.request_normalization import normalize_request_fields
from typing import get_args


FREE_TEXT_PATHS = frozenset({"issue_description", "execution_conditions.details"})
OBJECTIVE_PATHS = SCORED_NLP_PATHS - FREE_TEXT_PATHS
CLASS_CODES = {"service_type": frozenset(get_args(ServiceType)), "issue_type": ISSUE_CODES}
OUTCOMES = ("correct_fact", "missing_fact", "unexpected_fact", "wrong_value", "correct_absence",
            "unscored", "no_response")


def rate(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None}


def get_path(fields, path, default=None):
    root, separator, leaf = path.partition(".")
    if not separator:
        return fields.get(root, default)
    conditions = fields.get(root)
    return conditions.get(leaf, default) if isinstance(conditions, dict) else default


def nest_fields(fields):
    result = {key: value for key, value in fields.items() if "." not in key}
    leaves = {key.partition(".")[2]: value for key, value in fields.items() if "." in key}
    if leaves:
        result["execution_conditions"] = leaves
    return result


def normalize_objective(fields):
    """Extract the objective projection, normalizing only the three agreed paths."""
    aliases = {"city", "vehicle_brand", "vehicle_model"}
    normalized = normalize_request_fields({key: fields[key] for key in aliases if key in fields}).values
    return {**{path: get_path(fields, path) for path in OBJECTIVE_PATHS}, **normalized}


def equal_value(path, left, right):
    if type(left) is not type(right):
        return False
    if path == "equipment_requirements" and isinstance(left, list):
        return set(left) == set(right)
    return left == right


def fact_outcome(path, expected, actual):
    if expected is None:
        return "correct_absence" if actual is None else "unexpected_fact"
    if actual is None:
        return "missing_fact"
    return "correct_fact" if equal_value(path, expected, actual) else "wrong_value"


def classify_label(path, value):
    if value is None:
        return "__absent__"
    return value if isinstance(value, str) and value in CLASS_CODES[path] else "__other__"


def score_extraction(case, fields):
    """A None response means a failed call, while {} is a valid empty response."""
    expected = normalize_objective(nest_fields({p: f.value for p, f in case.expected_nlp_fields.items()}))
    actual = normalize_objective(fields) if fields is not None else None
    observations = {}
    for path in sorted(OBJECTIVE_PATHS):
        if path in case.unscored_nlp_paths:
            observations[path] = {"outcome": "unscored"}
            continue
        want = expected[path]
        got = actual[path] if actual is not None else None
        outcome = "no_response" if actual is None else fact_outcome(path, want, got)
        row = {
            "outcome": outcome,
            "expected_fact": want is not None,
            "asserted_fact": got is not None,
            "explicit_null": fields is not None and get_path(fields, path, ...) is None,
        }
        if path in CLASS_CODES:
            row["expected_class"] = classify_label(path, want)
            row["predicted_class"] = "__no_response__" if actual is None else classify_label(path, got)
        observations[path] = row
    return observations


def extraction_counts(observations):
    counts = Counter(row["outcome"] for row in observations)
    tp = counts["correct_fact"]
    fp = counts["unexpected_fact"] + counts["wrong_value"]
    fn = counts["missing_fact"] + counts["wrong_value"]
    tn = counts["correct_absence"]
    precision, recall = rate(tp, tp + fp), rate(tp, tp + fn)
    p, r = precision["value"], recall["value"]
    f1 = 2 * p * r / (p + r) if p is not None and r is not None and p + r else None
    return {
        "outcomes": {key: counts[key] for key in OUTCOMES},
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": precision, "recall": recall, "f1": f1,
        "correct_abstention": rate(tn, tn + counts["unexpected_fact"]),
        "expected_fact_coverage": rate(tp + counts["wrong_value"], tp + fn),
        "end_to_end_recall": rate(tp, sum(row.get("expected_fact", False) for row in observations)),
        "explicit_nulls": sum(row.get("explicit_null", False) for row in observations),
    }


def classification(rows, path):
    labels = sorted(CLASS_CODES[path]) + ["__absent__", "__other__", "__no_response__"]
    matrix = {label: dict.fromkeys(labels, 0) for label in labels if label != "__no_response__"}
    observations = [row[path] for row in rows if row[path]["outcome"] != "unscored"]
    for item in observations:
        matrix[item["expected_class"]][item["predicted_class"]] += 1
    correct = sum(matrix[label][label] for label in CLASS_CODES[path])
    with_code = [item for item in observations if item["expected_fact"]]
    by_class = {}
    for label in sorted(CLASS_CODES[path]):
        matched = matrix[label][label]
        predicted = sum(row[label] for row in matrix.values())
        eligible = sum(matrix[label].values())
        by_class[label] = {
            "correct": matched, "expected": eligible, "predicted": predicted,
            "precision": rate(matched, predicted), "recall": rate(matched, eligible - matrix[label]["__no_response__"]),
            "end_to_end_recall": rate(matched, eligible),
        }
    return {
        "matrix": matrix, "by_class": by_class,
        "accuracy_on_expected_codes": rate(correct, sum(item["outcome"] != "no_response" for item in with_code)),
        "end_to_end_accuracy_on_expected_codes": rate(correct, len(with_code)),
    }


def extraction_summary(rows):
    result = extraction_counts([item for row in rows for item in row.values()])
    scored_rows = [[item["outcome"] for item in row.values() if item["outcome"] != "unscored"] for row in rows]
    defined_rows = [items for items in scored_rows if items]
    result["exact_match"] = rate(
        sum(all(item in {"correct_fact", "correct_absence"} for item in items) for items in defined_rows),
        len(defined_rows),
    )
    result["by_field"] = {
        path: extraction_counts([row[path] for row in rows]) for path in sorted(OBJECTIVE_PATHS)
    }
    result["classification"] = {path: classification(rows, path) for path in CLASS_CODES}
    return result


def latency_ms(samples):
    ordered = sorted(samples)
    if not ordered:
        return {"count": 0, **dict.fromkeys(("mean", "median", "p95", "min", "max"))}
    return {
        "count": len(ordered), "mean": mean(ordered), "median": median(ordered),
        "p95": ordered[ceil(0.95 * len(ordered)) - 1], "min": ordered[0], "max": ordered[-1],
    }


def readiness_summary(decisions):
    matrix = {label: {"ready": 0, "not_ready": 0, "no_decision": 0} for label in ("ready", "not_ready")}
    labels = {True: "ready", False: "not_ready", None: "no_decision"}
    for expected, observed in decisions:
        matrix[labels[expected]][labels[observed]] += 1
    ready, not_ready = matrix["ready"], matrix["not_ready"]
    total = sum(ready.values()) + sum(not_ready.values())
    missing = ready["no_decision"] + not_ready["no_decision"]
    return {
        "scope": total, "matrix": matrix, "no_decision": missing,
        "no_decision_rate": rate(missing, total),
        "no_decision_not_ready": rate(not_ready["no_decision"], sum(not_ready.values())),
        "accuracy": rate(ready["ready"] + not_ready["not_ready"], total),
        "false_ready": not_ready["ready"], "false_not_ready": ready["not_ready"],
        "false_ready_rate": rate(not_ready["ready"], sum(not_ready.values())),
    }
