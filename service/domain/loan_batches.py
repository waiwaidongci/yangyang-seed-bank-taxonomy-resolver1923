"""Batch loan allocation against shared accession stock.

A batch groups several loan items (申请项).  Items are allocated together rather
than searched independently because several items may compete for the same
accession (馆藏).  Every filled item must draw its whole quantity from one
accession.  The planner first maximises the number of items it can fill, and when
two plans fill the same number it keeps the earliest application item on the
highest-ranked (best recall score) accession, then the next item, and so on.

Signed (issued) referrals keep reserving their quantity on the original accession
until the referral is revoked; only revocation returns the stock.  After a
taxonomy dictionary correction the unsigned items are re-planned against the new
matches while signed reservations stay pinned.  Issuance re-validates the stored
allocation inside the write transaction, so concurrent issuance or a dictionary
change can never double-occupy stock.
"""
import json
import secrets

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import (
    loan_terms as constraints,
    name_resolution as recall,
    taxonomy as policy,
)

MAX_ITEMS = 100


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS loan_batch(
            channel TEXT NOT NULL,
            batch_ref TEXT NOT NULL,
            client TEXT NOT NULL,
            day TEXT NOT NULL,
            plan_digest TEXT NOT NULL,
            PRIMARY KEY(channel, batch_ref)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS loan_batch_item(
            channel TEXT NOT NULL,
            batch_ref TEXT NOT NULL,
            position INTEGER NOT NULL,
            query TEXT NOT NULL,
            current_key TEXT,
            current_token TEXT,
            current_proof TEXT,
            current_versions TEXT,
            current_rank INTEGER,
            PRIMARY KEY(channel, batch_ref, position),
            FOREIGN KEY(channel, batch_ref) REFERENCES loan_batch(channel, batch_ref)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS batch_referral(
            receipt TEXT PRIMARY KEY,
            channel TEXT NOT NULL,
            batch_ref TEXT NOT NULL,
            position INTEGER NOT NULL,
            client TEXT NOT NULL,
            client_ref TEXT NOT NULL,
            day TEXT NOT NULL,
            source_key TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            proof TEXT NOT NULL,
            versions TEXT NOT NULL,
            token TEXT NOT NULL,
            cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1)),
            UNIQUE(channel, batch_ref, position),
            UNIQUE(channel, client, client_ref)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS batch_referral_source "
        "ON batch_referral(channel, source_key, cancelled)"
    )


# --------------------------------------------------------------------------- #
# Input admission
# --------------------------------------------------------------------------- #

def normalize_items(raw_items):
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= MAX_ITEMS:
        raise ValueError(f"items must contain 1–{MAX_ITEMS} loan requests")
    normalized = []
    seen_refs = set()
    for position, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise ValueError("each batch item must be an object")
        item_ref = policy.version_of(raw["item_ref"])
        if item_ref in seen_refs:
            raise ValueError("item_ref values must be unique within a batch")
        seen_refs.add(item_ref)
        fields = raw["criteria"]
        if not isinstance(fields, dict):
            raise ValueError("criteria must be an object")
        normalized.append({
            "position": position,
            "item_ref": item_ref,
            "criteria": {
                "name": policy.scientific_name(fields["name"]),
                "group": policy.channel_of({"channel": fields["group"]}),
                "quantity": constraints.integer(fields["quantity"], "quantity", 1, 10000),
            },
        })
    return normalized


def item_query(channel, day, item):
    return {"channel": channel, "day": day,
            "criteria": dict(item["criteria"])}


# --------------------------------------------------------------------------- #
# Candidate generation and ranking (reuses online recall)
# --------------------------------------------------------------------------- #

def rank_candidates(db, query):
    """Return eligible accessions in recall rank order with their live proof.

    The rank follows the online resolver: higher viability / shorter synonym
    chain first, accession key last as a deterministic tie-break.  Only the
    persisted fields are kept; stock is consulted separately through the
    effective control snapshot during allocation.
    """
    evaluation = recall.evaluate(db, query)
    return [{
        "key": hit["key"],
        "token": hit["token"],
        "proof": hit["proof"],
        "versions": {"revision": hit["revision"], "policy_version": hit["policy_version"],
                     "activation": hit["activation"], "control_version": hit["control_version"]},
    } for hit in evaluation.hits]


def control_stock(db, channel, key, day):
    snapshot = constraints.snapshot(db, channel, key, day)
    if snapshot["config"] is None:
        return None
    return snapshot["config"]["stock"]


