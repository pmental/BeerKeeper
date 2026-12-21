"""What happens at startup: applying a staged restore, and trimming
accounts over the device limit. Each test restarts the app in its own
process and data directory."""
import io
import os
import sqlite3
import zipfile

import httpx

from helpers import running_app


def _register(base, username):
    r = httpx.post(base + "/api/auth/register", json={"username": username, "email": f"{username}@example.com", "password": "start-password"})
    assert r.status_code == 200, r.text


def _archive_of(db_path, damage=False) -> bytes:
    """A backup archive of the database as it stands, write-ahead log
    included."""
    copy = db_path + ".copy"
    source, target = sqlite3.connect(db_path), sqlite3.connect(copy)
    source.backup(target)
    source.close()
    target.close()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        with open(copy, "rb") as f:
            zf.writestr("cellar.db", f.read())
    os.remove(copy)
    data = bytearray(buf.getvalue())
    if damage:
        info = zipfile.ZipFile(io.BytesIO(bytes(data))).getinfo("cellar.db")
        data[info.header_offset + 30 + len(info.filename) + info.compress_size // 2] ^= 0xFF
    return bytes(data)


def _usernames(data_dir):
    con = sqlite3.connect(os.path.join(data_dir, "cellar.db"))
    names = {row[0] for row in con.execute("SELECT username FROM users")}
    con.close()
    return names


def test_a_staged_restore_is_applied_at_restart(tmp_path):
    data_dir = str(tmp_path)
    with running_app(data_dir) as (base, _):
        _register(base, "before")
    snapshot = _archive_of(os.path.join(data_dir, "cellar.db"))
    with running_app(data_dir) as (base, _):
        _register(base, "after")
    with open(os.path.join(data_dir, ".pending_restore.zip"), "wb") as f:
        f.write(snapshot)

    with running_app(data_dir) as (base, _):
        assert httpx.get(base + "/api/health").status_code == 200
    assert "after" not in _usernames(data_dir) and "before" in _usernames(data_dir)
    assert not os.path.exists(os.path.join(data_dir, ".pending_restore.zip"))


def test_a_damaged_staged_restore_doesnt_stop_startup(tmp_path):
    data_dir = str(tmp_path)
    with running_app(data_dir) as (base, _):
        _register(base, "keeper")
    with open(os.path.join(data_dir, ".pending_restore.zip"), "wb") as f:
        f.write(_archive_of(os.path.join(data_dir, "cellar.db"), damage=True))

    with running_app(data_dir) as (base, log_path):
        assert httpx.get(base + "/api/health").status_code == 200
        assert "Kept the current database" in open(log_path).read()
    assert "keeper" in _usernames(data_dir)
    assert os.path.exists(os.path.join(data_dir, ".failed_restore.zip"))
    assert not os.path.exists(os.path.join(data_dir, ".pending_restore.zip"))


def test_accounts_over_the_device_limit_are_trimmed(tmp_path):
    data_dir = str(tmp_path)
    with running_app(data_dir) as (base, _):
        _register(base, "manydevices")
    con = sqlite3.connect(os.path.join(data_dir, "cellar.db"))
    user_id = con.execute("SELECT id FROM users WHERE username = 'manydevices'").fetchone()[0]
    for n in range(15):
        con.execute(
            "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, created_at) VALUES (?, ?, 'k', 'a', ?)",
            (user_id, f"https://push.example.com/old{n}", f"2026-01-{n + 1:02d} 00:00:00"),
        )
    con.commit()
    con.close()

    with running_app(data_dir):
        pass
    con = sqlite3.connect(os.path.join(data_dir, "cellar.db"))
    left = {row[0] for row in con.execute("SELECT endpoint FROM push_subscriptions WHERE user_id = ?", (user_id,))}
    con.close()
    assert len(left) == 10
    assert "https://push.example.com/old14" in left and "https://push.example.com/old0" not in left
