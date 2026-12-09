import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from connectors import MAX_BYTES, Drive, Dropbox, Item, Local, MediaProcessing, OAuth, Photos, sha256
from inventory import (
    PREFERENCE, PROVIDERS, Store, canonical_photos, duplicate_groups, duplicate_totals, find_item,
    migrate_demo, name_conflicts, png, scan, seed_demo, transfer,
)

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv("CLOUDSPACE_DATA_DIR", str(Path.home() / "cloud-space-data"))).expanduser().resolve()
ACCESS_PASSWORD = os.getenv("CLOUDSPACE_PASSWORD")
GOOGLE_SCOPES = {
    "drive": "https://www.googleapis.com/auth/drive",
    "photos": " ".join((
        "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata",
        "https://www.googleapis.com/auth/photoslibrary.appendonly",
        "https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
    )),
}
DROPBOX_SCOPES = "files.metadata.read files.content.read files.content.write"
OAUTH = {}
if os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"):
    for provider, scopes in GOOGLE_SCOPES.items():
        OAUTH[provider] = OAuth(
            os.environ["GOOGLE_CLIENT_ID"], os.environ["GOOGLE_CLIENT_SECRET"],
            "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", scopes,
        )
if os.getenv("DROPBOX_APP_KEY") and os.getenv("DROPBOX_APP_SECRET"):
    OAUTH["dropbox"] = OAuth(
        os.environ["DROPBOX_APP_KEY"], os.environ["DROPBOX_APP_SECRET"],
        "https://www.dropbox.com/oauth2/authorize", "https://api.dropboxapi.com/oauth2/token", DROPBOX_SCOPES,
    )
LOCAL = os.getenv("CLOUDSPACE_LOCAL_DIR")
if (OAUTH or LOCAL) and not ACCESS_PASSWORD:
    raise RuntimeError("CLOUDSPACE_PASSWORD is required when connecting real accounts or a local folder.")

CLASSES = {"drive": Drive, "photos": Photos, "dropbox": Dropbox}
PREVIEW_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif"}
SORT_COLUMNS = {"name": "File", "provider": "Provider", "size": "Size", "modified": "Modified"}
WORK_LOCK = Lock()
TOKEN_LOCK = Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if LOCAL:
        local = Path(LOCAL).expanduser().resolve(strict=True)
        if not local.is_dir() or any(
            parent.is_relative_to(local) or local.is_relative_to(parent) for parent in (DATA, ROOT)
        ):
            raise RuntimeError("CLOUDSPACE_LOCAL_DIR must be a dedicated folder separate from app code and data.")
    else:
        local = DATA / "imports"
        local.mkdir(exist_ok=True)
    app.state.local = Local(local)
    app.state.store = Store(DATA / "cloudspace.db")
    real = bool(OAUTH or LOCAL)
    app.state.store.reserve_workspace("connected" if real else "demo", app.state.local.root)
    app.state.demo = {} if real else seed_demo(DATA)
    if not real:
        migrate_demo(DATA, app.state.store, app.state.demo)
    for key, conn in app.state.demo.items():
        if key not in app.state.store.scans():
            scan(app.state.store, key, conn)
    yield


app = FastAPI(title="Cloud Space", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("CLOUDSPACE_SESSION_SECRET") or secrets.token_urlsafe(32),
    https_only=os.getenv("CLOUDSPACE_SECURE_COOKIES", "").lower() == "true",
)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")
SHARED_PATHS = {"", "/", "/inventory", "/photos", "/preview"}
PUBLIC_ASSETS = {"/static/style.css", "/static/inventory.js", "/icon.png"}


