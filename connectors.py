import hashlib
import json
import mimetypes
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import quote

import httpx

MAX_BYTES = 50 * 1024**2


class MediaProcessing(ValueError):
    pass


@dataclass(frozen=True)
class Item:
    id: str
    name: str
    path: str
    size: int | None
    mime: str
    modified: str = ""
    digest: str = ""
    revision: str = ""
    readable: bool = True
    parent: str = ""
    unreadable_reason: str = ""


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def matches_digest(data: bytes, digest: str) -> bool:
    if digest.startswith("md5:"):
        return digest == "md5:" + hashlib.md5(data, usedforsecurity=False).hexdigest()
    if digest.startswith("dropbox:"):
        block_size = 4 * 1024**2
        blocks = b"".join(hashlib.sha256(data[i:i + block_size]).digest() for i in range(0, len(data), block_size))
        return digest == "dropbox:" + hashlib.sha256(blocks).hexdigest()
    if digest.startswith("sha256:"):
        return digest == sha256(data)
    return not digest


def mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def bounded_read(response: httpx.Response) -> bytes:
    response.raise_for_status()
    data = bytearray()
    for chunk in response.iter_bytes():
        data.extend(chunk)
        if len(data) > MAX_BYTES:
            raise ValueError("Files over 50 MiB cannot be downloaded by this version.")
    return bytes(data)


class Connector:
    can_upload = True
    can_delete = True

    def list_items(self) -> Iterable[Item]:
        raise NotImplementedError

    def download(self, item: Item) -> bytes:
        raise NotImplementedError

    def upload(self, name: str, data: bytes, kind: str) -> Item:
        raise NotImplementedError

    def delete(self, item: Item) -> None:
        raise NotImplementedError

    def restore(self, item: Item, data: bytes) -> Item:
        return self.upload(item.name, data, item.mime)


class Local(Connector):
    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)

    def _path(self, id: str) -> Path:
        path = self.root / id
        if path.resolve() != path or not path.is_relative_to(self.root):
            raise ValueError("File is outside the configured folder or is a symlink.")
        return path

    def _item(self, path: Path) -> Item:
        stat = path.stat()
        relative = path.relative_to(self.root).as_posix()
        return Item(
            relative, path.name, relative, stat.st_size, mime(path.name),
            datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            revision=f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}",
        )

    def list_items(self) -> Iterable[Item]:
        for path in sorted(self.root.rglob("*")):
            if not path.is_symlink() and path.is_file():
                yield self._item(path)

    def download(self, item: Item) -> bytes:
        path = self._path(item.id)
        if item.revision and self._item(path).revision != item.revision:
            raise ValueError("The source changed. Scan again before retrying.")
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("Files over 50 MiB cannot be downloaded by this version.")
        return data

    def upload(self, name: str, data: bytes, kind: str) -> Item:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise ValueError("Invalid file name.")
        return self._write(name, data)

    def restore(self, item: Item, data: bytes) -> Item:
        return self._write(item.path, data)

    def _write(self, id: str, data: bytes) -> Item:
        path = self._path(id)
        with path.open("xb") as stream:
            stream.write(data)
        return self._item(path)

    def delete(self, item: Item) -> None:
        path = self._path(item.id)
        if self._item(path).revision != item.revision:
            raise ValueError("The source changed. It was not removed.")
        path.unlink()


class Demo(Local):
    def __init__(self, root: Path, label: str):
        super().__init__(root)
        self.label = label

    def _item(self, path: Path) -> Item:
        item = super()._item(path)
        if self.label == "Google Photos" and not item.mime.startswith(("image/", "video/")):
            raise ValueError("Google Photos only accepts photos and videos.")
        if self.label == "Dropbox" and item.path.startswith("Metadata only/"):
            return replace(item, readable=False)
        return item

    def download(self, item: Item) -> bytes:
        if not item.readable:
            raise ValueError("This sample file is available as metadata only.")
        return super().download(item)

    def upload(self, name: str, data: bytes, kind: str) -> Item:
        if self.label == "Google Photos" and not kind.startswith(("image/", "video/")):
            raise ValueError("Google Photos only accepts photos and videos.")
        return super().upload(name, data, kind)


@dataclass(frozen=True)
class OAuth:
    client_id: str
    secret: str
    authorize_url: str
    token_url: str
    scope: str

    def exchange(self, **fields) -> dict:
        try:
            with httpx.Client(timeout=30) as client:
                response = client.post(
                    self.token_url,
                    data={"client_id": self.client_id, "client_secret": self.secret, **fields},
                )
                response.raise_for_status()
                return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ValueError("Provider authorization failed. Reconnect in Settings.") from exc


