from dataclasses import replace
import re

import pytest
from fastapi.testclient import TestClient

import app as cloud
from inventory import Store, canonical_photos, duplicate_groups, find_item, migrate_demo, scan, seed_demo, transfer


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


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud, "DATA", tmp_path)
    monkeypatch.setattr(cloud, "ACCESS_PASSWORD", None)
    monkeypatch.setattr(cloud, "OAUTH", {})
    monkeypatch.setattr(cloud, "LOCAL", None)
    with TestClient(cloud.app) as client:
        yield client


def test_duplicate_evidence_and_inventory_filters(client):
    groups = duplicate_groups(cloud.app.state.store.rows())
    dolomites = next(group for group in groups if len(group["rows"]) == 3)
    html = client.get("/duplicates").text
    assert "SHA-256" in html and dolomites["key"].split(":")[1] in html
    assert html.count('class="thumbnail"') == 5
    assert "2,152 B" in html
    assert "6,528 B" in html and "6,528 B" in client.get("/").text
    assert "Same name, different content" in html and "Trip notes.txt" in html
    assert "Possible match" in html and "Packing list.txt" in html
    assert not any(group["exact"] and group["rows"][0]["name"] == "Trip notes.txt" for group in groups)

    filtered = client.get("/inventory", params={"provider": "dropbox", "copies": "duplicates"}).text
    assert "Camera receipt.txt" not in filtered
    assert f'href="/duplicates#{dolomites["key"]}"' in filtered and "3 copies" in filtered
    unique = client.get("/inventory", params={"copies": "unique"}).text
    assert "Camera receipt.txt" in unique and "Dolomites" not in unique


def test_inventory_sort_links_keep_filters(client):
    variants = {}
    for order in ("asc", "desc"):
        html = client.get("/inventory", params={"provider": "dropbox", "sort": "size", "order": order}).text
        variants[order] = html
        assert f'aria-sort="{order}ending"' in html
        other = "asc" if order == "desc" else "desc"
        assert f"provider=dropbox&amp;kind=&amp;copies=&amp;sort=size&amp;order={other}" in html
    assert variants["asc"].index("Camera receipt.txt") < variants["asc"].index("Dolomites backup.png")
    assert variants["desc"].index("Camera receipt.txt") > variants["desc"].index("Dolomites backup.png")


def test_rescan_flags_equal_size_photos_with_different_bytes(client):
    local = cloud.app.state.local
    item, _ = find_item(cloud.app.state.store, "drive", "Travel/Lake Bled.png")
    data = cloud.app.state.demo["drive"].download(item)
    path = local.root / item.name
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    scan(cloud.app.state.store, "local", local)
    assert "different checksums. Review" in client.get("/duplicates").text
    assert "6 photos" in client.get("/photos").text


def test_keeper_idempotent_stale_rejected_and_undo(client):
    db = cloud.app.state.store
    group = next(group for group in duplicate_groups(db.rows()) if len(group["rows"]) == 3)
    html = client.get("/duplicates").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', html)[1]
    form = {
        "csrf": csrf, "key": group["key"], "provider": "dropbox", "id": "Backups/Dolomites backup.png",
        "previous_provider": "photos", "previous_id": "Dolomites sunset.png",
    }
    assert client.post("/keeper", data=form, follow_redirects=False).status_code == 303
    assert client.post("/keeper", data=form, follow_redirects=False).status_code == 303
    assert client.post("/keeper", data={**form, "provider": "drive", "id": "Travel/Dolomites.png"}).status_code == 409
    assert client.post("/keeper", data={**form, "id": "missing.txt"}).status_code == 400
    html = client.get("/duplicates").text
    assert "Keeper changed from <strong>Dolomites sunset.png</strong>" in html
    assert "to <strong>Dolomites backup.png</strong>" in html
    assert "Dolomites backup.png" in client.get("/photos").text
    assert client.post("/keeper/undo", data={"csrf": csrf}).status_code == 200
    assert group["key"] not in db.keepers()
    assert "Dolomites sunset.png" in client.get("/photos").text


def test_existing_demo_migration_preserves_previous_changes(tmp_path):
    demo = seed_demo(tmp_path)
    db = Store(tmp_path / "test.db")
    removed = demo["drive"].root / "Projects/Roadmap.csv"
    removed.unlink()
    scan(db, "drive", demo["drive"])
    migrate_demo(tmp_path, db, demo)
    assert any(row["name"] == "Trip notes.txt" for row in db.rows())
    assert not removed.exists()
    example, _ = find_item(db, "drive", "Examples/Trip notes.txt")
    demo["drive"].delete(example)
    migrate_demo(tmp_path, db, demo)
    assert not (demo["drive"].root / example.path).exists()
