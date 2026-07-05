"""Sync qualifying matches into a Google Sheet (merge-safe), via the Sheets API.

Writes several tabs and OWNS only these — any other tab you keep (e.g. "Manual")
is never read or touched:
  - "Matches": every qualifying role (warm-first, deduped); your application
    tracking (Status / Applied Date / Notes) is preserved by Company + Role.
  - one tab per helper (named by the mutual friend): the COMPANIES that friend
    can introduce you to, one row each, with their own contacts, a "My Status"
    column (a LIVE formula reflecting your Matches statuses for that company —
    read-only, updates instantly), an "Overlap With" column naming any other
    helper who also knows that company (those rows are highlighted), a "Can
    Intro?" checkbox, and a "Note" — the last two are theirs to fill and are
    preserved across re-syncs (keyed by Company).
  - "Cold": companies with no connection (apply directly); Status / Note preserved.

Re-running refreshes the data but never wipes anyone's edits. Additive —
report.md, report.csv, and all scoring/report logic are untouched.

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

# Tabs this tool owns and rewrites. Any OTHER tab in the spreadsheet (e.g. a
# "Manual" tab you keep yourself) is never read or touched.
HELPER_COLS = ["Company", "Open Roles", "Best Fit", "My Status", "Your Contacts",
               "Overlap With", "Can Intro?", "Note"]
COLD_TAB = "Cold"
COLD_COLS = ["Company", "Open Roles", "Best Fit", "Top Role", "Link", "Status", "Note"]


def _status_formula(matches_tab: str) -> str:
    """Live formula for a helper row's 'My Status': the distinct Statuses of that
    company's roles on the Matches tab (Status=col A, Company=col E), joined.

    '{row}' is filled per row with the helper row's own sheet row (its Company is
    in column A of the helper tab). Updates instantly when Matches is edited.
    """
    mt = matches_tab.replace("'", "''")
    return ('=IFERROR(TEXTJOIN(", ", TRUE, UNIQUE(FILTER('
            f"'{mt}'!$A$2:$A, '{mt}'!$E$2:$E=$A{{row}}, '{mt}'!$A$2:$A<>\"\"))), \"\")")


class SheetsError(Exception):
    """Raised with an actionable message (e.g. missing Sheets scope)."""


def _a1col(i: int) -> str:
    """0-based column index -> A1 letter (0->A, 26->AA)."""
    s, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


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


def _read_preserved(svc, sheet_id: str, tab: str,
                    key_cols: tuple, preserve_cols: tuple) -> dict:
    """Map {key-tuple: {col: value}} for user-owned columns already in `tab`.

    Returns {} if the tab is missing/empty or lacks the key columns — so a fresh
    tab simply has nothing to preserve.
    """
    try:
        resp = svc.spreadsheets().values().get(spreadsheetId=sheet_id, range=tab).execute()
    except Exception:   # noqa: BLE001 — missing tab etc. -> nothing to preserve
        return {}
    values = resp.get("values", [])
    if not values:
        return {}
    col = {name: i for i, name in enumerate(values[0])}
    if not all(k in col for k in key_cols):
        return {}

    def cell(row, name):
        i = col.get(name)
        return row[i].strip() if (i is not None and i < len(row) and row[i] is not None) else ""

    out = {}
    for row in values[1:]:
        key = tuple(cell(row, k).lower() for k in key_cols)
        kept = {c: cell(row, c) for c in preserve_cols if cell(row, c)}
        if kept:
            out[key] = kept
    return out


def _format_tab(svc, sheet_id, tab_gid, columns, nrows, checkbox_cols, overlap_col, widths):
    reqs = [
        {"updateSheetProperties": {
            "properties": {"sheetId": tab_gid, "gridProperties": {"frozenRowCount": 1}},
            "fields": "gridProperties.frozenRowCount"}},
        {"repeatCell": {   # wrap + top-align every cell so multi-line cells read as lists
            "range": {"sheetId": tab_gid},
            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
            "fields": "userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment"}},
        {"repeatCell": {   # bold header
            "range": {"sheetId": tab_gid, "startRowIndex": 0, "endRowIndex": 1},
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
            "fields": "userEnteredFormat.textFormat.bold"}},
    ]
    for name, px in widths:
        if name in columns:
            i = columns.index(name)
            reqs.append({"updateDimensionProperties": {
                "range": {"sheetId": tab_gid, "dimension": "COLUMNS",
                          "startIndex": i, "endIndex": i + 1},
                "properties": {"pixelSize": px}, "fields": "pixelSize"}})
    if nrows > 0:
        for cb in checkbox_cols:
            if cb in columns:
                i = columns.index(cb)
                reqs.append({"setDataValidation": {
                    "range": {"sheetId": tab_gid, "startRowIndex": 1, "endRowIndex": nrows + 1,
                              "startColumnIndex": i, "endColumnIndex": i + 1},
                    "rule": {"condition": {"type": "BOOLEAN"}, "strict": True}}})
        if overlap_col in columns:
            letter = _a1col(columns.index(overlap_col))
            reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
                "ranges": [{"sheetId": tab_gid, "startRowIndex": 1, "endRowIndex": nrows + 1,
                            "startColumnIndex": 0, "endColumnIndex": len(columns)}],
                "booleanRule": {
                    "condition": {"type": "CUSTOM_FORMULA",
                                  "values": [{"userEnteredValue": f'=LEN(${letter}2)>0'}]},
                    "format": {"backgroundColor": {"red": 1, "green": 0.96, "blue": 0.79}}}}}})
    svc.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={"requests": reqs}).execute()


def _clear_conditional_formats(svc, sheet_id, tab_gid) -> None:
    """Drop existing conditional-format rules on a tab so re-syncs don't stack them."""
    meta = svc.spreadsheets().get(
        spreadsheetId=sheet_id,
        fields="sheets(properties.sheetId,conditionalFormats)").execute()
    n = 0
    for s in meta.get("sheets", []):
        if s["properties"]["sheetId"] == tab_gid:
            n = len(s.get("conditionalFormats", []))
            break
    if n:
        svc.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={"requests": [
            {"deleteConditionalFormatRule": {"sheetId": tab_gid, "index": 0}}
            for _ in range(n)]}).execute()