def held_quantity(db, channel, key):
    """Quantity reserved on an accession by non-cancelled batch referrals."""
    row = db.execute(
        "SELECT coalesce(sum(quantity),0) AS held FROM batch_referral "
        "WHERE channel=? AND source_key=? AND cancelled=0",
        (channel, key),
    ).fetchone()
    return row["held"]


def available_stock(db, channel, key, day):
    stock = control_stock(db, channel, key, day)
    if stock is None:
        return None
    return stock - held_quantity(db, channel, key)


# --------------------------------------------------------------------------- #
# Whole-batch allocation
# --------------------------------------------------------------------------- #

# Bound on the memoized search.  Realistic batches (a handful of shared
# accessions, bounded stock) stay well under this; a contrived multiple-knapsack
# instance that would otherwise run exponentially falls back to the documented
# greedy policy instead of stalling the write transaction.
MAX_SEARCH_STATES = 20_000


class SearchBudgetExceeded(Exception):
    pass


def greedy_allocate(ranked_lists, quantities, stock_lookup):
    """Deterministic fallback honouring the application-order preference.

    Items are handled in application order; each takes the highest-ranked
    accession that still holds its whole quantity, otherwise it stays unfilled.
    This never splits an item and never over-commits stock.
    """
    remaining = {}

    def free(key):
        if key not in remaining:
            remaining[key] = stock_lookup(key)
        return remaining[key]

    assignment = [None] * len(ranked_lists)
    for index, candidates in enumerate(ranked_lists):
        quantity = quantities[index]
        for rank, candidate in enumerate(candidates):
            if free(candidate["key"]) >= quantity:
                remaining[candidate["key"]] -= quantity
                assignment[index] = rank
                break
    return assignment


def allocate(ranked_lists, quantities, stock_lookup):
    """Pick at most one accession per item, filling as many items as possible.

    ``ranked_lists[i]`` is the rank-ordered candidate list for item ``i`` and
    ``quantities[i]`` its requested amount.  ``stock_lookup(key)`` reports the
    quantity still free on an accession after signed reservations.  Returns the
    chosen candidate rank per item (``None`` when the item cannot be filled).

    The search maximises the filled count, then applies the application-order
    rule: the lexicographically smallest rank vector (unfilled sorted last).

    The optimum is a multiple-knapsack assignment (NP-hard in the general case).
    A memoized dynamic program returns the exact optimum within
    ``MAX_SEARCH_STATES`` distinct states; beyond that budget the documented
    application-order greedy policy is used so the action stays bounded.
    """
    n = len(ranked_lists)
    remaining = {}
    memo = {}
    states = 0

    def free(key):
        if key not in remaining:
            remaining[key] = stock_lookup(key)
        return remaining[key]

    def state_key(index):
        # Only accessions touched so far can differ; the rest keep their initial
        # free amount, which the lookup reconstructs on first access.
        return (index, tuple(sorted(remaining.items())))

    def maximum_fill(index):
        nonlocal states
        if index == n:
            return 0
        key = state_key(index)
        if key in memo:
            return memo[key]
        states += 1
        if states > MAX_SEARCH_STATES:
            raise SearchBudgetExceeded
        best_here = maximum_fill(index + 1)  # leave item index unfilled
        quantity = quantities[index]
        for candidate in ranked_lists[index]:
            if free(candidate["key"]) >= quantity:
                remaining[candidate["key"]] -= quantity
                best_here = max(best_here, 1 + maximum_fill(index + 1))
                remaining[candidate["key"]] += quantity
        memo[key] = best_here
        return best_here

    try:
        target = maximum_fill(0)
    except SearchBudgetExceeded:
        return greedy_allocate(ranked_lists, quantities, stock_lookup)

    # Reconstruct the lexicographically smallest rank vector that reaches target.
    assignment = [None] * n
    for index in range(n):
        quantity = quantities[index]
        chosen = None
        for rank, candidate in enumerate(ranked_lists[index]):
            if free(candidate["key"]) >= quantity:
                remaining[candidate["key"]] -= quantity
                if 1 + maximum_fill(index + 1) == target:
                    chosen = rank
                    target -= 1
                    break
                remaining[candidate["key"]] += quantity
        assignment[index] = chosen  # None when the item must stay unfilled.
    return assignment


