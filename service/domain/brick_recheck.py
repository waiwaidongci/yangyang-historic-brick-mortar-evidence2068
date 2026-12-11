"""Brick-position re-inspection orders for the West Window verification flow.

The verified 28-day batch tells us *which specimens* exceed the absorption
limit.  The remaining question is which brick each over-limit specimen was
taken from.  This module turns that question into a persisted recheck order:

* ``uncover`` task -- lifting a marker on one brick immediately reveals the
  specimen number taken there; exactly one original mortar joint is damaged.
* ``film`` task -- requesting one archive roll (a pre-listed group of bricks)
  costs one night and the reply only says whether the group contains any
  over-limit brick (a boolean).

Registration may constrain the specimen<->brick correspondence.  Every complete
bijection consistent with the registration is an equally likely world.  The
planner enumerates those worlds, builds adaptive decision trees, keeps the
Pareto frontier of ``(worst-case damaged joints, expected nights)`` and selects
a deterministic guaranteed strategy.  When no strategy fits the foreman's
``max_uncovers`` / ``max_nights`` caps the order is refused (no wall work).

Orders/tasks/claims/replies live in SQLite so concurrent claims collapse to a
single task, retries never double-charge, and a restart reconstructs spent
joints/nights and the task still awaiting its reply.
"""
from fractions import Fraction
import json
import secrets
import sqlite3
import unicodedata
from itertools import product

from ..codec import encode, payload_hash
from ..errors import ServiceError

ID_MAX = 64
BUDGET_MAX = 64


# ---------------------------------------------------------------------------
# Tolerant input normalization (the service exposes one stable contract and a
# set of action aliases; field spellings from the operator entry are accepted
# wherever they unambiguously name the same concept).
# ---------------------------------------------------------------------------

def pick(data, *names, default=None):
    """Return the first present non-null field, trying exact then folded keys."""
    if not isinstance(data, dict):
        return default
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    folded = {str(key).casefold(): value for key, value in data.items()}
    for name in names:
        key = name.casefold()
        if key in folded and folded[key] is not None:
            return folded[key]
    return default


def as_id(value, what="identifier"):
    if isinstance(value, bool):
        raise ValueError(f"Invalid {what}")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError(f"Expected a string identifier for {what}")
    value = unicodedata.normalize("NFC", value).strip()
    if not value or len(value) > ID_MAX or any(
            unicodedata.category(char) in {"Cc", "Cs"} for char in value):
        raise ValueError(f"Invalid {what}: {value!r}")
    return value


def as_int(value, what, lower=0, upper=BUDGET_MAX):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} must be an integer")
    if not lower <= value <= upper:
        raise ValueError(f"{what} must be between {lower} and {upper}")
    return value


