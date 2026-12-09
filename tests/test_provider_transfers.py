import json

from connectors import Drive, Dropbox, Item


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
