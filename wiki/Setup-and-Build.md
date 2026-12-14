# Setup and Build — Cloud Space

## Try the offline demo

With Python 3.11 or later:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000 --no-access-log
```

Open <http://localhost:8000>. The demo uses sample files and photos; actions in demo mode change only the sample workspace.

## Connect your own workspace

- Use a **separate**, private `CLOUDSPACE_DATA_DIR` (default `~/cloud-space-data`); it holds the SQLite inventory, provider tokens, job history, imports and demo files. Run one server worker.
- Set `CLOUDSPACE_PASSWORD` before enabling any connector; use a strong random password and HTTPS for any non-local workspace. Configure proxy access logs to omit OAuth callback query strings and redact the token segment of `/share/…` URLs.
- Google Drive / Photos: set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` from a Google Web application OAuth client, enable the Drive API (and Photos Library + Picker APIs for Photos), and register `/oauth/drive/callback` and `/oauth/photos/callback` on the app's HTTPS origin.
- Dropbox: set `DROPBOX_APP_KEY` and `DROPBOX_APP_SECRET` for a scoped Dropbox API app with Full Dropbox access and the `files.metadata.read`, `files.content.read` and `files.content.write` permissions; register `/oauth/dropbox/callback`.
- Local folder: optional `CLOUDSPACE_LOCAL_DIR`, an existing dedicated folder separate from the app code/data directory.
- Hosted workspaces: set `CLOUDSPACE_PUBLIC_URL`, `CLOUDSPACE_SECURE_COOKIES=true` for HTTPS, and a random `CLOUDSPACE_SESSION_SECRET`. Keep secrets in the hosting environment, not in Git.
- In **Settings**, connect through the provider's consent screen, then scan. Never enter a provider password into Cloud Space.

See the README for the full provider table and reverse-proxy details.

## Tests

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```
