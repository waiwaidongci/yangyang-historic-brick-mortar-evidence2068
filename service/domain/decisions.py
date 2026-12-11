"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def _bounded_citations(decision, distinct):
    """Keep the decision's batch complete when the wall holds many cards.

    The citation list is bounded for proof handling, but a wall supplemented
    with dozens of cards at another curing age must not erase the 28-day batch
    that the compatibility decision is about.  When the bound is exceeded the
    decision-relevant batch (reference, register and same-curing-day checks)
    is returned first and alone when it fits; otherwise the priority ordering
    fills the bound.
    """
    if len(distinct) <= 64:
        return list(distinct.values())
    expected_day = (decision.get("diagnostic") or {}).get("expected", {}).get("curing_day")

    def batch_class(row):
        payload = row["payload"]
        kind = payload["kind"]
        if kind in ("substrate-reference", "sampling-register"):
            return 0
        if kind == "lab-check" and payload["details"].get("day") == expected_day:
            return 1
        return 2

    rows = list(distinct.values())
    batch = [row for row in rows if batch_class(row) <= 1]
    if batch and len(batch) <= 64:
        return batch
    ordered = sorted(rows, key=lambda row: (batch_class(row),))
    # Stable sort preserves the original ranking inside each priority class.
    return ordered[:64]


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    references = _bounded_citations(decision, distinct)
    if decision["issuable"] and not references:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, references


def union_spans(spans):
    """Coalesce ordered, half-open intervals for observed coverage and gap checks."""
    merged = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return merged


def span_length(spans):
    return sum(right - left for left, right in spans)


def intersection(first, second):
    left, right = max(first[0], second[0]), min(first[1], second[1])
    return [left, right] if left < right else None


def diagnosis(metric, expected, observed, checks):
    return {"metric": metric, "expected": expected, "observed": observed,
            "failed": [name for name, valid in checks if not valid],
            "violation_count": sum(not valid for _, valid in checks)}

CHANNELS = ("conservation-desk", "specification-review")
KINDS = ("substrate-reference", "lab-check", "sampling-register")
METHODS = ("capillary-scale-a", "capillary-scale-b")


def validate(raw):
    base = common_record(raw, ("site", "panel", "recipe", "campaign", "kind", "details"))
    kind, detail = choice(raw["kind"], KINDS), raw["details"]
    if kind == "substrate-reference":
        releases.fields(detail, ("day", "method", "capillary_ratio_permille", "compression_mpa10"))
        value = {"day": releases.integer(detail["day"], 1, 90), "method": choice(detail["method"], METHODS),
                 "capillary_ratio_permille": interval(detail["capillary_ratio_permille"], 1, 4001),
                 "compression_mpa10": releases.integer(detail["compression_mpa10"], 1, 400)}
    elif kind == "sampling-register":
        releases.fields(detail, ("samples",))
        value = {"samples": keys(detail["samples"], minimum=2)}
    else:
        releases.fields(detail, ("sample", "day", "method", "capillary_ratio_permille", "compression_mpa10"))
        value = {"sample": releases.key(detail["sample"]), "day": releases.integer(detail["day"], 1, 90),
                 "method": choice(detail["method"], METHODS),
                 "capillary_ratio_permille": releases.integer(detail["capillary_ratio_permille"], 1, 4000),
                 "compression_mpa10": releases.integer(detail["compression_mpa10"], 1, 400)}
    return base | {name: releases.key(raw[name]) for name in ("site", "panel", "recipe", "campaign")} | {"kind": kind, "details": value}


def query(raw):
    base = common_query(raw, ("site", "panel", "recipe", "campaign", "method"))
    return base | {name: releases.key(raw[name]) for name in ("site", "panel", "recipe", "campaign")} | {"method": choice(raw["method"], METHODS)}


def search_fields(record):
    detail = record["details"]
    return [(record["site"], 4), (record["panel"], 6), (record["recipe"], 5), (record["campaign"], 4),
            (" ".join(detail.get("samples", [])), 2), (detail.get("method", ""), 3)]


def relevance(question, row, clock):
    if any(question[name] != row[name] for name in ("site", "panel", "recipe", "campaign")):
        return None
    if row["kind"] != "sampling-register" and row["details"]["method"] != question["method"]:
        return None
    return 5 if row["kind"] == "substrate-reference" else 3


def narrow(scored):
    return scored


def _analyze(reference, register, observations):
    expected = {"samples": register["samples"], "curing_day": reference["day"],
                "capillary_ratio_permille": reference["capillary_ratio_permille"],
                "max_compression_mpa10": reference["compression_mpa10"]}
    left, right = reference["capillary_ratio_permille"]
    matching_day = [row for row in observations if row["day"] == reference["day"]]
    by_sample = {sample: [row for row in matching_day if row["sample"] == sample] for sample in register["samples"]}
    absent = sorted(sample for sample, rows in by_sample.items() if not rows)
    repeated = sorted(sample for sample, rows in by_sample.items() if len(rows) > 1)
    outside = sorted(sample for sample, rows in by_sample.items() if any(
        not left <= row["capillary_ratio_permille"] < right for row in rows))
    overstrength = sorted(sample for sample, rows in by_sample.items() if any(
        row["compression_mpa10"] > reference["compression_mpa10"] for row in rows))
    unregistered = sorted({row["sample"] for row in matching_day} - by_sample.keys())
    observed = {"matched_samples": len(by_sample) - len(absent), "missing_samples": absent, "repeated_samples": repeated,
                "outside_capillary_band": outside, "overstrength_samples": overstrength, "unregistered_samples": unregistered}
    return diagnosis("weathered-brick-lab-compatibility", expected, observed, [
        ("sample_coverage", not absent), ("unique_samples", not repeated), ("register_scope", not unregistered),
        ("capillary_band", not outside), ("compression_limit", not overstrength),
    ])


def decide(question, ranked, reader, channel, hidden, clock):
    if hidden or channel not in CHANNELS or not ranked:
        return unverified()
    groups = {kind: [] for kind in KINDS}
    for _, row in ranked:
        groups[row["payload"]["kind"]].append(row)
    reference, register = groups["substrate-reference"], groups["sampling-register"]
    rows = groups["lab-check"]
    all_rows = reference + register + rows
    if len(reference) != 1 or len(register) != 1:
        return result("trial_reference_incomplete", False), all_rows
    base = reference[0]["payload"]["details"]
    specs = register[0]["payload"]["details"]
    measurements = [row["payload"]["details"] for row in rows]
    report = _analyze(base, specs, measurements)
    if report["failed"]:
        return result("mortar_compatibility_review", False, diagnostic=report), all_rows
    return result("mortar_evidence_ready", True, panel=question["panel"], recipe=question["recipe"],
                  curing_day=base["day"], method=question["method"], diagnostic=report), all_rows
