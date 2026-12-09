from dataclasses import asdict, replace
import re

import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import app as cloud
from connectors import MAX_BYTES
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
            "revision": re.search(r'name="revision" value="([^"]+)"', response.text)[1],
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
    with TestClient(cloud.app, client=("127.0.0.1", 50000)) as client:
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


def test_inventory_trim_reset_provider_and_folder_links(client):
    overview = client.get("/").text
    assert 'href="/inventory?provider=drive">Google Drive' in overview
    assert "Files recorded in Inventory" in overview and "one keeper per exact duplicate group" in overview
    result = client.get("/inventory", params={"q": "  rOaD  ", "provider": "drive"})
    assert 'value="rOaD"' in result.text and "Roadmap.csv" in result.text
    assert 'autocomplete="off"' in result.text and 'href="/inventory">Reset filters' in result.text
    assert "path=Projects%2F" in result.text
    result = client.get("/inventory", params={"provider": "drive", "path": "Projects/"})
    assert 'aria-current="page">Projects' in result.text and "Transfer this folder" in result.text
    assert '<input type="checkbox" id="transfer-folder" name="folder" value="Projects/">' in result.text
    assert "Roadmap.csv" in result.text and "Dolomites.png" not in result.text
    special = client.get("/inventory", params={"q": "q+&%_"})
    assert 'value="q+&amp;%_"' in special.text and "No matching files" in special.text


@pytest.mark.parametrize("operation", ("Move", "Copy"))
def test_transfer_idempotency_and_undo(client, operation):
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/inventory").text)[1]
    form = {
        "csrf": csrf, "token": "submission", "provider": "drive", "id": "Projects/Roadmap.csv",
        "destination": "dropbox", "operation": operation, "confirm": "yes",
    }
    form["revision"] = revision_for("drive", form["id"])
    headers = {"Accept": "application/json"}
    assert client.post("/transfer", data=form, headers=headers).json() == {"location": "/jobs"}
    assert client.post("/transfer", data=form, headers=headers).json() == {"location": "/jobs"}
    db = cloud.app.state.store
    transfer_job, = db.jobs()
    assert transfer_job["status"] == "Completed"
    assert "Undo " + operation.lower() in client.get("/jobs").text
    client.post(f'/jobs/{transfer_job["id"]}/undo', data={"csrf": csrf})
    client.post(f'/jobs/{transfer_job["id"]}/undo', data={"csrf": csrf})
    undo_job, original_job = db.jobs()
    assert undo_job["status"] == "Completed"
    assert not original_job["can_undo"]
    assert find_item(db, "drive", "Projects/Roadmap.csv")[0].path == "Projects/Roadmap.csv"
    with pytest.raises(ValueError):
        find_item(db, "dropbox", "Roadmap.csv")


def test_moved_keeper_preserves_explicit_choice(client):
    db = cloud.app.state.store
    match = next(group for group in duplicate_groups(db.rows()) if len(group["rows"]) == 3)
    with db.connect() as connection:
        connection.execute("INSERT INTO keepers VALUES (?, ?, ?)", (match["key"], "dropbox", "Backups/Dolomites backup.png"))
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/inventory").text)[1]
    form = {"csrf": csrf, "provider": "dropbox", "id": "Backups/Dolomites backup.png", "destination": "photos", "operation": "Move", "confirm": "yes"}
    form["revision"] = revision_for(form["provider"], form["id"])
    client.post("/transfer", data=form)
    assert db.keepers()[match["key"]] == ("photos", "Dolomites backup.png")
    assert "Dolomites backup.png" in client.get("/photos").text
    assert "Keeper preference moved" in client.get("/jobs").text
    client.post("/transfer", data={**form, "provider": "photos", "id": "Dolomites backup.png", "destination": "dropbox",
                                   "revision": revision_for("photos", "Dolomites backup.png")})
    assert db.keepers()[match["key"]] == ("dropbox", "Dolomites backup.png")


