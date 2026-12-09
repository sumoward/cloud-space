import base64
import binascii
import hashlib
import hmac
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from connectors import MAX_BYTES, Drive, Dropbox, Local, OAuth, Photos, sha256
from inventory import (
    PREFERENCE, PROVIDERS, Store, canonical_photos, duplicate_groups, find_item, png, scan, seed_demo, transfer,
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


@app.middleware("http")
async def private_workspace(request: Request, call_next):
    if ACCESS_PASSWORD:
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
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


def display_bytes(size):
    if size is None:
        return "Unknown"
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
    csrf = request.session.setdefault("csrf", secrets.token_urlsafe(32))
    return templates.TemplateResponse(request, template, {
        "title": title, "providers": PROVIDERS, "csrf": csrf, "demo": bool(request.app.state.demo),
        "notice": request.session.pop("notice", ""), **context,
    })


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
        except (ValueError, httpx.HTTPError, OSError) as exc:
            db.job_status(job, "Failed", error_text(exc))
        except Exception:
            db.job_status(job, "Failed", "Unexpected error. Check both locations before retrying.")
        else:
            db.job_status(job, "Completed", detail)


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    rows = visible_rows(request)
    groups = [match for match in duplicate_groups(rows, store(request).keepers()) if match["exact"]]
    stats = {
        key: {
            "count": sum(row["provider"] == key for row in rows),
            "used": sum(row["size"] or 0 for row in rows if row["provider"] == key),
            "ready": ready(request, key),
        } for key in PROVIDERS
    }
    return render(
        request, "dashboard.html", "Overview", total=len(rows), stats=stats,
        used=sum(row["size"] or 0 for row in rows), copies=sum(len(group["rows"]) - 1 for group in groups),
        wasted=sum(group["wasted"] for group in groups), scans=store(request).scans(),
        photos=len(canonical_photos(rows, store(request).keepers())),
    )


@app.get("/inventory", response_class=HTMLResponse)
def inventory(request: Request, q: str = "", provider: str = "", kind: str = "", page: int = 1):
    rows = [
        row for row in visible_rows(request)
        if (not provider or provider == row["provider"])
        and q.casefold() in row["path"].casefold()
        and (not kind or (row["mime"].startswith(("image/", "video/")) == (kind == "media")))
    ]
    rows.sort(key=lambda row: (row["name"].casefold(), row["provider"], row["id"]))
    page = max(1, min(page, (len(rows) + 49) // 50))
    return render(
        request, "inventory.html", "Inventory", rows=rows[50 * (page-1):50 * page], total=len(rows),
        page=page, more=page * 50 < len(rows), q=q, provider=provider, kind=kind,
        filters=urlencode({"q": q, "provider": provider, "kind": kind}),
        targets=[key for key in PROVIDERS if ready(request, key)], max_bytes=MAX_BYTES,
    )


@app.get("/duplicates", response_class=HTMLResponse)
def duplicates(request: Request):
    return render(request, "duplicates.html", "Duplicates", groups=duplicate_groups(visible_rows(request), store(request).keepers()))


@app.post("/keeper")
def set_keeper(request: Request, csrf: str = Form(), key: str = Form(), provider: str = Form(), id: str = Form()):
    check_csrf(request, csrf)
    match = next((g for g in duplicate_groups(visible_rows(request)) if g["key"] == key), None)
    if not match or not any(row["provider"] == provider and row["id"] == id for row in match["rows"]):
        raise HTTPException(400, "This match no longer exists.")
    with store(request).connect() as db:
        db.execute("REPLACE INTO keepers VALUES (?, ?, ?)", (key, provider, id))
    return redirect(request, "/duplicates", "Preferred copy saved. No files were removed.")


@app.get("/photos", response_class=HTMLResponse)
def photos(request: Request):
    rows = canonical_photos(visible_rows(request), store(request).keepers())
    return render(request, "photos.html", "Canonical photos", rows=rows, preference=[PROVIDERS[key] for key in PREFERENCE])


@app.get("/preview")
def preview(request: Request, provider: str, id: str):
    try:
        item, _ = find_item(store(request), provider, id)
        if item.mime not in {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif"}:
            raise HTTPException(404)
        return Response(connector(request, provider).download(item), media_type=item.mime)
    except (ValueError, httpx.HTTPError, OSError):
        raise HTTPException(404, "Preview is unavailable.") from None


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
    request: Request, background: BackgroundTasks, csrf: str = Form(), provider: str = Form(),
    id: str = Form(), destination: str = Form(), operation: str = Form(), confirm: str = Form(""),
):
    check_csrf(request, csrf)
    if operation not in ("Move", "Copy") or provider == destination or not all(ready(request, key) for key in (provider, destination)):
        raise HTTPException(400, "Choose a different connected destination.")
    if operation == "Move" and confirm != "yes":
        return redirect(request, "/inventory", "Check the confirmation box before moving an item.")
    db = store(request)
    try:
        with TOKEN_LOCK:
            connections = {key: db.token(key).get("connection") for key in (provider, destination)}
            item, digest = find_item(db, provider, id)
    except (ValueError, httpx.HTTPError) as exc:
        return redirect(request, "/inventory", error_text(exc))
    if operation == "Move" and provider == "photos" and provider not in request.app.state.demo:
        return redirect(request, "/inventory", "Google Photos supports copying only.")
    job = db.new_job(operation, item.name, provider, destination)

    def perform():
        if any(db.token(key).get("connection") != version for key, version in connections.items()):
            raise ValueError("A provider was reconnected. Scan again before retrying.")
        src, dst = connector(request, provider), connector(request, destination)
        transfer(db, provider, destination, src, dst, item, operation == "Move", digest)
        return "Destination verified." + (" Source removed." if operation == "Move" else " Source kept.")

    background.add_task(run_job, db, job, perform)
    return redirect(request, "/jobs", f"{operation} queued.")


@app.post("/scan/{key}")
def queue_scan(request: Request, key: str, background: BackgroundTasks, csrf: str = Form()):
    check_csrf(request, csrf)
    if not ready(request, key):
        return redirect(request, "/settings", "Connect this provider before scanning.")
    db = store(request)
    job = db.new_job("Scan", PROVIDERS[key], key)

    def perform():
        count = scan(db, key, connector(request, key))
        return f"{count:,} items indexed."

    background.add_task(run_job, db, job, perform)
    return redirect(request, "/jobs", "Scan queued.")


def callback_url(request, key):
    base = os.getenv("CLOUDSPACE_PUBLIC_URL")
    if not base:
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
        host = request.headers.get("x-forwarded-host", request.url.netloc).split(",")[0].strip()
        parsed = urlsplit(f"{scheme}://{host}")
        if scheme not in ("http", "https") or not parsed.hostname or parsed.username or any((parsed.path, parsed.query, parsed.fragment)):
            raise HTTPException(400, "Invalid external host. Set CLOUDSPACE_PUBLIC_URL.")
        base = f"{scheme}://{host}"
    return f"{base.rstrip('/')}/oauth/{key}/callback"


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    return render(request, "settings.html", "Settings", states={
        key: (
            "Demo" if key in request.app.state.demo else "Local" if key == "local" else
            "Connected" if ready(request, key) else "Not connected" if key in OAUTH else "Not configured"
        ) for key in PROVIDERS
    }, oauth=OAUTH.keys(), scans=store(request).scans(), picker=bool(request.session.get("picker")))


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
