"""Sync qualifying matches into a Google Sheet (merge-safe), via the Sheets API.

Uses your existing ADC (no key file). Re-running refreshes the matches WITHOUT
wiping your tracking: your Status / Applied Date / Notes are matched back on
Company + Role. Additive — report.md, report.csv, and all scoring/report logic
are untouched. Same rows/ordering as export_csv.py (warm-first, deduped).

One-time setup (the Sheets API is enabled; ADC also needs the Sheets scope —
cloud-platform does NOT cover Workspace APIs):

    gcloud auth application-default login \\
      --scopes=https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/spreadsheets

Config (.env):
  GSHEET_ID   target spreadsheet id. Omit on the first run to create one — its id
              is printed; add it to .env so later runs update the same sheet.
  GSHEET_TAB  worksheet/tab name (default "Matches").

Usage:
  venv/bin/python gsheets.py            # create (first run) or update GSHEET_ID
  venv/bin/python main.py --report --sheets
"""
from __future__ import annotations

import os
import sys

import config
import db
import export_csv

# Sheets needs its own scope; keep cloud-platform too so the same ADC still
# serves Vertex. (For user ADC the scopes are fixed at login — see the header.)
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/cloud-platform",
]
PRESERVE = ("Status", "Applied Date", "Notes")   # user-owned columns, never overwritten
KEY_COLS = ("Company", "Role")                   # stable identity of a match row
SPREADSHEET_TITLE = "Connections Leverager — Job Matches"


class SheetsError(Exception):
    """Raised with an actionable message (e.g. missing Sheets scope)."""


def _service():
    import google.auth
    from googleapiclient.discovery import build
    creds, _ = google.auth.default(scopes=SCOPES)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def _is_scope_error(err) -> bool:
    s = str(err).lower()
    return ("accesstokenscopeinsufficient" in s or "insufficient authentication scopes" in s
            or "request had insufficient authentication scopes" in s
            or ("403" in s and "scope" in s))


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
    svc.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={"requests": [
        {"updateSheetProperties": {
            "properties": {"sheetId": tab_gid, "gridProperties": {"frozenRowCount": 1}},
            "fields": "gridProperties.frozenRowCount"}},
        {"repeatCell": {
            "range": {"sheetId": tab_gid, "startRowIndex": 0, "endRowIndex": 1},
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
            "fields": "userEnteredFormat.textFormat.bold"}},
    ]}).execute()


def sync(rows: list[dict], columns: list[str],
         sheet_id: str | None = None, tab: str = "Matches") -> tuple[str, bool]:
    """Create-or-update the sheet; preserve user columns. Returns (sheet_id, created)."""
    from googleapiclient.errors import HttpError
    try:
        svc = _service()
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
    except HttpError as e:
        if _is_scope_error(e):
            raise SheetsError(
                "Google Sheets access denied — your ADC lacks the Sheets scope. Run:\n"
                "  gcloud auth application-default login \\\n"
                "    --scopes=https://www.googleapis.com/auth/cloud-platform,"
                "https://www.googleapis.com/auth/spreadsheets") from e
        raise SheetsError(str(e)) from e


def main(argv=None) -> int:
    from dotenv import load_dotenv
    load_dotenv()
    sheet_id = os.getenv("GSHEET_ID")
    tab = os.getenv("GSHEET_TAB", "Matches")
    conn = db.connect()
    try:
        rows = export_csv.build_rows(conn)
    finally:
        conn.close()
    try:
        sheet_id, created = sync(rows, export_csv.COLUMNS, sheet_id=sheet_id, tab=tab)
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