def _write_tab(svc, sheet_id, tab, columns, rows, *, key_cols, preserve_cols=(),
               checkbox_cols=(), overlap_col=None, widths=(), formula_cols=None):
    """Write `rows` to `tab`, preserving user-owned columns by key. Idempotent.

    formula_cols maps a column name -> a template string with '{row}'; those cells
    are written as live formulas (USER_ENTERED) in a second pass, so a re-sync
    restores them (the bulk RAW pass leaves them blank first).
    """
    formula_cols = formula_cols or {}
    tab_gid = _tab_id(svc, sheet_id, tab)
    if preserve_cols:
        kept = _read_preserved(svc, sheet_id, tab, key_cols, preserve_cols)
        for r in rows:
            k = tuple(str(r.get(c, "")).strip().lower() for c in key_cols)
            for c, v in kept.get(k, {}).items():
                r[c] = v   # carry the user's edits forward

    def cellval(r, c):
        v = r.get(c, "")
        if c in checkbox_cols:
            if isinstance(v, bool):
                return v
            return str(v).strip().lower() in ("true", "1", "yes", "x", "✓")
        return v if isinstance(v, bool) else str(v)

    data = [list(columns)] + [[cellval(r, c) for c in columns] for r in rows]
    _clear_conditional_formats(svc, sheet_id, tab_gid)
    svc.spreadsheets().values().clear(spreadsheetId=sheet_id, range=tab).execute()
    svc.spreadsheets().values().update(
        spreadsheetId=sheet_id, range=f"{tab}!A1",
        valueInputOption="RAW", body={"values": data}).execute()
    # Second pass: write live formulas (need USER_ENTERED; RAW would store as text).
    for name, template in formula_cols.items():
        if name in columns and rows:
            letter = _a1col(columns.index(name))
            vals = [[template.format(row=r)] for r in range(2, len(rows) + 2)]
            svc.spreadsheets().values().update(
                spreadsheetId=sheet_id,
                range=f"{tab}!{letter}2:{letter}{len(rows) + 1}",
                valueInputOption="USER_ENTERED", body={"values": vals}).execute()
    _format_tab(svc, sheet_id, tab_gid, columns, len(rows), checkbox_cols, overlap_col, widths)


def _safe_tab(name: str) -> str:
    """Sheet tab titles can't contain []*?/\\: — strip them."""
    for ch in "[]*?/\\:":
        name = name.replace(ch, " ")
    return name.strip()[:90] or "Helper"


