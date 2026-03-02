import argparse
import configparser
import csv
import io
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Tuple

import pandas as pd
import psycopg2


def norm_col(s: str) -> str:
    """Normalize column names for matching (remove non-alnum, lowercase)."""
    if s is None:
        return ""
    s = str(s).strip().lower()
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def parse_csv_list(s: str) -> List[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


# normalized incoming header -> canonical staging column
SYNONYMS: Dict[str, Dict[str, str]] = {
    "customers": {
        norm_col("CustomerID"): "customer_id",
        norm_col("Customer ID"): "customer_id",
        norm_col("CompanyName"): "company_name",
        norm_col("Company Name"): "company_name",
        norm_col("PrimaryContact"): "primary_contact",
        norm_col("Primary Contact"): "primary_contact",
        norm_col("Contact"): "primary_contact",
        norm_col("Email"): "email",
        norm_col("E-mail"): "email",
        norm_col("Email Address"): "email",
        norm_col("Phone"): "phone",
        norm_col("Phone#"): "phone",
        norm_col("BillTo_Street"): "billto_street",
        norm_col("Bill To Street"): "billto_street",
        norm_col("BillTo Street"): "billto_street",
        norm_col("BillTo_City"): "billto_city",
        norm_col("BillTo City"): "billto_city",
        norm_col("BillTo_State"): "billto_state",
        norm_col("BillTo State"): "billto_state",
        norm_col("BillTo_Zip"): "billto_zip",
        norm_col("Zip"): "billto_zip",
        norm_col("Postal Code"): "billto_zip",
        norm_col("ShipTo_SameAsBillTo"): "shipto_sameasbillto",
        norm_col("ShipToSameAsBillTo"): "shipto_sameasbillto",
        norm_col("PaymentTerms"): "payment_terms",
        norm_col("Payment Terms"): "payment_terms",
        norm_col("Terms"): "payment_terms",
        norm_col("CreditLimitUSD"): "credit_limit_usd",
        norm_col("Credit Limit"): "credit_limit_usd",
        norm_col("TaxExempt"): "tax_exempt",
        norm_col("Tax Exempt"): "tax_exempt",
    },
    "vendors": {
        norm_col("VendorID"): "vendor_id",
        norm_col("Vendor ID"): "vendor_id",
        norm_col("VendorName"): "vendor_name",
        norm_col("Vendor Name"): "vendor_name",
        norm_col("PrimaryContact"): "primary_contact",
        norm_col("Primary Contact"): "primary_contact",
        norm_col("Contact"): "primary_contact",
        norm_col("Email"): "email",
        norm_col("Email Address"): "email",
        norm_col("Phone"): "phone",
        norm_col("Street"): "street",
        norm_col("Street Address"): "street",
        norm_col("City"): "city",
        norm_col("State"): "state",
        norm_col("Zip"): "zip",
        norm_col("Postal Code"): "zip",
        norm_col("PaymentTerms"): "payment_terms",
        norm_col("Terms"): "payment_terms",
        norm_col("LeadTimeDays"): "leadtimedays",
        norm_col("Lead Time (Days)"): "leadtimedays",
        norm_col("PreferredVendor"): "preferredvendor",
        norm_col("Preferred Vendor"): "preferredvendor",
    },
    "items": {
        norm_col("SKU"): "sku",
        norm_col("ProductName"): "productname",
        norm_col("Product Name"): "productname",
        norm_col("ProductType"): "producttype",
        norm_col("Type"): "producttype",
        norm_col("UoM"): "uom",
        norm_col("Category"): "category",
        norm_col("SalesPriceUSD"): "salespriceusd",
        norm_col("Sales Price USD"): "salespriceusd",
        norm_col("List Price"): "salespriceusd",
        norm_col("StandardCostUSD"): "standardcostusd",
        norm_col("Standard Cost USD"): "standardcostusd",
        norm_col("Std Cost"): "standardcostusd",
        norm_col("Tracking"): "tracking",
        norm_col("PrimaryVendorID"): "primaryvendorid",
        norm_col("Primary Vendor"): "primaryvendorid",
        norm_col("MinQty"): "minqty",
        norm_col("ReorderQty"): "reorderqty",
        norm_col("LeadTimeDays"): "leadtimedays",
        norm_col("Lead Time"): "leadtimedays",
        norm_col("Active"): "active",
    },
    "bom": {
        norm_col("ParentSKU"): "parentsku",
        norm_col("Parent SKU"): "parentsku",
        norm_col("Revision"): "revision",
        norm_col("ComponentSKU"): "componentsku",
        norm_col("Component SKU"): "componentsku",
        norm_col("ComponentQty"): "componentqty",
        norm_col("Component Qty"): "componentqty",
        norm_col("Qty"): "componentqty",
        norm_col("UoM"): "uom",
        norm_col("ScrapPct"): "scrappct",
        norm_col("Scrap %"): "scrappct",
        norm_col("EffectiveDate"): "effectivedate",
        norm_col("Effective Date"): "effectivedate",
        norm_col("Notes"): "notes",
    },
    "inventory": {
        norm_col("Warehouse"): "warehouse",
        norm_col("Location"): "location",
        norm_col("SKU"): "sku",
        norm_col("LotOrSerial"): "lotorserial",
        norm_col("Lot Or Serial"): "lotorserial",
        norm_col("QtyOnHand"): "qtyonhand",
        norm_col("Qty On Hand"): "qtyonhand",
        norm_col("UoM"): "uom",
        norm_col("UnitCostUSD"): "unitcostusd",
        norm_col("Unit Cost USD"): "unitcostusd",
        norm_col("LastCountDate"): "lastcountdate",
        norm_col("Last Count Date"): "lastcountdate",
    },
    "po_lines": {
        norm_col("PO_Number"): "po_number",
        norm_col("VendorID"): "vendorid",
        norm_col("VendorName"): "vendorname",
        norm_col("PO_Date"): "po_date",
        norm_col("Expected_Receipt_Date"): "expected_receipt_date",
        norm_col("Status"): "status",
        norm_col("Line"): "line",
        norm_col("SKU"): "sku",
        norm_col("Description"): "description",
        norm_col("QtyOrdered"): "qtyordered",
        norm_col("QtyReceived"): "qtyreceived",
        norm_col("UnitPriceUSD"): "unitpriceusd",
        norm_col("Warehouse"): "warehouse",
        norm_col("ReceiptRef"): "receiptref",
    },
    "so_lines": {
        norm_col("SO_Number"): "so_number",
        norm_col("CustomerID"): "customerid",
        norm_col("CustomerName"): "customername",
        norm_col("Order_Date"): "order_date",
        norm_col("Promise_Date"): "promise_date",
        norm_col("Status"): "status",
        norm_col("Line"): "line",
        norm_col("SKU"): "sku",
        norm_col("Description"): "description",
        norm_col("QtyOrdered"): "qtyordered",
        norm_col("QtyShipped"): "qtyshipped",
        norm_col("UnitPriceUSD"): "unitpriceusd",
        norm_col("Warehouse"): "warehouse",
        norm_col("ShipmentRef"): "shipmentref",
        norm_col("InvoiceRef"): "invoiceref",
    },
}


@dataclass
class EntityConfig:
    name: str
    sheet_clean: str
    sheet_dirty: str
    stage_table: str
    procedure: str
    key_field: str
    expected_headers: List[str]


def load_ini(path: str) -> Tuple[dict, dict, dict, dict]:
    cfg = configparser.ConfigParser()
    read_ok = cfg.read(path)
    if not read_ok:
        raise SystemExit(f"Could not read config: {path}")

    if not cfg.has_section("db"):
        raise SystemExit("Missing [db] section in ingest.ini")

    db = dict(cfg["db"])
    loader = dict(cfg["loader"]) if cfg.has_section("loader") else {}

    packs = {}
    entities = {}

    for section in cfg.sections():
        if section.startswith("pack:"):
            packs[section.split("pack:", 1)[1]] = dict(cfg[section])
        elif section.startswith("entity:"):
            entities[section.split("entity:", 1)[1]] = dict(cfg[section])

    return db, loader, packs, entities


def workbook_sheetnames(xlsx_path: str) -> List[str]:
    xl = pd.ExcelFile(xlsx_path, engine="openpyxl")
    return xl.sheet_names


def find_header_row(xlsx_path: str, sheet: str, expected_headers: List[str], scan_rows: int) -> int:
    df = pd.read_excel(xlsx_path, sheet_name=sheet, header=None, nrows=scan_rows, engine="openpyxl")
    expected_norm = {norm_col(h) for h in expected_headers}

    for i in range(len(df)):
        row_vals = [v for v in df.iloc[i].tolist() if pd.notna(v)]
        if not row_vals:
            continue

        tokens = [norm_col(v) for v in row_vals if str(v).strip()]
        if not tokens:
            continue

        hits = sum(1 for t in tokens if t in expected_norm)
        min_hits = max(3, len(expected_headers) // 4)
        if hits >= min_hits:
            return i

    return 0


def read_sheet_as_df(xlsx_path: str, sheet: str, header_row: int) -> pd.DataFrame:
    df = pd.read_excel(
        xlsx_path,
        sheet_name=sheet,
        header=header_row,
        dtype=str,
        keep_default_na=False,
        engine="openpyxl",
    )
    # pandas 2.x/3.x-safe string trimming
    df = df.apply(lambda col: col.map(lambda x: x.strip() if isinstance(x, str) else x))

    df = df.replace({"": None})
    df = df.dropna(how="all")
    df = df.fillna("")
    return df


def map_to_stage_columns(entity_name: str, df: pd.DataFrame) -> pd.DataFrame:
    syn = SYNONYMS.get(entity_name, {})
    rename_map = {}
    for col in df.columns:
        n = norm_col(col)
        if n in syn:
            rename_map[col] = syn[n]
    return df.rename(columns=rename_map)


def split_schema_table(qualified: str) -> Tuple[str, str]:
    if "." in qualified:
        s, t = qualified.split(".", 1)
        return s.strip(), t.strip()
    return "public", qualified.strip()


def get_table_columns(conn, qualified_table: str) -> List[str]:
    schema, table = split_schema_table(qualified_table)
    q = """
    SELECT column_name
    FROM information_schema.columns
    WHERE table_schema = %s AND table_name = %s
    ORDER BY ordinal_position
    """
    with conn.cursor() as cur:
        cur.execute(q, (schema, table))
        cols = [r[0] for r in cur.fetchall()]

    # skip auto-default timestamp columns
    cols = [c for c in cols if c not in ("ingested_at",)]
    return cols


def insert_batch(conn, entity: str, source_file: str) -> int:
    q = "INSERT INTO ingest.batch(entity, source_file) VALUES (%s, %s) RETURNING batch_id"
    with conn.cursor() as cur:
        cur.execute(q, (entity, source_file))
        batch_id = cur.fetchone()[0]
    conn.commit()
    return batch_id


def mark_batch_failed(conn, batch_id: int, err: Exception) -> None:
    """
    If a run crashes after a batch row is created, mark it FAILED so it doesn't stay RUNNING forever.
    Stores a short error message in ingest.batch.notes.
    """
    if not batch_id:
        return

    # If the current transaction is in an aborted state, rollback before attempting the UPDATE
    try:
        conn.rollback()
    except Exception:
        pass

    msg = f"{type(err).__name__}: {err}"
    if len(msg) > 500:
        msg = msg[:497] + "..."

    q = """
    UPDATE ingest.batch
    SET status = 'FAILED',
        ended_at = now(),
        notes = %s
    WHERE batch_id = %s
      AND status = 'RUNNING'
    """
    try:
        with conn.cursor() as cur:
            cur.execute(q, (msg, batch_id))
        conn.commit()
    except Exception:
        # Don't hide the original exception if this update fails
        try:
            conn.rollback()
        except Exception:
            pass


def copy_dataframe(conn, table: str, cols: List[str], df: pd.DataFrame) -> None:
    df = df[cols]

    buf = io.StringIO()
    df.to_csv(buf, index=False, header=False, quoting=csv.QUOTE_MINIMAL)
    buf.seek(0)

    schema, tname = split_schema_table(table)
    col_list = ", ".join([f'"{c}"' for c in cols])
    sql = f'COPY "{schema}"."{tname}" ({col_list}) FROM STDIN WITH (FORMAT CSV)'

    with conn.cursor() as cur:
        cur.copy_expert(sql, buf)
    conn.commit()


def call_procedure(conn, proc: str, batch_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(f"CALL {proc}(%s);", (batch_id,))
    conn.commit()


def fetch_batch_summary(conn, batch_id: int) -> dict:
    q = """
    SELECT batch_id, entity, status, rows_in, rows_valid, rows_error, started_at, ended_at
    FROM ingest.batch
    WHERE batch_id=%s
    """
    with conn.cursor() as cur:
        cur.execute(q, (batch_id,))
        row = cur.fetchone()
    if not row:
        return {}
    keys = ["batch_id", "entity", "status", "rows_in", "rows_valid", "rows_error", "started_at", "ended_at"]
    return dict(zip(keys, row))


def main():
    ap = argparse.ArgumentParser(description="Excel → stg.* → core.process_* demo loader")
    ap.add_argument("--config", required=True, help="Path to ingest.ini")
    ap.add_argument("--pack", required=True, help="Pack name (partners | items_bom | ops)")
    ap.add_argument("--file", required=True, help="Path to Excel workbook")
    args = ap.parse_args()

    if not os.path.exists(args.file):
        raise SystemExit(f"File not found: {args.file}")

    db_cfg, loader_cfg, packs_cfg, entities_cfg = load_ini(args.config)

    if args.pack not in packs_cfg:
        raise SystemExit(f"Unknown pack '{args.pack}'. Check [pack:{args.pack}] in {args.config}")

    scan_rows = int(loader_cfg.get("header_scan_rows", "60"))
    entity_names = parse_csv_list(packs_cfg[args.pack].get("entities", ""))

    if not entity_names:
        raise SystemExit(f"No entities configured for pack '{args.pack}'")

    sheetnames = workbook_sheetnames(args.file)

    conn = psycopg2.connect(
        host=db_cfg["host"],
        port=int(db_cfg["port"]),
        dbname=db_cfg["database"],
        user=db_cfg["user"],
        password=db_cfg["password"],
    )

    print(f"\nWorkbook: {args.file}")
    print(f"Sheets: {sheetnames}\n")

    try:
        for en in entity_names:
            if en not in entities_cfg:
                raise SystemExit(f"Missing [entity:{en}] section in {args.config}")

            e = entities_cfg[en]
            ec = EntityConfig(
                name=en,
                sheet_clean=e["sheet_clean"],
                sheet_dirty=e["sheet_dirty"],
                stage_table=e["stage_table"],
                procedure=e["procedure"],
                key_field=e["key_field"],
                expected_headers=parse_csv_list(e.get("expected_headers", "")),
            )

            if ec.sheet_dirty in sheetnames:
                sheet = ec.sheet_dirty
            elif ec.sheet_clean in sheetnames:
                sheet = ec.sheet_clean
            else:
                raise SystemExit(f"[{en}] Neither '{ec.sheet_dirty}' nor '{ec.sheet_clean}' found in workbook.")

            header_row = find_header_row(args.file, sheet, ec.expected_headers, scan_rows=scan_rows)
            df = read_sheet_as_df(args.file, sheet, header_row=header_row)
            df = map_to_stage_columns(ec.name, df)

            stage_cols = get_table_columns(conn, ec.stage_table)

            excel_first_data_row = header_row + 2
            df["_row_num"] = [excel_first_data_row + i for i in range(len(df))]

            if ec.key_field not in df.columns:
                df[ec.key_field] = ""

            # Drop common junk rows: blank key
            df = df[df[ec.key_field].astype(str).str.strip() != ""]

            batch_id = insert_batch(conn, ec.name, os.path.abspath(args.file))

            try:
                load = pd.DataFrame(index=df.index)
                for c in stage_cols:
                    if c == "batch_id":
                        load[c] = batch_id
                    elif c == "row_num":
                        load[c] = df["_row_num"].astype(int)
                    elif c == "source_file":
                        load[c] = os.path.abspath(args.file)
                    elif c == "source_sheet":
                        load[c] = sheet
                    else:
                        load[c] = df[c] if c in df.columns else ""

                print(f"== {ec.name.upper()} ==")
                print(f"  sheet: {sheet} (header row index {header_row})")
                print(f"  stage: {ec.stage_table}")
                print(f"  proc : {ec.procedure}")
                print(f"  rows : {len(load)}")

                copy_dataframe(conn, ec.stage_table, stage_cols, load)
                call_procedure(conn, ec.procedure, batch_id)

                summary = fetch_batch_summary(conn, batch_id)
                print(
                    f"  batch: {batch_id}  status={summary.get('status')}  "
                    f"in={summary.get('rows_in')}  ok={summary.get('rows_valid')}  err={summary.get('rows_error')}\n"
                )

            except Exception as ex:
                mark_batch_failed(conn, batch_id, ex)
                raise

        print("Done.\n")

    finally:
        conn.close()


if __name__ == "__main__":
    main()
