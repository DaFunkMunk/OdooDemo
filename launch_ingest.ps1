param(
  [ValidateSet('partners','items_bom','ops','sync_odoo')]
  [string]$Pack
)

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$bat = Join-Path $PSScriptRoot 'ingest.bat'
$ini = Join-Path $PSScriptRoot 'ingest.ini'
$venvPy = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$odooSyncPy = Join-Path $PSScriptRoot 'odoo_sync.py'

function Select-ExcelFile([string]$InitialDir) {
  Add-Type -AssemblyName System.Windows.Forms
  $dlg = New-Object System.Windows.Forms.OpenFileDialog
  $dlg.Filter = "Excel files (*.xlsx)|*.xlsx|All files (*.*)|*.*"
  $dlg.InitialDirectory = $InitialDir
  $dlg.Multiselect = $false
  if ($dlg.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
    throw "No file selected."
  }
  return $dlg.FileName
}

function Confirm-Proceed([string]$Title, [string[]]$Lines) {
  Write-Host "`n================ PREVIEW ================" -ForegroundColor Yellow
  Write-Host $Title -ForegroundColor Yellow
  foreach ($l in $Lines) { Write-Host $l }
  Write-Host "=========================================" -ForegroundColor Yellow

  $ans = Read-Host "Proceed? (Y/N)"
  return ($ans -match '^(Y|y|YES|yes)$')
}

function Show-BatchSummaryForFile([string]$FilePath, [datetime]$StartTime) {
  if (-not (Test-Path $venvPy)) {
    Write-Host "NOTE: .venv python not found at $venvPy. Skipping batch summary." -ForegroundColor Yellow
    return
  }
  if (-not (Test-Path $ini)) {
    Write-Host "NOTE: ingest.ini not found at $ini. Skipping batch summary." -ForegroundColor Yellow
    return
  }

  $env:INGEST_INI   = $ini
  $env:INGEST_FILE  = $FilePath
  $env:INGEST_START = $StartTime.ToString("o")

  $tmpPy = Join-Path $env:TEMP ("ingest_batch_summary_{0}.py" -f ([guid]::NewGuid().ToString("N")))

  $pyScript = @'
import os, sys, configparser
from datetime import datetime, timedelta, timezone
import psycopg2

ini_path = os.environ.get("INGEST_INI")
file_path = os.environ.get("INGEST_FILE")
start_iso = os.environ.get("INGEST_START")
base = os.path.basename(file_path or "")

cfg = configparser.ConfigParser()
cfg.read(ini_path)
db = cfg["db"]

start_dt = None
if start_iso:
    try:
        start_dt = datetime.fromisoformat(start_iso)
    except Exception:
        start_dt = None

if start_dt is None:
    start_dt = datetime.now(timezone.utc) - timedelta(minutes=30)

conn = psycopg2.connect(
    host=db["host"],
    port=int(db["port"]),
    dbname=db["database"],
    user=db["user"],
    password=db["password"],
)

pattern = f"%{base}%"

q = """
SELECT batch_id, entity, status, rows_in, rows_valid, rows_error, started_at
FROM ingest.batch
WHERE started_at >= %s
  AND (source_file = %s OR source_file ILIKE %s)
ORDER BY batch_id DESC;
"""

with conn.cursor() as cur:
    cur.execute(q, (start_dt, file_path, pattern))
    rows = cur.fetchall()

if not rows:
    q2 = """
    SELECT batch_id, entity, status, rows_in, rows_valid, rows_error, started_at
    FROM ingest.batch
    WHERE started_at > now() - interval '2 hours'
      AND (source_file = %s OR source_file ILIKE %s)
    ORDER BY batch_id DESC;
    """
    with conn.cursor() as cur:
        cur.execute(q2, (file_path, pattern))
        rows = cur.fetchall()

conn.close()

print("")
print("Batch Summary (this file):")
if not rows:
    print("  (no ingest.batch rows found for this file yet)")
    sys.exit(0)

total_ok = 0
total_err = 0
for b_id, ent, status, rin, rvalid, rerr, started_at in rows:
    ok = int(rvalid or 0)
    er = int(rerr or 0)
    total_ok += ok
    total_err += er
    print(f"  batch_id={b_id}  entity={ent}  status={status}  in={rin}  ok={ok}  err={er}")

print(f"ROW RESULTS: OK={total_ok}  ERR={total_err}")
'@

  try {
    Set-Content -Path $tmpPy -Value $pyScript -Encoding UTF8
    Write-Host "`nBatch Summary (this run):" -ForegroundColor Yellow
    $out = & $venvPy $tmpPy 2>&1
    if ($out) { $out | ForEach-Object { Write-Host $_ } }
  }
  catch {
    Write-Host "NOTE: Batch summary failed (non-fatal): $($_.Exception.Message)" -ForegroundColor Yellow
  }
  finally {
    Remove-Item $tmpPy -ErrorAction SilentlyContinue
    Remove-Item Env:\INGEST_INI   -ErrorAction SilentlyContinue
    Remove-Item Env:\INGEST_FILE  -ErrorAction SilentlyContinue
    Remove-Item Env:\INGEST_START -ErrorAction SilentlyContinue
  }
}

