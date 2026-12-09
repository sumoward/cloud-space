import json

from pathlib import Path

from app import run_job
from connectors import Drive, Dropbox, Item, Photos
from inventory import Store, seed_demo, transfer


def test_dropbox_upload_does_not_reuse_identical_existing_file(monkeypatch):
    connector = Dropbox("fake")

    def upload(method, url, *, headers, content):
        args = json.loads(headers["Dropbox-API-Arg"])
        assert args["strict_conflict"] is True
        assert args["mode"] == "add" and args["autorename"] is True
        return {"id": "id:new", "name": "same (1).txt", "path_display": "/same (1).txt", "size": 1, "rev": "new"}

    monkeypatch.setattr(connector, "request", upload)
    assert connector.upload("same.txt", b"x", "text/plain").id == "id:new"


def test_drive_restore_untrashes_the_original_file(monkeypatch):
    drive = Drive("fake")
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        if method == "PATCH":
            return {"id": "original", "name": "file.txt", "size": "1", "mimeType": "text/plain"}
        if url.endswith("/original"):
            return {"trashed": True, "parents": ["parent"]}
        return {"files": []}

    monkeypatch.setattr(drive, "request", request)
    item = Item("original", "file.txt", "Folder/file.txt", 1, "text/plain")
    restored = drive.restore(item, b"x")
    assert restored.id == item.id and restored.path == item.path
    assert calls[-1] == ("PATCH", drive.files + "/original", {"trashed": False})


def test_processing_photos_video_keeps_source(tmp_path, monkeypatch):
    store = Store(tmp_path / "items.db")
    source = seed_demo(tmp_path)["drive"]
    item = source.upload("video.mp4", b"video bytes", "video/mp4")
    photos = Photos("fake")
    monkeypatch.setattr(photos, "upload", lambda *args: Item("photo", item.name, item.name, None, item.mime))
    monkeypatch.setattr(photos, "request", lambda *args, **kwargs: {"mediaMetadata": {"video": {"status": "PROCESSING"}}})
    job = store.new_job("Move", item.name, "drive", "photos")
    run_job(store, job, lambda: transfer(store, "drive", "photos", source, photos, item, True))
    assert store.jobs()[0]["status"] == "Processing"
    assert Path(source.root / item.path).is_file()


def test_dropbox_export_only_files_are_not_transferable():
    item = Dropbox._item({
        "id": "id:paper", "name": "notes.paper", "path_display": "/notes.paper",
        "size": 0, "rev": "paper", "is_downloadable": False,
    })
    assert not item.readable
    assert "Export only" in item.unreadable_reason