@app.middleware("http")
async def private_workspace(request: Request, call_next):
    path = request.url.path
    shared = path.startswith("/share/")
    if ACCESS_PASSWORD and not shared and not (request.method in {"GET", "HEAD"} and path in PUBLIC_ASSETS):
        if request.url.scheme != "https":
            try:
                loopback = bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
            except ValueError:
                loopback = False
            if not loopback or "x-forwarded-proto" in request.headers or "forwarded" in request.headers:
                response = error_page(request, 403, "HTTPS required", "Use HTTPS to sign in, or open Cloud Space directly from its local machine.")
                response.headers["Cache-Control"] = "no-store"
                return response
        try:
            scheme, encoded = request.headers.get("authorization", "").split(" ", 1)
            supplied = base64.b64decode(encoded, validate=True).decode().partition(":")
            allowed = scheme.lower() == "basic" and supplied[0] == "cloudspace" and hmac.compare_digest(
                supplied[2].encode(), ACCESS_PASSWORD.encode(),
            )
        except (ValueError, binascii.Error):
            allowed = False
        if not allowed:
            return PlainTextResponse("Cloud Space is private.", 401, headers={"WWW-Authenticate": 'Basic realm="Cloud Space"'})
    try:
        if shared:
            token, separator, view = path[len("/share/"):].partition("/")
            with store(request).connect() as db:
                share = db.execute("SELECT id, label FROM shares WHERE token=? AND revoked IS NULL", (token,)).fetchone()
                if share:
                    request.state.share = share["label"]
                    request.state.view_root = "/share/" + token
                    if request.method == "GET" and (separator + view) in SHARED_PATHS:
                        db.execute("UPDATE shares SET last_used=CURRENT_TIMESTAMP WHERE id=?", (share["id"],))
            if not share:
                response = error_page(request, 404, "Share link unavailable", "This link is invalid or has been revoked.")
            elif request.method != "GET":
                response = error_page(request, 405, "Read-only view", "Share links do not allow changes.")
            elif separator + view not in SHARED_PATHS:
                response = error_page(request, 404, "Page not found", "This page is not available through a share link.")
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)
    except Exception as exc:
        logging.getLogger(__name__).error("Workspace request failed: %s", type(exc).__name__)
        response = error_page(request, 500, "Something went wrong", "Try again. If the problem continues, contact the workspace owner.")
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer" if shared else "same-origin"
    return response


def display_bytes(size, exact=False):
    if size is None:
        return "Unknown"
    if exact:
        return f"{size:,} B"
    value = size
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:,} B" if unit == "B" else f"{value:,.1f} {unit}"
        value /= 1024


templates.env.filters["bytes"] = display_bytes


def store(request: Request) -> Store:
    return request.app.state.store


def connector(request: Request, key: str):
    if key == "local":
        return request.app.state.local
    if key in request.app.state.demo:
        return request.app.state.demo[key]
    if key not in OAUTH:
        raise ValueError("This provider is not configured.")
    with TOKEN_LOCK:
        token = store(request).token(key)
        if not token.get("access_token"):
            raise ValueError("Connect this provider in Settings.")
        if token.get("expires_at", 0) <= time.time() + 60:
            refresh = token.get("refresh_token")
            if not refresh:
                raise ValueError("Authorization expired. Reconnect in Settings.")
            token = save_token(
                request, key, OAUTH[key].exchange(grant_type="refresh_token", refresh_token=refresh),
                refresh, token["connection"],
            )
    return CLASSES[key](token["access_token"])


def save_token(request, key, token, refresh=None, connection=None):
    token["expires_at"] = time.time() + int(token.get("expires_in", 3600))
    token["connection"] = connection or secrets.token_urlsafe(16)
    if refresh:
        token.setdefault("refresh_token", refresh)
    store(request).save_token(key, token)
    return token


def ready(request, provider):
    return provider == "local" or provider in request.app.state.demo or (
        provider in OAUTH and bool(store(request).token(provider).get("access_token"))
    )


def visible_rows(request):
    connected = {key for key in PROVIDERS if ready(request, key)}
    return [row for row in store(request).rows() if row["provider"] in connected]


def render(request, template, title, **context):
    shared = hasattr(request.state, "share")
    csrf = "" if shared else request.session.setdefault("csrf", secrets.token_urlsafe(32))
    return templates.TemplateResponse(request, template, {
        "title": title, "providers": PROVIDERS, "csrf": csrf, "demo": bool(request.app.state.demo),
        "notice": "" if shared else request.session.pop("notice", ""),
        "shared": shared, "share_label": getattr(request.state, "share", ""),
        "view_root": getattr(request.state, "view_root", ""), **context,
    })


def error_page(request, status, title, detail):
    return templates.TemplateResponse(request, "error.html", {
        "title": title, "detail": detail, "view_root": getattr(request.state, "view_root", ""),
        "shared": request.url.path.startswith("/share/"), "error": True,
    }, status_code=status)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    title = {404: "Page not found", 403: "Access denied", 405: "Method not allowed"}.get(exc.status_code, "Request could not be completed")
    response = error_page(request, exc.status_code, title, exc.detail)
    if exc.headers:
        response.headers.update(exc.headers)
    return response


