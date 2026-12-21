"""CSV imports, admin catalog imports and upload limits."""
import pytest
import starlette.formparsers as formparsers

from app import models, uploads
from app.database import SessionLocal

from conftest import make_client


@pytest.fixture
def parsed_bytes(monkeypatch):
    """Counts how much multipart file data the server parses."""
    counter = {"bytes": 0}
    original = formparsers.MultiPartParser.on_part_data

    def counting(self, data, start, end):
        counter["bytes"] += end - start
        return original(self, data, start, end)

    monkeypatch.setattr(formparsers.MultiPartParser, "on_part_data", counting)
    return counter


def csv_file(text, name="import.csv"):
    return {"file": (name, text, "text/csv")}


def test_cellar_csv_import(new_account):
    a = new_account("importer")
    r = a.client.post("/api/cellar/import", files=csv_file("brewery,beer,quantity\nMikkeller,Beer Geek Breakfast,2\n"), headers=a.headers)
    assert r.status_code == 200 and r.json()["created"] == 1, r.text
    assert "Beer Geek Breakfast" in a.client.get("/api/cellar/export").text


@pytest.mark.parametrize("path", ["/api/cellar/import", "/api/admin/restore"])
def test_anonymous_uploads_arent_parsed(path, parsed_bytes):
    """Uploads are only read once the sender is known to be allowed."""
    r = make_client().post(path, files={"file": ("big.bin", b"x" * (30 * 1024 * 1024), "application/octet-stream")})
    assert r.status_code in (401, 413)
    assert parsed_bytes["bytes"] == 0


def test_oversized_request_bodies_are_refused():
    r = make_client().post("/api/auth/login", data={"username": "x", "password": "y" * (2 * 1024 * 1024)})
    assert r.status_code == 413


def test_a_file_just_over_the_limit_names_it(new_account):
    a = new_account("bigfile")
    big = b"brewery,beer\n" + b"A,B\n" * (int(10.5 * 1024 * 1024) // 4)
    r = a.client.post("/api/cellar/import", files=csv_file(big), headers=a.headers)
    assert r.status_code == 413 and "10 MB" in r.text


def test_an_upload_without_a_file_is_explained(new_account):
    a = new_account("nofile")
    r = a.client.post("/api/cellar/import", data={"other": "x"}, headers=a.headers)
    assert r.status_code == 400 and "file" in r.text.lower()


def test_large_restore_uploads_still_reach_validation(admin):
    r = admin.client.post("/api/admin/restore", files={"file": ("b.zip", b"z" * (3 * 1024 * 1024), "application/zip")}, headers=admin.headers)
    assert r.status_code == 400


def test_non_utf8_csv_is_a_clear_error(admin, new_account):
    a = new_account("latin1")
    latin1 = "brewery,beer\nMalmö Brygghus,Öl\n".encode("latin-1")
    assert a.client.post("/api/cellar/import", files=csv_file(latin1), headers=a.headers).status_code == 400
    for path in ("/api/admin/breweries/import", "/api/admin/beers/import"):
        assert admin.client.post(path, files=csv_file(latin1), headers=admin.headers).status_code == 400


def test_unparseable_csv_is_a_clear_error(new_account):
    a = new_account("hugefield")
    huge = 'brewery,beer,batch_notes\nA,B,"' + "x" * 200_000 + '"\n'
    assert a.client.post("/api/cellar/import", files=csv_file(huge), headers=a.headers).status_code == 400


def test_cellar_import_has_a_row_limit(new_account):
    a = new_account("manyrows")
    r = a.client.post("/api/cellar/import", files=csv_file("brewery,beer\n" + "a,b\n" * 20_001), headers=a.headers)
    assert r.status_code == 400 and "rows" in r.text
    db = SessionLocal()
    imported = db.query(models.CellarEntry).join(models.User).filter(models.User.username == a.username).count()
    db.close()
    assert imported == 0


def test_only_the_first_errors_are_kept():
    errors = uploads.BoundedErrors()
    for n in range(5000):
        errors.append(f"Row {n}: bad")
    errors.extend(f"Row {n}: warning" for n in range(5000))
    assert len(errors) == uploads.MAX_REPORTED_ERRORS


def test_every_skipped_row_is_counted(new_account):
    a = new_account("badrows")
    r = a.client.post("/api/cellar/import", files=csv_file("brewery,beer\n" + ",\n" * 500), headers=a.headers)
    result = r.json()
    assert result["skipped"] == 500 and len(result["errors"]) == 20


def test_admin_brewery_import_with_repeated_names(admin):
    r = admin.client.post("/api/admin/breweries/import", files=csv_file("name\nDupe Brewery\nDupe Brewery\ndupe brewery\n"), headers=admin.headers)
    assert r.status_code == 200 and r.json()["created"] == 1, r.text


def test_admin_beer_import_with_repeated_rows(admin):
    r = admin.client.post("/api/admin/beers/import", files=csv_file("name,brewery\nTwin,Twin Brewery\nTwin,Twin Brewery\n"), headers=admin.headers)
    assert r.status_code == 200 and r.json()["created"] == 1, r.text


def test_admin_imports_check_brewery_names(admin):
    long_name = "B" * 300
    r = admin.client.post("/api/admin/breweries/import", files=csv_file(f"name\n{long_name}\nNormal Brewery Ltd\n"), headers=admin.headers)
    assert r.json()["created"] == 1 and r.json()["skipped"] == 1

    r = admin.client.post("/api/admin/beers/import", files=csv_file(f"name,brewery\nSome Beer,{long_name}\n"), headers=admin.headers)
    assert r.json()["created"] == 0
    db = SessionLocal()
    assert db.query(models.Brewery).filter(models.Brewery.name == long_name).count() == 0
    db.close()


def test_admin_import_errors_name_the_field(admin):
    r = admin.client.post("/api/admin/beers/import", files=csv_file("name,brewery,abv\nStrong,Field Brewery,250\n"), headers=admin.headers)
    message = r.json()["errors"][0]
    assert "abv" in message and "validation error" not in message