def id_list(value, what="identifier"):
    """Normalize a list of identifiers; also accept comma/space separated text."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = [part for chunk in value.replace("，", ",").replace("；", ";").replace(";", ",").split(",")
                 for part in chunk.split()]
        return [as_id(part, what) for part in parts if part]
    if isinstance(value, (list, tuple)):
        result = []
        for item in value:
            if isinstance(item, (list, tuple)):
                result.extend(id_list(item, what))
            else:
                result.append(as_id(item, what))
        return result
    raise ValueError(f"{what} must be a list of identifiers")


def _dedupe(items):
    seen, result = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _budget_pair(data):
    limits = pick(data, "limits", "budget", "constraints", "caps", "quota")
    source = limits if isinstance(limits, dict) else data
    uncover = pick(source, "max_uncovers", "max_uncover", "max_uncoverings",
                   "max_joint_openings", "max_openings", "max_damage",
                   "max_joints", "joint_budget", "uncover_limit", "max_揭")
    nights = pick(source, "max_nights", "max_night", "max_wait_nights",
                  "max_wait", "nights_budget", "night_budget", "max_waits",
                  "night_limit", "max_等")
    if uncover is None or nights is None:
        raise ValueError("Provide max_uncovers (maximum brick uncoverings) and "
                         "max_nights (maximum archive nights)")
    return as_int(uncover, "max_uncovers"), as_int(nights, "max_nights")


def normalize_allowed(raw, specimens, bricks):
    """Map every specimen to the brick ids it may have come from."""
    brick_set = set(bricks)
    specimen_set = set(specimens)
    result = {specimen: list(bricks) for specimen in specimens}
    if raw is None:
        return result

    entries = []  # (specimen_id, [brick_id, ...])
    if isinstance(raw, dict):
        raw_keys = [as_id(key, "registration key") for key in raw.keys()]
        brick_like = sum(key in brick_set for key in raw_keys)
        specimen_like = sum(key in specimen_set for key in raw_keys)
        invert = brick_like > specimen_like and brick_like > 0 and specimen_like == 0
        for key, value in raw.items():
            key = as_id(key, "registration key")
            ids = id_list(value, "brick position")
            if invert:
                # {brick: [specimens that may be at it]} -> invert later
                for specimen in ids:
                    if specimen not in specimen_set:
                        raise ValueError(f"Registration mentions unknown specimen {specimen!r}")
                    entries.append((specimen, [key]))
            else:
                if key not in specimen_set:
                    raise ValueError(f"Registration mentions unknown specimen {key!r}")
                entries.append((key, ids))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                specimen = as_id(pick(item, "specimen", "specimen_id", "sample", "id", "name"),
                                 "specimen")
                positions = pick(item, "bricks", "brick_positions", "positions",
                                  "possible_bricks", "candidates", "allowed")
                entries.append((specimen, id_list(positions, "brick position")))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                entries.append((as_id(item[0], "specimen"), id_list(item[1], "brick position")))
            else:
                raise ValueError("Registration entries must be {specimen, bricks} objects")
    else:
        raise ValueError("allowed must be an object keyed by specimen or a list of entries")

    for specimen, positions in entries:
        if specimen not in result:
            raise ValueError(f"Registration mentions unknown specimen {specimen!r}")
        positions = _dedupe(positions)
        if not positions:
            raise ValueError(f"Specimen {specimen} must allow at least one brick")
        unknown = [position for position in positions if position not in brick_set]
        if unknown:
            raise ValueError(f"Specimen {specimen} lists unknown brick(s): {unknown}")
        result[specimen] = positions
    return result


def _preset_films(name, bricks):
    name = str(name or "").casefold().replace("_", "-").replace(" ", "-")
    singles = [[brick] for brick in bricks]
    pairs = [[bricks[i], bricks[j]] for i in range(len(bricks)) for j in range(i + 1, len(bricks))]
    if name in {"singles-and-pairs", "single-and-pairs", "singletons-and-pairs",
                "all-singles-and-pairs", "single-pair", "single-and-pair"}:
        return singles + pairs
    if name in {"pairs", "all-pairs", "pair-groups", "two-bricks"}:
        return pairs
    if name in {"singles", "single", "all-singles", "single-bricks"}:
        return singles
    return singles


def normalize_films(raw, bricks, catalog_name=None):
    """Return deduplicated film catalog as [{id, bricks:[...]}]."""
    if raw is None:
        groups = [{"id": None, "bricks": group}
                  for group in _preset_films(catalog_name, bricks)]
    elif isinstance(raw, dict):
        groups = normalize_films(pick(raw, "groups", "films", "rolls", "catalog"),
                                bricks, catalog_name)
        return groups
    elif isinstance(raw, list):
        groups = []
        for item in raw:
            label = None
            if isinstance(item, dict):
                label = pick(item, "id", "roll_id", "film_id", "name", "roll")
                group = pick(item, "bricks", "positions", "group", "ids", "shots", "brick_group")
                label = as_id(label, "film id") if label is not None else None
            else:
                group = item
            ids = _dedupe(id_list(group, "film group"))
            if not ids:
                raise ValueError("Each film roll must photograph a non-empty brick group")
            unknown = [bid for bid in ids if bid not in bricks]
            if unknown:
                raise ValueError(f"Film group lists unknown brick(s): {unknown}")
            groups.append({"id": label, "bricks": ids})
    else:
        raise ValueError("films must be a list of brick groups")

    canonical_order = {bid: index for index, bid in enumerate(bricks)}
    deduped, seen = [], set()
    for index, group in enumerate(groups):
        ordered = sorted(group["bricks"], key=lambda bid: canonical_order[bid])
        key = tuple(ordered)
        if key in seen:
            continue
        seen.add(key)
        label = group.get("id") or f"film-{index + 1}"
        deduped.append({"id": as_id(label, "film id"), "bricks": ordered, "key": key})
    if not deduped:
        raise ValueError("The archive has no usable film rolls")
    return deduped


def normalize_selection(value):
    text = str(value or "damage-first").casefold().replace("_", "-").replace(" ", "-")
    if "night" in text or "foreman" in text or "average" in text or "mean" in text:
        return "nights-first"
    return "damage-first"


def normalize_spec(data):
    if not isinstance(data, dict):
        raise ValueError("Recheck order input must be a JSON object")
    order_id = pick(data, "order_id", "order_no", "order", "recheck_order_id",
                    "recheck_id", "ticket", "单号", "id")
    order_id = as_id(order_id, "order id") if order_id is not None else None
    actor = as_id(pick(data, "actor", "foreman", "operator", "commander", default="foreman"),
                  "actor")
    bricks = _dedupe(id_list(pick(data, "bricks", "brick_positions", "positions",
                                  "brick_ids", "brick", "砖位"), "brick position"))
    specimens = _dedupe(id_list(pick(data, "specimens", "specimen_ids", "samples",
                                     "registered_samples", "specimen", "试件"), "specimen"))
    overlimit = _dedupe(id_list(pick(data, "overlimit", "overlimit_specimens",
                                      "over_limit_specimens", "exceeding_specimens",
                                      "violating_specimens", "bad_specimens",
                                      "over_limit", "超限试件"), "over-limit specimen"))
    max_uncovers, max_nights = _budget_pair(data)
    allowed = normalize_allowed(pick(data, "allowed", "possible", "possible_positions",
                                     "candidates", "registration", "mapping_hints",
                                     "allowed_positions", "may_be_at"), specimens, bricks)
    catalog_name = pick(data, "film_catalog", "catalog", "catalog_name", "roll_catalog")
    films = normalize_films(pick(data, "films", "film_rolls", "rolls", "film_groups",
                                  "film_catalog_groups", "底片"), bricks, catalog_name)
    selection = normalize_selection(pick(data, "selection", "objective", "strategy",
                                         "preference", "selector", "choice", "mode",
                                         "optimize", "criterion", "查法", "选法"))
    return {
        "order_id": order_id,
        "actor": actor,
        "bricks": bricks,
        "specimens": specimens,
        "overlimit": overlimit,
        "max_uncovers": max_uncovers,
        "max_nights": max_nights,
        "allowed": allowed,
        "films": [{key: value for key, value in film.items() if key != "key"} for film in films],
        "selection": selection,
    }


# ---------------------------------------------------------------------------
# Exact planning over uniform complete correspondences.
# ---------------------------------------------------------------------------

def enumerate_worlds(spec):
    """All bijections specimen index -> brick index allowed by registration."""
    specimens, bricks = spec["specimens"], spec["bricks"]
    if len(specimens) != len(bricks):
        raise ValueError("Each specimen maps to one brick and each brick holds "
                         "exactly one specimen: counts must match")
    brick_index = {bid: i for i, bid in enumerate(bricks)}
    allowed = [[brick_index[bid] for bid in spec["allowed"][sid]] for sid in specimens]
    worlds, current, used = [], [-1] * len(specimens), [False] * len(bricks)

    def assign(specimen):
        if specimen == len(specimens):
            worlds.append(tuple(current))
            return
        for brick in allowed[specimen]:
            if not used[brick]:
                used[brick] = True
                current[specimen] = brick
                assign(specimen + 1)
                used[brick] = False

    assign(0)
    return worlds


def over_brick_sets(belief, over_index):
    return {frozenset(world[specimen] for specimen in over_index) for world in belief}


def _tree_first_task(tree):
    if tree["kind"] == "leaf":
        return {"kind": "complete", "bricks": tree["bricks"]}
    if tree["kind"] == "uncover":
        return {"kind": "uncover", "brick": tree["brick"]}
    return {"kind": "film", "group": tree["group"]}


def _tree_key(tree):
    return encode(tree)


def pareto_prune(options):
    """Keep nondominated (worst-case joints D, expected nights E) options."""
    ordered = sorted(options, key=lambda option: (option["D"], option["E"],
                                                  _tree_key(option["tree"])))
    kept, best_expected = [], None
    for option in ordered:
        if best_expected is None or option["E"] < best_expected:
            kept.append(option)
            best_expected = option["E"]
    return kept


def plan_recheck(spec):
    """Return the selected strategy tree plus the full Pareto frontier."""
    bricks, specimens = spec["bricks"], spec["specimens"]
    brick_index = {bid: i for i, bid in enumerate(bricks)}
    specimen_index = {sid: i for i, sid in enumerate(specimens)}
    over_index = [specimen_index[sid] for sid in spec["overlimit"]]
    worlds = tuple(enumerate_worlds(spec))
    if not worlds:
        raise ValueError("The registration allows no complete specimen-brick correspondence")
    root_belief = frozenset(worlds)
    film_groups = [tuple(brick_index[bid] for bid in film["bricks"]) for film in spec["films"]]
    memo = {}

    def solve(belief, budget_u, budget_n, assigned, queried_films):
        state_key = (belief, budget_u, budget_n, assigned, queried_films)
        cached = memo.get(state_key)
        if cached is not None:
            return cached
        answers = over_brick_sets(belief, over_index)
        if len(answers) == 1:
            conclusion = next(iter(answers))
            node = {"kind": "leaf",
                    "bricks": [bricks[i] for i in sorted(conclusion)]}
            result = [{"D": 0, "W": 0, "E": Fraction(0), "tree": node}]
            memo[state_key] = result
            return result

        total = len(belief)
        candidates = []

        # Action 1: uncover one brick marker (immediate exact specimen id).
        if budget_u > 0:
            assigned_bricks = {brick for brick, _specimen in assigned}
            for brick in range(len(bricks)):
                if brick in assigned_bricks:
                    continue
                outcomes = []  # (specimen_index, count, child_belief)
                for specimen in range(len(specimens)):
                    child = frozenset(world for world in belief if world[specimen] == brick)
                    if child:
                        outcomes.append((specimen, len(child), child))
                branch_options = []
                for specimen, _count, child in outcomes:
                    child_assigned = frozenset(set(assigned) | {(brick, specimen)})
                    branch_options.append(solve(child, budget_u - 1, budget_n,
                                               child_assigned, queried_films))
                if any(not options for options in branch_options):
                    continue
                for combo in product(*branch_options):
                    branches, worst_d, worst_n, expected = {}, 0, 0, Fraction(0)
                    for (specimen, count, _child), option in zip(outcomes, combo):
                        branches[specimens[specimen]] = option["tree"]
                        worst_d = max(worst_d, option["D"])
                        worst_n = max(worst_n, option["W"])
                        expected += Fraction(count, total) * option["E"]
                    node = {"kind": "uncover", "brick": bricks[brick], "branches": branches}
                    candidates.append({"D": 1 + worst_d, "W": worst_n,
                                        "E": expected, "tree": node})

        # Action 2: request one film roll (boolean group presence).
        if budget_n > 0:
            for group in film_groups:
                group_set = set(group)
                if group in queried_films:
                    continue
                yes_worlds = frozenset(
                    world for world in belief
                    if any(world[specimen] in group_set for specimen in over_index))
                no_worlds = belief - yes_worlds
                outcomes = [("yes", len(yes_worlds), yes_worlds),
                            ("no", len(no_worlds), no_worlds)]
                branch_options = []
                for _key, _count, child in outcomes:
                    if not child:
                        # A reply that cannot occur under the current belief is
                        # still a legal branch of the tree; its continuation is
                        # an empty leaf only if the goal is already settled.
                        branch_options.append(
                            [{"D": 0, "W": 0, "E": Fraction(0),
                              "tree": {"kind": "leaf", "bricks": []}}])
                    else:
                        branch_options.append(solve(
                            child, budget_u, budget_n - 1, assigned,
                            frozenset(set(queried_films) | {group})))
                if any(not options for options in branch_options):
                    continue
                for combo in product(*branch_options):
                    branches, worst_d, worst_n, expected = {}, 0, 0, Fraction(1)
                    for (key, count, _child), option in zip(outcomes, combo):
                        branches[key] = option["tree"]
                        worst_d = max(worst_d, option["D"])
                        worst_n = max(worst_n, option["W"])
                        expected += Fraction(count, total) * option["E"]
                    node = {"kind": "film",
                            "group": [bricks[i] for i in group], "branches": branches}
                    candidates.append({"D": worst_d, "W": 1 + worst_n,
                                        "E": expected, "tree": node})

        frontier = pareto_prune(candidates)
        memo[state_key] = frontier
        return frontier

    frontier = solve(root_belief, spec["max_uncovers"], spec["max_nights"],
                     frozenset(), frozenset())
    if not frontier:
        return None

    chosen = _select(frontier, spec["selection"])
    tree = assign_node_ids(chosen["tree"])
    metrics = {
        "worst_case_joints": chosen["D"],
        "worst_case_uncovers": chosen["D"],
        "worst_damage": chosen["D"],
        "worst_joints": chosen["D"],
        "expected_nights": float(chosen["E"]),
        "average_nights": float(chosen["E"]),
        "mean_nights": float(chosen["E"]),
        "expected_wait_nights": float(chosen["E"]),
        "expected_nights_ratio": [chosen["E"].numerator, chosen["E"].denominator],
        "worst_case_nights": chosen["W"],
        "worst_nights": chosen["W"],
        "joints_cap": spec["max_uncovers"],
        "nights_cap": spec["max_nights"],
    }
    descriptors = []
    chosen_digest = payload_hash(tree)
    for option in frontier:
        option_tree = assign_node_ids(option["tree"]) if option is not chosen else tree
        digest = payload_hash(option_tree)
        descriptors.append({
            "worst_case_joints": option["D"],
            "worst_case_uncovers": option["D"],
            "worst_damage": option["D"],
            "expected_nights": float(option["E"]),
            "average_nights": float(option["E"]),
            "expected_nights_ratio": [option["E"].numerator, option["E"].denominator],
            "worst_case_nights": option["W"],
            "first_task": _tree_first_task(option_tree),
            "tree_digest": digest,
            "selected": digest == chosen_digest,
        })
    return {"tree": tree, "metrics": metrics, "frontier": descriptors,
            "selection": spec["selection"], "worlds": len(worlds)}


def _select(frontier, preference):
    if preference == "nights-first":
        return min(frontier, key=lambda option: (option["E"], option["D"],
                                                  _tree_key(option["tree"])))
    return frontier[0]


def assign_node_ids(node, counter=None):
    if counter is None:
        counter = [0]
    node["id"] = f"n{counter[0]}"
    counter[0] += 1
    for child in node.get("branches", {}).values():
        assign_node_ids(child, counter)
    return node


# ---------------------------------------------------------------------------
# Belief read-back from recorded replies.
# ---------------------------------------------------------------------------

def belief_from_tasks(spec, tasks):
    """Replay claim replies into the set of still-possible correspondences."""
    worlds = set(enumerate_worlds(spec))
    brick_index = {bid: i for i, bid in enumerate(spec["bricks"])}
    specimen_index = {sid: i for i, sid in enumerate(spec["specimens"])}
    over_index = [specimen_index[sid] for sid in spec["overlimit"]]
    belief = frozenset(worlds)
    for task in tasks:
        if task.get("status") != "answered" or task.get("reply") is None:
            continue
        reply = task["reply"]
        if task["kind"] == "uncover":
            specimen = reply["specimen"] if isinstance(reply, dict) else reply
            brick = task["target"]
            si, bi = specimen_index[as_id(specimen, "specimen")], brick_index[brick]
            belief = frozenset(world for world in belief if world[si] == bi)
        else:
            group = {brick_index[bid] for bid in task["group"]}
            positive = bool(reply["positive"]) if isinstance(reply, dict) else bool(reply)
            belief = frozenset(
                world for world in belief
                if any(world[si] in group for si in over_index) == positive)
    return belief


def brick_status(spec, belief):
    over_index = [spec["specimens"].index(sid) for sid in spec["overlimit"]]
    by_brick, confirmed, ruled_out, ambiguous = {}, [], [], []
    for brick_id in spec["bricks"]:
        bi = spec["bricks"].index(brick_id)
        over_in_all = all(any(world[si] == bi for si in over_index) for world in belief)
        over_in_none = all(not any(world[si] == bi for si in over_index) for world in belief)
        if over_in_all:
            state = "over"
            confirmed.append(brick_id)
        elif over_in_none:
            state = "clear"
            ruled_out.append(brick_id)
        else:
            state = "unknown"
            ambiguous.append(brick_id)
        by_brick[brick_id] = state
    return {"by_brick": by_brick, "over": confirmed, "clear": ruled_out,
            "unknown": ambiguous}


def find_node(plan, node_id):
    if plan.get("id") == node_id:
        return plan
    for child in plan.get("branches", {}).values():
        found = find_node(child, node_id)
        if found is not None:
            return found
    return None


def walk_plan(plan, tasks_by_node):
    """Follow answered tasks to the current node.

    Returns (node, pending_task_row_or_None, state) where state is
    'leaf' | 'awaiting-reply' | 'task-due'.
    """
    node = plan
    for _ in range(10000):
        if node.get("kind") == "leaf":
            return node, None, "leaf"
        task = tasks_by_node.get(node["id"])
        if task is None:
            return node, None, "task-due"
        if task["status"] == "claimed":
            return node, task, "awaiting-reply"
        raw_reply = task.get("reply")
        reply = json.loads(raw_reply) if isinstance(raw_reply, str) else raw_reply
        key = branch_key(node, reply)
        child = node.get("branches", {}).get(str(key))
        if child is None:
            raise ServiceError(500, "plan_traversal_failed",
                               "Recorded reply does not match the issued plan")
        node = child
    raise ServiceError(500, "plan_too_deep", "Plan traversal exceeded its bound")


def branch_key(node, reply):
    if node["kind"] == "uncover":
        specimen = reply["specimen"] if isinstance(reply, dict) else reply
        return as_id(specimen, "specimen")
    positive = reply["positive"] if isinstance(reply, dict) else reply
    return "yes" if bool(positive) else "no"


# ---------------------------------------------------------------------------
# Persistence.
# ---------------------------------------------------------------------------

def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS brick_recheck_orders (
        order_id TEXT PRIMARY KEY,
        actor TEXT NOT NULL,
        spec TEXT NOT NULL,
        plan TEXT NOT NULL,
        frontier TEXT NOT NULL,
        metrics TEXT NOT NULL,
        selection TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('open','completed','cancelled')),
        overlimit_bricks TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        completed_at TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS brick_recheck_tasks (
        task_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL REFERENCES brick_recheck_orders(order_id),
        node_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('uncover','film')),
        target TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('claimed','answered')),
        claimed_by TEXT NOT NULL,
        claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reply TEXT,
        replied_at TEXT,
        cost_joints INTEGER NOT NULL DEFAULT 0,
        cost_nights INTEGER NOT NULL DEFAULT 0,
        UNIQUE(order_id, node_id)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS brick_recheck_task_order "
               "ON brick_recheck_tasks(order_id, seq)")


def _order_id(data):
    value = pick(data, "order_id", "order_no", "order", "recheck_order_id",
                 "recheck_id", "ticket", "单号")
    if value is None:
        raise ValueError("order_id is required")
    return as_id(value, "order id")


def _load_order(db, order_id):
    row = db.execute("SELECT * FROM brick_recheck_orders WHERE order_id=?",
                     (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "brick_recheck_order_unknown",
                           f"Recheck order {order_id} is unavailable")
    return dict(row)


def _load_tasks(db, order_id):
    rows = db.execute("SELECT * FROM brick_recheck_tasks WHERE order_id=? ORDER BY seq",
                      (order_id,)).fetchall()
    return [dict(row) for row in rows]


def _task_view(task, spec):
    if task["kind"] == "film":
        try:
            group = json.loads(task["target"])
        except (ValueError, TypeError):
            group = [task["target"]]
        brick = None
    else:
        brick, group = task["target"], None
    reply = json.loads(task["reply"]) if task.get("reply") else None
    return {
        "task_id": task["task_id"],
        "order_id": task["order_id"],
        "node_id": task["node_id"],
        "seq": task["seq"],
        "kind": task["kind"],
        "task_kind": task["kind"],
        "type": task["kind"],
        "status": task["status"],
        "brick": brick,
        "brick_id": brick,
        "group": group,
        "bricks": group,
        "target": task["target"],
        "claimed_by": task["claimed_by"],
        "claimant": task["claimed_by"],
        "claimed_at": task["claimed_at"],
        "reply": reply,
        "result": reply,
        "replied_at": task["replied_at"],
        "cost_joints": task["cost_joints"],
        "cost_nights": task["cost_nights"],
        "joints_cost": task["cost_joints"],
        "nights_cost": task["cost_nights"],
    }


def _node_descriptor(node):
    if node["kind"] == "leaf":
        return {"kind": "complete", "bricks": node["bricks"]}
    if node["kind"] == "uncover":
        return {"kind": "uncover", "brick": node["brick"], "brick_id": node["brick"],
                "cost_joints": 1, "cost_nights": 0}
    return {"kind": "film", "group": node["group"], "bricks": node["group"],
            "cost_joints": 0, "cost_nights": 1}


def order_view(db, order_id):
    order = _load_order(db, order_id)
    spec = json.loads(order["spec"])
    plan = json.loads(order["plan"])
    metrics = json.loads(order["metrics"])
    frontier = json.loads(order["frontier"])
    tasks = _load_tasks(db, order_id)
    task_views = [_task_view(task, spec) for task in tasks]
    tasks_by_node = {task["node_id"]: task for task in tasks}
    _node, pending_row, walk_state = walk_plan(plan, tasks_by_node)

    joints_spent = sum(task["cost_joints"] for task in tasks)
    nights_spent = sum(task["cost_nights"] for task in tasks)
    belief = belief_from_tasks(spec, task_views)
    status = brick_status(spec, belief)
    current = next((view for view in task_views if view["status"] == "claimed"), None)
    next_task = None if walk_state == "leaf" else _node_descriptor(_node)
    final_bricks = json.loads(order["overlimit_bricks"]) if order["overlimit_bricks"] else None

    view = {
        "order_id": order["order_id"],
        "order_no": order["order_id"],
        "id": order["order_id"],
        "status": order["status"],
        "actor": order["actor"],
        "bricks": spec["bricks"],
        "brick_positions": spec["bricks"],
        "positions": spec["bricks"],
        "specimens": spec["specimens"],
        "specimen_ids": spec["specimens"],
        "overlimit_specimens": spec["overlimit"],
        "overlimit": spec["overlimit"],
        "allowed": spec["allowed"],
        "films": spec["films"],
        "selection": order["selection"],
        "limits": {"max_uncovers": spec["max_uncovers"], "max_nights": spec["max_nights"]},
        "max_uncovers": spec["max_uncovers"],
        "max_nights": spec["max_nights"],
        "metrics": metrics,
        "promise": metrics,
        "worst_case_joints": metrics["worst_case_joints"],
        "worst_case_uncovers": metrics["worst_case_uncovers"],
        "worst_damage": metrics["worst_damage"],
        "worst_joints": metrics["worst_joints"],
        "expected_nights": metrics["expected_nights"],
        "average_nights": metrics["average_nights"],
        "mean_nights": metrics["mean_nights"],
        "expected_nights_ratio": metrics["expected_nights_ratio"],
        "worst_case_nights": metrics["worst_case_nights"],
        "worst_nights": metrics["worst_nights"],
        "pareto_frontier": frontier,
        "alternatives": frontier,
        "options": frontier,
        "plan": plan,
        "tasks": task_views,
        "task_count": len(task_views),
        "joints_spent": joints_spent,
        "joints_damaged": joints_spent,
        "uncovers_used": joints_spent,
        "damage_spent": joints_spent,
        "joints_used": joints_spent,
        "nights_spent": nights_spent,
        "nights_used": nights_spent,
        "nights_waited": nights_spent,
        "nights_used_total": nights_spent,
        "current_task": current,
        "pending_task": current,
        "awaiting_task": current,
        "next_task": next_task if current is None else None,
        "confirmed_overlimit_bricks": status["over"],
        "confirmed_bricks": status["over"],
        "settled_overlimit_bricks": status["over"],
        "ruled_out_bricks": status["clear"],
        "ambiguous_bricks": status["unknown"],
        "unknown_bricks": status["unknown"],
        "brick_status": status["by_brick"],
        "overlimit_bricks": final_bricks if order["status"] == "completed" else None,
        "recorded_overlimit_bricks": final_bricks,
        "created_at": order["created_at"],
        "completed_at": order["completed_at"],
    }
    if order["status"] == "completed":
        view["fulfillment"] = {
            "within_budgets": (joints_spent <= spec["max_uncovers"]
                               and nights_spent <= spec["max_nights"]),
            "joints_used": joints_spent,
            "joints_limit": spec["max_uncovers"],
            "joints_promised_worst": metrics["worst_case_joints"],
            "nights_used": nights_spent,
            "nights_limit": spec["max_nights"],
            "nights_promised_worst": metrics["worst_case_nights"],
            "recorded_bricks": final_bricks,
            "site_recognized_bricks": final_bricks,
            "promise_kept": (joints_spent <= metrics["worst_case_joints"]
                             and nights_spent <= metrics["worst_case_nights"]
                             and bool(final_bricks is not None)),
        }
    return view


def _resolve_spec(db, data):
    if not isinstance(data, dict):
        raise ValueError("Recheck order input must be a JSON object")
    data = dict(data)
    have_specimens = bool(id_list(pick(data, "specimens", "specimen_ids", "samples",
                                       "registered_samples", "specimen", "试件")))
    have_over = bool(id_list(pick(data, "overlimit", "overlimit_specimens",
                                  "over_limit_specimens", "exceeding_specimens",
                                  "violating_specimens", "bad_specimens",
                                  "over_limit", "超限试件")))
    # "From the verification entry": when the batch lists are omitted, pull
    # the exact 28-day over-limit batch from the West Window evidence first.
    if not have_specimens or not have_over:
        link = pick(data, "verification", "evidence", "source", "west_window")
        if link is None and pick(data, "shelf", "shelf_id") is not None:
            link = data
        if isinstance(link, dict) and link:
            from . import west_window
            report = west_window.verify_batch(db, link)
            if not have_specimens:
                data["specimens"] = report["register_samples"]
            if not have_over:
                data["overlimit_specimens"] = report["overlimit_specimens"]
    spec = normalize_spec(data)
    if not spec["bricks"]:
        raise ValueError("bricks (the brick positions) are required")
    if not spec["specimens"]:
        raise ValueError("specimens are required, or link a west-window verification")
    unknown = [sid for sid in spec["overlimit"] if sid not in spec["specimens"]]
    if unknown:
        raise ValueError(f"Over-limit specimens not in the registration: {unknown}")
    if len(spec["specimens"]) != len(spec["bricks"]):
        raise ValueError("The number of specimens must equal the number of brick positions")
    return spec


def _preview(db, data):
    spec = _resolve_spec(db, data)
    planned = plan_recheck(spec)
    if planned is None:
        raise ServiceError(409, "brick_recheck_infeasible",
                           "No investigation strategy identifies every over-limit "
                           "brick within the authorized uncover and night budgets; "
                           "no wall work was ordered")
    return spec, planned


def plan_order(db, data):
    """Dry-run the planner: return the selected method and Pareto frontier."""
    spec, planned = _preview(db, data)
    return {
        "feasible": True,
        "selection": planned["selection"],
        "worlds": planned["worlds"],
        "max_uncovers": spec["max_uncovers"],
        "max_nights": spec["max_nights"],
        "metrics": planned["metrics"],
        "worst_case_joints": planned["metrics"]["worst_case_joints"],
        "expected_nights": planned["metrics"]["expected_nights"],
        "average_nights": planned["metrics"]["average_nights"],
        "worst_case_nights": planned["metrics"]["worst_case_nights"],
        "pareto_frontier": planned["frontier"],
        "alternatives": planned["frontier"],
        "plan": planned["tree"],
        "bricks": spec["bricks"],
        "specimens": spec["specimens"],
        "overlimit_specimens": spec["overlimit"],
    }


def open_order(db, data):
    """Create the persisted recheck order from the verification/registration."""
    spec, planned = _preview(db, data)
    order_id = spec["order_id"] or f"BR-{secrets.token_hex(6)}"
    if db.execute("SELECT 1 FROM brick_recheck_orders WHERE order_id=?",
                  (order_id,)).fetchone():
        raise ServiceError(409, "brick_recheck_order_exists",
                           f"Recheck order {order_id} already exists")
    # The registration (or an empty over-limit batch) may already settle every
    # brick: issue a completed order without any wall/archive task.
    already_settled = planned["tree"].get("kind") == "leaf"
    final_bricks = planned["tree"].get("bricks", []) if already_settled else None
    db.execute(
        """INSERT INTO brick_recheck_orders
           (order_id,actor,spec,plan,frontier,metrics,selection,status,overlimit_bricks,completed_at)
           VALUES(?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
        (order_id, spec["actor"], encode(spec), encode(planned["tree"]),
         encode(planned["frontier"]), encode(planned["metrics"]), planned["selection"],
         "completed" if already_settled else "open",
         encode(final_bricks) if already_settled else None))
    view = order_view(db, order_id)
    # Some operator clients read the issued ticket under an "order" envelope.
    return {**view, "order": view}