function Invoke-IngestBat([string]$PackName, [string]$FilePath) {
  if (-not (Test-Path $FilePath)) {
    Write-Host "File not found: $FilePath" -ForegroundColor Red
    return $false
  }

  $startTime = Get-Date

  $cmdLine = "`"$bat`" $PackName `"$FilePath`""
  $out = & cmd.exe /c $cmdLine 2>&1
  if ($out) { $out | ForEach-Object { Write-Host $_ } }
  $exit = $LASTEXITCODE

  if ($exit -ne 0) {
    Write-Host "`nFAILED (exit $exit) for: $FilePath" -ForegroundColor Red
    Write-Host "^^^ Error details are shown above. The loop will continue." -ForegroundColor Yellow
    Show-BatchSummaryForFile $FilePath $startTime
    return $false
  }

  Write-Host "`nSUCCESS for: $FilePath" -ForegroundColor Green
  Show-BatchSummaryForFile $FilePath $startTime
  return $true
}

function Invoke-OdooSync {
  if (-not (Test-Path $venvPy)) {
    Write-Host "ERROR: .venv python not found: $venvPy" -ForegroundColor Red
    return $false
  }
  if (-not (Test-Path $ini)) {
    Write-Host "ERROR: ingest.ini not found: $ini" -ForegroundColor Red
    return $false
  }
  if (-not (Test-Path $odooSyncPy)) {
    Write-Host "ERROR: odoo_sync.py not found: $odooSyncPy" -ForegroundColor Red
    return $false
  }

  $supportedCsv = (& $venvPy $odooSyncPy --list-entities 2>$null | Select-Object -First 1)
  if (-not $supportedCsv) {
    Write-Host "ERROR: Could not determine supported sync entities from $odooSyncPy" -ForegroundColor Red
    return $false
  }

  Write-Host "`nSelect Odoo sync entities:" -ForegroundColor Cyan
  Write-Host "  Supported: $supportedCsv"
  Write-Host "  Enter comma list (example: partners,items) or ALL"
  $entityChoice = Read-Host "Entities [default: ALL]"
  if ([string]::IsNullOrWhiteSpace($entityChoice)) {
    $entityChoice = "all"
  }

  $title = "Odoo Sync"
  $lines = @(
    "Action : core.* -> Odoo (XML-RPC upsert)",
    "Supported: $supportedCsv",
    "Selected : $entityChoice",
    "Script : $odooSyncPy",
    "Config : $ini"
  )
  if (-not (Confirm-Proceed -Title $title -Lines $lines)) {
    Write-Host "Cancelled." -ForegroundColor Yellow
    return $true
  }

  Write-Host "`nRunning Odoo sync (entities: $entityChoice)..." -ForegroundColor Cyan
  $out = & $venvPy $odooSyncPy --config $ini --entities $entityChoice 2>&1
  if ($out) { $out | ForEach-Object { Write-Host $_ } }
  $exit = $LASTEXITCODE

  if ($exit -ne 0) {
    Write-Host "`nODOO SYNC FAILED (exit $exit)" -ForegroundColor Red
    return $false
  }

  Write-Host "`nODOO SYNC SUCCESS" -ForegroundColor Green
  return $true
}