def sync_all(conn, sheet_id: str | None, *, sa_key: str | None = None,
             impersonate: str | None = None, matches_tab: str = "Matches") -> dict:
    """Sync the Matches tab + one tab per helper + a Cold tab. Returns a summary.

    Owns only those tabs; any other tab (e.g. your "Manual" one) is never touched.
    All user-owned columns are preserved by key on re-sync:
      - Matches:     Status / Applied Date / Notes   (key: Company + Role)
      - helper tabs: Can Intro? / Note               (key: Company)
      - Cold:        Status / Note                   (key: Company)
    """
    who = impersonate or _sa_email(sa_key) or "the service account"
    if not sheet_id:
        raise SheetsError(
            f"GSHEET_ID is required. Create a Google Sheet, Share it (Editor) with "
            f"{who}, and set GSHEET_ID to its id.")
    try:
        svc = _service(sa_key=sa_key, impersonate=impersonate)

        # 1. Matches — your per-role master (preserve your tracking columns).
        rows = export_csv.build_rows(conn)
        _write_tab(svc, sheet_id, matches_tab, export_csv.COLUMNS, rows,
                   key_cols=("Company", "Role"),
                   preserve_cols=("Status", "Applied Date", "Notes"),
                   widths=(("Role", 280), ("Intro Paths", 440),
                           ("Why It Fits", 380), ("Angle", 300)))

        # 2 + 3. Per-helper tabs (per company) and the Cold tab.
        helpers, companies = export_csv.build_outreach(conn)
        summary = {"matches": len(rows), "helpers": {}, "cold": 0,
                   "sheet_id": sheet_id}

        def best(c):
            return f"{c['best']}/10"

        status_formula = _status_formula(matches_tab)
        for f in helpers:
            hrows = []
            for c in companies:
                if f in c["friends"]:
                    others = [o for o in c["friends"] if o != f]
                    hrows.append({
                        "Company": c["company"], "Open Roles": c["roles"],
                        "Best Fit": best(c), "My Status": "",
                        "Your Contacts": c["by_friend"][f],
                        "Overlap With": ", ".join(others),
                        "Can Intro?": False, "Note": ""})
            hrows.sort(key=lambda r: (-int(r["Best Fit"].split("/")[0]),
                                      -r["Open Roles"], r["Company"].lower()))
            _write_tab(svc, sheet_id, _safe_tab(f), HELPER_COLS, hrows,
                       key_cols=("Company",), preserve_cols=("Can Intro?", "Note"),
                       checkbox_cols=("Can Intro?",), overlap_col="Overlap With",
                       widths=(("Company", 200), ("My Status", 120),
                               ("Your Contacts", 380), ("Overlap With", 160),
                               ("Note", 260)),
                       formula_cols={"My Status": status_formula})
            summary["helpers"][f] = len(hrows)

        crows = [{"Company": c["company"], "Open Roles": c["roles"], "Best Fit": best(c),
                  "Top Role": c["top_role"], "Link": c["link"], "Status": "", "Note": ""}
                 for c in companies if not c["friends"]]
        crows.sort(key=lambda r: (-int(r["Best Fit"].split("/")[0]),
                                  -r["Open Roles"], r["Company"].lower()))
        _write_tab(svc, sheet_id, COLD_TAB, COLD_COLS, crows,
                   key_cols=("Company",), preserve_cols=("Status", "Note"),
                   widths=(("Company", 200), ("Top Role", 280),
                           ("Link", 320), ("Note", 240)))
        summary["cold"] = len(crows)
        return summary
    except SheetsError:
        raise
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
    conn = db.connect()
    try:
        s = sync_all(conn, os.getenv("GSHEET_ID"),
                     sa_key=os.getenv("GSHEET_SA_KEY"),
                     impersonate=os.getenv("GSHEET_SA_IMPERSONATE"),
                     matches_tab=os.getenv("GSHEET_TAB", "Matches"))
    except SheetsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    url = f"https://docs.google.com/spreadsheets/d/{s['sheet_id']}/edit"
    print(f"Synced -> {url}")
    print(f"  Matches: {s['matches']} roles")
    for f, n in s["helpers"].items():
        print(f"  {f}: {n} companies")
    print(f"  Cold: {s['cold']} companies")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
