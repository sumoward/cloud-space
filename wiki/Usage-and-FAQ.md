# Usage and FAQ — Cloud Space

## Everyday use

- Browse **Inventory**, expand a row's **Transfer** action and choose a destination, or select multiple files and use the bulk controls. A folder link opens its indexed contents, with an option to transfer all indexed files in the folder and its subfolders.
- Use **Copy** to keep the source, or explicitly confirm **Move** to remove it only after the destination has been read back and verified.
- **Jobs** shows the outcome and, where supported, an **Undo** action. Undo checks the recorded destination before removing anything and does not overwrite files at the original path.
- In **Duplicates**, choose which exact copy represents the photo in **Canonical photos**, without deleting anything.
- **Share → Create read-only link** shares the live Overview, Inventory and Canonical photos. **Share** shows when each link was created and last used; **Revoke** disables it immediately.

## FAQ

**Can I scan my whole Google Photos library?**
No. Since March 2025 the Library API can list only app-created media. Use **Choose photos** in Settings to pick items at Google (up to 20 per picker session), then **Import selection** copies them into Local folder, leaving the Google originals untouched.

**What happens if a transfer fails verification?**
The source is always kept. Interrupted or failed transfers can leave a destination copy; check both locations before retrying. Media Google re-encodes may fail the byte-for-byte destination check.

**Where do transfers land?**
At the destination root, including bulk transfers from a folder. Local and demo files never overwrite an existing name, and Dropbox can rename on collision.

**Are duplicates visual matches?**
No — the exact match view compares bytes (SHA-256), not visual similarity. Same-name-and-size matches are listed separately as possible matches.

**Why does owner sign-in through my HTTPS proxy say “HTTPS required”?**
Uvicorn normally trusts only loopback. Configure `--proxy-headers --forwarded-allow-ips=<proxy address>` with your actual proxy address (never `*`); see the README.

**Screenshot:** pending — no screenshot asset exists in the repository yet.