function Select-Pack([string]$CurrentPack) {
  if ($CurrentPack) { return $CurrentPack }
  Write-Host "Select pack:" -ForegroundColor Cyan
  Write-Host "  1) partners    (Customers/Vendors)"
  Write-Host "  2) items_bom   (Items + BOM)"
  Write-Host "  3) ops         (Inventory + PO + SO)"
  Write-Host "  4) sync_odoo   (Sync core -> Odoo: select entities)"
  $choice = Read-Host "Enter 1-4"
  switch ($choice) {
    '1' { return 'partners' }
    '2' { return 'items_bom' }
    '3' { return 'ops' }
    '4' { return 'sync_odoo' }
    default { throw "Invalid selection." }
  }
}

function Get-DefaultDir([string]$PackName) {
  $d = switch ($PackName) {
    'partners'  { Join-Path $PSScriptRoot 'Legacy_PCV' }
    'items_bom' { Join-Path $PSScriptRoot 'Legact_Items&BOM' }
    'ops'       { Join-Path $PSScriptRoot 'Legact_Inventory_POSO' }
    default     { $PSScriptRoot }
  }
  if (-not (Test-Path $d)) { return $PSScriptRoot }
  return $d
}

do {
  $Pack = Select-Pack $Pack

  if ($Pack -eq 'sync_odoo') {
    $ok = Invoke-OdooSync
    Write-Host "`nACTION RESULT: " -NoNewline -ForegroundColor Cyan
    Write-Host ($(if ($ok) { "OK" } else { "FAILED" })) -ForegroundColor ($(if ($ok) { "Green" } else { "Red" }))
  }
  else {
    $defaultDir = Get-DefaultDir $Pack

    Write-Host "`nSelect run mode:" -ForegroundColor Cyan
    Write-Host "  1) Choose ONE file"
    Write-Host "  2) Ingest ALL .xlsx files in the folder"
    $mode = Read-Host "Enter 1-2"

    $selectedFiles = @()

    switch ($mode) {
      '1' { $selectedFiles = @( Select-ExcelFile $defaultDir ) }
      '2' {
        $files = Get-ChildItem $defaultDir -Filter '*.xlsx' -File | Sort-Object Name
        if (-not $files -or $files.Count -eq 0) { throw "No .xlsx files found in: $defaultDir" }
        $selectedFiles = $files.FullName
      }
      default { throw "Invalid mode selection." }
    }

    $title = "Ingest Preview"
    $lines = @(
      "Pack   : $Pack",
      "Folder : $defaultDir",
      "Files  :"
    ) + ($selectedFiles | ForEach-Object { "  - $_" })

    if (-not (Confirm-Proceed -Title $title -Lines $lines)) {
      Write-Host "Cancelled." -ForegroundColor Yellow
    } else {
      $okCount = 0
      $failCount = 0

      foreach ($f in $selectedFiles) {
        Write-Host "`nRunning pack: $Pack" -ForegroundColor Cyan
        Write-Host "File: $f"

        $ok = Invoke-IngestBat $Pack $f
        if ($ok) { $okCount++ } else { $failCount++ }
      }

      Write-Host "`nFILE RESULTS: OK=$okCount  FAILED=$failCount" -ForegroundColor Cyan
    }
  }

  $again = Read-Host "`nIngest more? (Y/N)"
  if ($again -match '^(Y|y|YES|yes)$') {
    Remove-Variable Pack -ErrorAction SilentlyContinue
  }
} while ($again -match '^(Y|y|YES|yes)$')

Write-Host "`nDone. Press Enter to close..." -ForegroundColor Green
[void][System.Console]::ReadLine()
