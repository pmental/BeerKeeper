import contextlib
import io
import logging
import os
import sqlite3
import tempfile
import zipfile
import zlib

from app.database import DATA_DIR, DB_PATH

log = logging.getLogger("cellar.backup")

PENDING_RESTORE_PATH = os.path.join(DATA_DIR, ".pending_restore.zip")
# Where a staged restore goes if it can't be applied at startup, so it
# isn't retried on every start and is still there to look at.
FAILED_RESTORE_PATH = os.path.join(DATA_DIR, ".failed_restore.zip")

ZIP_DB_ENTRY = "cellar.db"

# Cap on the *uncompressed* database, checked before it's pulled into
# memory. The upload itself is capped, but zip compresses well and a
# deliberately crafted archive can expand to orders of magnitude more
# than it weighs on the wire - so the upload limit alone doesn't bound
# what a restore can allocate. This is far above any realistic cellar
# (the bundled ~10k brewery list is a few MB) while keeping a malicious
# archive from exhausting memory.
MAX_DB_BYTES = 256 * 1024 * 1024

# A backup/restore of a database that doesn't even loosely resemble this
# app's schema would be worse than useless - this is a cheap sanity check
# against uploading the wrong file, not full schema validation.
_EXPECTED_TABLES = {"users", "beers", "breweries", "cellar_entries", "consumption_logs"}


def create_backup_bytes() -> bytes:
    """A single zip with a consistent, point-in-time snapshot of the live
    database - every account, cellar, brewery, beer, and beer style, not
    just your own - using SQLite's own backup API, not just reading the
    file, which could catch it mid-write in this app's WAL mode."""
    source = sqlite3.connect(DB_PATH)
    dest = sqlite3.connect(":memory:")
    try:
        source.backup(dest)
        db_bytes = dest.serialize()
    finally:
        source.close()
        dest.close()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(ZIP_DB_ENTRY, db_bytes)
    return buf.getvalue()


def validate_backup_zip(data: bytes) -> None:
    """Raises ValueError with a human-readable reason if this doesn't look
    like a real, intact BeerKeeper backup. The database entry is validated
    via a real temp file rather than an in-memory connection: this app's
    databases are in WAL mode, and SQLite's `:memory:` databases handle a
    deserialized WAL-flagged header oddly (fails with "unable to open
    database file" even for a perfectly valid backup) - a real file
    sidesteps that entirely, and is a more faithful check anyway since a
    real file is exactly how this data gets used at actual restore time."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("That's not a valid backup file (not a zip archive).")

    names = zf.namelist()
    if ZIP_DB_ENTRY not in names:
        raise ValueError(f"That backup is missing {ZIP_DB_ENTRY} - doesn't look like a BeerKeeper backup.")

    # A backup this app produces contains exactly one entry. Anything else
    # didn't come from here, and there's no reason to carry it around in
    # the pending-restore file.
    unexpected = [n for n in names if n != ZIP_DB_ENTRY]
    if unexpected:
        raise ValueError(
            f"That backup contains unexpected files ({', '.join(unexpected[:3])}"
            f"{'...' if len(unexpected) > 3 else ''}) - only {ZIP_DB_ENTRY} is expected."
        )

    # Check the size the archive claims before decompressing anything...
    if zf.getinfo(ZIP_DB_ENTRY).file_size > MAX_DB_BYTES:
        raise ValueError("The database inside that backup is too large to restore.")

    # ...then read with a hard ceiling anyway, since that header is just a
    # number in the archive and a crafted one can understate the truth.
    try:
        with zf.open(ZIP_DB_ENTRY) as fh:
            db_bytes = fh.read(MAX_DB_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError):
        raise ValueError("That backup file is damaged (its contents don't match their checksum).")
    if len(db_bytes) > MAX_DB_BYTES:
        raise ValueError("The database inside that backup is too large to restore.")
    if not db_bytes.startswith(b"SQLite format 3\x00"):
        raise ValueError("The database inside that backup isn't a valid SQLite file.")

    fd, tmp_path = tempfile.mkstemp(suffix=".db")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(db_bytes)
        conn = sqlite3.connect(tmp_path)
        try:
            cur = conn.cursor()
            cur.execute("PRAGMA integrity_check")
            result = cur.fetchone()
            if result[0] != "ok":
                raise ValueError(f"The database in that backup failed an integrity check: {result[0]}")
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {row[0] for row in cur.fetchall()}
        except sqlite3.Error as e:
            raise ValueError(f"Couldn't read the database in that backup: {e}")
        finally:
            conn.close()
    finally:
        os.remove(tmp_path)

    missing = _EXPECTED_TABLES - tables
    if missing:
        raise ValueError(f"Doesn't look like a BeerKeeper database (missing tables: {', '.join(sorted(missing))}).")


def stage_restore(data: bytes) -> None:
    """Validates and stages a restore for the *next startup* - deliberately
    not applied to the live database. Swapping a SQLite file out from
    under an active connection pool is exactly the kind of thing that
    corrupts data; doing the swap at a clean startup, before any
    connection is opened, is the safe way to do this.

    Written to a temporary name and renamed into place, so a crash or a
    full disk mid-write can't leave a half-written archive to be applied.
    """
    validate_backup_zip(data)
    tmp = PENDING_RESTORE_PATH + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, PENDING_RESTORE_PATH)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp)
        raise


def cancel_pending_restore() -> bool:
    if os.path.exists(PENDING_RESTORE_PATH):
        os.remove(PENDING_RESTORE_PATH)
        return True
    return False


def has_pending_restore() -> bool:
    return os.path.exists(PENDING_RESTORE_PATH)


def apply_pending_restore_if_any() -> bool:
    """Called at startup, before any DB connection is opened anywhere else
    in the app. Returns True if a restore was applied.

    The current database isn't touched until the replacement is fully
    written and checked. If anything goes wrong before that, the app
    starts on the current database and the archive is set aside, rather
    than failing on every start.
    """
    if not os.path.exists(PENDING_RESTORE_PATH):
        return False

    tmp_db = DB_PATH + ".restoring"
    try:
        with open(PENDING_RESTORE_PATH, "rb") as f:
            data = f.read()
        # Checked again rather than trusted from upload time: the archive
        # has been sitting on disk since then.
        validate_backup_zip(data)
        with zipfile.ZipFile(io.BytesIO(data)) as zf, open(tmp_db, "wb") as f:
            f.write(zf.read(ZIP_DB_ENTRY))
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:  # noqa: BLE001 - any failure means keeping the current database
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp_db)
        os.replace(PENDING_RESTORE_PATH, FAILED_RESTORE_PATH)
        log.error(
            "Kept the current database: the pending restore couldn't be applied (%s). The archive was moved to %s.",
            str(e).rstrip(".") or type(e).__name__,
            FAILED_RESTORE_PATH,
        )
        return False

    # Only now, with the replacement ready: the WAL/SHM companion files hold
    # not-yet-checkpointed writes against the database being replaced, and
    # would corrupt or be misapplied to the new one if left in place.
    for suffix in ("-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(DB_PATH + suffix)
    os.replace(tmp_db, DB_PATH)
    os.remove(PENDING_RESTORE_PATH)
    return True
