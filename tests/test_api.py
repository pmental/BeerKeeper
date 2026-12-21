"""Everyday use of the API: the cellar, history, account and public pages."""
from app import models
from app.database import SessionLocal


def test_health_and_auth_config(anon):
    assert anon.get("/api/health").json() == {"status": "ok"}
    assert anon.get("/api/auth/config").json()["password_auth_enabled"] is True


def test_cellar_lifecycle(new_account):
    a = new_account("cellar")
    r = a.client.post(
        "/api/cellar",
        json={"beer": {"name": "Imperial Stout", "new_brewery_name": "Omnipollo"}, "quantity": 3, "best_before": "2027-01-01"},
        headers=a.headers,
    )
    assert r.status_code == 200, r.text
    entry_id = r.json()["id"]

    assert a.client.patch(f"/api/cellar/{entry_id}", json={"quantity": 4}, headers=a.headers).json()["quantity"] == 4

    r = a.client.post(f"/api/cellar/{entry_id}/drink", json={"quantity": 1, "note": "lovely", "rating": 4.5}, headers=a.headers)
    assert r.status_code == 200, r.text
    logs = a.client.get("/api/consumption").json()
    assert len(logs) == 1 and logs[0]["rating"] == 4.5

    assert any(b["name"] == "Omnipollo" for b in a.client.get("/api/breweries?q=omni").json())


def test_required_fields_cant_be_cleared(new_account):
    """An explicit null for a column that can't be empty is a validation
    error, not a server error."""
    a = new_account("nulls")
    entry_id = a.client.post(
        "/api/cellar", json={"beer": {"name": "Null Ale", "new_brewery_name": "Null Brewing"}}, headers=a.headers
    ).json()["id"]
    assert a.client.patch(f"/api/cellar/{entry_id}", json={"quantity": None}, headers=a.headers).status_code == 422
    assert a.client.patch(f"/api/cellar/{entry_id}", json={"location": None}, headers=a.headers).status_code == 422
    # Fields that can be empty still can be.
    r = a.client.patch(f"/api/cellar/{entry_id}", json={"custom_location": None, "best_before": None}, headers=a.headers)
    assert r.status_code == 200

    a.client.post(f"/api/cellar/{entry_id}/drink", json={"quantity": 1}, headers=a.headers)
    log_id = a.client.get("/api/consumption").json()[0]["id"]
    assert a.client.patch(f"/api/consumption/{log_id}", json={"consumed_on": None}, headers=a.headers).status_code == 422
    assert a.client.patch("/api/account", json={"default_sort": None}, headers=a.headers).status_code == 422


def test_account_settings(new_account):
    a = new_account("settings")
    r = a.client.patch("/api/account", json={"unit_system": "imperial"}, headers=a.headers)
    assert r.json()["unit_system"] == "imperial"


def test_public_pages_show_first_name_only(new_account, anon):
    a = new_account("public")
    db = SessionLocal()
    db.query(models.User).filter_by(username=a.username).first().display_name = "Alice Liddell"
    db.commit()
    db.close()
    a.client.post("/api/cellar", json={"beer": {"name": "Public Porter", "new_brewery_name": "Open Brewing"}}, headers=a.headers)

    listed = {u["username"]: u["display_name"] for u in anon.get("/api/public/cellars").json()}
    assert listed[a.username] == "Alice"
    assert anon.get(f"/api/public/u/{a.username}").json()["display_name"] == "Alice"
    feed = [x for x in anon.get("/api/public/recent").json() if x.get("username") == a.username]
    assert all(x["display_name"] == "Alice" for x in feed)
    # The account itself still has the full name.
    assert a.client.get("/api/auth/me").json()["display_name"] == "Alice Liddell"


def test_admin_settings_need_admin(admin, new_account):
    assert admin.client.get("/api/admin/settings").status_code == 200
    assert new_account("notadmin").client.get("/api/admin/settings").status_code == 403


def test_logout(new_account):
    a = new_account("logout")
    assert a.client.post("/api/auth/logout").status_code == 200
    assert a.client.get("/api/auth/me").status_code == 401
