"""Create one production-only order and one prepared task per saved revision."""
import json
import os
import time
import uuid

from design_sources import read
from order_designs import archive_io, asset_paths, digest, persist_asset
from pixel_order_designs import FIELDS, artwork_document
from print_store import utcnow


def enabled():
    return os.environ.get("ORDER_REMAKE_ENABLED") == "true"


def identity(order_id, version, revision_hash):
    return "MK-" + digest([order_id, version, revision_hash])[:32]


def _copy_layer_assets(app, child_id, document):
    if document.get("mode") == "pixel-v1":
        # Keep the exact V1 pixels, extraction masks and original alpha contract.
        return document
    def copy(path):
        return path, persist_asset(app, child_id, read(app, path))
    paths = dict(archive_io(app, copy, sorted(asset_paths(document))))

    def replace(value):
        if isinstance(value, str):
            return paths.get(value, value)
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    return replace(document)


def create(app, order_id, revision, actor):
    child_id = identity(order_id, revision["version"], revision["content_hash"])
    document = _copy_layer_assets(app, child_id, revision["document"])
    artwork = artwork_document(document)
    if not artwork.get("mockupPath"):
        # Drafts saved before product previews were introduced are still
        # finishable. Generate from the saved revision, never the parent card.
        from pixel_extraction import preview
        from pixel_order_designs import sha
        raw = read(app, artwork["outputPath"])
        if sha(raw) != artwork["outputSha"]:
            raise ValueError("修改版生產圖雜湊不符")
        artwork = {**artwork, "mockupPath": persist_asset(app, child_id, preview(raw))}
        document = artwork if document.get("mode") == "pixel-v1" else {**document, "revisionPrint": artwork}
    child_hash = digest(document)
    if app.USE_SUPABASE:
        return app.SUPABASE.rpc("create_remanufacture_order", {
            "p_parent": order_id, "p_version": revision["version"], "p_hash": revision["content_hash"],
            "p_child": child_id, "p_actor": actor, "p_document": document, "p_child_hash": child_hash,
        }).execute().data

    store = app.print_center.store
    if store.path != app.commerce.store.path:
        raise RuntimeError("Atomic remanufacture requires one local database")
    with store.connection(True) as db:
        existing = db.execute("SELECT * FROM print_jobs WHERE order_id=? AND attempt_no=1", (child_id,)).fetchone()
        if existing:
            return store._decode(existing)
        row = db.execute("SELECT value FROM orders WHERE id=?", (order_id,)).fetchone()
        parent = json.loads(row[0]) if row else None
        latest = db.execute("SELECT version,content_hash FROM order_design_versions WHERE order_id=? "
                            "ORDER BY version DESC LIMIT 1", (order_id,)).fetchone()
        if (not parent or parent.get("status") == "作廢" or not parent.get("print_path")
                or not latest or tuple(latest) != (revision["version"], revision["content_hash"])):
            return None
        if db.execute("""SELECT 1 FROM print_jobs j JOIN orders o ON o.id=j.order_id
            WHERE (o.id=? OR json_extract(o.value,'$.remake_source_id')=?)
            AND (j.state IN ('SENDING','UNKNOWN')
                 OR coalesce(j.ambiguous_operation,'') NOT IN ('','operator_confirmed_missing'))""",
            (order_id,order_id)).fetchone():
            return None
        if db.execute("""SELECT 1 FROM print_events e JOIN print_jobs j ON j.id=e.job_id
            WHERE j.order_id=? AND e.event_type='MANUAL_REPRINT_AUTHORIZED'
            AND json_extract(e.payload_json,'$.version')=? AND json_extract(e.payload_json,'$.versionHash')=?""",
            (order_id, revision["version"], revision["content_hash"])).fetchone():
            return None
        profile = artwork["profile"]
        root = parent
        if artwork.get("mode") == "pixel-v1":
            while root.get("remake_source_id"):
                root = json.loads(db.execute("SELECT value FROM orders WHERE id=?", (root["remake_source_id"],)).fetchone()[0])
        source = db.execute("SELECT * FROM print_jobs WHERE id=? AND order_id=?", (profile["sourceJobId"], root["id"])).fetchone()
        if (not source or not source["profile_complete"] or source["artwork_sha256"] != artwork["baseSha"]
                or any(source[key] != profile[key] for key in FIELDS)):
            return None
        now = utcnow()
        snapshot = {key: parent[key] for key in ("customer_name", "model_id", "model_name", "style_id", "style_name", "quantity")}
        child = dict(snapshot, id=child_id, payment_method="免付款（重製）", unit_price=0, total=0,
                     status="待列印", print_path=artwork["outputPath"], mockup_path=artwork["mockupPath"],
                     created_at_unix=int(time.time()), remake_source_id=order_id,
                     remake_source_version=revision["version"], remake_source_hash=revision["content_hash"])
        db.execute("INSERT INTO orders (id,value) VALUES (?,?)", (child_id, json.dumps(child)))
        db.execute("INSERT INTO order_design_versions VALUES (?,?,?,?,?,?,?)",
                   (child_id, 1, json.dumps(document), actor, "remake-source", child_hash, now))
        job = {key: source[key] for key in FIELDS}
        job.update(id=str(uuid.uuid4()), order_id=child_id, attempt_no=1, manual_independent=1,
                   artwork_path=artwork["outputPath"], artwork_sha256=artwork["outputSha"], profile_complete=1,
                   artwork_token_nonce=uuid.uuid4().hex, state="PREPARED", created_at=now, updated_at=now, prepared_at=now)
        db.execute(f"INSERT INTO print_jobs ({','.join(job)}) VALUES ({','.join('?' for _ in job)})", tuple(job.values()))
        audit = dict(actor=actor, version=1, versionHash=child_hash, sourceOrderId=order_id,
                     sourceVersion=revision["version"], outputSha=artwork["outputSha"], sourceJobId=source["id"])
        db.execute("""INSERT INTO print_events(id,job_id,event_key,event_type,payload_json,created_at)
            VALUES (?,?,?,'MANUAL_REPRINT_AUTHORIZED',?,?)""",
            (str(uuid.uuid4()), job["id"], "remake:" + child_id, json.dumps(audit), now))
        return job