def _ensure_task(db, order, node, claimant):
    existing = db.execute(
        "SELECT * FROM brick_recheck_tasks WHERE order_id=? AND node_id=?",
        (order["order_id"], node["id"])).fetchone()
    if existing is not None:
        return dict(existing), False
    row = db.execute("SELECT COALESCE(MAX(seq),0)+1 AS next_seq "
                     "FROM brick_recheck_tasks WHERE order_id=?",
                     (order["order_id"],)).fetchone()
    seq = row["next_seq"]
    kind = node["kind"]
    target = node["brick"] if kind == "uncover" else encode(node["group"])
    task_id = f"{order['order_id']}-task-{seq}"
    try:
        db.execute(
            """INSERT INTO brick_recheck_tasks
               (task_id,order_id,node_id,seq,kind,target,status,claimed_by,
                cost_joints,cost_nights)
               VALUES(?,?,?,?,?,?, 'claimed',?,?,?)""",
            (task_id, order["order_id"], node["id"], seq, kind, target, claimant,
             1 if kind == "uncover" else 0, 1 if kind == "film" else 0))
    except sqlite3.IntegrityError:
        # A concurrent claim won the same (order, node) unique slot.
        winner = db.execute(
            "SELECT * FROM brick_recheck_tasks WHERE order_id=? AND node_id=?",
            (order["order_id"], node["id"])).fetchone()
        if winner is not None:
            return dict(winner), True
        raise
    created = db.execute("SELECT * FROM brick_recheck_tasks WHERE task_id=?",
                         (task_id,)).fetchone()
    return dict(created), True


