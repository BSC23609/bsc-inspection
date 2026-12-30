"""Microsoft Graph helpers — OneDrive upload + read, using the same app
registration as the Node QMS (TENANT_ID / CLIENT_ID / CLIENT_SECRET / USER_ID)."""
import time
import asyncio
import httpx
from urllib.parse import quote
from .config import TENANT_ID, CLIENT_ID, CLIENT_SECRET, USER_ID

_GRAPH = "https://graph.microsoft.com/v1.0"

# Cache the Graph token in-process. A token is valid ~60-75 min, so re-using it
# (instead of a fresh OAuth round-trip on every upload/read) removes a network
# call from each OneDrive operation — a big speed-up on saves and backfills.
_token_cache = {"value": None, "exp": 0.0}


async def get_token() -> str:
    now = time.time()
    if _token_cache["value"] and now < _token_cache["exp"]:
        return _token_cache["value"]
    data = {
        "grant_type": "client_credentials",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "scope": "https://graph.microsoft.com/.default",
    }
    url = f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(url, data=data)
        j = r.json()
    if "access_token" not in j:
        raise RuntimeError(f"Graph token error: {j}")
    tok = j["access_token"]
    try:
        ttl = float(j.get("expires_in", 3600))
    except (TypeError, ValueError):
        ttl = 3600.0
    _token_cache["value"] = tok
    _token_cache["exp"] = now + max(60.0, ttl - 120.0)   # refresh 2 min early
    return tok


async def check_access() -> dict:
    """Health check for OneDrive/Graph access. Gets a token AND confirms Graph accepts
    it with a cheap drive read, so an expired Azure client secret (token stage) or a
    revoked permission (drive stage) is caught. Never raises — returns
    {ok, stage, detail}. Used by the /admin/graph-health endpoint."""
    try:
        token = await get_token()
    except Exception as e:                     # expired/invalid client secret lands here
        return {"ok": False, "stage": "token", "detail": f"{type(e).__name__}: {str(e)[:300]}"}
    url = f"{_GRAPH}/users/{USER_ID}/drive/root?$select=id,name"
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 200:
            return {"ok": True, "stage": "drive", "detail": "ok"}
        return {"ok": False, "stage": "drive", "detail": f"HTTP {r.status_code}: {r.text[:200]}"}
    except Exception as e:
        return {"ok": False, "stage": "drive", "detail": f"{type(e).__name__}: {str(e)[:300]}"}


async def check_write() -> dict:
    """Health check for WRITE access: actually upload a tiny file to OneDrive. A read can
    succeed while writes fail — most often when the OneDrive is FULL (HTTP 507) or a file
    is locked (423). This is the operation the inspection modules really use. Never raises."""
    try:
        token = await get_token()
    except Exception as e:
        return {"ok": False, "stage": "token", "detail": f"{type(e).__name__}: {str(e)[:300]}"}
    from .config import ONEDRIVE_BASE
    path = f"{ONEDRIVE_BASE}/Config/_healthcheck.txt"
    url = _item_url(path, "/content")
    try:
        async with httpx.AsyncClient(timeout=40) as c:
            r = await c.put(url, headers={"Authorization": f"Bearer {token}",
                                          "Content-Type": "text/plain"},
                            content=f"health {time.time():.0f}".encode())
        if r.status_code in (200, 201):
            return {"ok": True, "stage": "write", "detail": f"upload ok -> {path}"}
        return {"ok": False, "stage": "write", "detail": f"HTTP {r.status_code}: {r.text[:300]}"}
    except Exception as e:
        return {"ok": False, "stage": "write", "detail": f"{type(e).__name__}: {str(e)[:300]}"}


def _item_url(path: str, suffix: str) -> str:
    return f"{_GRAPH}/users/{USER_ID}/drive/root:/{quote(path)}:{suffix}"


