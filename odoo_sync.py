import argparse
import configparser
import datetime as dt
import sys
import xmlrpc.client
from typing import Any, Dict, List, Optional, Tuple

import psycopg2

SUPPORTED_ENTITIES = ("partners", "items")


def load_ini(path: str) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    if not cfg.read(path):
        raise SystemExit(f"Could not read config: {path}")
    for sec in ("db", "odoo"):
        if not cfg.has_section(sec):
            raise SystemExit(f"Missing [{sec}] section in {path}")
    return cfg


def pg_connect(cfg: configparser.ConfigParser):
    db = cfg["db"]
    return psycopg2.connect(
        host=db["host"],
        port=int(db["port"]),
        dbname=db["database"],
        user=db["user"],
        password=db["password"],
    )


def odoo_connect(cfg: configparser.ConfigParser):
    o = cfg["odoo"]
    url = o["url"].rstrip("/")
    db = o["db"]
    user = o["username"]
    pw = o["password"]

    common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common")
    uid = common.authenticate(db, user, pw, {})
    if not uid:
        raise SystemExit("Odoo auth failed (check [odoo] db/username/password).")

    models = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object")
    return url, db, uid, pw, models


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_entities_arg(raw: str) -> List[str]:
    text = (raw or "").strip().lower()
    if not text or text == "all":
        return list(SUPPORTED_ENTITIES)

    entities = [x.strip().lower() for x in text.split(",") if x.strip()]
    bad = [x for x in entities if x not in SUPPORTED_ENTITIES]
    if bad:
        raise SystemExit(
            f"Unsupported entities: {', '.join(sorted(set(bad)))}. "
            f"Supported: {', '.join(SUPPORTED_ENTITIES)}"
        )

    # preserve input order and dedupe
    out: List[str] = []
    seen = set()
    for e in entities:
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out


# ----------------------------
# Sync state/log helpers
# ----------------------------
def upsert_state(
    pg, entity: str, external_key: str, odoo_model: str, odoo_id: Optional[int],
    source_updated_at: Optional[dt.datetime], status: str, message: Optional[str]
) -> None:
    q = """
    INSERT INTO core.odoo_sync_state(entity, external_key, odoo_model, odoo_id, last_source_updated_at, last_synced_at, last_status, last_message)
    VALUES (%s,%s,%s,%s,%s,now(),%s,%s)
    ON CONFLICT (entity, external_key)
    DO UPDATE SET
      odoo_id = EXCLUDED.odoo_id,
      last_source_updated_at = EXCLUDED.last_source_updated_at,
      last_synced_at = now(),
      last_status = EXCLUDED.last_status,
      last_message = EXCLUDED.last_message;
    """
    with pg.cursor() as cur:
        cur.execute(q, (entity, external_key, odoo_model, odoo_id, source_updated_at, status, message))
    pg.commit()


def insert_log(
    pg, entity: str, external_key: str, action: str, status: str, odoo_model: str,
    odoo_id: Optional[int], message: Optional[str], source_updated_at: Optional[dt.datetime]
) -> None:
    q = """
    INSERT INTO core.odoo_sync_log(entity, external_key, action, status, odoo_model, odoo_id, message, source_updated_at)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s);
    """
    with pg.cursor() as cur:
        cur.execute(q, (entity, external_key, action, status, odoo_model, odoo_id, message, source_updated_at))
    pg.commit()


def should_skip(pg, entity: str, external_key: str, source_updated_at: Optional[dt.datetime]) -> bool:
    if not source_updated_at:
        return False
    q = """
    SELECT last_source_updated_at, last_status
    FROM core.odoo_sync_state
    WHERE entity=%s AND external_key=%s
    """
    with pg.cursor() as cur:
        cur.execute(q, (entity, external_key))
        row = cur.fetchone()
    if not row:
        return False
    last_src, last_status = row
    return (last_status == "SUCCESS") and (last_src is not None) and (last_src >= source_updated_at)


# ----------------------------
# Odoo upserts
# ----------------------------
def odoo_search(models, db, uid, pw, model: str, domain: List) -> List[int]:
    return models.execute_kw(db, uid, pw, model, "search", [domain], {"limit": 10})


def odoo_create(models, db, uid, pw, model: str, vals: Dict[str, Any]) -> int:
    return models.execute_kw(db, uid, pw, model, "create", [vals])


def odoo_write(models, db, uid, pw, model: str, ids: List[int], vals: Dict[str, Any]) -> bool:
    return models.execute_kw(db, uid, pw, model, "write", [ids, vals])


def odoo_search_read(models, db, uid, pw, model: str, domain: List, fields: List[str]) -> List[Dict[str, Any]]:
    return models.execute_kw(db, uid, pw, model, "search_read", [domain], {"fields": fields, "limit": 10})


def get_model_fields(models, db, uid, pw, model: str) -> set:
    meta = models.execute_kw(db, uid, pw, model, "fields_get", [], {"attributes": ["type"]})
    return set(meta.keys())


