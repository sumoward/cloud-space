# Cloud Space

Cloud Space is a single-workspace browser app for seeing files across Google Drive, Google Photos, Dropbox and a local folder. It includes an offline demo with sample files and photos. Actions in demo mode change only the sample workspace.

## Try it

With Python 3.11 or later:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000 --no-access-log
```

Open <http://localhost:8000>. Browse **Inventory**, expand a row’s **Transfer** action and choose a destination, or select multiple files and use the bulk controls. A folder link opens its indexed contents, with an option to transfer all indexed files in the folder and its subfolders. Use **Copy** to keep the source, or explicitly confirm **Move** to remove it only after the destination has been read back and verified. **Jobs** shows the outcome and, where supported, an **Undo** action. In **Duplicates**, choose which exact copy represents the photo in **Canonical photos**, without deleting anything.

## Connect your own workspace

Use a **separate** `CLOUDSPACE_DATA_DIR` for a connected workspace. The default is `~/cloud-space-data`; it holds the SQLite inventory, provider tokens, job history, imports and demo files. Run one server worker. Use a private data directory; tokens are stored locally in SQLite, not encrypted by this app.

Set `CLOUDSPACE_PASSWORD` before enabling any connector. The browser sign-in username is `cloudspace`; use a strong random password and HTTPS for any non-local workspace. The owner account manages the workspace; guests use separate read-only links. Configure proxy access logs to omit OAuth callback query strings and redact the token segment of `/share/…` URLs.

If a reverse proxy terminates HTTPS, configure Uvicorn to trust that proxy's source address. For example, if the proxy connects from `192.0.2.10`, add `--proxy-headers --forwarded-allow-ips=192.0.2.10` to the launch command above. Replace the example with your actual proxy address; do not use `*`. The proxy must overwrite `X-Forwarded-Proto` with the original connection's scheme and sanitize `X-Forwarded-For`. Restrict access to the Uvicorn listener to the proxy. Without explicit configuration, Uvicorn normally trusts only loopback, so owner sign-in through a non-loopback HTTPS proxy returns “HTTPS required.”

| Provider | Environment and authorization |
| --- | --- |
| Google Drive | Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` from a Google Web application OAuth client. Enable the Drive API and register `/oauth/drive/callback` on the app’s HTTPS origin. Google requests full Drive access for inventory, uploads and moving files to trash. |
| Google Photos | Use the same Google OAuth client, enable the Photos Library and Photos Picker APIs, and register `/oauth/photos/callback`. The app requests read access to app-created media, permission to append media, and read access to items you choose in the picker. |
| Dropbox | Set `DROPBOX_APP_KEY` and `DROPBOX_APP_SECRET`. Create a scoped Dropbox API app with Full Dropbox access to index existing files across the account. Enable `files.metadata.read`, `files.content.read` and `files.content.write`, and register `/oauth/dropbox/callback`. |
| Local folder | Optional `CLOUDSPACE_LOCAL_DIR`: an existing dedicated folder separate from the app code/data directory. Without it, **Local folder** uses a private imports folder under the data directory. Moves out of the local folder delete that source file. |

Set `CLOUDSPACE_PUBLIC_URL` to the app origin for a hosted workspace, e.g. `https://cloudspace.example.com`. Otherwise callback URLs use the request scheme and host, including `X-Forwarded-Proto` and `X-Forwarded-Host`; any reverse proxy must strip untrusted versions of those headers and set its own. Set `CLOUDSPACE_SECURE_COOKIES=true` for HTTPS, and provision a random `CLOUDSPACE_SESSION_SECRET` to preserve sessions across restarts. Keep secrets in the hosting environment, not in Git.

In **Settings**, connect through the provider’s consent screen, then scan. Never enter a provider password into Cloud Space. For Photos you can click **Choose photos**, finish the selection at Google, return to Settings, and click **Import selection**. This copies up to 20 selected items per picker session into Local folder and leaves the Google originals untouched. Since March 2025 the Library API can list only app-created media; there is no full-library scan or API deletion of Google Photos originals.

## Share a read-only view

Use **Share → Create read-only link**. Links show the live Overview, Inventory and Canonical photos (including photo previews), not a snapshot. Anyone with the URL can see those views without the owner password, but cannot change anything. **Share** shows when each link was created and last used. Select **Revoke** to disable it immediately. Share only with the intended recipients, and set the owner password before running the workspace anywhere other people can reach. A link to a loopback address works only from the machine running Cloud Space; it does not publish the app.

## First-version limits

- Scanning indexes metadata and downloads eligible files temporarily to compute comparable SHA-256 hashes across providers. Files over 50 MiB are metadata-only; unknown sizes are omitted from totals. The exact match view compares bytes, not visual similarity. Same-name-and-size matches are shown separately as possible matches and do not affect storage estimates or canonical selection.
- Native Google Docs, Sheets and Slides are shown in inventory, but export and transfer are not supported. Google Photos can upload photos and videos and serve as a copy source, but cannot be a move source. Media that Google re-encodes may fail the byte-for-byte destination check; the source is always kept if verification fails.
- Transfers target the destination root, including bulk transfers from a folder. Local and demo files never overwrite an existing name, and Dropbox can rename on collision. Jobs run in the app process. Interrupted or failed transfers can leave a destination copy; check both locations before retrying. Undo checks the recorded destination before removing anything and does not overwrite files at the original path. Transfers into real Google Photos cannot be undone because its API cannot delete media.

## Test

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

## Documentation and wiki

- Wiki (seed pages in [`wiki/`](wiki/), to be published to the GitHub wiki): [Home](https://github.com/sumoward/cloud-space/wiki), [Architecture](https://github.com/sumoward/cloud-space/wiki/Architecture), [Setup and Build](https://github.com/sumoward/cloud-space/wiki/Setup-and-Build), [Usage and FAQ](https://github.com/sumoward/cloud-space/wiki/Usage-and-FAQ), [AI Lessons Learned](https://github.com/sumoward/cloud-space/wiki/AI-Lessons-Learned)
- Contributing: [CONTRIBUTING.md](CONTRIBUTING.md) · Security: [SECURITY.md](SECURITY.md) · Code of conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

## Licence

MIT — see [LICENSE](LICENSE).