async def upload_file(token: str, path: str, content: bytes, content_type: str, tries: int = 3):
    """Upload to OneDrive, retrying transient failures (429 throttling, 423 locked,
    5xx, network blips) so a bulk run doesn't silently drop files. Small backoff so a
    page of uploads still fits Vercel's time limit."""
    url = _item_url(path, "/content")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": content_type}
    last_err = None
    for attempt in range(max(1, tries)):
        try:
            async with httpx.AsyncClient(timeout=60) as c:
                r = await c.put(url, headers=headers, content=content)
            if r.status_code < 300:
                return
            if r.status_code in (423, 429, 500, 502, 503, 504) and attempt < tries - 1:
                try:
                    wait = float(r.headers.get("Retry-After", 0) or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                await asyncio.sleep(min(wait or (1.2 * (attempt + 1)), 6.0))
                continue
            raise RuntimeError(f"Upload failed ({r.status_code}): {r.text}")
        except (httpx.TransportError, httpx.TimeoutException) as e:
            last_err = e
            if attempt < tries - 1:
                await asyncio.sleep(1.2 * (attempt + 1))
                continue
            raise
    if last_err:
        raise last_err


async def create_folder(token: str, parent_path: str, name: str) -> bool:
    """Create an (empty) folder `name` under `parent_path` in OneDrive. Idempotent:
    an existing folder is left untouched (409 Conflict is treated as success). The
    parent folder must already exist. Used to pre-create the per-machine report
    subfolders so each machine shows Daily / Quarterly / Breakdown even when empty."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/root:/{quote(parent_path)}:/children"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    body = {"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(url, headers=headers, json=body)
    return r.status_code in (200, 201, 409)


async def list_children(token: str, path: str) -> list[dict]:
    """List the immediate children of a folder path. Returns [{id,name,is_folder}].
    Empty list on any failure (e.g. the folder doesn't exist)."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/root:/{quote(path)}:/children"
           f"?$select=id,name,folder,file,size,lastModifiedDateTime&$top=999")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return []
    return [{"id": it.get("id"), "name": it.get("name"), "is_folder": ("folder" in it),
             "size": it.get("size") or 0, "modified": it.get("lastModifiedDateTime") or ""}
            for it in (r.json().get("value") or [])]


async def list_versions(token: str, item_id: str) -> list[dict]:
    """Version history of a drive item, newest first. Returns [{id,size,modified}]."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/versions"
           f"?$select=id,size,lastModifiedDateTime")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return []
    return [{"id": v.get("id"), "size": v.get("size") or 0,
             "modified": v.get("lastModifiedDateTime") or ""}
            for v in (r.json().get("value") or [])]


async def restore_version(token: str, item_id: str, version_id: str) -> bool:
    """Restore a previous version of a drive item. Returns True on success."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/versions/{version_id}/restoreVersion"
    async with httpx.AsyncClient(timeout=40) as c:
        r = await c.post(url, headers={"Authorization": f"Bearer {token}"})
    return r.status_code in (200, 204)


async def list_files_deep(token: str, path: str, max_depth: int = 1) -> list[dict]:
    """All files under `path` and its sub-folders down to max_depth, as
    [{id,name,parent_path,parent_id}]. Used by the report tools now that PDFs live in
    date-wise sub-folders (max_depth=1 covers folder/<date>/file)."""
    out: list[dict] = []
    kids = await list_children(token, path)
    for c in kids:
        if c.get("is_folder"):
            if max_depth > 0:
                out.extend(await list_files_deep(token, f"{path}/{c['name']}", max_depth - 1))
        else:
            out.append({"id": c["id"], "name": c["name"], "parent_path": path,
                        "parent_id": None})
    return out


async def move_item(token: str, item_id: str, target_parent_id: str) -> bool:
    """Move a drive item (file or folder) into the folder with id target_parent_id."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.patch(url, headers=headers,
                          json={"parentReference": {"id": target_parent_id}})
    return r.status_code < 300


async def list_children_by_id(token: str, item_id: str) -> list[dict]:
    """List immediate children of a folder by its item id. Returns [{id,name,is_folder}]."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/children"
           f"?$select=id,name,folder,file&$top=999")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return []
    return [{"id": it.get("id"), "name": it.get("name"), "is_folder": ("folder" in it)}
            for it in (r.json().get("value") or [])]