class Remote(Connector):
    def __init__(self, token: str):
        self.headers = {"Authorization": f"Bearer {token}"}

    def request(self, method: str, url: str, *, headers=None, **kwargs) -> dict:
        with httpx.Client(timeout=45) as client:
            response = client.request(method, url, headers=self.headers | (headers or {}), **kwargs)
            response.raise_for_status()
            return response.json() if response.content else {}

    def read(self, method: str, url: str, *, headers=None, **kwargs) -> bytes:
        with httpx.Client(timeout=45) as client, client.stream(
            method, url, headers=self.headers | (headers or {}), **kwargs,
        ) as response:
            return bounded_read(response)


class Drive(Remote):
    files = "https://www.googleapis.com/drive/v3/files"
    fields = "id,name,size,mimeType,modifiedTime,md5Checksum,version,parents"

    @staticmethod
    def _item(row: dict, path: str | None = None) -> Item:
        checksum = row.get("md5Checksum")
        return Item(
            row["id"], row["name"], path or row["name"],
            int(row["size"]) if "size" in row else None, row["mimeType"],
            row.get("modifiedTime", ""), f"md5:{checksum}" if checksum else "",
            row.get("version", ""), not row["mimeType"].startswith("application/vnd.google-apps."),
            next(iter(row.get("parents", [])), ""),
        )

    def list_items(self) -> Iterable[Item]:
        rows = []
        by_id = {}
        token = None
        while True:
            params = {"q": "trashed = false", "pageSize": 1000, "fields": f"nextPageToken,files({self.fields})"}
            if token:
                params["pageToken"] = token
            page = self.request("GET", self.files, params=params)
            for row in page.get("files", []):
                rows.append(row)
                by_id[row["id"]] = row
            token = page.get("nextPageToken")
            if not token:
                break
        for row in rows:
            if row["mimeType"] == "application/vnd.google-apps.folder":
                continue
            names = [row["name"]]
            seen = {row["id"]}
            parent = next(iter(row.get("parents", [])), None)
            while parent in by_id and parent not in seen:
                seen.add(parent)
                names.append(by_id[parent]["name"])
                parent = next(iter(by_id[parent].get("parents", [])), None)
            yield self._item(row, "/".join(reversed(names)))

    def download(self, item: Item) -> bytes:
        return self.read("GET", f"{self.files}/{quote(item.id, safe='')}", params={"alt": "media"})

    def upload(self, name: str, data: bytes, kind: str) -> Item:
        return self._upload(name, data, kind)

    def restore(self, item: Item, data: bytes) -> Item:
        url = f"{self.files}/{quote(item.id, safe='')}"
        try:
            current = self.request("GET", url, params={"fields": "parents,trashed,md5Checksum"})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            current = {}
        if current and not current["trashed"]:
            raise ValueError("The original Drive file is no longer in the trash.")
        parent = item.parent or next(iter(current.get("parents", [])), "")
        if not parent:
            raise ValueError("The original Drive folder could not be identified.")
        escaped_name = item.name.replace("\\", "\\\\").replace("'", "\\'")
        existing = self.request("GET", self.files, params={
            "q": f"trashed = false and '{parent}' in parents and name = '{escaped_name}'", "fields": "files(id)",
        })
        if existing.get("files"):
            raise ValueError("The original Drive path is occupied. No file was replaced.")
        if current:
            checksum = current.get("md5Checksum")
            if checksum and not matches_digest(data, f"md5:{checksum}"):
                raise ValueError("The original Drive file changed in Trash.")
            try:
                restored = self.request("PATCH", url, params={"fields": self.fields}, json={"trashed": False})
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (403, 404):
                    raise
            else:
                return self._item(restored, item.path)
        return replace(self._upload(item.name, data, item.mime, parent), path=item.path)

    def _upload(self, name: str, data: bytes, kind: str, parent: str = "") -> Item:
        metadata = {"name": name, "mimeType": kind}
        if parent:
            metadata["parents"] = [parent]
        row = self.request("POST", self.files, json=metadata, params={"fields": "id"})
        id = quote(row["id"], safe="")
        try:
            result = self.request(
                "PATCH", f"https://www.googleapis.com/upload/drive/v3/files/{id}",
                params={"uploadType": "media", "fields": self.fields},
                headers={"Content-Type": kind}, content=data,
            )
        except httpx.HTTPError:
            self.request("PATCH", f"{self.files}/{id}", json={"trashed": True})
            raise
        return self._item(result)

    def delete(self, item: Item) -> None:
        url = f"{self.files}/{quote(item.id, safe='')}"
        current = self.request("GET", url, params={"fields": "version"})
        if current.get("version") != item.revision:
            raise ValueError("The source changed. It was not removed.")
        self.request("PATCH", url, json={"trashed": True})