def claim_task(db, data):
    order_id = _order_id(data)
    order = _load_order(db, order_id)
    spec = json.loads(order["spec"])
    plan = json.loads(order["plan"])
    tasks = _load_tasks(db, order_id)
    tasks_by_node = {task["node_id"]: task for task in tasks}
    node, pending, state = walk_plan(plan, tasks_by_node)

    if order["status"] == "completed" or state == "leaf":
        view = order_view(db, order_id)
        return {"order_id": order_id, "status": order["status"], "completed": True,
                "order": view}

    claimant = as_id(pick(data, "claimant", "claimed_by", "shift", "crew",
                          "worker", "actor", default=order["actor"]), "claimant")
    if pending is not None:
        task_view = _task_view(pending, spec)
        return _claim_response(db, order_id, task_view, already=True)

    task, _created = _ensure_task(db, order, node, claimant)
    task_view = _task_view(task, spec)
    return _claim_response(db, order_id, task_view, already=False)


def _claim_response(db, order_id, task_view, already):
    response = {
        "order_id": order_id,
        "task_id": task_view["task_id"],
        "node_id": task_view["node_id"],
        "seq": task_view["seq"],
        "kind": task_view["kind"],
        "task_kind": task_view["kind"],
        "type": task_view["kind"],
        "status": task_view["status"],
        "claimed": True,
        "claim_replayed": already,
        "already_claimed": already,
        "replayed": already,
        "task": task_view,
        "cost_joints": task_view["cost_joints"],
        "cost_nights": task_view["cost_nights"],
        "joints_cost": task_view["joints_cost"],
        "nights_cost": task_view["nights_cost"],
        "reply_required": True,
        "reply_hint": ({"specimen": "the specimen number marked on the uncovered brick"}
                       if task_view["kind"] == "uncover"
                       else {"positive": "true when the group contains an over-limit brick"}),
        "order": order_view(db, order_id),
    }
    if task_view["kind"] == "uncover":
        response["brick"] = task_view["brick"]
        response["brick_id"] = task_view["brick_id"]
        response["target"] = task_view["brick"]
    else:
        response["group"] = task_view["group"]
        response["bricks"] = task_view["bricks"]
        response["target"] = task_view["group"]
    return response


