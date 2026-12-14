# Architecture — Cloud Space

## Shape of the app

- `app.py` — the FastAPI/Uvicorn web app: owner sign-in, inventory, jobs, duplicates, photos, settings and read-only share views, rendered with Jinja2 templates in `templates/` and static assets in `static/`.
- `connectors.py` — provider connectors for Google Drive, Google Photos, Dropbox and a local folder.
- `inventory.py` — the SQLite-backed inventory: scanned metadata, SHA-256 hashes where eligible, job history, imports and provider tokens, all under `CLOUDSPACE_DATA_DIR` (default `~/cloud-space-data`).
- `tests/` — pytest suites for provider transfers and workspace behaviour.

## Key design points (from the README)

- **One workspace, one worker.** Use a separate `CLOUDSPACE_DATA_DIR` for a connected workspace and run a single server worker. Tokens are stored locally in SQLite, not encrypted by the app, so the data directory must be private.
- **Copy vs. move.** Copy keeps the source. Move removes the source only after the destination has been read back and verified; if verification fails, the source is always kept.
- **Exact duplicates only.** Scanning downloads eligible files temporarily to compute comparable SHA-256 hashes across providers. Files over 50 MiB are metadata-only. Same-name-and-size matches are shown separately as possible matches and do not affect storage estimates or canonical-photo selection. Duplicates lets you choose which exact copy represents a photo in Canonical photos, without deleting anything.
- **Provider limits are surfaced, not hidden.** Native Google Docs/Sheets/Slides are shown but export/transfer is unsupported. Google Photos can upload and serve as a copy source but not a move source, and transfers into real Google Photos cannot be undone. Since March 2025 the Photos Library API can list only app-created media; there is no full-library scan or API deletion of Google Photos originals.
- **Sharing.** Read-only share links show the live Overview, Inventory and Canonical photos (including previews), not a snapshot. Anyone with the URL can view; links can be revoked immediately.
- **Auth and proxying.** Set `CLOUDSPACE_PASSWORD` before enabling any connector (username `cloudspace`). Behind an HTTPS reverse proxy, Uvicorn must be told to trust that proxy's source address explicitly — never `*` — and the proxy must overwrite `X-Forwarded-Proto` and sanitise `X-Forwarded-For`.