async def rename_item(token: str, item_id: str, new_name: str) -> bool:
    """Rename a drive item (file or folder) in place. Fails if a sibling already has
    the new name (409) — the caller then merges instead."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.patch(url, headers=headers, json={"name": new_name})
    return r.status_code < 300


async def set_file_dates(token: str, item_id: str, modified_iso: str,
                         created_iso: str | None = None) -> bool:
    """Set a drive item's createdDateTime / lastModifiedDateTime (fileSystemInfo).
    Used to stamp a report PDF with its real inspection date so OneDrive can be
    sorted date-wise even when the file name doesn't lead with the date. ISO strings
    must be UTC, e.g. 2026-11-04T06:30:00Z."""
    fsi = {"lastModifiedDateTime": modified_iso}
    if created_iso:
        fsi["createdDateTime"] = created_iso
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.patch(url, headers=headers, json={"fileSystemInfo": fsi})
    return r.status_code < 300


async def read_text(token: str, path: str) -> str | None:
    """Return a file's text content, or None if it doesn't exist."""
    url = _item_url(path, "/content")
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code == 200:
        return r.text
    return None


async def delete_item(token: str, item_id: str) -> bool:
    """Delete a drive item (file or folder) by id. Returns True on success (204) or
    if it was already gone (404). Used when an admin deletes a work order and its
    report PDF together."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.delete(url, headers={"Authorization": f"Bearer {token}"})
    return r.status_code in (204, 404)