def check_csrf(request, csrf):
    if not hmac.compare_digest(csrf.encode(), request.session.get("csrf", "!").encode()):
        raise HTTPException(403, "Reload the page and try again.")


def redirect(request, path, notice):
    request.session["notice"] = notice
    return RedirectResponse(path, status_code=303)


def error_text(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Provider returned HTTP {exc.response.status_code}. Check permissions and try again."
    if isinstance(exc, FileExistsError):
        return "A file with that name already exists in the destination. No file was replaced."
    if isinstance(exc, ValueError):
        return str(exc)
    return "The operation could not complete. Check the provider before retrying."


def run_job(db, job, action):
    with WORK_LOCK:
        db.job_status(job, "Running")
        try:
            detail = action()
        except MediaProcessing as exc:
            db.job_status(job, "Processing", str(exc))
        except (ValueError, httpx.HTTPError, OSError) as exc:
            db.job_status(job, "Failed", error_text(exc))
        except Exception:
            db.job_status(job, "Failed", "Unexpected error. Check both locations before retrying.")
        else:
            db.job_status(job, "Completed", detail)


@app.get("/", response_class=HTMLResponse)
@app.get("/share/{token}", response_class=HTMLResponse)
@app.get("/share/{token}/", response_class=HTMLResponse)
def dashboard(request: Request):
    rows = visible_rows(request)
    keepers = store(request).keepers()
    copies, wasted = duplicate_totals(duplicate_groups(rows, keepers))
    stats = {
        key: {
            "count": sum(row["provider"] == key for row in rows),
            "used": sum(row["size"] or 0 for row in rows if row["provider"] == key),
            "ready": ready(request, key),
        } for key in PROVIDERS
    }
    return render(
        request, "dashboard.html", "Overview", total=len(rows), stats=stats,
        used=sum(row["size"] or 0 for row in rows), copies=copies, wasted=wasted, scans=store(request).scans(),
        photos=len(canonical_photos(rows, keepers)),
    )


@app.get("/inventory", response_class=HTMLResponse)
@app.get("/share/{token}/inventory", response_class=HTMLResponse)
def inventory(
    request: Request, q: str = "", provider: str = "", kind: str = "", page: int = 1,
    copies: str = "", sort: str = "name", order: str = "asc", path: str = "",
):
    q = q.strip()
    path = path.strip("/")
    prefix = path + "/" if path else ""
    if provider not in PROVIDERS:
        provider = ""
    if kind not in ("media", "other"):
        kind = ""
    all_rows = visible_rows(request)
    matches = {}
    for match in sorted(duplicate_groups(all_rows), key=lambda group: group["exact"]):
        for row in match["rows"]:
            matches[row["provider"], row["id"]] = match
    if copies not in ("duplicates", "unique"):
        copies = ""
    sort = sort if sort in SORT_COLUMNS else "name"
    order = "desc" if order == "desc" else "asc"
    rows = [
        {**row, "match": matches.get((row["provider"], row["id"]))} for row in all_rows
        if (not provider or provider == row["provider"])
        and row["path"].lstrip("/").startswith(prefix)
        and q.casefold() in row["path"].casefold()
        and (not kind or (row["mime"].startswith(("image/", "video/")) == (kind == "media")))
        and (not copies or ((row["provider"], row["id"]) in matches) == (copies == "duplicates"))
    ]
    rows.sort(key=lambda row: (row["name"].casefold(), row["provider"], row["id"]))

    def value(row):
        raw = PROVIDERS[row["provider"]] if sort == "provider" else row[sort]
        return raw.casefold() if isinstance(raw, str) else raw

    known = [row for row in rows if value(row) not in (None, "")]
    unknown = [row for row in rows if value(row) in (None, "")]
    rows = sorted(known, key=value, reverse=order == "desc") + unknown
    page = max(1, min(page, (len(rows) + 49) // 50))
    fields = {"q": q, "provider": provider, "kind": kind, "copies": copies}
    if path:
        fields["path"] = prefix
    view = {"sort": sort, "order": order}
    inventory_url = getattr(request.state, "view_root", "") + "/inventory"

    def folder_links(parts, key):
        return [
            (name, inventory_url + "?" + urlencode({
                "provider": key, "path": "/".join(parts[:index + 1]) + "/",
                "kind": kind, "copies": copies, **view,
            }))
            for index, name in enumerate(parts)
        ]

    page_rows = rows[50 * (page-1):50 * page]
    targets = [] if hasattr(request.state, "share") else [key for key in PROVIDERS if ready(request, key)]
    folder_destinations = [
        key for key in targets if key != provider and all(
            row["mime"].startswith(("image/", "video/")) or key != "photos"
            for row in all_rows if row["provider"] == provider and row["path"].lstrip("/").startswith(prefix)
        )
    ] if path and provider and (provider != "drive" or request.app.state.demo) else []
    for row in page_rows:
        row["folders"] = folder_links(row["path"].lstrip("/").split("/")[:-1], row["provider"])
        row["destinations"] = [key for key in targets if transfer_error(row, row["provider"], key, False, True) is None]
        row["version"] = item_version(row)
        row["selection"] = json.dumps([row["provider"], row["id"], row["version"]])
    folder_version = selection_version([
        (row["provider"], row["id"], item_version(row)) for row in all_rows
        if path and row["provider"] == provider and row["path"].lstrip("/").startswith(prefix)
    ]) if folder_destinations else ""
    sort_links = {
        key: urlencode({**fields, "sort": key, "order": "desc" if key == sort and order == "asc" else "asc"})
        for key in SORT_COLUMNS
    }
    return render(
        request, "inventory.html", "Inventory", rows=page_rows, total=len(rows),
        page=page, more=page * 50 < len(rows), q=q, provider=provider, kind=kind,
        copies=copies, sort=sort, order=order, columns=SORT_COLUMNS, sort_links=sort_links,
        path=prefix, breadcrumbs=folder_links(path.split("/"), provider) if path else [],
        provider_root=inventory_url + "?" + urlencode({"provider": provider, "kind": kind, "copies": copies, **view}),
        filters=urlencode({**fields, **view}),
        targets=targets, max_bytes=MAX_BYTES, transfer_token=secrets.token_urlsafe(24),
        folder_destinations=folder_destinations,
        folder_transfer_available=bool(folder_destinations),
        folder_version=folder_version,
    )


@app.get("/duplicates", response_class=HTMLResponse)
def duplicates(request: Request):
    rows = visible_rows(request)
    groups = duplicate_groups(rows, store(request).keepers())
    copies, wasted = duplicate_totals(groups)
    return render(
        request, "duplicates.html", "Duplicates", groups=groups, conflicts=name_conflicts(rows),
        copies=copies, wasted=wasted, preview_types=PREVIEW_TYPES, max_bytes=MAX_BYTES,
        algorithms={"sha256": "SHA-256", "md5": "MD5", "dropbox": "Dropbox content hash"},
        keeper_notice=request.session.get("keeper_notice"),
    )


@app.post("/keeper")
def set_keeper(
    request: Request, csrf: str = Form(), key: str = Form(), provider: str = Form(), id: str = Form(),
    previous_provider: str = Form(), previous_id: str = Form(),
):
    check_csrf(request, csrf)
    workspace = store(request)
    with WORK_LOCK, workspace.connect() as db:
        keepers = workspace.keepers()
        match = next((g for g in duplicate_groups(visible_rows(request), keepers) if g["key"] == key and g["exact"]), None)
        selected = next((row for row in match["rows"] if (row["provider"], row["id"]) == (provider, id)), None) if match else None
        if selected is None:
            raise HTTPException(400, "This match no longer exists.")
        previous = match["keeper"]
        if selected is previous:
            return RedirectResponse(f"/duplicates#{key}", status_code=303)
        if (previous["provider"], previous["id"]) != (previous_provider, previous_id):
            raise HTTPException(409, "The keeper changed. Refresh the group before choosing another.")
        db.execute("REPLACE INTO keepers VALUES (?, ?, ?)", (key, provider, id))
    request.session["keeper_notice"] = {
        "key": key, "selected": [provider, id], "prior": keepers.get(key),
        "previous_name": previous["name"], "previous_provider": previous["provider"],
        "new_name": selected["name"], "new_provider": provider,
    }
    return RedirectResponse(f"/duplicates#{key}", status_code=303)


@app.post("/keeper/undo")
def undo_keeper(request: Request, csrf: str = Form()):
    check_csrf(request, csrf)
    change = request.session.pop("keeper_notice", None)
    if not change:
        return RedirectResponse("/duplicates", status_code=303)
    key = change["key"]
    with WORK_LOCK, store(request).connect() as db:
        current = db.execute("SELECT provider, item_id FROM keepers WHERE group_key=?", (key,)).fetchone()
        if not current or list(current) != change["selected"]:
            return redirect(request, "/duplicates", "The keeper changed again. Nothing was undone.")
        if change["prior"]:
            db.execute("REPLACE INTO keepers VALUES (?, ?, ?)", (key, *change["prior"]))
        else:
            db.execute("DELETE FROM keepers WHERE group_key=?", (key,))
    return RedirectResponse(f"/duplicates#{key}", status_code=303)


@app.get("/photos", response_class=HTMLResponse)
@app.get("/share/{token}/photos", response_class=HTMLResponse)
def photos(request: Request):
    rows = canonical_photos(visible_rows(request), store(request).keepers())
    return render(request, "photos.html", "Canonical photos", rows=rows, preference=[PROVIDERS[key] for key in PREFERENCE])


@app.get("/preview")
@app.get("/share/{token}/preview")
def preview(request: Request, provider: str, id: str):
    if hasattr(request.state, "share"):
        allowed = canonical_photos(visible_rows(request), store(request).keepers())
        if not any(row["provider"] == provider and row["id"] == id for row in allowed):
            raise HTTPException(404)
    try:
        item, _ = find_item(store(request), provider, id)
        if item.mime not in PREVIEW_TYPES:
            raise HTTPException(404)
        return Response(connector(request, provider).download(item), media_type=item.mime)
    except (ValueError, httpx.HTTPError, OSError):
        raise HTTPException(404, "Preview is unavailable.") from None


@app.get("/share", response_class=HTMLResponse)
def shares(request: Request):
    with store(request).connect() as db:
        links = db.execute("SELECT * FROM shares ORDER BY id DESC").fetchall()
    return render(request, "share.html", "Share", links=links, origin=public_origin(request), protected=bool(ACCESS_PASSWORD))


@app.post("/share")
def create_share(request: Request, csrf: str = Form(), label: str = Form("", max_length=100)):
    check_csrf(request, csrf)
    with store(request).connect() as db:
        db.execute("INSERT INTO shares (token, label) VALUES (?, ?)", (secrets.token_urlsafe(32), label.strip()))
    return redirect(request, "/share", "Read-only link created.")


@app.post("/shares/{id}/revoke")
def revoke_share(request: Request, id: int, csrf: str = Form()):
    check_csrf(request, csrf)
    with store(request).connect() as db:
        db.execute("UPDATE shares SET revoked=CURRENT_TIMESTAMP WHERE id=? AND revoked IS NULL", (id,))
    return redirect(request, "/share", "Link revoked.")


@app.get("/icon.png")
def icon():
    def pixel(x, y):
        cloud = (
            (x - 69)**2 + (y - 105)**2 < 26**2 or (x - 97)**2 + (y - 86)**2 < 31**2
            or (x - 125)**2 + (y - 105)**2 < 25**2 or (69 <= x <= 125 and 101 <= y <= 129)
        )
        return (255, 255, 255) if cloud else (49, 124, 255)

    return Response(png(192, 192, pixel), media_type="image/png")


@app.get("/jobs", response_class=HTMLResponse)
def jobs(request: Request):
    rows = store(request).jobs()
    return render(request, "jobs.html", "Jobs", jobs=rows, active=any(row["status"] in ("Queued", "Running") for row in rows))


@app.post("/transfer")
def queue_transfer(
    request: Request, background: BackgroundTasks, csrf: str = Form(), provider: str = Form(""),
    id: str = Form(""), destination: str = Form(), operation: str = Form(), confirm: str = Form(""),
    token: str = Form(""), selection: list[str] = Form([]), folder: str = Form(""),
    return_query: str = Form(""), revision: str = Form(""), folder_version: str = Form(""),
):
    check_csrf(request, csrf)
    inventory_url = "/inventory" + ("?" + return_query if return_query else "")

    def result(path, notice):
        if request.headers.get("accept") == "application/json":
            if path == "/jobs":
                request.session["notice"] = notice
                return JSONResponse({"location": path})
            return JSONResponse({"message": notice}, status_code=422)
        return redirect(request, path, notice)

    if operation not in ("Move", "Copy") or not ready(request, destination):
        return result(inventory_url, "Choose a connected destination and an operation.")
    if operation == "Move" and confirm != "yes":
        return result(inventory_url, "Check the confirmation box before moving an item.")
    db = store(request)
    demo = bool(request.app.state.demo)
    if folder and provider:
        if provider == "drive" and not demo:
            return result(inventory_url, "Select individual Drive files. Folder transfers cannot distinguish folders with the same name.")
        prefix = folder.strip("/") + "/"
        items = [(row["provider"], row["id"], item_version(row)) for row in visible_rows(request)
                 if row["provider"] == provider and row["path"].lstrip("/").startswith(prefix)]
        if operation == "Move" and items and folder_version != selection_version(items):
            return result(inventory_url, "This folder changed. Reload Inventory before moving it.")
    elif id:
        items = [(provider, id, revision)]
    else:
        try:
            items = [json.loads(value) for value in selection]
            if any(not isinstance(pair, list) or len(pair) not in (2, 3)
                   or not all(isinstance(value, str) for value in pair) for pair in items):
                raise ValueError
            items = [tuple(pair) if len(pair) == 3 else (*pair, "") for pair in items]
        except (TypeError, ValueError):
            raise HTTPException(400, "Invalid file selection.") from None
    if not items:
        if token:
            with db.connect() as connection:
                if connection.execute("SELECT 1 FROM transfers WHERE token=?", (token,)).fetchone():
                    return result("/jobs", "Transfer already submitted.")
        return result(inventory_url, "Select at least one file.")
    if not token:
        token = hashlib.sha256(json.dumps([csrf, items, operation, destination]).encode()).hexdigest()
    planned = []
    existing = 0
    blocked = []
    with TOKEN_LOCK, db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for source, item_id, version in dict.fromkeys(items):
            duplicate = connection.execute("""
                SELECT 1 FROM transfers JOIN jobs ON jobs.id = transfers.job_id
                WHERE provider=? AND item_id=? AND
                (token=? OR jobs.status IN ('Queued','Running'))
            """, (source, item_id, token)).fetchone()
            if duplicate:
                existing += 1
                continue
            try:
                if not ready(request, source):
                    raise ValueError("The source is not connected.")
                item, digest = find_item(db, source, item_id)
                if operation == "Move" and version != item_version({**asdict(item), "fingerprint": digest}):
                    raise ValueError("This file changed. Reload Inventory before moving it.")
                reason = transfer_error(asdict(item), source, destination, operation == "Move", demo)
                if reason:
                    raise ValueError(reason)
            except ValueError as exc:
                blocked.append(str(exc))
                continue
            versions = {key: db.token(key).get("connection") for key in (source, destination)}
            job = connection.execute(
                "INSERT INTO jobs (operation, name, source, destination) VALUES (?, ?, ?, ?)",
                (operation, item.name, source, destination),
            ).lastrowid
            connection.execute("INSERT INTO transfers (job_id, token, provider, item_id) VALUES (?, ?, ?, ?)",
                               (job, token, source, item_id))
            planned.append((job, source, item, digest, versions))

    def perform(job, source, item, digest, versions):
        check_connections(db, versions)
        src, dst = connector(request, source), connector(request, destination)
        moved = operation == "Move"
        created, fingerprint, keeper_moved = transfer(db, source, destination, src, dst, item, moved, digest)
        if dst.can_delete:
            with db.connect() as connection:
                connection.execute("UPDATE transfers SET receipt=? WHERE job_id=?", (
                    json.dumps({"original": asdict(item), "created": asdict(created),
                                "fingerprint": fingerprint, "connections": versions}), job,
                ))
        return ("Destination verified." + (" Source removed." if moved else " Source kept.")
                + (" Keeper preference moved with the file." if keeper_moved else "")
                + (" Undo unavailable: Google Photos does not allow deletion." if not dst.can_delete else ""))

    for entry in planned:
        background.add_task(run_job, db, entry[0], lambda entry=entry: perform(*entry))
    skipped = f" {len(blocked)} skipped: " + " ".join(dict.fromkeys(blocked)) if blocked else ""
    if planned:
        return result("/jobs", f"{len(planned)} {operation.lower()} job(s) queued." + skipped)
    if existing:
        return result("/jobs", "Transfer already submitted." + skipped)
    return result(inventory_url, blocked[0] if blocked else "No files found.")


def transfer_error(item, source, destination, move, demo):
    if source == destination:
        return "Choose a different destination."
    if item["size"] is not None and item["size"] > MAX_BYTES:
        return f"Too large to transfer (over {MAX_BYTES // 1024**2} MiB)."
    if not item["readable"]:
        return item.get("unreadable_reason") or "This file is inventory only."
    if destination == "photos" and not item["mime"].startswith(("image/", "video/")):
        return "Google Photos accepts photos and videos only."
    if move and source == "photos" and not demo:
        return "Google Photos supports copying only."
    return None


def selection_version(items):
    return hashlib.sha256(json.dumps(sorted(items)).encode()).hexdigest()


def item_version(item):
    return selection_version([item["revision"], item["modified"], item["fingerprint"]])


def check_connections(db, versions):
    if any(db.token(key).get("connection") != version for key, version in versions.items()):
        raise ValueError("A provider was reconnected. Nothing was changed.")


@app.post("/jobs/{job_id}/undo")
def queue_undo(request: Request, job_id: int, background: BackgroundTasks, csrf: str = Form()):
    check_csrf(request, csrf)
    db = store(request)
    with db.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("""
            SELECT jobs.*, receipt FROM jobs JOIN transfers ON transfers.job_id = jobs.id
            WHERE jobs.id=? AND jobs.status='Completed' AND receipt != '' AND undo_job IS NULL
        """, (job_id,)).fetchone()
        if not row:
            return redirect(request, "/jobs", "This transfer cannot be undone again.")
        source, destination = row["source"], row["destination"]
        job = connection.execute(
            "INSERT INTO jobs (operation, name, source, destination) VALUES (?, ?, ?, ?)",
            ("Undo " + row["operation"], row["name"], destination, source if row["operation"] == "Move" else ""),
        ).lastrowid
        connection.execute("UPDATE transfers SET undo_job=? WHERE job_id=?", (job, job_id))
    receipt = json.loads(row["receipt"])

    def perform():
        check_connections(db, receipt["connections"])
        dst = connector(request, destination)
        created = Item(**receipt["created"])
        original = Item(**receipt["original"])
        if row["operation"] == "Move":
            transfer(db, destination, source, dst, connector(request, source), created, True,
                     receipt["fingerprint"], restore=original)
            return "Restored and verified at the original path. Moved copy removed."
        if sha256(dst.download(created)) != receipt["fingerprint"]:
            raise ValueError("The destination file changed. Nothing was removed.")
        dst.delete(created)
        with db.connect() as connection:
            connection.execute("DELETE FROM items WHERE provider=? AND id=?", (destination, created.id))
        return "Verified and removed the created copy."

    background.add_task(run_job, db, job, perform)
    return redirect(request, "/jobs", "Undo queued.")


@app.post("/scan/{key}")
def queue_scan(request: Request, key: str, background: BackgroundTasks, csrf: str = Form()):
    check_csrf(request, csrf)
    wants_json = request.headers.get("accept") == "application/json"
    if not ready(request, key):
        if wants_json:
            return JSONResponse({"message": "Connect this provider before scanning."}, status_code=422)
        return redirect(request, "/settings", "Connect this provider before scanning.")
    db = store(request)
    job = db.new_job("Scan", PROVIDERS[key], key)

    def perform():
        count = scan(db, key, connector(request, key))
        return f"{count:,} items indexed."

    background.add_task(run_job, db, job, perform)
    if wants_json:
        return JSONResponse({"job": job}, status_code=202)
    return redirect(request, "/jobs", "Scan queued.")


def public_origin(request):
    base = os.getenv("CLOUDSPACE_PUBLIC_URL")
    if not base:
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
        host = request.headers.get("x-forwarded-host", request.url.netloc).split(",")[0].strip()
        parsed = urlsplit(f"{scheme}://{host}")
        if scheme not in ("http", "https") or not parsed.hostname or parsed.username or any((parsed.path, parsed.query, parsed.fragment)):
            raise HTTPException(400, "Invalid external host. Set CLOUDSPACE_PUBLIC_URL.")
        base = f"{scheme}://{host}"
    return base.rstrip("/")


def callback_url(request, key):
    return f"{public_origin(request)}/oauth/{key}/callback"


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    return render(request, "settings.html", "Settings", states={
        key: (
            "Demo" if key in request.app.state.demo else "Local" if key == "local" else
            "Connected" if ready(request, key) else "Not connected" if key in OAUTH else "Not configured"
        ) for key in PROVIDERS
    }, oauth=OAUTH.keys(), scans=store(request).scans(), picker=bool(request.session.get("picker")),
        callbacks={key: callback_url(request, key) for key in CLASSES})


@app.post("/oauth/{key}")
def begin_oauth(request: Request, key: str, csrf: str = Form()):
    check_csrf(request, csrf)
    if key not in OAUTH:
        raise HTTPException(404)
    oauth = OAUTH[key]
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    callback = callback_url(request, key)
    request.session["oauth"] = {"key": key, "state": state, "verifier": verifier, "callback": callback}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = {
        "client_id": oauth.client_id, "response_type": "code", "scope": oauth.scope, "state": state,
        "redirect_uri": callback, "code_challenge": challenge, "code_challenge_method": "S256",
    }
    params.update({"token_access_type": "offline"} if key == "dropbox" else {"access_type": "offline", "prompt": "consent"})
    return RedirectResponse(f"{oauth.authorize_url}?{urlencode(params)}", status_code=303)


@app.get("/oauth/{key}/callback")
def oauth_callback(request: Request, key: str, state: str = "", code: str = ""):
    pending = request.session.pop("oauth", {})
    if key not in OAUTH or pending.get("key") != key or not hmac.compare_digest(state.encode(), pending["state"].encode()):
        raise HTTPException(400, "Invalid OAuth state. Start from Settings.")
    if not code:
        return redirect(request, "/settings", "Authorization was not completed.")
    try:
        with WORK_LOCK, TOKEN_LOCK:
            token = OAUTH[key].exchange(
                grant_type="authorization_code", code=code, code_verifier=pending["verifier"],
                redirect_uri=pending["callback"],
            )
            save_token(request, key, token)
            with store(request).connect() as db:
                db.execute("DELETE FROM items WHERE provider=?", (key,))
                db.execute("DELETE FROM scans WHERE provider=?", (key,))
    except ValueError as exc:
        return redirect(request, "/settings", error_text(exc))
    if key == "photos":
        request.session.pop("picker", None)
    return redirect(request, "/settings", f"{PROVIDERS[key]} connected. Run a scan to index it.")


@app.post("/picker/start")
def start_picker(request: Request, csrf: str = Form()):
    check_csrf(request, csrf)
    try:
        conn = connector(request, "photos")
        if not isinstance(conn, Photos):
            raise ValueError("Connect your Google Photos account before importing.")
        session = conn.start_picker()
    except (ValueError, httpx.HTTPError) as exc:
        return redirect(request, "/settings", error_text(exc))
    request.session["picker"] = {
        "id": session["id"], "connection": store(request).token("photos").get("connection"),
    }
    return RedirectResponse(session["pickerUri"], status_code=303)


@app.post("/picker/import")
def import_picker(request: Request, background: BackgroundTasks, csrf: str = Form()):
    check_csrf(request, csrf)
    session = request.session.get("picker")
    if not session:
        return redirect(request, "/settings", "Start a Google Photos selection first.")
    try:
        conn = connector(request, "photos")
        if not isinstance(conn, Photos):
            raise ValueError("Connect your Google Photos account before importing.")
        if session["connection"] != store(request).token("photos").get("connection"):
            raise ValueError("Google Photos was reconnected. Start a new selection.")
        entries = list(conn.picked_items(session["id"]))
    except (ValueError, httpx.HTTPError) as exc:
        return redirect(request, "/settings", error_text(exc))
    request.session.pop("picker", None)
    db = store(request)
    job = db.new_job("Import", "Selected Google Photos", "photos", "local")

    def perform():
        if session["connection"] != db.token("photos").get("connection"):
            raise ValueError("Google Photos was reconnected. Start a new selection.")
        local = request.app.state.local
        succeeded = 0
        for entry in entries:
            try:
                media = entry["mediaFile"]
                data = conn.download_media(media["baseUrl"], media["mimeType"])
                path = Path(media["filename"])
                name = path.name
                attempt = 1
                while True:
                    try:
                        item = local.upload(name, data, media["mimeType"])
                    except FileExistsError:
                        attempt += 1
                        name = f"{path.stem} ({attempt}){path.suffix}"
                    else:
                        break
                with db.connect() as connection:
                    db.upsert(connection, "local", item, sha256(data))
                succeeded += 1
            except (ValueError, OSError, httpx.HTTPError):
                continue
        if succeeded != len(entries):
            raise ValueError(f"Imported {succeeded} of {len(entries)} items. Some files were unavailable or exceeded 50 MiB.")
        return f"{succeeded} items copied to Local folder. Originals were not changed."

    background.add_task(run_job, db, job, perform)
    return redirect(request, "/jobs", "Photo import queued.")