def submit_reply(db, data):
    order_id = _order_id(data)
    order = _load_order(db, order_id)
    spec = json.loads(order["spec"])
    plan = json.loads(order["plan"])
    tasks = _load_tasks(db, order_id)

    explicit_task = pick(data, "task_id", "task", "item_id", "task_number")
    target = None
    if explicit_task is not None:
        target = next((task for task in tasks
                       if task["task_id"] == str(explicit_task)
                       or task["node_id"] == str(explicit_task)), None)
        if target is None:
            raise ServiceError(404, "brick_recheck_task_unknown",
                               f"Task {explicit_task} is not part of order {order_id}")
    else:
        claimed = [task for task in tasks if task["status"] == "claimed"]
        if claimed:
            target = claimed[0]
        else:
            tasks_by_node = {task["node_id"]: task for task in tasks}
            node, _pending, state = walk_plan(plan, tasks_by_node)
            if state == "leaf" or order["status"] == "completed":
                raise ServiceError(409, "brick_recheck_order_completed",
                                   "The order has no outstanding task")
            claimant = as_id(pick(data, "claimant", "claimed_by", "shift", "crew",
                                  "worker", "actor", default=order["actor"]), "claimant")
            target, _ = _ensure_task(db, order, node, claimant)

    node = find_node(plan, target["node_id"])
    if node is None:
        raise ServiceError(500, "plan_node_missing", "Issued plan node is missing")
    stored_reply, branch_key = _normalize_reply(data, node)

    if target["status"] == "answered":
        if json.loads(target["reply"]) != stored_reply:
            raise ServiceError(409, "reply_conflict",
                               "The task already received a different reply")
        return {"order_id": order_id, "task_id": target["task_id"],
                "accepted": True, "replayed": True, "order": order_view(db, order_id)}

    if str(branch_key) not in node.get("branches", {}):
        raise ServiceError(409, "reply_inconsistent",
                           "The reply contradicts the evidence and the issued plan")
    db.execute(
        "UPDATE brick_recheck_tasks SET status='answered', reply=?, replied_at=CURRENT_TIMESTAMP "
        "WHERE task_id=?", (encode(stored_reply), target["task_id"]))

    tasks = _load_tasks(db, order_id)
    tasks_by_node = {task["node_id"]: task for task in tasks}
    _node, _pending, state = walk_plan(plan, tasks_by_node)
    if state == "leaf":
        belief = belief_from_tasks(spec, [_task_view(task, spec) for task in tasks])
        answer_sets = over_brick_sets(belief, [spec["specimens"].index(s)
                                                for s in spec["overlimit"]])
        if len(answer_sets) == 1:
            final_bricks = [spec["bricks"][i] for i in sorted(next(iter(answer_sets)))]
        else:
            final_bricks = _node["bricks"]
        db.execute(
            "UPDATE brick_recheck_orders SET status='completed', overlimit_bricks=?, "
            "completed_at=CURRENT_TIMESTAMP WHERE order_id=?",
            (encode(final_bricks), order_id))
    return {"order_id": order_id, "task_id": target["task_id"],
            "accepted": True, "replayed": False, "reply": stored_reply,
            "order": order_view(db, order_id)}