async def download_item(token: str, item_id: str) -> bytes | None:
    """Return a drive item's raw bytes by its id, or None if it can't be fetched.
    Used by the Monitor's View / Download buttons to stream a report PDF."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/content"
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    return r.content if r.status_code == 200 else None


# ---- Outgoing mail via Graph (app-only; reuses the OneDrive app registration) ----
def mail_ready() -> bool:
    """True when the Graph app + a sender mailbox (USER_ID) are configured. Sending
    additionally needs the Mail.Send application permission granted on the Azure app."""
    return bool(TENANT_ID and CLIENT_ID and CLIENT_SECRET and USER_ID)


import base64 as _b64


async def send_mail(to, subject: str, html: str, cc=None, attachments=None) -> tuple[bool, str]:
    """Send an HTML email as the USER_ID mailbox via Graph /sendMail. `to`/`cc` may be a
    string, a comma/semicolon list, or a list. `attachments` is a list of
    (filename, bytes, mime) tuples. Returns (ok, detail). Never raises."""
    import re as _re

    def _addrs(v):
        if not v:
            return []
        items = v if isinstance(v, (list, tuple)) else _re.split(r"[;,]", str(v))
        return [{"emailAddress": {"address": x.strip()}} for x in items if (x or "").strip()]

    to_r = _addrs(to)
    if not to_r:
        return False, "No To address"
    cc_r = _addrs(cc)
    msg = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": html},
        "toRecipients": to_r,
    }
    if cc_r:
        msg["ccRecipients"] = cc_r
    if attachments:
        msg["attachments"] = [{
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": fn,
            "contentType": mime or "application/octet-stream",
            "contentBytes": _b64.b64encode(data).decode("ascii"),
        } for fn, data, mime in attachments]
    try:
        token = await get_token()
    except Exception as e:  # noqa: BLE001
        return False, f"Graph token error: {str(e)[:150]}"
    url = f"{_GRAPH}/users/{quote(USER_ID)}/sendMail"
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.post(url, headers={"Authorization": f"Bearer {token}",
                                           "Content-Type": "application/json"},
                             json={"message": msg, "saveToSentItems": True})
    except Exception as e:  # noqa: BLE001
        return False, f"Graph sendMail error: {type(e).__name__}: {str(e)[:120]}"
    if r.status_code in (200, 202):
        return True, "sent"
    detail = ""
    try:
        detail = (r.json().get("error", {}) or {}).get("message", "")[:180]
    except Exception:  # noqa: BLE001
        detail = r.text[:180]
    if r.status_code in (403, 401):
        return False, ("Graph refused to send (grant the Mail.Send application permission to "
                       f"the Azure app and admin-consent it). {detail}")
    return False, f"Graph sendMail HTTP {r.status_code}: {detail}"


# ---- Workbook table helpers (append rows to an existing OneDrive .xlsx) ----
async def create_table(token: str, item_id: str, address: str, name: str = "",
                       has_headers: bool = True) -> tuple:
    """Ensure an Excel table named `name` exists. If the file already has a table (e.g. one
    left by Excel's repair under another name), rename the first one to `name`; otherwise
    create a table over `address` via Graph (server-side, so no 'workbook repaired'). Returns
    (table_name_or_None, detail)."""
    base = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as c:
        lr = await c.get(f"{base}/tables?$select=id,name", headers={"Authorization": f"Bearer {token}"})
        existing = (lr.json().get("value") or []) if lr.status_code == 200 else []
        if existing:
            t0 = existing[0]
            tid = t0.get("id") or t0.get("name")
            if name and t0.get("name") != name:
                pr = await c.patch(f"{base}/tables/{tid}", headers=hdr, json={"name": name})
                if pr.status_code >= 300:
                    return None, f"rename HTTP {pr.status_code}: {pr.text[:250]}"
            return (name or t0.get("name")), "renamed existing table"
        r = await c.post(f"{base}/tables/add", headers=hdr,
                         json={"address": address, "hasHeaders": has_headers})
        if r.status_code >= 300:
            return None, f"tables/add HTTP {r.status_code}: {r.text[:250]}"
        tid = r.json().get("id") or r.json().get("name")
        if name and tid:
            pr = await c.patch(f"{base}/tables/{tid}", headers=hdr, json={"name": name})
            if pr.status_code >= 300:
                return (r.json().get("name") or name), f"created; rename HTTP {pr.status_code}"
    return (name or tid), "created"


async def get_item_id(token: str, path: str) -> str | None:
    url = f"{_GRAPH}/users/{USER_ID}/drive/root:/{quote(path)}"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    return r.json().get("id") if r.status_code == 200 else None


async def require_item_id(token: str, path: str) -> str:
    """Like get_item_id, but RAISE if the item is missing. Callers that must write into an
    existing workbook (the Excel inspection logs) need a real id, not None. Restored after a
    refactor dropped it — its absence silently broke every Excel log-row write."""
    item_id = await get_item_id(token, path)
    if not item_id:
        raise RuntimeError(f"OneDrive item not found: {path}")
    return item_id


async def column_values(token: str, item_id: str, table: str, col_index: int) -> list[str]:
    """Values of one column (0-based index) in a workbook table's data body — used to dedupe
    a backfill against rows already logged. Returns [] if the table is empty or unreadable."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}/dataBodyRange"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return []
    out = []
    for row in (r.json().get("values") or []):
        if 0 <= col_index < len(row):
            v = row[col_index]
            out.append("" if v is None else str(v))
    return out


async def table_columns(token: str, item_id: str, table: str) -> list[str]:
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}/columns?$select=name"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return []
    return [col.get("name", "") for col in (r.json().get("value") or [])]


async def ensure_table_columns(token: str, item_id: str, table: str, expected: list[str]):
    """Add any missing trailing columns so the table holds at least `expected`."""
    cur = await table_columns(token, item_id, table)
    added = 0
    async with httpx.AsyncClient(timeout=30) as c:
        for i in range(len(cur), len(expected)):
            r = await c.post(
                f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}/columns",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"name": expected[i]})
            if r.status_code < 300:
                added += 1
            else:
                break
    return {"before": len(cur), "expected": len(expected), "added": added}


async def create_session(token: str, item_id: str) -> str | None:
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/createSession"
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(url, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                         json={"persistChanges": True})
    return r.json().get("id") if r.status_code < 300 else None