def replan(db, channel, day, items, pinned):
    """(Re)compute the plan.

    ``pinned`` maps item position to a candidate that a signed referral already
    owns.  Pinned items are not re-matched; their reservation stays on the
    original accession and is subtracted from the stock available to everyone
    else.  Unsigned items are ranked against the currently active dictionary and
    controls, then allocated together.
    """
    ranked_lists = []
    quantities = []
    live = {}
    pinned_load = {}
    for item in items:
        quantities.append(item["criteria"]["quantity"])
        if item["position"] in pinned:
            candidate = pinned[item["position"]]
            ranked_lists.append([candidate])
            live[item["position"]] = [candidate]
            # Signed referrals already reduced available_stock via held_quantity;
            # track their load so it is added back and charged exactly once below.
            pinned_load[candidate["key"]] = (
                pinned_load.get(candidate["key"], 0) + item["criteria"]["quantity"])
        else:
            query = item_query(channel, day, item)
            candidates = rank_candidates(db, query)
            ranked_lists.append(candidates)
            live[item["position"]] = candidates

    def stock_lookup(key):
        value = available_stock(db, channel, key, day)
        if value is None:
            # A missing control means the accession is unusable.
            return -1
        # Restore signed reservations: allocate() charges them again as it assigns
        # the pinned items, leaving other items to see the true free amount.
        return value + pinned_load.get(key, 0)

    assignment = allocate(ranked_lists, quantities, stock_lookup)
    plan = []
    for item, rank in zip(items, assignment):
        position = item["position"]
        if position in pinned:
            candidate = pinned[position]
            plan.append({"position": position, "item_ref": item["item_ref"],
                         "rank": 0, "candidate": candidate, "pinned": True})
        elif rank is None:
            plan.append({"position": position, "item_ref": item["item_ref"],
                         "rank": None, "candidate": None, "pinned": False})
        else:
            plan.append({"position": position, "item_ref": item["item_ref"],
                         "rank": rank, "candidate": live[position][rank],
                         "pinned": False})
    return plan


def plan_digest(plan, day):
    payload = [{"position": entry["position"],
                "key": None if entry["candidate"] is None else entry["candidate"]["key"],
                "token": None if entry["candidate"] is None else entry["candidate"]["token"],
                "pinned": entry["pinned"]} for entry in plan]
    return payload_hash({"day": day, "plan": payload})


# --------------------------------------------------------------------------- #
# Persistence helpers
# --------------------------------------------------------------------------- #

def get_batch(db, channel, batch_ref):
    row = db.execute("SELECT * FROM loan_batch WHERE channel=? AND batch_ref=?",
                     (channel, batch_ref)).fetchone()
    if row is None:
        raise ServiceError(404, "batch_unknown", "Loan batch is unknown")
    return row


def load_items(db, channel, batch_ref):
    rows = db.execute(
        "SELECT * FROM loan_batch_item WHERE channel=? AND batch_ref=? ORDER BY position",
        (channel, batch_ref),
    ).fetchall()
    items = []
    for row in rows:
        query = json.loads(row["query"])
        items.append({"position": row["position"],
                      "item_ref": query["item_ref"],
                      "criteria": query["criteria"]})
    return items


def render_item(row):
    versions = json.loads(row["current_versions"]) if row["current_versions"] else None
    proof = json.loads(row["current_proof"]) if row["current_proof"] else None
    return {"position": row["position"], "item_ref": json.loads(row["query"])["item_ref"],
            "rank": row["current_rank"],
            "key": row["current_key"], "token": row["current_token"],
            "proof": proof, "versions": versions}


def render_plan(db, channel, batch_ref):
    batch = get_batch(db, channel, batch_ref)
    item_rows = db.execute(
        "SELECT * FROM loan_batch_item WHERE channel=? AND batch_ref=? ORDER BY position",
        (channel, batch_ref),
    ).fetchall()
    referrals = db.execute(
        "SELECT * FROM batch_referral WHERE channel=? AND batch_ref=? ORDER BY position",
        (channel, batch_ref),
    ).fetchall()
    issued = {row["position"]: render_referral(row) for row in referrals}
    items = []
    filled = 0
    for row in item_rows:
        rendered = render_item(row)
        if row["current_key"] is not None:
            filled += 1
        if row["position"] in issued:
            rendered["receipt"] = issued[row["position"]]["receipt"]
            rendered["status"] = issued[row["position"]]["status"]
        else:
            rendered["status"] = "planned"
        items.append(rendered)
    return {"channel": channel, "batch_ref": batch_ref, "client": batch["client"],
            "day": batch["day"], "filled": filled, "total": len(item_rows),
            "plan_digest": batch["plan_digest"], "items": items}


def render_referral(row):
    return {"receipt": row["receipt"], "channel": row["channel"], "batch_ref": row["batch_ref"],
            "position": row["position"], "client": row["client"], "client_ref": row["client_ref"],
            "issued_on": row["day"], "key": row["source_key"], "quantity": row["quantity"],
            "proof": json.loads(row["proof"]), "versions": json.loads(row["versions"]),
            "token": row["token"], "cancelled": bool(row["cancelled"]),
            "status": "cancelled" if row["cancelled"] else "issued"}


