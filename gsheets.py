"""Sync qualifying matches into a Google Sheet (merge-safe), via the Sheets API.

Uses your existing ADC (no key file). Re-running refreshes the matches WITHOUT
wiping your tracking: your Status / Applied Date / Notes are matched back on
Company + Role. Additive — report.md, report.csv, and all scoring/report logic
are untouched. Same rows/ordering as export_csv.py (warm-first, deduped).

Auth: SERVICE ACCOUNT IMPERSONATION (no key file). Google blocks the default
gcloud client from Workspace scopes, and many orgs block SA key downloads, so
neither user-ADC-with-Sheets-scope nor a SA key works. Instead your existing
user ADC (cloud-platform scope — already set up for Vertex) mints a short-lived
token for a service account, scoped to Sheets. Vertex auth is untouched.

One-time setup (the Sheets API is enabled):
  1. GCP console → IAM & Admin → Service Accounts → create one (no roles needed).
  2. Grant YOUR user account "Service Account Token Creator"
     (roles/iam.serviceAccountTokenCreator) ON that service account, so your ADC
     may impersonate it. (Also enable the IAM Service Account Credentials API.)
  3. Create a Google Sheet, Share it (Editor) with the SA's email
     (…@<project>.iam.gserviceaccount.com), and put its id in GSHEET_ID.

Config (.env):
  GSHEET_SA_IMPERSONATE  the service-account email to impersonate (no key needed).
  GSHEET_ID              target spreadsheet id (required — the SA can't make a sheet you'd see).
  GSHEET_TAB             worksheet/tab name (default "Matches").
  GSHEET_SA_KEY          (alt, if your org allows keys) path to a SA JSON key instead.

Usage:
  venv/bin/python gsheets.py
  venv/bin/python main.py --report --sheets
"""
from __future__ import annotations

import os
import sys

import config
import db
import export_csv

SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
PRESERVE = ("Status", "Applied Date", "Notes")   # user-owned columns, never overwritten
KEY_COLS = ("Company", "Role")                   # stable identity of a match row
SPREADSHEET_TITLE = "Connections Leverager — Job Matches"


class SheetsError(Exception):
    """Raised with an actionable message (e.g. missing Sheets scope)."""


def _service(sa_key: str | None = None, impersonate: str | None = None):
    from googleapiclient.discovery import build
    if impersonate:
        # User ADC (cloud-platform) mints a short-lived, Sheets-scoped token for
        # the SA. No key file; sidesteps the Workspace-scope block on user login.
        import google.auth
        from google.auth import impersonated_credentials
        source, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds = impersonated_credentials.Credentials(
            source_credentials=source, target_principal=impersonate,
            target_scopes=SHEETS_SCOPES, lifetime=3600)
    elif sa_key:
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_file(
            sa_key, scopes=SHEETS_SCOPES)
    else:
        import google.auth
        creds, _ = google.auth.default(scopes=SHEETS_SCOPES)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def _sa_email(sa_key: str | None) -> str:
    if not sa_key:
        return ""
    import json
    try:
        with open(sa_key) as f:
            return json.load(f).get("client_email", "")
    except OSError:
        return ""


def _is_scope_error(err) -> bool:
    s = str(err).lower()
    return ("accesstokenscopeinsufficient" in s or "insufficient authentication scopes" in s
            or "request had insufficient authentication scopes" in s
            or ("403" in s and "scope" in s))


def _is_permission_error(err) -> bool:
    s = str(err).lower()
    return ("permission_denied" in s or "403" in s
            or "the caller does not have permission" in s) and not _is_scope_error(err)


def _is_impersonation_error(err) -> bool:
    s = str(err).lower()
    return ("iam.serviceaccounts.getaccesstoken" in s or "token creator" in s
            or "unable to acquire impersonated credentials" in s
            or "iamcredentials" in s)


def _tab_id(svc, sheet_id: str, tab: str):
    """Return the gid of `tab`, creating the tab if it doesn't exist."""
    meta = svc.spreadsheets().get(spreadsheetId=sheet_id, fields="sheets.properties").execute()
    for s in meta.get("sheets", []):
        if s["properties"]["title"] == tab:
            return s["properties"]["sheetId"]
    resp = svc.spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
    ).execute()
    return resp["replies"][0]["addSheet"]["properties"]["sheetId"]


def _create(svc, tab: str) -> str:
    body = {"properties": {"title": SPREADSHEET_TITLE},
            "sheets": [{"properties": {"title": tab}}]}
    ss = svc.spreadsheets().create(body=body, fields="spreadsheetId").execute()
    return ss["spreadsheetId"]


def _read_preserved(svc, sheet_id: str, tab: str) -> dict:
    """Map {(company,role): {col: value}} for the user-owned columns already in the sheet."""
    try:
        resp = svc.spreadsheets().values().get(
            spreadsheetId=sheet_id, range=tab).execute()
    except Exception:
        return {}
    values = resp.get("values", [])
    if not values:
        return {}
    header = values[0]
    col = {name: i for i, name in enumerate(header)}
    if not all(k in col for k in KEY_COLS):
        return {}

    def cell(row, name):
        i = col.get(name)
        return row[i].strip() if (i is not None and i < len(row)) else ""

    out = {}
    for row in values[1:]:
        key = tuple(cell(row, k).lower() for k in KEY_COLS)
        kept = {c: cell(row, c) for c in PRESERVE if cell(row, c)}
        if kept:
            out[key] = kept
    return out