async def close_session(token: str, item_id: str, session_id: str):
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            await c.post(f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/closeSession",
                         headers={"Authorization": f"Bearer {token}", "workbook-session-id": session_id})
    except Exception:
        pass


def _clean_row(values: list) -> list:
    # Flatten any line breaks in cell values to single spaces — embedded newlines make Excel
    # wrap a cell over several lines, which is what produced the tall/uneven log rows.
    return [(v.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
             if isinstance(v, str) else v) for v in values]


async def add_table_row(token: str, item_id: str, table: str, values: list):
    """Append one row ([[...]]) to a workbook table, using a short-lived session."""
    values = _clean_row(values)
    sid = await create_session(token, item_id)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if sid:
        headers["workbook-session-id"] = sid
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}/rows/add"
    try:
        async with httpx.AsyncClient(timeout=90) as c:
            r = await c.post(url, headers=headers, json={"values": [values]})
        if r.status_code >= 300:
            raise RuntimeError(f"rows/add failed ({r.status_code}): {r.text[:300]}")
    finally:
        if sid:
            await close_session(token, item_id, sid)


async def add_table_rows(token: str, item_id: str, table: str, rows: list):
    """Append MANY rows to a workbook table in ONE request (one short-lived session), so a
    backfill of dozens/hundreds of rows is a single call instead of one-per-row. Rows are
    posted in chunks to keep each request small."""
    rows = [_clean_row(r) for r in (rows or []) if r is not None]
    if not rows:
        return
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}/rows/add"
    sid = await create_session(token, item_id)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if sid:
        headers["workbook-session-id"] = sid
    try:
        async with httpx.AsyncClient(timeout=120) as c:
            for i in range(0, len(rows), 100):          # chunk so a big backfill stays reliable
                chunk = rows[i:i + 100]
                r = await c.post(url, headers=headers, json={"values": chunk})
                if r.status_code >= 300:
                    raise RuntimeError(f"rows/add (bulk) failed ({r.status_code}): {r.text[:300]}")
    finally:
        if sid:
            await close_session(token, item_id, sid)


async def read_table(token: str, item_id: str, table: str):
    """Return (column_names, rows) for a workbook table; ([],[]) on any failure."""
    cols = await table_columns(token, item_id, table)
    if not cols:
        return [], []
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}"
           f"/rows?$select=values&$top=5000")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return cols, []
    rows = []
    for item in (r.json().get("value") or []):
        vals = item.get("values") or [[]]
        rows.append(vals[0] if vals else [])
    return cols, rows


def col_letter(n: int) -> str:
    """0-based column index -> spreadsheet letter (0->A, 3->D, 8->I, 26->AA)."""
    s = ""
    n += 1
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


async def table_body_anchor(token: str, item_id: str, table: str):
    """(sheet_name, top_row_1based, left_col_0based) of a table's data body, or None.
    Lets a caller address a specific body cell by (row_index, col_index)."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}"
           f"/dataBodyRange?$select=address,rowIndex,columnIndex")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return None
    j = r.json()
    addr = j.get("address", "")                 # e.g. "Sheet1!A2:U1056"
    sheet = addr.split("!")[0].strip("'") if "!" in addr else "Sheet1"
    return sheet, int(j.get("rowIndex", 1)) + 1, int(j.get("columnIndex", 0))


async def update_cell(token: str, item_id: str, sheet: str, address: str, value):
    """PATCH a single worksheet cell (address like 'A886') to `value`."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/range(address='{address}')")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.patch(url, headers=headers, json={"values": [[value]]})
    if r.status_code >= 300:
        raise RuntimeError(f"cell patch {address} failed ({r.status_code}): {r.text[:200]}")