def get_selection_values(models, db, uid, pw, model: str, field: str) -> List[str]:
    meta = models.execute_kw(db, uid, pw, model, "fields_get", [[field]], {"attributes": ["selection"]})
    pairs = meta.get(field, {}).get("selection", []) or []
    return [p[0] for p in pairs if p]


def init_stats(entity: str) -> Dict[str, Any]:
    return {
        "entity": entity,
        "total": 0,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "failed": 0,
    }


def map_product_type(t: Optional[str], allowed_types: List[str]) -> str:
    if not t:
        t = ""
    tl = t.strip().lower()
    allowed = set(allowed_types)

    if "service" in tl and "service" in allowed:
        return "service"
    if "consum" in tl and "consu" in allowed:
        return "consu"
    if "product" in allowed:
        return "product"
    if "consu" in allowed:
        return "consu"
    if "service" in allowed:
        return "service"
    if "combo" in allowed:
        return "combo"
    if allowed_types:
        return allowed_types[0]
    return "product"


def upsert_partner(models, db, uid, pw, ref: str, vals: Dict[str, Any]) -> Tuple[str, int]:
    model = "res.partner"
    ids = odoo_search(models, db, uid, pw, model, [("ref", "=", ref)])
    if ids:
        odoo_write(models, db, uid, pw, model, ids, vals)
        return "UPDATE", ids[0]
    new_id = odoo_create(models, db, uid, pw, model, vals)
    return "CREATE", new_id


def upsert_product(models, db, uid, pw, sku: str, vals_template: Dict[str, Any]) -> Tuple[str, int]:
    # Match on product.product.default_code (Internal Reference)
    prod = odoo_search_read(models, db, uid, pw, "product.product", [("default_code", "=", sku)], ["id", "product_tmpl_id"])
    if prod:
        product_id = prod[0]["id"]
        tmpl_id = prod[0]["product_tmpl_id"][0]
        odoo_write(models, db, uid, pw, "product.template", [tmpl_id], vals_template)
        return "UPDATE", product_id

    # Create template, then set default_code on its single variant
    tmpl_id = odoo_create(models, db, uid, pw, "product.template", vals_template)
    variant = odoo_search_read(models, db, uid, pw, "product.product", [("product_tmpl_id", "=", tmpl_id)], ["id"])
    if variant:
        product_id = variant[0]["id"]
        odoo_write(models, db, uid, pw, "product.product", [product_id], {"default_code": sku})
        return "CREATE", product_id

    # fallback (shouldn't happen)
    return "CREATE", -1


# ----------------------------
# Entity syncs from core.*
# ----------------------------
def sync_partners(pg, models, db, uid, pw, partner_fields: set) -> List[Dict[str, Any]]:
    customer_stats = init_stats("customers")
    vendor_stats = init_stats("vendors")

    # Customers
    with pg.cursor() as cur:
        cur.execute("""
          SELECT customer_id, company_name, email, phone, billto_street, billto_city, billto_state, billto_zip, updated_at
          FROM core.customer
          ORDER BY customer_id
        """)
        rows = cur.fetchall()

    for customer_id, name, email, phone, street, city, state, zipc, updated_at in rows:
        key = str(customer_id).strip()
        if not key:
            continue
        customer_stats["total"] += 1
        if should_skip(pg, "customers", key, updated_at):
            insert_log(pg, "customers", key, "SKIP", "SKIPPED", "res.partner", None, "No changes since last sync", updated_at)
            customer_stats["skipped"] += 1
            continue

        vals = {
            "ref": key,
            "name": name,
            "email": email or False,
            "phone": phone or False,
            "street": street or False,
            "city": city or False,
            "state_id": False,  # optional: map state properly later
            "zip": zipc or False,
        }
        if "customer_rank" in partner_fields:
            vals["customer_rank"] = 1

        try:
            action, odoo_id = upsert_partner(models, db, uid, pw, key, vals)
            upsert_state(pg, "customers", key, "res.partner", odoo_id, updated_at, "SUCCESS", action)
            insert_log(pg, "customers", key, action, "SUCCESS", "res.partner", odoo_id, None, updated_at)
            if action == "CREATE":
                customer_stats["created"] += 1
            else:
                customer_stats["updated"] += 1
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            upsert_state(pg, "customers", key, "res.partner", None, updated_at, "FAILED", msg)
            insert_log(pg, "customers", key, "FAIL", "FAILED", "res.partner", None, msg, updated_at)
            customer_stats["failed"] += 1

    # Vendors
    with pg.cursor() as cur:
        cur.execute("""
          SELECT vendor_id, vendor_name, email, phone, street, city, state, zip, updated_at
          FROM core.vendor
          ORDER BY vendor_id
        """)
        rows = cur.fetchall()

    for vendor_id, name, email, phone, street, city, state, zipc, updated_at in rows:
        key = str(vendor_id).strip()
        if not key:
            continue
        vendor_stats["total"] += 1
        if should_skip(pg, "vendors", key, updated_at):
            insert_log(pg, "vendors", key, "SKIP", "SKIPPED", "res.partner", None, "No changes since last sync", updated_at)
            vendor_stats["skipped"] += 1
            continue

        vals = {
            "ref": key,
            "name": name,
            "email": email or False,
            "phone": phone or False,
            "street": street or False,
            "city": city or False,
            "state_id": False,
            "zip": zipc or False,
        }
        if "supplier_rank" in partner_fields:
            vals["supplier_rank"] = 1

        try:
            action, odoo_id = upsert_partner(models, db, uid, pw, key, vals)
            upsert_state(pg, "vendors", key, "res.partner", odoo_id, updated_at, "SUCCESS", action)
            insert_log(pg, "vendors", key, action, "SUCCESS", "res.partner", odoo_id, None, updated_at)
            if action == "CREATE":
                vendor_stats["created"] += 1
            else:
                vendor_stats["updated"] += 1
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            upsert_state(pg, "vendors", key, "res.partner", None, updated_at, "FAILED", msg)
            insert_log(pg, "vendors", key, "FAIL", "FAILED", "res.partner", None, msg, updated_at)
            vendor_stats["failed"] += 1

    return [customer_stats, vendor_stats]

