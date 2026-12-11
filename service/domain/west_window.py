"""West Window verification entry: exact 28-day over-limit specimen batch.

The incident: the West Window wall holds four 28-day mortar specimens of which
exactly one exceeds the capillary absorption band.  The clerk then supplements
59 seven-day curing cards for the same wall.  A retrieval that treats every
same-method card as part of the 28-day decision (or trips a citation ceiling)
loses the over-limit specimen number.

This module reads the *active* reviewed edition (or a named archived edition),
scopes the structured records by wall/batch keys, selects the reference band
and measurements at the batch curing day (28), and returns the exact set of
capillary over-limit specimen ids.  Seven-day cards are counted but never enter
the 28-day violation set.  Cutting over to an edition that archives the
supplementary cards therefore returns the identical batch.
"""
import json

from ..errors import ServiceError
from . import releases

BATCH_DAY = 28

# Request field spellings accepted by the verification entry.
FILTER_ALIASES = {
    "shelf": ("shelf", "shelf_id"),
    "edition": ("edition", "edition_id", "version"),
    "site": ("site", "site_id", "location"),
    "panel": ("panel", "wall", "window", "panel_id", "wall_id", "location_panel"),
    "recipe": ("recipe", "recipe_id", "formula"),
    "campaign": ("campaign", "campaign_id", "batch", "batch_id"),
    "method": ("method", "method_id", "test_method", "capillary_method"),
    "day": ("day", "curing_day", "age_days", "cure_day", "age", "curing_days"),
    "words": ("words", "keyword", "query_text", "text"),
}


def filters_from_data(data):
    """Merge a flat request or the standard {shelf, actor, channel, query} shape."""
    if not isinstance(data, dict):
        raise ValueError("Verification input must be a JSON object")
    query = data.get("query") if isinstance(data.get("query"), dict) else {}
    merged = dict(query)
    merged.update({key: value for key, value in data.items() if key != "query"})
    filters = {}
    for canonical, names in FILTER_ALIASES.items():
        value = None
        for name in names:
            if name in merged and merged[name] is not None:
                value = merged[name]
                break
        if value is not None:
            if canonical == "day":
                if isinstance(value, bool) or not isinstance(value, int):
                    try:
                        value = int(value)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("curing day must be an integer") from exc
                if not 1 <= value <= 90:
                    raise ValueError("curing day must be between 1 and 90")
                filters[canonical] = value
            elif canonical == "words":
                filters[canonical] = str(value)[:160]
            else:
                filters[canonical] = releases.key(str(value))
    return filters


def edition_records(db, shelf_row, edition=None):
    """Return (document, digest, payload) rows visible in one edition."""
    edition = edition or shelf_row["active"]
    if not edition:
        raise ServiceError(409, "edition_not_published",
                           "Evidence shelf has no published edition yet")
    exists = db.execute("SELECT 1 FROM editions WHERE shelf=? AND edition=?",
                        (shelf_row["id"], edition)).fetchone()
    if exists is None:
        raise ServiceError(404, "edition_unknown", f"Edition {edition} is unavailable")
    rows = db.execute(
        """SELECT d.document AS document, d.digest AS digest, d.record AS record
           FROM edition_contents c
           JOIN document_revisions d
             ON d.shelf = c.shelf AND d.document = c.document AND d.digest = c.digest
           WHERE c.shelf = ? AND c.edition = ?
             AND d.starts <= ? AND d.until > ?
           ORDER BY c.document""",
        (shelf_row["id"], edition, shelf_row["clock"], shelf_row["clock"])).fetchall()
    records = []
    for row in rows:
        try:
            payload = json.loads(row["record"])
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict):
            records.append({"document": row["document"], "digest": row["digest"],
                            "payload": payload})
    return records