async def update_row_cells(token: str, item_id: str, sheet: str,
                           first_col_idx: int, row_1based: int, values: list):
    """PATCH a horizontal run of cells on one row, starting at `first_col_idx` (0-based)."""
    start = col_letter(first_col_idx)
    end = col_letter(first_col_idx + len(values) - 1)
    addr = f"{start}{row_1based}:{end}{row_1based}"
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/range(address='{addr}')")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.patch(url, headers=headers, json={"values": [list(values)]})
    if r.status_code >= 300:
        raise RuntimeError(f"row patch {addr} failed ({r.status_code}): {r.text[:200]}")


async def worksheet_used_values(token: str, item_id: str, sheet: str):
    """(top_row_1based, values_2d) of a worksheet's used range — includes stray cells typed
    below a table, which the table APIs don't see. (None, []) on failure."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/usedRange(valuesOnly=true)?$select=address,values")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return None, []
    j = r.json()
    addr = j.get("address", "")                 # e.g. "Sheet1!A1:U1064"
    cell = addr.split("!")[-1].split(":")[0]    # "A1"
    m = "".join(ch for ch in cell if ch.isdigit())
    top = int(m) if m else 1
    return top, (j.get("values") or [])


async def worksheet_used_text_drive(token: str, drive_id: str, item_id: str, sheet: str):
    """(top_row, text_2d) of a worksheet's used range on an explicit drive, using the
    FORMATTED text (so a date-typed header like 26-Jan reads as 'Jan-26', not a serial)."""
    url = (f"{_GRAPH}/drives/{drive_id}/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/usedRange?$select=address,text")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return None, []
    j = r.json()
    cell = j.get("address", "").split("!")[-1].split(":")[0]
    m = "".join(ch for ch in cell if ch.isdigit())
    return (int(m) if m else 1), (j.get("text") or [])


async def set_formulas_drive(token: str, drive_id: str, item_id: str, sheet: str,
                             address: str, formulas_2d: list):
    """Set cell FORMULAS (not values) in a workbook on an explicit drive."""
    url = (f"{_GRAPH}/drives/{drive_id}/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/range(address='{address}')")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.patch(url, headers=headers, json={"formulas": formulas_2d})
    if r.status_code >= 300:
        raise RuntimeError(f"formula patch {address} failed ({r.status_code}): {r.text[:200]}")


async def update_range(token: str, item_id: str, sheet: str, address: str, values_2d: list):
    """PATCH a rectangular worksheet range (address like 'B2:B1200') with a 2-D values array.
    Values only — it does not alter column widths, formats or the table definition."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/range(address='{address}')")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.patch(url, headers=headers, json={"values": values_2d})
    if r.status_code >= 300:
        raise RuntimeError(f"range patch {address} failed ({r.status_code}): {r.text[:200]}")


async def update_range_drive(token: str, drive_id: str, item_id: str, sheet: str,
                             address: str, values_2d: list):
    """Like update_range but targets an explicit drive (not USER_ID's own drive), so the
    app's application-level Graph token can write a range in a workbook on another user's
    OneDrive. Values only — no format/width/table changes."""
    url = (f"{_GRAPH}/drives/{drive_id}/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/range(address='{address}')")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.patch(url, headers=headers, json={"values": values_2d})
    if r.status_code >= 300:
        raise RuntimeError(f"range patch {address} failed ({r.status_code}): {r.text[:200]}")