def test_transfer_validation_and_folder_bulk(client):
    inventory = client.get("/inventory", params={"q": "roadmap"}).text
    csrf = re.search(r'name="csrf" value="([^"]+)"', inventory)[1]
    assert "Cancel</button>" in inventory and "photos and videos only" in inventory
    form = {"csrf": csrf, "provider": "drive", "id": "Projects/Roadmap.csv",
            "destination": "dropbox", "operation": "Move", "return_query": "q=roadmap"}
    headers = {"Accept": "application/json"}
    response = client.post("/transfer", data=form, headers=headers)
    assert response.status_code == 422 and "confirmation box" in response.json()["message"]
    response = client.post("/transfer", data={**form, "destination": "photos", "operation": "Copy"}, headers=headers)
    assert response.status_code == 422 and "only" in response.json()["message"]
    db = cloud.app.state.store
    item, digest = find_item(db, "drive", form["id"])
    with db.connect() as connection:
        db.upsert(connection, "drive", replace(item, size=MAX_BYTES + 1), digest)
    assert "Too large to transfer (over 50 MiB)" in client.get("/inventory", params={"q": "roadmap"}).text
    client.post("/transfer", data={"csrf": csrf, "provider": "drive", "folder": "Projects/",
                                  "destination": "dropbox", "operation": "Copy"})
    job, = db.jobs()
    assert job["name"] == "Cloud Space brief.txt" and job["status"] == "Completed"
    client.post("/transfer", data={"csrf": csrf, "selection": ['["photos", "Lake Bled.png"]', '["photos", "Pacific coast.png"]'],
                                  "destination": "drive", "operation": "Copy"})
    assert len(db.jobs()) == 3 and all(row["status"] == "Completed" for row in db.jobs())


def test_share_scope_owner_auth_and_revocation(client, monkeypatch):
    monkeypatch.setattr(cloud, "ACCESS_PASSWORD", "test-owner-password")
    owner = ("cloudspace", "test-owner-password")
    assert client.get("/inventory").status_code == 401
    assert client.get("/share").status_code == 401
    assert client.get("/settings").status_code == 401
    page = client.get("/share", auth=owner)
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
    page = client.post("/share", auth=owner, data={"csrf": csrf, "label": "Family review"})
    path = re.search(r'href="(/share/[\w-]+)">Open read-only view', page.text)[1]
    assert "Last used never" in page.text

    with TestClient(cloud.app, client=("127.0.0.1", 50000)) as guest:
        overview = guest.get(path)
        assert overview.status_code == 200 and "Family review" in overview.text
        assert "Manage connections" not in overview.text and "/scan/" not in overview.text
        assert overview.headers["Referrer-Policy"] == "no-referrer"
        inventory = guest.get(path + "/inventory", params={"q": "roadmap"})
        assert inventory.status_code == 200 and "Roadmap.csv" in inventory.text
        assert 'action="/transfer"' not in inventory.text and "Transfer this folder" not in inventory.text
        assert f'action="{path}/inventory"' in inventory.text and "path=Projects" in inventory.text
        photos = guest.get(path + "/photos")
        assert photos.status_code == 200 and f'src="{path}/preview?' in photos.text
        assert guest.get(path + "/preview", params={"provider": "photos", "id": "Lake Bled.png"}).status_code == 200
        assert guest.get(path + "/preview", params={"provider": "drive", "id": "Travel/Lake Bled.png"}).status_code == 404
        assert guest.get("/static/style.css").status_code == 200
        assert guest.get(path + "/settings").status_code == 404
        assert guest.get(path + "/jobs").status_code == 404
        for endpoint in ("/transfer", "/scan/drive", "/keeper", "/oauth/drive", "/inventory"):
            assert guest.post(path + endpoint, data={"csrf": csrf}, auth=owner).status_code == 405
        assert guest.post("/transfer", data={"csrf": csrf}).status_code == 401

    page = client.get("/share", auth=owner)
    assert "Last used never" not in page.text
    revoke = re.search(r'action="(/shares/\d+/revoke)"', page.text)[1]
    assert client.post(revoke, auth=owner, data={"csrf": "wrong"}).status_code == 403
    assert "Link revoked" in client.post(revoke, auth=owner, data={"csrf": csrf}).text
    assert client.get(path + "/inventory").status_code == 404
    assert client.get(path + "/preview", params={"provider": "photos", "id": "Lake Bled.png"}).status_code == 404


