"""Apply independently versioned operational controls to search candidates."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import accessions as collection, taxonomy as policy


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS control(
            channel TEXT NOT NULL,
            key TEXT NOT NULL,
            version INTEGER NOT NULL,
            starts TEXT NOT NULL,
            config TEXT NOT NULL,
            digest TEXT NOT NULL,
            PRIMARY KEY(channel,key,version),
            UNIQUE(channel,key,starts)
        )
    """)


def snapshot(db, channel, key, day):
    row = db.execute(
        "SELECT version,starts,config,digest FROM control "
        "WHERE channel=? AND key=? AND starts<=? ORDER BY starts DESC LIMIT 1",
        (channel, key, day),
    ).fetchone()
    if row is None:
        return {"control_version": None, "config": None, "control_digest": None}
    return {"control_version": row["version"], "config": json.loads(row["config"]),
            "control_digest": row["digest"], "starts": row["starts"]}


def publish(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    collection.read(db, {"channel": channel, "key": key})
    version = collection.revision_of(data["version"])
    starts = policy.day_of(data["starts"])
    config = normalize_control(data["config"])
    digest = payload_hash(config)
    existing = db.execute(
        "SELECT starts,digest FROM control WHERE channel=? AND key=? AND version=?",
        (channel, key, version),
    ).fetchone()
    if existing is not None:
        if (existing["starts"], existing["digest"]) != (starts, digest):
            raise ServiceError(409, "control_immutable", "Existing control cannot be rewritten")
        return snapshot(db, channel, key, starts)
    latest = db.execute(
        "SELECT version,starts FROM control "
        "WHERE channel=? AND key=? ORDER BY version DESC LIMIT 1", (channel, key),
    ).fetchone()
    if latest and (version <= latest["version"] or starts <= latest["starts"]):
        raise ServiceError(409, "control_out_of_order", "Control version and effective date must advance")
    db.execute("INSERT INTO control VALUES(?,?,?,?,?,?)",
               (channel, key, version, starts, encode(config), digest))
    return snapshot(db, channel, key, starts)


def read(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    day = policy.day_of(data["day"])
    return {"key": key} | snapshot(db, channel, key, day)


def history(db, data):
    channel = policy.channel_of(data)
    key = collection.key_of(data["key"])
    rows = db.execute(
        "SELECT version,starts,config,digest FROM control WHERE channel=? AND key=? "
        "ORDER BY version DESC LIMIT 50", (channel, key),
    )
    return {"key": key, "control_history": [
        {"version": row["version"], "starts": row["starts"],
         "config": json.loads(row["config"]), "digest": row["digest"]} for row in rows
    ]}


def eligibility(db, channel, record, query):
    live = snapshot(db, channel, record["key"], query["day"])
    if live["config"] is None:
        return live | {"eligible": False, "reason": "missing_control"}
    allowed, reason = qualify(record["data"], live["config"],
                              query | {"source_revision": record["revision"]})
    return live | {"eligible": allowed, "reason": reason}


def inspect(db, data):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    keys = data.get("keys", [])
    if not isinstance(keys, list) or not 1 <= len(keys) <= 100:
        raise ValueError("keys must contain 1–100 source identifiers")
    states = {}
    for key in keys:
        key = collection.key_of(key)
        if key not in states:
            states[key] = snapshot(db, channel, key, day)
    absent = [key for key, control in states.items() if control["config"] is None]
    return {"day": day, "controls": states, "missing": sorted(absent)}


def integer(value, name, minimum=0, maximum=100_000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def choice(value, name, allowed):
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(sorted(allowed))}")
    return value




def normalize_control(raw):
    circulation = raw["circulation"]
    if type(circulation) is not bool:
        raise ValueError("circulation must be true or false")
    groups = raw["groups"]
    if not isinstance(groups, list) or not 1 <= len(groups) <= 30:
        raise ValueError("1–30 loan groups are required")
    return {"circulation": circulation, "stock": integer(raw["stock"], "stock", 0, 10000),
            "groups": sorted({policy.channel_of({"channel": group}) for group in groups}),
            "tested_through": policy.day_of(raw["tested_through"])}


def qualify(source, control, query):
    if not control["circulation"]:
        return False, "restricted_accession"
    if query["group"] not in control["groups"]:
        return False, "group_forbidden"
    if query["day"] > control["tested_through"]:
        return False, "viability_test_expired"
    if control["stock"] < query["quantity"]:
        return False, "quantity_unavailable"
    return True, None


def loan_stock_by_origin(db, data):
    channel = policy.channel_of(data)
    day = policy.day_of(data["day"])
    query = {"day": day, "group": policy.channel_of({"channel": data["group"]}), "quantity": 1}
    summary = {}
    for record in collection.active_records(db, channel):
        source = record["data"]
        if source["conserved_on"] > day:
            continue
        state = eligibility(db, channel, record, query)
        if state["eligible"]:
            source_origin = source["origin"]
            summary[source_origin] = summary.get(source_origin, 0) + state["config"]["stock"]
    return {"day": day, "loan_stock_by_origin": summary}
