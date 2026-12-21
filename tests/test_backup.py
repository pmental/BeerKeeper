"""Backup validation, staging a restore, and applying it at startup.

These call the backup functions directly against the test run's data
directory; tests/test_startup.py covers a real restart.
"""
import builtins
import errno
import io
import os
import zipfile

import pytest

from app import backup
from app.database import DATA_DIR, DB_PATH, engine


@pytest.fixture
def good_backup():
    return backup.create_backup_bytes()


def damaged(archive: bytes) -> bytes:
    """The same archive with one byte of the database entry flipped."""
    data = bytearray(archive)
    info = zipfile.ZipFile(io.BytesIO(archive)).getinfo(backup.ZIP_DB_ENTRY)
    data[info.header_offset + 30 + len(info.filename) + info.compress_size // 2] ^= 0xFF
    return bytes(data)


@pytest.fixture
def no_pending():
    for name in os.listdir(DATA_DIR):
        if "restore" in name:
            os.remove(os.path.join(DATA_DIR, name))
    yield
    for name in os.listdir(DATA_DIR):
        if "restore" in name:
            os.remove(os.path.join(DATA_DIR, name))


def test_a_damaged_backup_is_refused_with_a_reason(good_backup):
    with pytest.raises(ValueError):
        backup.validate_backup_zip(damaged(good_backup))


def test_a_failed_staging_write_leaves_nothing_behind(good_backup, no_pending, monkeypatch):
    real_open = builtins.open

    def disk_full_open(path, mode="r", *args, **kwargs):
        f = real_open(path, mode, *args, **kwargs)
        if "w" in mode and "restore" in str(path):
            real_write = f.write

            def write(data):
                real_write(data[: len(data) // 2])
                raise OSError(errno.ENOSPC, "No space left on device")

            f.write = write
        return f

    monkeypatch.setattr(builtins, "open", disk_full_open)
    with pytest.raises(OSError):
        backup.stage_restore(good_backup)
    monkeypatch.setattr(builtins, "open", real_open)
    assert not backup.has_pending_restore()
    assert not [n for n in os.listdir(DATA_DIR) if "restore" in n]


def test_a_damaged_pending_restore_keeps_the_current_database(good_backup, no_pending):
    engine.dispose()
    with open(DB_PATH, "rb") as f:
        live = f.read()
    with open(DB_PATH + "-wal", "ab"):
        pass
    with open(backup.PENDING_RESTORE_PATH, "wb") as f:
        f.write(damaged(good_backup))

    assert backup.apply_pending_restore_if_any() is False
    with open(DB_PATH, "rb") as f:
        assert f.read() == live
    assert os.path.exists(DB_PATH + "-wal")
    assert not backup.has_pending_restore()
    assert os.path.exists(backup.FAILED_RESTORE_PATH)


def test_a_good_pending_restore_is_applied(good_backup, no_pending):
    engine.dispose()
    with open(backup.PENDING_RESTORE_PATH, "wb") as f:
        f.write(good_backup)
    assert backup.apply_pending_restore_if_any() is True
    with open(DB_PATH, "rb") as f:
        assert f.read() == zipfile.ZipFile(io.BytesIO(good_backup)).read(backup.ZIP_DB_ENTRY)
    assert not backup.has_pending_restore()


def test_staging_through_the_admin_page(admin, good_backup, no_pending):
    r = admin.client.post("/api/admin/restore", files={"file": ("b.zip", good_backup, "application/zip")}, headers=admin.headers)
    assert r.status_code == 200, r.text
    assert admin.client.get("/api/admin/restore").json()["pending"] is True
    assert admin.client.delete("/api/admin/restore", headers=admin.headers).json()["pending"] is False