def test_owner_password_requires_https_or_direct_loopback(client, monkeypatch):
    monkeypatch.setattr(cloud, "ACCESS_PASSWORD", "example")
    auth = ("cloudspace", "example")
    assert client.get("/inventory", auth=auth).status_code == 200
    assert client.get("/inventory", auth=auth, headers={"X-Forwarded-Proto": "https"}).status_code == 403
    with TestClient(cloud.app, client=("192.0.2.1", 1234)) as remote:
        response = remote.get("/inventory", auth=auth)
        assert response.status_code == 403 and "HTTPS required" in response.text
        assert "www-authenticate" not in response.headers
        assert remote.get("https://testserver/inventory", auth=auth).status_code == 200


def test_owner_password_behind_trusted_https_proxy(client, monkeypatch):
    monkeypatch.setattr(cloud, "ACCESS_PASSWORD", "example")
    auth = ("cloudspace", "example")
    proxy = "192.0.2.10"
    headers = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.20"}
    proxied_app = ProxyHeadersMiddleware(cloud.app, trusted_hosts=proxy)
    proxied = TestClient(proxied_app, client=(proxy, 1234))
    untrusted = TestClient(proxied_app, client=("192.0.2.11", 1234))
    assert proxied.get("/inventory", headers=headers, auth=auth).status_code == 200
    assert proxied.get("/inventory", headers={**headers, "X-Forwarded-Proto": "http"}, auth=auth).status_code == 403
    assert untrusted.get("/inventory", headers=headers, auth=auth).status_code == 403


def test_html_errors(client, monkeypatch):
    for path in ("/not-a-real-page", "/share/not-a-real-link"):
        response = client.get(path)
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("text/html")
        assert 'href="/"' in response.text and "Cloud Space" in response.text

    def unavailable(request):
        raise RuntimeError("private internal detail")

    monkeypatch.setattr(cloud, "visible_rows", unavailable)
    response = client.get("/inventory")
    assert response.status_code == 500 and "Something went wrong" in response.text
    assert "private internal detail" not in response.text


def test_provider_setup_and_scan_fallback(client):
    settings = client.get("/settings")
    for value in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "CLOUDSPACE_PASSWORD"):
        assert value in settings.text
    for provider in ("drive", "photos", "dropbox"):
        assert f"http://testserver/oauth/{provider}/callback" in settings.text
    assert "Request changes" not in settings.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', settings.text)[1]
    response = client.post("/scan/drive", data={"csrf": csrf}, headers={"Accept": "application/json"})
    assert response.status_code == 202 and response.json()["job"]
    response = client.post("/scan/drive", data={"csrf": csrf}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/jobs"


def test_real_drive_folder_transfer_requires_explicit_file_selection(client, monkeypatch):
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/inventory").text)[1]
    monkeypatch.setattr(cloud.app.state, "demo", {})
    response = client.post("/transfer", data={
        "csrf": csrf, "provider": "drive", "folder": "Projects/", "destination": "local",
        "operation": "Move", "confirm": "yes",
    }, headers={"Accept": "application/json"})
    assert response.status_code == 422 and "cannot distinguish" in response.json()["message"]
    assert not cloud.app.state.store.jobs()


def revision_for(provider, id):
    item, digest = find_item(cloud.app.state.store, provider, id)
    return cloud.item_version({**asdict(item), "fingerprint": digest})


def test_move_rejects_a_stale_inventory_form(client):
    page = client.get("/inventory", params={"q": "roadmap"}).text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
    revision = re.search(r'name="revision" value="([^"]+)"', page)[1]
    drive = cloud.app.state.demo["drive"]
    path = drive.root / "Projects/Roadmap.csv"
    path.write_bytes(b"newer content")
    scan(cloud.app.state.store, "drive", drive)
    response = client.post("/transfer", data={
        "csrf": csrf, "provider": "drive", "id": "Projects/Roadmap.csv", "destination": "dropbox",
        "operation": "Move", "confirm": "yes", "revision": revision,
    }, headers={"Accept": "application/json"})
    assert response.status_code == 422 and "This file changed" in response.json()["message"]
    assert path.read_bytes() == b"newer content"
