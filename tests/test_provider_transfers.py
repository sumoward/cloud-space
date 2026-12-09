import json

from connectors import Dropbox


def test_dropbox_upload_does_not_reuse_identical_existing_file(monkeypatch):
    connector = Dropbox("fake")

    def upload(method, url, *, headers, content):
        args = json.loads(headers["Dropbox-API-Arg"])
        assert args["strict_conflict"] is True
        assert args["mode"] == "add" and args["autorename"] is True
        return {"id": "id:new", "name": "same (1).txt", "path_display": "/same (1).txt", "size": 1, "rev": "new"}

    monkeypatch.setattr(connector, "request", upload)
    assert connector.upload("same.txt", b"x", "text/plain").id == "id:new"
