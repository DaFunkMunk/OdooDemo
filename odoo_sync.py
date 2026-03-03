import argparse
import configparser
import datetime as dt
import sys
import xmlrpc.client
from typing import Any, Dict, List, Optional, Tuple

import psycopg2

SUPPORTED_ENTITIES = ("partners", "items", "inventory", "po", "so", "bom")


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


def to_float_or(value: Any, default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except Exception:
        return default


def date_to_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m-%d")
    return str(value)


def model_exists(models, db, uid, pw, model: str) -> bool:
    cnt = models.execute_kw(db, uid, pw, "ir.model", "search_count", [[("model", "=", model)]])
    return bool(cnt)


def module_states(models, db, uid, pw, module_names: List[str]) -> Dict[str, str]:
    rows = models.execute_kw(
        db, uid, pw, "ir.module.module", "search_read",
        [[("name", "in", module_names)]],
        {"fields": ["name", "state"], "limit": len(module_names)},
    )
    states = {r["name"]: r["state"] for r in rows}
    for m in module_names:
        states.setdefault(m, "unknown")
    return states


def is_none_marshaled_fault(exc: Exception) -> bool:
    txt = str(exc)
    return "cannot marshal None unless allow_none is enabled" in txt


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


def find_partner_by_ref(models, db, uid, pw, ref: str) -> Optional[int]:
    rows = odoo_search_read(models, db, uid, pw, "res.partner", [("ref", "=", ref)], ["id"])
    return rows[0]["id"] if rows else None


def find_product_by_sku(models, db, uid, pw, sku: str) -> Optional[Dict[str, Any]]:
    rows = odoo_search_read(
        models, db, uid, pw, "product.product", [("default_code", "=", sku)],
        ["id", "default_code", "uom_id", "product_tmpl_id", "is_storable"],
    )
    return rows[0] if rows else None


def ensure_storable(models, db, uid, pw, product: Dict[str, Any]) -> None:
    if product.get("is_storable"):
        return
    tmpl_id = product["product_tmpl_id"][0]
    odoo_write(models, db, uid, pw, "product.template", [tmpl_id], {"is_storable": True})


def first_warehouse_info(models, db, uid, pw) -> Optional[Dict[str, Any]]:
    rows = odoo_search_read(models, db, uid, pw, "stock.warehouse", [], ["id", "name", "code", "lot_stock_id", "company_id"])
    return rows[0] if rows else None


def get_or_create_internal_location(
    models, db, uid, pw, parent_location_id: int, company_id: Optional[int], warehouse_code: str, location_code: str
) -> int:
    wh_name = f"SYNC-{warehouse_code}"
    rows = odoo_search_read(
        models, db, uid, pw, "stock.location",
        [("name", "=", wh_name), ("usage", "=", "internal"), ("location_id", "=", parent_location_id)],
        ["id"],
    )
    if rows:
        wh_loc_id = rows[0]["id"]
    else:
        vals = {"name": wh_name, "usage": "internal", "location_id": parent_location_id}
        if company_id:
            vals["company_id"] = company_id
        wh_loc_id = odoo_create(models, db, uid, pw, "stock.location", vals)

    child_name = location_code
    rows = odoo_search_read(
        models, db, uid, pw, "stock.location",
        [("name", "=", child_name), ("usage", "=", "internal"), ("location_id", "=", wh_loc_id)],
        ["id"],
    )
    if rows:
        return rows[0]["id"]

    vals = {"name": child_name, "usage": "internal", "location_id": wh_loc_id}
    if company_id:
        vals["company_id"] = company_id
    return odoo_create(models, db, uid, pw, "stock.location", vals)


def get_or_create_lot(models, db, uid, pw, lot_name: str, product_id: int) -> int:
    rows = odoo_search_read(
        models, db, uid, pw, "stock.lot",
        [("name", "=", lot_name), ("product_id", "=", product_id)],
        ["id"],
    )
    if rows:
        return rows[0]["id"]
    return odoo_create(models, db, uid, pw, "stock.lot", {"name": lot_name, "product_id": product_id})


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


def sync_inventory(pg, models, db, uid, pw) -> Dict[str, Any]:
    stats = init_stats("inventory")

    wh = first_warehouse_info(models, db, uid, pw)
    if not wh or not wh.get("lot_stock_id"):
        stats["failed"] += 1
        raise RuntimeError("No stock warehouse with lot_stock_id found in Odoo.")
    parent_stock_loc = wh["lot_stock_id"][0]
    company_id = wh["company_id"][0] if wh.get("company_id") else None

    with pg.cursor() as cur:
        cur.execute(
            """
            SELECT warehouse, location, sku, lot_or_serial, qty_on_hand, updated_at
            FROM core.inventory_on_hand
            ORDER BY warehouse, location, sku, lot_or_serial
            """
        )
        rows = cur.fetchall()

    for warehouse, location, sku, lot_or_serial, qty_on_hand, updated_at in rows:
        key = f"{warehouse}|{location}|{sku}|{lot_or_serial or ''}"
        stats["total"] += 1
        if should_skip(pg, "inventory", key, updated_at):
            insert_log(pg, "inventory", key, "SKIP", "SKIPPED", "stock.quant", None, "No changes since last sync", updated_at)
            stats["skipped"] += 1
            continue

        try:
            product = find_product_by_sku(models, db, uid, pw, str(sku))
            if not product:
                raise ValueError(f"SKU not found in Odoo: {sku}")
            ensure_storable(models, db, uid, pw, product)

            loc_id = get_or_create_internal_location(
                models, db, uid, pw, parent_stock_loc, company_id, str(warehouse), str(location)
            )

            lot_id = None
            lot_text = (str(lot_or_serial).strip() if lot_or_serial is not None else "")
            if lot_text:
                lot_id = get_or_create_lot(models, db, uid, pw, lot_text, product["id"])

            domain = [("product_id", "=", product["id"]), ("location_id", "=", loc_id)]
            domain.append(("lot_id", "=", lot_id if lot_id else False))
            existing = odoo_search_read(models, db, uid, pw, "stock.quant", domain, ["id"])
            inv_qty = to_float_or(qty_on_hand, 0.0)

            action = "CREATE"
            if existing:
                quant_id = existing[0]["id"]
                odoo_write(
                    models, db, uid, pw, "stock.quant", [quant_id],
                    {"inventory_quantity": inv_qty, "inventory_quantity_set": True},
                )
                action = "UPDATE"
            else:
                vals = {"product_id": product["id"], "location_id": loc_id, "inventory_quantity": inv_qty}
                if lot_id:
                    vals["lot_id"] = lot_id
                quant_id = odoo_create(models, db, uid, pw, "stock.quant", vals)

            try:
                models.execute_kw(db, uid, pw, "stock.quant", "action_apply_inventory", [[quant_id]])
            except Exception as apply_ex:
                # Odoo 19 XML-RPC may apply successfully but fail marshaling a None return value.
                if not is_none_marshaled_fault(apply_ex):
                    raise

            upsert_state(pg, "inventory", key, "stock.quant", quant_id, updated_at, "SUCCESS", action)
            insert_log(pg, "inventory", key, action, "SUCCESS", "stock.quant", quant_id, None, updated_at)
            if action == "CREATE":
                stats["created"] += 1
            else:
                stats["updated"] += 1
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            upsert_state(pg, "inventory", key, "stock.quant", None, updated_at, "FAILED", msg)
            insert_log(pg, "inventory", key, "FAIL", "FAILED", "stock.quant", None, msg, updated_at)
            stats["failed"] += 1

    return stats


def sync_purchase_orders(pg, models, db, uid, pw) -> Dict[str, Any]:
    stats = init_stats("po")

    with pg.cursor() as cur:
        cur.execute(
            """
            SELECT po_number, vendor_id, vendor_name, po_date, expected_receipt_date, status, updated_at
            FROM core.purchase_order_header
            ORDER BY po_number
            """
        )
        headers = cur.fetchall()

    for po_number, vendor_id, vendor_name, po_date, expected_receipt_date, status, updated_at in headers:
        key = str(po_number)
        stats["total"] += 1
        if should_skip(pg, "po", key, updated_at):
            insert_log(pg, "po", key, "SKIP", "SKIPPED", "purchase.order", None, "No changes since last sync", updated_at)
            stats["skipped"] += 1
            continue

        try:
            partner_id = find_partner_by_ref(models, db, uid, pw, str(vendor_id))
            if not partner_id:
                raise ValueError(f"Vendor not found in Odoo by ref: {vendor_id}")

            with pg.cursor() as cur:
                cur.execute(
                    """
                    SELECT line, sku, description, qty_ordered, unit_price_usd
                    FROM core.purchase_order_line
                    WHERE po_number = %s
                    ORDER BY line
                    """,
                    (po_number,),
                )
                lines = cur.fetchall()

            line_cmds: List[List[Any]] = [[5, 0, 0]]
            planned_dt = date_to_str(expected_receipt_date) or date_to_str(po_date) or date_to_str(updated_at)
            for line_no, sku, description, qty_ordered, unit_price_usd in lines:
                product = find_product_by_sku(models, db, uid, pw, str(sku))
                if not product:
                    raise ValueError(f"SKU not found in Odoo: {sku}")
                uom_id = product["uom_id"][0] if product.get("uom_id") else False
                line_vals = {
                    "product_id": product["id"],
                    "name": description or str(sku),
                    "product_qty": to_float_or(qty_ordered, 0.0),
                    "price_unit": to_float_or(unit_price_usd, 0.0),
                }
                if uom_id:
                    line_vals["product_uom_id"] = uom_id
                if planned_dt:
                    line_vals["date_planned"] = planned_dt
                line_cmds.append([0, 0, line_vals])

            vals = {
                "partner_id": partner_id,
                "origin": str(po_number),
                "partner_ref": str(po_number),
                "order_line": line_cmds,
            }
            if date_to_str(po_date):
                vals["date_order"] = date_to_str(po_date)

            existing = odoo_search_read(models, db, uid, pw, "purchase.order", [("origin", "=", str(po_number))], ["id"])
            if existing:
                order_id = existing[0]["id"]
                odoo_write(models, db, uid, pw, "purchase.order", [order_id], vals)
                action = "UPDATE"
            else:
                order_id = odoo_create(models, db, uid, pw, "purchase.order", vals)
                action = "CREATE"

            upsert_state(pg, "po", key, "purchase.order", order_id, updated_at, "SUCCESS", action)
            insert_log(pg, "po", key, action, "SUCCESS", "purchase.order", order_id, None, updated_at)
            if action == "CREATE":
                stats["created"] += 1
            else:
                stats["updated"] += 1
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            upsert_state(pg, "po", key, "purchase.order", None, updated_at, "FAILED", msg)
            insert_log(pg, "po", key, "FAIL", "FAILED", "purchase.order", None, msg, updated_at)
            stats["failed"] += 1

    return stats


def sync_sales_orders(pg, models, db, uid, pw) -> Dict[str, Any]:
    stats = init_stats("so")

    with pg.cursor() as cur:
        cur.execute(
            """
            SELECT so_number, customer_id, customer_name, order_date, promise_date, status, updated_at
            FROM core.sales_order_header
            ORDER BY so_number
            """
        )
        headers = cur.fetchall()

    for so_number, customer_id, customer_name, order_date, promise_date, status, updated_at in headers:
        key = str(so_number)
        stats["total"] += 1
        if should_skip(pg, "so", key, updated_at):
            insert_log(pg, "so", key, "SKIP", "SKIPPED", "sale.order", None, "No changes since last sync", updated_at)
            stats["skipped"] += 1
            continue

        try:
            partner_id = find_partner_by_ref(models, db, uid, pw, str(customer_id))
            if not partner_id:
                raise ValueError(f"Customer not found in Odoo by ref: {customer_id}")

            with pg.cursor() as cur:
                cur.execute(
                    """
                    SELECT line, sku, description, qty_ordered, unit_price_usd
                    FROM core.sales_order_line
                    WHERE so_number = %s
                    ORDER BY line
                    """,
                    (so_number,),
                )
                lines = cur.fetchall()

            line_cmds: List[List[Any]] = [[5, 0, 0]]
            for line_no, sku, description, qty_ordered, unit_price_usd in lines:
                product = find_product_by_sku(models, db, uid, pw, str(sku))
                if not product:
                    raise ValueError(f"SKU not found in Odoo: {sku}")
                uom_id = product["uom_id"][0] if product.get("uom_id") else False
                line_vals = {
                    "product_id": product["id"],
                    "name": description or str(sku),
                    "product_uom_qty": to_float_or(qty_ordered, 0.0),
                    "price_unit": to_float_or(unit_price_usd, 0.0),
                }
                if uom_id:
                    line_vals["product_uom_id"] = uom_id
                line_cmds.append([0, 0, line_vals])

            vals = {
                "partner_id": partner_id,
                "origin": str(so_number),
                "client_order_ref": str(so_number),
                "order_line": line_cmds,
            }
            if date_to_str(order_date):
                vals["date_order"] = date_to_str(order_date)
            if date_to_str(promise_date):
                vals["validity_date"] = date_to_str(promise_date)

            existing = odoo_search_read(models, db, uid, pw, "sale.order", [("origin", "=", str(so_number))], ["id"])
            if existing:
                order_id = existing[0]["id"]
                odoo_write(models, db, uid, pw, "sale.order", [order_id], vals)
                action = "UPDATE"
            else:
                order_id = odoo_create(models, db, uid, pw, "sale.order", vals)
                action = "CREATE"

            upsert_state(pg, "so", key, "sale.order", order_id, updated_at, "SUCCESS", action)
            insert_log(pg, "so", key, action, "SUCCESS", "sale.order", order_id, None, updated_at)
            if action == "CREATE":
                stats["created"] += 1
            else:
                stats["updated"] += 1
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            upsert_state(pg, "so", key, "sale.order", None, updated_at, "FAILED", msg)
            insert_log(pg, "so", key, "FAIL", "FAILED", "sale.order", None, msg, updated_at)
            stats["failed"] += 1

    return stats


def sync_bom(pg, models, db, uid, pw, bom_type_options: List[str]) -> Dict[str, Any]:
    stats = init_stats("bom")
    bom_type = "normal" if "normal" in bom_type_options else (bom_type_options[0] if bom_type_options else False)

    with pg.cursor() as cur:
        cur.execute(
            """
            SELECT bom_id, parent_sku, revision, updated_at
            FROM core.bom_header
            ORDER BY bom_id
            """
        )
        headers = cur.fetchall()

    for bom_id, parent_sku, revision, updated_at in headers:
        key = f"{parent_sku}|{revision}"
        stats["total"] += 1
        if should_skip(pg, "bom", key, updated_at):
            insert_log(pg, "bom", key, "SKIP", "SKIPPED", "mrp.bom", None, "No changes since last sync", updated_at)
            stats["skipped"] += 1
            continue

        try:
            parent = find_product_by_sku(models, db, uid, pw, str(parent_sku))
            if not parent:
                raise ValueError(f"Parent SKU not found in Odoo: {parent_sku}")

            with pg.cursor() as cur:
                cur.execute(
                    """
                    SELECT line_num, component_sku, component_qty
                    FROM core.bom_line
                    WHERE bom_id = %s
                    ORDER BY line_num
                    """,
                    (bom_id,),
                )
                lines = cur.fetchall()

            line_cmds: List[List[Any]] = [[5, 0, 0]]
            for line_num, component_sku, component_qty in lines:
                comp = find_product_by_sku(models, db, uid, pw, str(component_sku))
                if not comp:
                    raise ValueError(f"Component SKU not found in Odoo: {component_sku}")
                uom_id = comp["uom_id"][0] if comp.get("uom_id") else False
                vals = {"product_id": comp["id"], "product_qty": to_float_or(component_qty, 0.0)}
                if uom_id:
                    vals["product_uom_id"] = uom_id
                line_cmds.append([0, 0, vals])

            code = f"{parent_sku}:{revision}"
            vals = {
                "code": code,
                "product_tmpl_id": parent["product_tmpl_id"][0],
                "product_qty": 1.0,
                "bom_line_ids": line_cmds,
            }
            if bom_type:
                vals["type"] = bom_type

            existing = odoo_search_read(models, db, uid, pw, "mrp.bom", [("code", "=", code)], ["id"])
            if existing:
                rec_id = existing[0]["id"]
                odoo_write(models, db, uid, pw, "mrp.bom", [rec_id], vals)
                action = "UPDATE"
            else:
                rec_id = odoo_create(models, db, uid, pw, "mrp.bom", vals)
                action = "CREATE"

            upsert_state(pg, "bom", key, "mrp.bom", rec_id, updated_at, "SUCCESS", action)
            insert_log(pg, "bom", key, action, "SUCCESS", "mrp.bom", rec_id, None, updated_at)
            if action == "CREATE":
                stats["created"] += 1
            else:
                stats["updated"] += 1
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            upsert_state(pg, "bom", key, "mrp.bom", None, updated_at, "FAILED", msg)
            insert_log(pg, "bom", key, "FAIL", "FAILED", "mrp.bom", None, msg, updated_at)
            stats["failed"] += 1

    return stats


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
    bom_type_values: List[str] = []
    if model_exists(models, db, uid, pw, "mrp.bom"):
        bom_type_values = get_selection_values(models, db, uid, pw, "mrp.bom", "type")

    mod_states = module_states(models, db, uid, pw, ["stock", "purchase", "sale_management", "mrp"])

    print(f"Odoo URL: {url}")
    print(f"Odoo DB : {db}")
    print(f"Entities: {entities}\n")
    print(f"Detected partner rank fields: customer_rank={'customer_rank' in partner_fields}, supplier_rank={'supplier_rank' in partner_fields}")
    print(f"Detected product.template.type values: {product_type_values}\n")
    print(
        "Module states: "
        f"stock={mod_states.get('stock')}, purchase={mod_states.get('purchase')}, "
        f"sale_management={mod_states.get('sale_management')}, mrp={mod_states.get('mrp')}\n"
    )

    summaries: List[Dict[str, Any]] = []
    preflight_errors: List[str] = []

    required_models = {
        "partners": ["res.partner"],
        "items": ["product.template", "product.product"],
        "inventory": ["stock.quant", "stock.location", "stock.warehouse"],
        "po": ["purchase.order", "purchase.order.line"],
        "so": ["sale.order", "sale.order.line"],
        "bom": ["mrp.bom", "mrp.bom.line"],
    }
    for ent in entities:
        missing = [m for m in required_models.get(ent, []) if not model_exists(models, db, uid, pw, m)]
        if missing:
            preflight_errors.append(f"{ent}: missing Odoo model(s): {', '.join(missing)}")

    if preflight_errors:
        print("Preflight checks failed:")
        for e in preflight_errors:
            print(f"  - {e}")
        print("\nInstall missing Odoo apps (Purchase, Sales, Manufacturing) and retry.")
        raise SystemExit(1)

    try:
        if "partners" in entities:
            print("Syncing partners (customers/vendors) ...")
            summaries.extend(sync_partners(pg, models, db, uid, pw, partner_fields))
            print("Partners sync complete.\n")

        if "items" in entities:
            print("Syncing items (products) ...")
            summaries.append(sync_items(pg, models, db, uid, pw, product_type_values))
            print("Items sync complete.\n")

        if "inventory" in entities:
            print("Syncing inventory on hand ...")
            summaries.append(sync_inventory(pg, models, db, uid, pw))
            print("Inventory sync complete.\n")

        if "po" in entities:
            print("Syncing purchase orders ...")
            summaries.append(sync_purchase_orders(pg, models, db, uid, pw))
            print("Purchase order sync complete.\n")

        if "so" in entities:
            print("Syncing sales orders ...")
            summaries.append(sync_sales_orders(pg, models, db, uid, pw))
            print("Sales order sync complete.\n")

        if "bom" in entities:
            print("Syncing BOMs ...")
            summaries.append(sync_bom(pg, models, db, uid, pw, bom_type_values))
            print("BOM sync complete.\n")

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
