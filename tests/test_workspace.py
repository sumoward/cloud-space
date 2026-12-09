from dataclasses import replace
import re

import pytest
from fastapi.testclient import TestClient

import app as cloud
from inventory import Store, canonical_photos, duplicate_groups, find_item, scan, seed_demo, transfer


@pytest.fixture
def demo(tmp_path):
    connectors = seed_demo(tmp_path)
    store = Store(tmp_path / "test.db")
    for key, connector in connectors.items():
        scan(store, key, connector)
    return store, connectors


def test_exact_matches_across_names_and_providers(demo):
    store, _ = demo
    groups = duplicate_groups(store.rows())
    assert sorted(len(group["rows"]) for group in groups) == [2, 2, 3]
    assert all(group["exact"] for group in groups)
    dolomites = next(group for group in groups if len(group["rows"]) == 3)
    assert dolomites["keeper"]["provider"] == "photos"
    assert dolomites["wasted"] == 2 * dolomites["keeper"]["size"]


def test_canonical_photos_honor_keeper_without_merging_possible_matches(demo):
    store, _ = demo
    rows = store.rows()
    match = next(group for group in duplicate_groups(rows) if len(group["rows"]) == 3)
    keepers = {match["key"]: ("drive", "Travel/Dolomites.png")}
    assert {row["name"] for row in canonical_photos(rows, keepers)} == {
        "Dolomites.png", "Lake Bled.png", "Joshua Tree.png", "Pacific coast.png", "Misty forest.png",
    }
    bled = next(row for row in rows if row["provider"] == "photos" and row["name"] == "Lake Bled.png")
    bled["fingerprint"] = ""
    assert any(not group["exact"] for group in duplicate_groups(rows))
    assert len(canonical_photos(rows, keepers)) == 6


@pytest.mark.parametrize("move", (False, True))
def test_demo_copy_and_move(demo, move):
    store, connectors = demo
    item, digest = find_item(store, "drive", "Travel/Dolomites.png")
    content = connectors["drive"].download(item)
    transfer(store, "drive", "dropbox", connectors["drive"], connectors["dropbox"], item, move, digest)
    copied, fingerprint = find_item(store, "dropbox", item.name)
    assert connectors["dropbox"].download(copied) == content
    assert fingerprint == digest
    assert (connectors["drive"].root / item.path).exists() is not move
    assert any(row["id"] == item.id and row["provider"] == "drive" for row in store.rows()) is not move


def test_move_keeps_source_if_destination_cannot_be_verified(demo, monkeypatch):
    store, connectors = demo
    item, digest = find_item(store, "drive", "Travel/Dolomites.png")
    monkeypatch.setattr(connectors["dropbox"], "download", lambda item: b"modified")
    with pytest.raises(ValueError, match="Source kept"):
        transfer(store, "drive", "dropbox", connectors["drive"], connectors["dropbox"], item, True, digest)
    assert connectors["drive"].download(item)


def test_move_refuses_a_changed_source(demo):
    store, connectors = demo
    item, digest = find_item(store, "drive", "Travel/Dolomites.png")
    path = connectors["drive"].root / item.path
    path.write_bytes(b"replacement")
    updated = next(row for row in connectors["drive"].list_items() if row.id == item.id)
    with pytest.raises(ValueError, match="source changed"):
        transfer(store, "drive", "dropbox", connectors["drive"], connectors["dropbox"], replace(item, revision=updated.revision), True, digest)
    assert path.read_bytes() == b"replacement"


def test_demo_transfer_through_browser_routes(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud, "DATA", tmp_path)
    monkeypatch.setattr(cloud, "ACCESS_PASSWORD", None)
    monkeypatch.setattr(cloud, "OAUTH", {})
    monkeypatch.setattr(cloud, "LOCAL", None)
    with TestClient(cloud.app) as client:
        response = client.get("/inventory", params={"q": "roadmap"})
        assert response.status_code == 200
        assert "Roadmap.csv" in response.text and "Misty forest" not in response.text
        csrf = re.search(r'name="csrf" value="([^"]+)"', response.text)[1]
        form = {
            "csrf": csrf, "provider": "drive", "id": "Projects/Roadmap.csv",
            "destination": "dropbox", "operation": "Move",
        }
        assert client.post("/transfer", data={**form, "csrf": "wrong"}).status_code == 403
        assert "confirmation box" in client.post("/transfer", data=form).text
        result = client.post("/transfer", data={**form, "confirm": "yes"})
        assert result.url.path == "/jobs"
        assert "Destination verified. Source removed." in result.text
        assert "No matching files" in client.get("/inventory", params={"provider": "drive", "q": "roadmap"}).text
        assert "Roadmap.csv" in client.get("/inventory", params={"provider": "dropbox", "q": "roadmap"}).text
