import hashlib
import json
import math
import sqlite3
import struct
import zlib
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

import httpx

from connectors import MAX_BYTES, Connector, Demo, Item, MediaProcessing, matches_digest, sha256

PROVIDERS = {
    "drive": "Google Drive", "photos": "Google Photos", "dropbox": "Dropbox", "local": "Local folder",
}
PREFERENCE = ("photos", "drive", "dropbox", "local")


def png(width: int, height: int, pixel) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(
        b"\0" + bytes(channel for x in range(width) for channel in pixel(x, y))
        for y in range(height)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def landscape(seed: int) -> bytes:
    skies = [(239, 170, 113), (143, 187, 210), (198, 178, 228), (230, 177, 151), (155, 197, 184)]
    sky = skies[seed % len(skies)]

    def pixel(x, y):
        if (x - (45 + seed * 27) % 260) ** 2 + (y - 49) ** 2 < 19**2:
            return (255, 236, 184)
        for level in range(3):
            ridge = 100 + 32 * level + 22 * math.sin(x / (31 - level * 6) + seed + level)
            ridge += 8 * math.cos(x / 13 + level * seed)
            if y < ridge:
                color = sky if level == 0 else (47 + (3 - level) * 29, 67 + 19 * (3 - level), 84 + seed * 7)
                return tuple(max(0, c - y // 12) for c in color)
        return (30 + seed * 4, 55 + seed * 3, 61 + seed * 8)

    return png(320, 200, pixel)


def seed_demo(data_dir: Path) -> dict[str, Demo]:
    base = data_dir / "demo"
    folders = {
        "drive": {
            "Projects/Cloud Space brief.txt": b"Cloud Space\nProject brief: organize the archive.\n",
            "Projects/Roadmap.csv": b"milestone,status\nInventory,in progress\n",
            "Travel/Dolomites.png": 0,
            "Travel/Lake Bled.png": 1,
            "Archive/Travel checklist.txt": b"Passport\nCamera\nCharger\n",
        },
        "photos": {
            "Dolomites sunset.png": 0, "Lake Bled.png": 1,
            "Joshua Tree.png": 2, "Pacific coast.png": 3, "Misty forest.png": 4,
        },
        "dropbox": {
            "Backups/Dolomites backup.png": 0,
            "Backups/Travel checklist.txt": b"Passport\nCamera\nCharger\n",
            "Receipts/Camera receipt.txt": b"Used camera: archived receipt\n",
            "Projects/Notes.txt": b"Sort out the photo archive.\n",
        },
    }
    for key, files in folders.items():
        root = base / key
        root.mkdir(parents=True, exist_ok=True)
        if not (base / ".seeded").exists():
            (root / "Inbox").mkdir(exist_ok=True)
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(landscape(content) if isinstance(content, int) else content)
    (base / ".seeded").touch()
    return {key: Demo(base / key, PROVIDERS[key]) for key in folders}


def migrate_demo(data_dir: Path, store, connectors) -> None:
    marker = data_dir / "demo" / ".duplicate-examples-v2"
    if marker.exists():
        return
    examples = {
        "drive": {"Examples/Trip notes.txt": b"Depart Monday\n", "Examples/Packing list.txt": b"Camera\nMap\n"},
        "dropbox": {"Examples/Trip notes.txt": b"Depart next Friday\n", "Metadata only/Packing list.txt": b"Camera\nMap\n"},
    }
    for key, files in examples.items():
        for name, content in files.items():
            path = connectors[key].root / name
            path.parent.mkdir(exist_ok=True)
            try:
                with path.open("xb") as stream:
                    stream.write(content)
            except FileExistsError:
                continue
        scan(store, key, connectors[key])
    marker.touch()


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS items (
                    provider TEXT NOT NULL, id TEXT NOT NULL, item TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, PRIMARY KEY (provider, id)
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, operation TEXT NOT NULL,
                    name TEXT NOT NULL, source TEXT NOT NULL, destination TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'Queued', detail TEXT NOT NULL DEFAULT '',
                    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS keepers (
                    group_key TEXT PRIMARY KEY, provider TEXT NOT NULL, item_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transfers (
                    job_id INTEGER PRIMARY KEY, token TEXT NOT NULL, provider TEXT NOT NULL,
                    item_id TEXT NOT NULL, receipt TEXT NOT NULL DEFAULT '', undo_job INTEGER,
                    UNIQUE (token, provider, item_id)
                );
                CREATE TABLE IF NOT EXISTS tokens (provider TEXT PRIMARY KEY, token TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS shares (
                    id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
                    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_used TEXT, revoked TEXT
                );
                CREATE TABLE IF NOT EXISTS workspace (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS scans (
                    provider TEXT PRIMARY KEY, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                UPDATE jobs SET status = 'Interrupted', detail = 'Check both locations before retrying.'
                    WHERE status IN ('Queued', 'Running');
            """)
        path.chmod(0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def rows(self) -> list[dict]:
        with self.connect() as db:
            return [
                {**json.loads(row["item"]), "provider": row["provider"], "fingerprint": row["fingerprint"]}
                for row in db.execute("SELECT * FROM items")
            ]

    def reserve_workspace(self, mode: str, local_root: Path):
        expected = {"mode": mode, "local_root": str(local_root)}
        with self.connect() as db:
            existing = dict(db.execute("SELECT key, value FROM workspace"))
            if existing and existing != expected:
                raise RuntimeError("Use a separate CLOUDSPACE_DATA_DIR when changing workspace mode or local folder.")
            db.executemany("INSERT OR IGNORE INTO workspace VALUES (?, ?)", expected.items())

    def replace(self, provider: str, items: list[tuple[Item, str]]) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM items WHERE provider = ?", (provider,))
            for item, fingerprint in items:
                self.upsert(db, provider, item, fingerprint)
            db.execute("REPLACE INTO scans (provider) VALUES (?)", (provider,))

    @staticmethod
    def upsert(db, provider, item, fingerprint):
        db.execute("REPLACE INTO items VALUES (?, ?, ?, ?)", (
            provider, item.id, json.dumps(asdict(item)), fingerprint,
        ))

    def token(self, provider: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT token FROM tokens WHERE provider = ?", (provider,)).fetchone()
            return json.loads(row["token"]) if row else {}

    def save_token(self, provider: str, token: dict) -> None:
        with self.connect() as db:
            db.execute("REPLACE INTO tokens VALUES (?, ?)", (provider, json.dumps(token)))

    def scans(self) -> dict:
        with self.connect() as db:
            return {row["provider"]: row["updated"] for row in db.execute("SELECT * FROM scans")}

    def new_job(self, operation, name, source, destination="") -> int:
        with self.connect() as db:
            result = db.execute(
                "INSERT INTO jobs (operation, name, source, destination) VALUES (?, ?, ?, ?)",
                (operation, name, source, destination),
            )
            return result.lastrowid

    def job_status(self, id, status, detail=""):
        with self.connect() as db:
            db.execute("UPDATE jobs SET status=?, detail=? WHERE id=?", (status, detail, id))

    def jobs(self):
        with self.connect() as db:
            return db.execute("""
                SELECT jobs.*, (receipt != '' AND undo_job IS NULL) AS can_undo
                FROM jobs LEFT JOIN transfers ON transfers.job_id = jobs.id ORDER BY jobs.id DESC
            """).fetchall()

    def keepers(self):
        with self.connect() as db:
            return {
                row["group_key"]: (row["provider"], row["item_id"])
                for row in db.execute("SELECT * FROM keepers")
            }


def scan(store: Store, provider: str, connector: Connector) -> int:
    old = {row["id"]: row for row in store.rows() if row["provider"] == provider}
    items = []
    for item in connector.list_items():
        previous = old.get(item.id, {})
        digest = item.digest
        if item.revision and item.revision == previous.get("revision") and previous["fingerprint"].startswith("sha256:"):
            digest = previous["fingerprint"]
            if item.size is None:
                item = Item(**{**asdict(item), "size": previous["size"]})
        elif item.readable and (item.size is None or item.size <= MAX_BYTES):
            try:
                data = connector.download(item)
                if matches_digest(data, item.digest):
                    digest = sha256(data)
                    if item.size is None:
                        item = Item(**{**asdict(item), "size": len(data)})
            except (ValueError, OSError, httpx.HTTPError):
                pass
        items.append((item, digest))
    store.replace(provider, items)
    return len(items)


def find_item(store: Store, provider: str, id: str) -> tuple[Item, str]:
    with store.connect() as db:
        row = db.execute("SELECT item, fingerprint FROM items WHERE provider=? AND id=?", (provider, id)).fetchone()
        if not row:
            raise ValueError("Item is not in the inventory. Scan again.")
        return Item(**json.loads(row["item"])), row["fingerprint"]


def preferred(rows):
    return min(rows, key=lambda row: (PREFERENCE.index(row["provider"]), row["name"].casefold(), row["id"]))


def duplicate_groups(rows, keepers=None):
    by_hash = defaultdict(list)
    by_name = defaultdict(list)
    for row in rows:
        if row["fingerprint"]:
            by_hash[row["fingerprint"]].append(row)
        if row["size"] is not None:
            by_name[(row["name"].casefold(), row["size"])].append(row)

    result = []
    for key, candidates in sorted(by_hash.items()):
        if len(candidates) > 1:
            result.append(group(key, candidates, True, keepers))

    for key, candidates in sorted(by_name.items()):
        families = {
            row["fingerprint"].split(":")[0] for row in candidates if row["fingerprint"]
        }
        has_unknown = any(not row["fingerprint"] for row in candidates)
        hashes = {row["fingerprint"] for row in candidates if row["fingerprint"]}
        if len(candidates) > 1 and (has_unknown or len(hashes) > 1):
            match = group("name:" + hashlib.sha256(repr(key).encode()).hexdigest(), candidates, False, keepers)
            match["different"] = len(families) == 1 and len(hashes) > 1
            result.append(match)
    return result


def name_conflicts(rows):
    by_name = defaultdict(list)
    for row in rows:
        if row["fingerprint"]:
            by_name[row["name"].casefold()].append(row)
    return [
        candidates for _, candidates in sorted(by_name.items())
        if len({row["fingerprint"].split(":", 1)[0] for row in candidates}) == 1
        and len({row["fingerprint"] for row in candidates}) > 1
        and len({row["size"] for row in candidates}) > 1
    ]


def duplicate_totals(groups):
    exact = [group for group in groups if group["exact"]]
    return sum(len(group["rows"]) - 1 for group in exact), sum(group["wasted"] for group in exact)


def group(key, rows, exact, keepers):
    keeper = (keepers or {}).get(key)
    selected = next((row for row in rows if (row["provider"], row["id"]) == keeper), None) or preferred(rows)
    return {
        "key": key, "rows": rows, "exact": exact, "keeper": selected,
        "wasted": sum(row["size"] or 0 for row in rows if row is not selected),
    }


def canonical_photos(rows, keepers=None):
    photos = [row for row in rows if row["mime"].startswith("image/")]
    excluded = {
        (row["provider"], row["id"])
        for match in duplicate_groups(photos, keepers)
        if match["exact"]
        for row in match["rows"] if row is not match["keeper"]
    }
    return sorted(
        (row for row in photos if (row["provider"], row["id"]) not in excluded),
        key=lambda row: row["name"].casefold(),
    )


def transfer(store: Store, source, destination, src, dst, item: Item, move: bool, expected="", restore=None):
    if not item.readable or not dst.can_upload or (move and not src.can_delete):
        raise ValueError("This file or provider does not support that transfer.")
    if item.size is not None and item.size > MAX_BYTES:
        raise ValueError("Files over 50 MiB cannot be transferred by this version.")
    data = src.download(item)
    fingerprint = sha256(data)
    if not matches_digest(data, expected or item.digest):
        raise ValueError("The source changed. Scan again before retrying.")
    created = dst.restore(restore, data) if restore else dst.upload(item.name, data, item.mime)
    with store.connect() as db:
        store.upsert(db, destination, created, created.digest)
    try:
        copied = dst.download(created)
    except MediaProcessing:
        raise
    except Exception as exc:
        raise ValueError("The destination copy could not be verified. Source kept; check the destination.") from exc
    if sha256(copied) != fingerprint:
        raise ValueError("Destination differs from the source. Source kept; check the destination.")
    with store.connect() as db:
        store.upsert(db, destination, Item(**{**asdict(created), "size": len(copied)}), fingerprint)
    if move:
        try:
            src.delete(item)
        except Exception as exc:
            raise ValueError("Copy verified, but source removal could not be confirmed. Check both locations.") from exc
        with store.connect() as db:
            db.execute("DELETE FROM items WHERE provider=? AND id=?", (source, item.id))
            keeper_moved = db.execute(
                "UPDATE keepers SET provider=?, item_id=? WHERE provider=? AND item_id=?",
                (destination, created.id, source, item.id),
            ).rowcount
    else:
        keeper_moved = 0
    return created, fingerprint, bool(keeper_moved)