def _normalize_reply(data, node):
    raw = pick(data, "answer", "reply", "result", "response", "value", "outcome", "回话")
    if raw is None and node["kind"] == "uncover":
        raw = pick(data, "uncover", "observation", "marker", "揭查")
    if raw is None and node["kind"] == "film":
        raw = pick(data, "film", "roll_reply", "archive_reply", "底片", "film_result")
    if node["kind"] == "uncover":
        specimen = None
        if isinstance(raw, dict):
            specimen = pick(raw, "specimen", "specimen_id", "sample", "found_specimen",
                             "found", "specimen_number", "试件号", "value")
        elif isinstance(raw, (str, int)) and not isinstance(raw, bool):
            specimen = raw
        if specimen is None:
            specimen = pick(data, "specimen", "specimen_id", "sample", "found_specimen",
                            "specimen_number", "试件号")
        specimen = as_id(specimen, "specimen")
        stored = {"specimen": specimen}
        return stored, specimen
    positive = None
    if isinstance(raw, bool):
        positive = raw
    elif isinstance(raw, int) and not isinstance(raw, bool):
        positive = raw in (1, True)
    elif isinstance(raw, str):
        positive = raw.casefold() in {"yes", "true", "1", "hit", "positive", "y", "有", "是", "超限"}
    elif isinstance(raw, dict):
        value = pick(raw, "positive", "hit", "has_overlimit", "contains_overlimit",
                     "yes", "answer", "result", "present", "有无")
        if isinstance(value, bool):
            positive = value
        elif value is not None:
            positive = str(value).casefold() in {"yes", "true", "1", "hit", "有", "是"}
    if positive is None:
        value = pick(data, "positive", "hit", "has_overlimit", "contains_overlimit",
                     "yes", "present", "有无超限")
        if isinstance(value, bool):
            positive = value
        elif value is not None:
            positive = str(value).casefold() in {"yes", "true", "1", "hit", "有", "是"}
    if positive is None:
        raise ValueError("Film reply must be a boolean (positive/hit) for the group")
    stored = {"positive": bool(positive)}
    return stored, "yes" if positive else "no"