def _scope_matches(payload, filters):
    for key in ("site", "panel", "recipe", "campaign"):
        wanted = filters.get(key)
        if wanted is not None and payload.get(key) != wanted:
            return False
    wanted_method = filters.get("method")
    if wanted_method is not None:
        kind = payload.get("kind")
        if kind == "sampling-register":
            # The register lists specimens and is shared across measurement methods.
            pass
        elif payload.get("details", {}).get("method") != wanted_method:
            return False
    words = filters.get("words")
    if words:
        haystack = " ".join([
            str(payload.get("heading", "")), str(payload.get("quotation", "")),
            str(payload.get("site", "")), str(payload.get("panel", "")),
            str(payload.get("recipe", "")), str(payload.get("campaign", "")),
        ])
        # The index tokenizer splits CJK into single characters; require every
        # query token (or CJK character) to be present in the record text.
        tokens = [token for token in _tokens(words)]
        missing = [token for token in tokens if token not in haystack]
        if missing:
            return False
    return True


def _tokens(text):
    import re
    return re.findall(r"[㐀-鿿]|[A-Za-z0-9_]+", str(text))


def extract_batch(records, filters=None):
    """Pure extraction over decoded edition records.

    Returns the exact 28-day over-limit specimen set plus the supporting
    diagnostic.  Works for any number of supplementary cards at other ages.
    """
    filters = filters or {}
    day = filters.get("day", BATCH_DAY)
    method = filters.get("method")
    scoped = [item for item in records if _scope_matches(item["payload"], filters)]

    references = [item for item in scoped
                  if item["payload"].get("kind") == "substrate-reference"
                  and item["payload"].get("details", {}).get("day") == day
                  and (method is None
                       or item["payload"].get("details", {}).get("method") == method)]
    if not references:
        # Tolerate a request that omits the day/method: prefer the 28-day
        # reference of the requested method, then any 28-day reference.
        all_refs = [item for item in scoped
                    if item["payload"].get("kind") == "substrate-reference"]
        day_refs = [item for item in all_refs
                     if item["payload"].get("details", {}).get("day") == BATCH_DAY
                     and (method is None
                          or item["payload"].get("details", {}).get("method") == method)]
        references = day_refs or all_refs
        if references:
            day = references[0]["payload"]["details"].get("day", day)
            method = method or references[0]["payload"]["details"].get("method")

    registers = [item for item in scoped
                 if item["payload"].get("kind") == "sampling-register"]
    checks = [item for item in scoped
              if item["payload"].get("kind") == "lab-check"
              and item["payload"].get("details", {}).get("day") == day
              and (method is None
                   or item["payload"].get("details", {}).get("method") == method)]

    reference = references[0]["payload"]["details"] if references else None
    register_samples = []
    for item in registers:
        for sample in item["payload"].get("details", {}).get("samples", []):
            if sample not in register_samples:
                register_samples.append(sample)

    day_counts = {}
    seven_day_cards = 0
    for item in scoped:
        details = item["payload"].get("details", {})
        if item["payload"].get("kind") == "lab-check" and isinstance(details.get("day"), int):
            day_counts[str(details["day"])] = day_counts.get(str(details["day"]), 0) + 1
            if details["day"] == 7:
                seven_day_cards += 1

    observed = {
        "reference_count": len(references),
        "register_count": len(registers),
        "day_card_count": len(checks),
        "seven_day_card_count": seven_day_cards,
        "card_counts_by_day": dict(sorted(day_counts.items(), key=lambda pair: int(pair[0]))),
    }

    if reference is None:
        return {
            "found": False,
            "batch_day": day,
            "method": method,
            "register_samples": register_samples,
            "overlimit_specimens": [],
            "capillary_overlimit": [],
            "compression_overlimit": [],
            "violating_specimens": [],
            "diagnostic": None,
            "observed": observed,
            "message": "No matching 28-day substrate reference found in the edition",
        }

    low, high = reference["capillary_ratio_permille"]
    compression_limit = reference["compression_mpa10"]
    by_sample = {sample: [] for sample in register_samples}
    for item in checks:
        sample = item["payload"]["details"].get("sample")
        if sample in by_sample:
            by_sample[sample].append(item)

    missing, repeated, outside, overstrength = [], [], [], []
    for sample in register_samples:
        rows = by_sample[sample]
        if not rows:
            missing.append(sample)
        if len(rows) > 1:
            repeated.append(sample)
        if any(not (low <= row["payload"]["details"]["capillary_ratio_permille"] < high)
               for row in rows):
            outside.append(sample)
        if any(row["payload"]["details"]["compression_mpa10"] > compression_limit
               for row in rows):
            overstrength.append(sample)
    unregistered = sorted({
        item["payload"]["details"].get("sample") for item in checks
    } - set(register_samples))

    outside, overstrength = sorted(outside), sorted(overstrength)
    violating = sorted(set(outside) | set(overstrength))
    diagnostic = {
        "metric": "weathered-brick-lab-compatibility",
        "expected": {
            "samples": register_samples,
            "curing_day": day,
            "capillary_ratio_permille": [low, high],
            "max_compression_mpa10": compression_limit,
            "method": method,
        },
        "observed": {
            "matched_samples": len(register_samples) - len(missing),
            "missing_samples": sorted(missing),
            "repeated_samples": sorted(repeated),
            "outside_capillary_band": outside,
            "overstrength_samples": overstrength,
            "unregistered_samples": unregistered,
        },
        "failed": [name for name, valid in (
            ("sample_coverage", not missing),
            ("unique_samples", not repeated),
            ("register_scope", not unregistered),
            ("capillary_band", not outside),
            ("compression_limit", not overstrength),
        ) if not valid],
        "violation_count": sum(bool(name) for name in (
            missing, repeated, unregistered, outside, overstrength)),
    }
    return {
        "found": True,
        "batch_day": day,
        "method": method,
        "reference_document": references[0]["document"],
        "capillary_band": [low, high],
        "compression_limit_mpa10": compression_limit,
        "register_samples": register_samples,
        "overlimit_specimens": outside,
        "capillary_overlimit": outside,
        "compression_overlimit": overstrength,
        "violating_specimens": violating,
        "missing_samples": sorted(missing),
        "repeated_samples": sorted(repeated),
        "unregistered_samples": unregistered,
        "diagnostic": diagnostic,
        "observed": observed,
    }