class Dropbox(Remote):
    api = "https://api.dropboxapi.com/2/files"
    content = "https://content.dropboxapi.com/2/files"

    @staticmethod
    def _item(row: dict) -> Item:
        checksum = row.get("content_hash")
        readable = row.get("is_downloadable", True)
        return Item(
            row["id"], row["name"], row["path_display"], row["size"], mime(row["name"]),
            row.get("server_modified", ""), f"dropbox:{checksum}" if checksum else "",
            row["rev"], readable,
            unreadable_reason="" if readable else "Export only; direct transfer is not supported.",
        )

    def list_items(self) -> Iterable[Item]:
        page = self.request("POST", f"{self.api}/list_folder", json={"path": "", "recursive": True})
        while True:
            yield from (self._item(row) for row in page["entries"] if row[".tag"] == "file")
            if not page["has_more"]:
                break
            page = self.request("POST", f"{self.api}/list_folder/continue", json={"cursor": page["cursor"]})

    def download(self, item: Item) -> bytes:
        return self.read("POST", f"{self.content}/download", headers={
            "Dropbox-API-Arg": json.dumps({"path": f"rev:{item.revision}" if item.revision else item.id}),
        })

    def upload(self, name: str, data: bytes, kind: str) -> Item:
        return self._upload("/" + name, data, True)

    def restore(self, item: Item, data: bytes) -> Item:
        return self._upload(item.path, data, False)

    def _upload(self, path: str, data: bytes, autorename: bool) -> Item:
        return self._item(self.request("POST", f"{self.content}/upload", headers={
            "Dropbox-API-Arg": json.dumps({"path": path, "mode": "add", "autorename": autorename, "strict_conflict": True}),
            "Content-Type": "application/octet-stream",
        }, content=data))

    def delete(self, item: Item) -> None:
        self.request("POST", f"{self.api}/delete_v2", json={"path": item.id, "parent_rev": item.revision})


class Photos(Remote):
    can_delete = False
    library = "https://photoslibrary.googleapis.com/v1"
    picker = "https://photospicker.googleapis.com/v1"

    @staticmethod
    def _item(row: dict) -> Item:
        return Item(
            row["id"], row["filename"], row["filename"], None, row["mimeType"],
            row.get("mediaMetadata", {}).get("creationTime", ""),
        )

    def list_items(self) -> Iterable[Item]:
        params = {"pageSize": 100}
        while True:
            page = self.request("GET", f"{self.library}/mediaItems", params=params)
            yield from (self._item(row) for row in page.get("mediaItems", []))
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]

    def download(self, item: Item) -> bytes:
        row = self.request("GET", f"{self.library}/mediaItems/{quote(item.id, safe='')}")
        if item.mime.startswith("video/"):
            status = row.get("mediaMetadata", {}).get("video", {}).get("status")
            if status == "PROCESSING" or (not row.get("baseUrl") and status != "FAILED"):
                raise MediaProcessing("Google Photos is still processing the video. The source was kept; scan Photos later to check the upload.")
        return self.download_media(row["baseUrl"], item.mime)

    def download_media(self, base_url: str, kind: str) -> bytes:
        return self.read("GET", base_url + ("=dv" if kind.startswith("video/") else "=d"))

    def start_picker(self) -> dict:
        return self.request("POST", f"{self.picker}/sessions", json={"pickingConfig": {"maxItemCount": "20"}})

    def picked_items(self, session: str) -> Iterable[dict]:
        row = self.request("GET", f"{self.picker}/sessions/{quote(session, safe='')}")
        if not row.get("mediaItemsSet"):
            raise ValueError("Finish selecting in Google Photos before importing.")
        params = {"sessionId": session, "pageSize": 100}
        while True:
            page = self.request("GET", f"{self.picker}/mediaItems", params=params)
            yield from page.get("mediaItems", [])
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]

    def upload(self, name: str, data: bytes, kind: str) -> Item:
        if not kind.startswith(("image/", "video/")):
            raise ValueError("Google Photos only accepts photos and videos.")
        with httpx.Client(timeout=45) as client:
            result = client.post(f"{self.library}/uploads", headers=self.headers | {
                "Content-Type": "application/octet-stream",
                "X-Goog-Upload-Content-Type": kind,
                "X-Goog-Upload-Protocol": "raw",
            }, content=data)
            result.raise_for_status()
        row = self.request("POST", f"{self.library}/mediaItems:batchCreate", json={
            "newMediaItems": [{"simpleMediaItem": {"fileName": name, "uploadToken": result.text}}],
        })["newMediaItemResults"][0]
        if "mediaItem" not in row:
            raise ValueError("Google Photos did not accept the upload.")
        return self._item(row["mediaItem"])