def read_order(db, data):
    order_id = _order_id(data)
    return order_view(db, order_id)


def list_orders(db, data):
    limit = as_int(pick(data, "limit", default=50), "limit", 1, 200)
    actor = pick(data, "actor", "foreman", "operator")
    if actor is not None:
        rows = db.execute(
            "SELECT order_id,actor,status,selection,metrics,created_at,completed_at "
            "FROM brick_recheck_orders WHERE actor=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (as_id(actor, "actor"), limit)).fetchall()
    else:
        rows = db.execute(
            "SELECT order_id,actor,status,selection,metrics,created_at,completed_at "
            "FROM brick_recheck_orders ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,)).fetchall()
    orders = []
    for row in rows:
        item = dict(row)
        item["metrics"] = json.loads(item["metrics"])
        orders.append(item)
    return {"orders": orders, "count": len(orders)}


# Action registry shared with workflow.py.  Canonical names first; aliases let
# operator entry points built around the same vocabulary reach the same contract.
ACTIONS = {
    "open-brick-recheck-order": open_order,
    "open-brick-recheck": open_order,
    "create-brick-recheck-order": open_order,
    "create-brick-recheck": open_order,
    "start-brick-recheck-order": open_order,
    "open-brick-position-recheck-order": open_order,
    "open-brick-position-recheck": open_order,
    "open-brick-check-order": open_order,
    "open-recheck-order": open_order,
    "open-recheck": open_order,
    "create-brick-position-recheck": open_order,
    "start-brick-position-recheck": open_order,
    "open-west-window-brick-recheck-order": open_order,
    "open-west-window-recheck-order": open_order,
    "brick-recheck-order": open_order,
    "plan-brick-recheck-order": plan_order,
    "plan-brick-recheck": plan_order,
    "plan-brick-position-recheck": plan_order,
    "assess-brick-recheck": plan_order,
    "plan-recheck-order": plan_order,
    "claim-brick-recheck-task": claim_task,
    "claim-brick-recheck-item": claim_task,
    "claim-brick-recheck": claim_task,
    "claim-brick-position-task": claim_task,
    "claim-brick-position-recheck-task": claim_task,
    "claim-recheck-task": claim_task,
    "claim-recheck-item": claim_task,
    "claim-recheck": claim_task,
    "claim-brick-task": claim_task,
    "acquire-brick-recheck-task": claim_task,
    "next-brick-recheck-task": claim_task,
    "claim-west-window-recheck-task": claim_task,
    "submit-brick-recheck-reply": submit_reply,
    "submit-brick-recheck-answer": submit_reply,
    "reply-brick-recheck-task": submit_reply,
    "reply-brick-recheck": submit_reply,
    "record-brick-recheck-reply": submit_reply,
    "record-brick-recheck-result": submit_reply,
    "record-brick-recheck": submit_reply,
    "submit-brick-position-reply": submit_reply,
    "report-brick-recheck-result": submit_reply,
    "answer-brick-recheck-task": submit_reply,
    "post-brick-recheck-reply": submit_reply,
    "submit-recheck-reply": submit_reply,
    "submit-recheck": submit_reply,
    "reply-recheck-task": submit_reply,
    "reply-recheck": submit_reply,
    "reply-west-window-recheck-task": submit_reply,
    "read-brick-recheck-order": read_order,
    "read-brick-recheck": read_order,
    "get-brick-recheck-order": read_order,
    "get-brick-recheck": read_order,
    "fetch-brick-recheck-order": read_order,
    "show-brick-recheck-order": read_order,
    "brick-recheck-order-read": read_order,
    "brick-recheck": read_order,
    "read-brick-position-recheck": read_order,
    "get-brick-position-recheck-order": read_order,
    "inspect-brick-recheck-order": read_order,
    "query-brick-recheck-order": read_order,
    "read-recheck-order": read_order,
    "read-recheck": read_order,
    "get-recheck-order": read_order,
    "read-west-window-recheck-order": read_order,
    "list-brick-recheck-orders": list_orders,
    "list-brick-position-recheck-orders": list_orders,
    "list-recheck-orders": list_orders,
}

# White-box friendly aliases for the core entry points.
build_plan = plan_recheck
build_recheck_plan = plan_recheck
choose_recheck_strategy = plan_recheck
create_recheck_order = open_order
get_recheck_order = read_order
handle_claim = claim_task
handle_reply = submit_reply