async def autofit_columns(token: str, item_id: str, sheet: str):
    """Auto-fit every column on a worksheet's used range so no cell shows '#####' (too narrow).
    Formatting only — it changes no value and leaves the table definition untouched."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/worksheets('{sheet}')/usedRange/format/autofitColumns")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.post(url, headers=headers, json={})
    if r.status_code >= 300:
        raise RuntimeError(f"autofit failed ({r.status_code}): {r.text[:200]}")


async def set_table_style(token: str, item_id: str, table: str, style: str = "TableStyleMedium2"):
    """Apply a built-in Excel table style (banded rows + styled header). Table-native, so it
    does not disturb the data or the append contract."""
    url = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook/tables/{table}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.patch(url, headers=headers, json={"style": style})
    if r.status_code >= 300:
        raise RuntimeError(f"table style failed ({r.status_code}): {r.text[:200]}")


async def freeze_rows(token: str, item_id: str, sheet: str, count: int = 1):
    """Freeze the top `count` rows of a worksheet so the header stays visible when scrolling.
    Graph's freezePanes action is picky about how the worksheet is addressed, so try the
    name-path, quoted-name, and worksheet-id forms in turn."""
    base = f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
    candidates = [
        f"{base}/worksheets/{quote(sheet)}/freezePanes/freezeRows",
        f"{base}/worksheets('{sheet}')/freezePanes/freezeRows",
    ]
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as c:
        # resolve the worksheet id as a third, most-reliable candidate
        try:
            wr = await c.get(f"{base}/worksheets('{sheet}')?$select=id",
                             headers={"Authorization": f"Bearer {token}"})
            if wr.status_code == 200:
                wid = wr.json().get("id")
                if wid:
                    candidates.append(f"{base}/worksheets/{quote(wid)}/freezePanes/freezeRows")
        except Exception:
            pass
        last = ""
        for url in candidates:
            r = await c.post(url, headers=headers, json={"count": count})
            if r.status_code < 300:
                return
            last = f"{r.status_code}: {r.text[:160]}"
    raise RuntimeError(f"freeze rows failed ({last})")


async def format_range(token: str, item_id: str, sheet: str, address: str, *,
                       fill: str = None, bold: bool = None, font_color: str = None,
                       font_name: str = None, font_size: float = None,
                       h_align: str = None, v_align: str = None, wrap: bool = None,
                       row_height: float = None):
    """Set fill / font / alignment / row-height on a worksheet range (e.g. 'A1:KD1'). Each
    aspect is a small PATCH; only the ones passed are changed. Formatting only — no values."""
    base = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
            f"/worksheets('{sheet}')/range(address='{address}')")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=90) as c:
        if fill:
            await c.patch(f"{base}/format/fill", headers=headers, json={"color": fill})
        font = {}
        if bold is not None: font["bold"] = bold
        if font_color: font["color"] = font_color
        if font_name: font["name"] = font_name
        if font_size: font["size"] = font_size
        if font:
            await c.patch(f"{base}/format/font", headers=headers, json=font)
        fmt = {}
        if h_align: fmt["horizontalAlignment"] = h_align
        if v_align: fmt["verticalAlignment"] = v_align
        if wrap is not None: fmt["wrapText"] = wrap
        if row_height is not None: fmt["rowHeight"] = row_height
        if fmt:
            await c.patch(f"{base}/format", headers=headers, json=fmt)


async def delete_table_row(token: str, item_id: str, table: str, index: int) -> bool:
    """Delete one table row by 0-based body index (shifts rows below it up)."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/tables/{table}/rows/itemAt(index={int(index)})")
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.delete(url, headers=headers)
    if r.status_code >= 300:
        raise RuntimeError(f"row delete index={index} failed ({r.status_code}): {r.text[:200]}")
    return True

# redeploy: flush Graph token cache after Mail.Send grant (2026-12-15T08:16Z)


async def get_table_row(token: str, item_id: str, table: str, index: int) -> list:
    """Values of one table body row by 0-based index."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/tables/{table}/rows/itemAt(index={int(index)})")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code >= 300:
        raise RuntimeError(f"row read index={index} failed ({r.status_code}): {r.text[:200]}")
    vals = (r.json().get("values") or [[]])[0]
    return ["" if v is None else v for v in vals]


async def update_table_row(token: str, item_id: str, table: str, index: int, values: list):
    """Overwrite one table body row (0-based index) in place."""
    url = (f"{_GRAPH}/users/{USER_ID}/drive/items/{item_id}/workbook"
           f"/tables/{table}/rows/itemAt(index={int(index)})")
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.patch(url, headers={"Authorization": f"Bearer {token}",
                                        "Content-Type": "application/json"},
                          json={"values": [_clean_row(values)]})
    if r.status_code >= 300:
        raise RuntimeError(f"row update index={index} failed ({r.status_code}): {r.text[:200]}")