def persist_plan(db, channel, batch_ref, plan, day, digest):
    for entry in plan:
        candidate = entry["candidate"]
        row = db.execute(
            "SELECT position FROM loan_batch_item WHERE channel=? AND batch_ref=? AND position=?",
            (channel, batch_ref, entry["position"]),
        ).fetchone()
        if candidate is None:
            db.execute(
                "UPDATE loan_batch_item SET current_key=NULL,current_token=NULL,"
                "current_proof=NULL,current_versions=NULL,current_rank=NULL "
                "WHERE channel=? AND batch_ref=? AND position=?",
                (channel, batch_ref, entry["position"]),
            )
        else:
            db.execute(
                "UPDATE loan_batch_item SET current_key=?,current_token=?,current_proof=?,"
                "current_versions=?,current_rank=? WHERE channel=? AND batch_ref=? AND position=?",
                (candidate["key"], candidate["token"], encode(candidate["proof"]),
                 encode(candidate["versions"]), entry["rank"],
                 channel, batch_ref, entry["position"]),
            )
    db.execute("UPDATE loan_batch SET plan_digest=?, day=? WHERE channel=? AND batch_ref=?",
               (digest, day, channel, batch_ref))


def pinned_candidates(db, channel, batch_ref):
    """Candidates owned by live (non-cancelled) referrals, kept on their stock."""
    rows = db.execute(
        "SELECT * FROM batch_referral WHERE channel=? AND batch_ref=? AND cancelled=0",
        (channel, batch_ref),
    ).fetchall()
    pinned = {}
    for row in rows:
        pinned[row["position"]] = {
            "key": row["source_key"], "token": row["token"],
            "proof": json.loads(row["proof"]), "versions": json.loads(row["versions"]),
        }
    return pinned


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #

def open_batch(db, data):
    channel = policy.channel_of(data)
    batch_ref = policy.version_of(data["batch_ref"])
    client = policy.version_of(data["client"])
    day = policy.day_of(data["day"])
    items = normalize_items(data["items"])
    existing = db.execute("SELECT 1 FROM loan_batch WHERE channel=? AND batch_ref=?",
                          (channel, batch_ref)).fetchone()
    if existing is not None:
        raise ServiceError(409, "batch_exists", "Batch reference is already open")
    db.execute(
        "INSERT INTO loan_batch(channel,batch_ref,client,day,plan_digest) VALUES(?,?,?,?,?)",
        (channel, batch_ref, client, day, ""),
    )
    for item in items:
        query = {"item_ref": item["item_ref"], "criteria": item["criteria"]}
        db.execute(
            "INSERT INTO loan_batch_item(channel,batch_ref,position,query) VALUES(?,?,?,?)",
            (channel, batch_ref, item["position"], encode(query)),
        )
    plan = replan(db, channel, day, items, pinned={})
    digest = plan_digest(plan, day)
    persist_plan(db, channel, batch_ref, plan, day, digest)
    return render_plan(db, channel, batch_ref)


def replan_batch(db, data):
    """Re-match unsigned items under the current dictionary / controls."""
    channel = policy.channel_of(data)
    batch_ref = policy.version_of(data["batch_ref"])
    day = policy.day_of(data["day"])
    get_batch(db, channel, batch_ref)
    items = load_items(db, channel, batch_ref)
    pinned = pinned_candidates(db, channel, batch_ref)
    plan = replan(db, channel, day, items, pinned)
    digest = plan_digest(plan, day)
    persist_plan(db, channel, batch_ref, plan, day, digest)
    return render_plan(db, channel, batch_ref)


def get_plan(db, data):
    channel = policy.channel_of(data)
    return render_plan(db, channel, batch_ref=policy.version_of(data["batch_ref"]))