def _format_header(svc, sheet_id: str, tab_gid: int, ncols: int) -> None:
    cols = export_csv.COLUMNS
    requests = [
        # Freeze the header row.
        {"updateSheetProperties": {
            "properties": {"sheetId": tab_gid, "gridProperties": {"frozenRowCount": 1}},
            "fields": "gridProperties.frozenRowCount"}},
        # Wrap text + top-align every cell so multi-line cells read as lists.
        {"repeatCell": {
            "range": {"sheetId": tab_gid},
            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
            "fields": "userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment"}},
        # Bold the header row.
        {"repeatCell": {
            "range": {"sheetId": tab_gid, "startRowIndex": 0, "endRowIndex": 1},
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
            "fields": "userEnteredFormat.textFormat.bold"}},
    ]
    # Widen the text-heavy columns so the wrapped lists aren't cramped.
    for name, px in (("Role", 280), ("Intro Paths", 440), ("Why It Fits", 380), ("Angle", 300)):
        if name in cols:
            i = cols.index(name)
            requests.append({"updateDimensionProperties": {
                "range": {"sheetId": tab_gid, "dimension": "COLUMNS",
                          "startIndex": i, "endIndex": i + 1},
                "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    svc.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={"requests": requests}).execute()


def sync(rows: list[dict], columns: list[str], sheet_id: str | None = None,
         tab: str = "Matches", sa_key: str | None = None,
         impersonate: str | None = None) -> tuple[str, bool]:
    """Create-or-update the sheet; preserve user columns. Returns (sheet_id, created).

    With a service account (impersonation or key), GSHEET_ID is required: a
    SA-created sheet would live in the robot's Drive, invisible to you — so
    create + share one yourself.
    """
    who = impersonate or _sa_email(sa_key) or "the service account"
    if (impersonate or sa_key) and not sheet_id:
        raise SheetsError(
            f"GSHEET_ID is required with a service account. Create a Google Sheet, "
            f"Share it (Editor) with {who}, and set GSHEET_ID to its id. "
            "(A service account can't create a sheet you'd be able to see.)")
    try:
        svc = _service(sa_key=sa_key, impersonate=impersonate)
        created = sheet_id is None
        if created:
            sheet_id = _create(svc, tab)
            tab_gid = _tab_id(svc, sheet_id, tab)
        else:
            tab_gid = _tab_id(svc, sheet_id, tab)
            preserved = _read_preserved(svc, sheet_id, tab)
            for r in rows:
                key = tuple(str(r[k]).strip().lower() for k in KEY_COLS)
                for c, v in preserved.get(key, {}).items():
                    r[c] = v   # carry the user's tracking forward

        data = [list(columns)] + [[str(r[c]) for c in columns] for r in rows]
        svc.spreadsheets().values().clear(spreadsheetId=sheet_id, range=tab).execute()
        svc.spreadsheets().values().update(
            spreadsheetId=sheet_id, range=f"{tab}!A1",
            valueInputOption="RAW", body={"values": data}).execute()
        _format_header(svc, sheet_id, tab_gid, len(columns))
        return sheet_id, created
    except Exception as e:   # noqa: BLE001 — classify SDK/auth errors into one message
        if _is_impersonation_error(e):
            raise SheetsError(
                f"Could not impersonate {who}. Grant your account "
                "'Service Account Token Creator' (roles/iam.serviceAccountTokenCreator) "
                "ON that service account, and enable the IAM Service Account "
                "Credentials API.") from e
        if _is_scope_error(e):
            raise SheetsError("Sheets scope missing on the credentials.") from e
        if _is_permission_error(e):
            raise SheetsError(
                f"Access denied to the sheet. Open it → Share → add {who} as Editor, "
                "and confirm GSHEET_ID is correct.") from e
        raise SheetsError(str(e)) from e


def main(argv=None) -> int:
    from dotenv import load_dotenv
    load_dotenv()
    sheet_id = os.getenv("GSHEET_ID")
    tab = os.getenv("GSHEET_TAB", "Matches")
    sa_key = os.getenv("GSHEET_SA_KEY")
    impersonate = os.getenv("GSHEET_SA_IMPERSONATE")
    conn = db.connect()
    try:
        rows = export_csv.build_rows(conn)
    finally:
        conn.close()
    try:
        sheet_id, created = sync(rows, export_csv.COLUMNS, sheet_id=sheet_id,
                                 tab=tab, sa_key=sa_key, impersonate=impersonate)
    except SheetsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
    warm = sum(1 for r in rows if r["Tier"] == "Warm")
    print(f"Synced {len(rows)} matches ({warm} warm) to '{tab}' -> {url}")
    if created:
        print(f"\nCreated a new spreadsheet. Add this to .env so future runs update it:\n"
              f"  GSHEET_ID={sheet_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
