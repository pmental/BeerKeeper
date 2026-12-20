import csv
import io

from fastapi import HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile

_CHUNK_SIZE = 1024 * 1024  # 1 MB

# Headroom between a route's file limit and its request body limit, for
# the multipart wrapping around the file. A file just over its own limit
# then gets read_upload_limited's message naming the limit, rather than
# the bare 413 from the body limit.
MULTIPART_OVERHEAD = 1024 * 1024

# How many problems an import reports back. Every skipped row is still
# counted; only the messages are capped.
MAX_REPORTED_ERRORS = 20


def body_limit(max_file_bytes: int) -> int:
    """The request body limit for a route that takes one file of up to
    max_file_bytes."""
    return max_file_bytes + MULTIPART_OVERHEAD


class BoundedErrors(list):
    """An import's error messages, keeping only the first few.

    A file can have one problem per row, and holding a message for each
    would let a large file of bad rows use far more memory than the file
    itself, only for all but the first few to be thrown away.
    """

    def append(self, message: str) -> None:
        if len(self) < MAX_REPORTED_ERRORS:
            super().append(message)

    def extend(self, messages) -> None:
        for message in messages:
            self.append(message)


def first_validation_message(e: Exception) -> str:
    """One readable line out of a validation failure, rather than the
    multi-line dump Pydantic produces."""
    errors = getattr(e, "errors", None)
    if callable(errors):
        try:
            first = errors()[0]
            field = ".".join(str(p) for p in first.get("loc", ()) if p != "beer")
            return f"{field or 'row'}: {first.get('msg', 'invalid value')}"
        except Exception:  # noqa: BLE001
            pass
    return str(e).splitlines()[0]


async def read_upload_limited(file: UploadFile, max_bytes: int) -> bytes:
    """Reads an upload in chunks, rejecting it as soon as it exceeds
    max_bytes, with a message naming the limit. The request body limit
    (see app/main.py) already bounds the whole request; this is the
    tighter, per-file limit."""
    chunks = []
    total = 0
    while True:
        chunk = await file.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File too large (max {max_bytes // (1024 * 1024)} MB).",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def read_uploaded_file(request: Request, max_bytes: int) -> bytes:
    """The contents of the "file" field of a multipart upload.

    Upload routes call this from their body instead of declaring a
    File(...) parameter, because FastAPI parses a declared file before
    the route's dependencies run, the login check included, so anyone
    could have an upload parsed and spooled to disk. Called from the
    body, parsing only starts once the caller is known to be allowed.
    """
    async with request.form(max_files=1, max_fields=1) as form:
        file = form.get("file")
        if not isinstance(file, StarletteUploadFile):
            raise HTTPException(status_code=400, detail="Choose a file to upload.")
        return await read_upload_limited(file, max_bytes)


async def read_csv_upload(request: Request, max_bytes: int, max_rows: int) -> tuple[list[str], list[dict]]:
    """The header and rows of an uploaded CSV file.

    Parsed in full before anything is imported, so a file that turns out
    to be unreadable halfway through is refused as a whole with a reason
    the person can act on, rather than failing with a server error.
    Parsing happens in a worker thread, and stops at max_rows: parsed
    rows take far more memory than the file, so the byte limit alone
    doesn't bound them.
    """
    raw = await read_uploaded_file(request, max_bytes)
    return await run_in_threadpool(_parse_csv, raw, max_rows)


def _parse_csv(raw: bytes, max_rows: int) -> tuple[list[str], list[dict]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=400,
            detail='That file isn\'t UTF-8 text. In Excel, save it as "CSV UTF-8" and try again.',
        )
    rows = []
    try:
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            if len(rows) == max_rows:
                raise HTTPException(
                    status_code=400,
                    detail=f"That file has more than {max_rows:,} rows. Split it into smaller files and import them one at a time.",
                )
            rows.append(row)
    except csv.Error as e:
        raise HTTPException(status_code=400, detail=f"Couldn't read that file as CSV: {e}")
    return list(reader.fieldnames or []), rows