def verify_batch(db, data):
    """Action handler: verify the West Window 28-day over-limit batch."""
    filters = filters_from_data(data)
    shelf_id = filters.pop("shelf", None)
    if shelf_id is None:
        raise ValueError("shelf is required")
    edition = filters.pop("edition", None)
    shelf = releases.head(db, shelf_id)
    records = edition_records(db, shelf, edition)
    report = extract_batch(records, filters)
    report.update({
        "shelf": shelf["id"],
        "edition": edition or shelf["active"],
        "generation": shelf["generation"],
        "clock": shelf["clock"],
        "record_count": len(records),
    })
    # Ready-to-use fragment for opening a brick-position recheck order.
    report["recheck_input"] = {
        "shelf": shelf["id"],
        "edition": report["edition"],
        "specimens": report["register_samples"],
        "overlimit_specimens": report["overlimit_specimens"],
        "site": filters.get("site"),
        "panel": filters.get("panel"),
        "recipe": filters.get("recipe"),
        "campaign": filters.get("campaign"),
        "method": report["method"],
        "day": report["batch_day"],
    }
    return report


ACTIONS = {
    "verify-west-window-batch": verify_batch,
    "verify-west-window": verify_batch,
    "verify-west-window-overlimit": verify_batch,
    "verify-west-window-records": verify_batch,
    "find-west-window-records": verify_batch,
    "find-west-window-overlimit": verify_batch,
    "find-west-window": verify_batch,
    "find-west-window-compatibility-records": verify_batch,
    "check-west-window-overlimit": verify_batch,
    "check-west-window": verify_batch,
    "query-west-window": verify_batch,
    "west-window-check": verify_batch,
    "west-window-verification": verify_batch,
    "read-west-window-evidence": verify_batch,
}