def sync_items(pg, models, db, uid, pw, allowed_product_types: List[str]) -> Dict[str, Any]:
    item_stats = init_stats("items")
    with pg.cursor() as cur:
        cur.execute("""
          SELECT sku, product_name, product_type, sales_price_usd, standard_cost_usd, active, updated_at
          FROM core.item
          ORDER BY sku
        """)
        rows = cur.fetchall()

    for sku, name, ptype, list_price, cost, active, updated_at in rows:
        key = str(sku).strip()
        if not key:
            continue
        item_stats["total"] += 1
        if should_skip(pg, "items", key, updated_at):
            insert_log(pg, "items", key, "SKIP", "SKIPPED", "product.product", None, "No changes since last sync", updated_at)
            item_stats["skipped"] += 1
            continue

        vals_tmpl = {
            "name": name,
            "type": map_product_type(ptype, allowed_product_types),
            "list_price": float(list_price) if list_price is not None else 0.0,
            "standard_price": float(cost) if cost is not None else 0.0,
            "active": bool(active) if active is not None else True,
        }

        try:
            action, product_id = upsert_product(models, db, uid, pw, key, vals_tmpl)
            upsert_state(pg, "items", key, "product.product", product_id, updated_at, "SUCCESS", action)
            insert_log(pg, "items", key, action, "SUCCESS", "product.product", product_id, None, updated_at)
            if action == "CREATE":
                item_stats["created"] += 1
            else:
                item_stats["updated"] += 1
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            upsert_state(pg, "items", key, "product.product", None, updated_at, "FAILED", msg)
            insert_log(pg, "items", key, "FAIL", "FAILED", "product.product", None, msg, updated_at)
            item_stats["failed"] += 1

    return item_stats


def main():
    ap = argparse.ArgumentParser(description="Production-style sync: core.* -> Odoo via XML-RPC")
    ap.add_argument("--config", help="Path to ingest.ini")
    ap.add_argument("--entities", default="all", help=f"Comma list or 'all'. Supported: {','.join(SUPPORTED_ENTITIES)}")
    ap.add_argument("--list-entities", action="store_true", help="Print supported entities and exit")
    args = ap.parse_args()

    if args.list_entities:
        print(",".join(SUPPORTED_ENTITIES))
        return

    if not args.config:
        raise SystemExit("--config is required unless --list-entities is used")

    cfg = load_ini(args.config)
    entities = parse_entities_arg(args.entities)

    pg = pg_connect(cfg)
    url, db, uid, pw, models = odoo_connect(cfg)
    partner_fields = get_model_fields(models, db, uid, pw, "res.partner")
    product_type_values = get_selection_values(models, db, uid, pw, "product.template", "type")

    print(f"Odoo URL: {url}")
    print(f"Odoo DB : {db}")
    print(f"Entities: {entities}\n")
    print(f"Detected partner rank fields: customer_rank={'customer_rank' in partner_fields}, supplier_rank={'supplier_rank' in partner_fields}")
    print(f"Detected product.template.type values: {product_type_values}\n")

    summaries: List[Dict[str, Any]] = []

    try:
        if "partners" in entities:
            print("Syncing partners (customers/vendors) ...")
            summaries.extend(sync_partners(pg, models, db, uid, pw, partner_fields))
            print("Partners sync complete.\n")

        if "items" in entities:
            print("Syncing items (products) ...")
            summaries.append(sync_items(pg, models, db, uid, pw, product_type_values))
            print("Items sync complete.\n")

        print("Sync summary:")
        total_failed = 0
        for s in summaries:
            total_failed += int(s["failed"])
            print(
                f"  {s['entity']}: total={s['total']} created={s['created']} "
                f"updated={s['updated']} skipped={s['skipped']} failed={s['failed']}"
            )

        if total_failed > 0:
            print(f"\nCOMPLETED WITH FAILURES: {total_failed} records failed.")
            raise SystemExit(1)

        print("\nDone.")
    finally:
        pg.close()


if __name__ == "__main__":
    main()