def issue_item(db, data):
    """Sign one planned item, re-validating its allocation in the transaction."""
    channel = policy.channel_of(data)
    batch_ref = policy.version_of(data["batch_ref"])
    position = constraints.integer(data["position"], "position", 0, MAX_ITEMS - 1)
    client = policy.version_of(data["client"])
    client_ref = policy.version_of(data["client_ref"])
    day = policy.day_of(data["day"])
    token = data.get("token")
    if token is not None and (not isinstance(token, str) or len(token) != 64):
        raise ValueError("token must be the plan evidence digest")
    get_batch(db, channel, batch_ref)
    item_row = db.execute(
        "SELECT * FROM loan_batch_item WHERE channel=? AND batch_ref=? AND position=?",
        (channel, batch_ref, position),
    ).fetchone()
    if item_row is None:
        raise ServiceError(404, "item_unknown", "Batch item is unknown")
    if item_row["current_key"] is None:
        raise ServiceError(409, "item_unfilled", "Item has no allocated accession")

    existing = db.execute(
        "SELECT * FROM batch_referral WHERE channel=? AND batch_ref=? AND position=?",
        (channel, batch_ref, position),
    ).fetchone()
    if existing is not None:
        # Idempotent retry: never reserve the quantity twice.
        rendered = render_referral(existing)
        if rendered["client_ref"] != client_ref or rendered["client"] != client:
            raise ServiceError(409, "reference_conflict",
                               "Item already issued under another client reference")
        return rendered

    # Re-validate against live state within the write transaction.  The stored
    # allocation must still be present in a fresh plan before signing.
    items = load_items(db, channel, batch_ref)
    pinned = pinned_candidates(db, channel, batch_ref)
    fresh = replan(db, channel, day, items, pinned)
    fresh_entry = next(entry for entry in fresh if entry["position"] == position)
    stored_key = item_row["current_key"]
    if fresh_entry["candidate"] is None or fresh_entry["candidate"]["key"] != stored_key:
        raise ServiceError(409, "allocation_stale",
                           "Stored allocation left the plan; re-plan before issuing")
    candidate = fresh_entry["candidate"]
    if token is not None and candidate["token"] != token:
        raise ServiceError(409, "candidate_stale",
                           "Candidate no longer matches active versions and controls")
    quantity = items[position]["criteria"]["quantity"]
    available = available_stock(db, channel, stored_key, day)
    if available is None or available < quantity:
        raise ServiceError(409, "quantity_unavailable",
                           "Accession stock is exhausted by other referrals")

    receipt = secrets.token_hex(16)
    db.execute(
        "INSERT INTO batch_referral(receipt,channel,batch_ref,position,client,client_ref,"
        "day,source_key,quantity,proof,versions,token) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (receipt, channel, batch_ref, position, client, client_ref, day, stored_key,
         quantity, encode(candidate["proof"]), encode(candidate["versions"]), candidate["token"]),
    )
    # The newly signed item becomes pinned; re-derive the remaining unsigned plan
    # so its stock reservation is reflected for the other items.
    pinned_after = pinned_candidates(db, channel, batch_ref)
    plan = replan(db, channel, day, items, pinned_after)
    digest = plan_digest(plan, day)
    persist_plan(db, channel, batch_ref, plan, day, digest)
    return render_referral(db.execute(
        "SELECT * FROM batch_referral WHERE receipt=?", (receipt,)).fetchone())


def revoke_item(db, data):
    """Revoke a signed referral; its reserved quantity returns to the accession."""
    channel = policy.channel_of(data)
    receipt = policy.version_of(data["receipt"])
    day = policy.day_of(data["day"])
    row = db.execute("SELECT * FROM batch_referral WHERE channel=? AND receipt=?",
                     (channel, receipt)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No batch receipt for this channel")
    if not row["cancelled"]:
        db.execute("UPDATE batch_referral SET cancelled=1 WHERE receipt=?", (receipt,))
        row = db.execute("SELECT * FROM batch_referral WHERE receipt=?", (receipt,)).fetchone()
        # Returned stock lets unsigned items re-match under current versions.
        items = load_items(db, channel, row["batch_ref"])
        pinned = pinned_candidates(db, channel, row["batch_ref"])
        plan = replan(db, channel, day, items, pinned)
        digest = plan_digest(plan, day)
        persist_plan(db, channel, row["batch_ref"], plan, day, digest)
    return render_referral(row)


def read_referral(db, data):
    """Read a referral back by its number, including the original name path."""
    channel = policy.channel_of(data)
    receipt = policy.version_of(data["receipt"])
    row = db.execute("SELECT * FROM batch_referral WHERE channel=? AND receipt=?",
                     (channel, receipt)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No batch receipt for this channel")
    rendered = render_referral(row)
    proof = rendered["proof"]
    rendered["requested_name"] = proof["query_chain"][0]
    rendered["query_chain"] = proof["query_chain"]
    rendered["source_chain"] = proof["source_chain"]
    rendered["lineage_digest"] = payload_hash(proof["query_chain"])
    return rendered


def batch_history(db, data):
    channel = policy.channel_of(data)
    client = policy.version_of(data["client"])
    rows = db.execute(
        "SELECT * FROM batch_referral WHERE channel=? AND client=? ORDER BY rowid DESC LIMIT 100",
        (channel, client),
    ).fetchall()
    return {"channel": channel, "client": client,
            "receipts": [render_referral(row) for row in rows]}
