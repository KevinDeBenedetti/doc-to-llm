"""Checks a ZIP archive passes before any parser opens it (#125).

Office files are ZIP archives: their extractors (DOCX, PPTX, XLSX) call
`check_zip` first, so a zip bomb or an entry that names a path outside the
archive never reaches a parser. The checks read the archive's directory, not
its content: the sizes are the declared ones, and a part that inflates past
its declared size fails its CRC check when the parser reads it.
"""

import io
import re
import zipfile
from pathlib import PurePosixPath

from src.core.config import settings
from src.domain.ports import ExtractionError

# An entry inflated more than this many times its compressed size, once past
# RATIO_FLOOR bytes: a large empty table compresses that well, and the total
# stays capped by MAX_UNCOMPRESSED_BYTES.
MAX_RATIO = 100
RATIO_FLOOR = 10 * 1024 * 1024
# A Windows drive (C:) at the start of a path.
DRIVE = re.compile(r"^[A-Za-z]:")


def _unsafe_path(name: str) -> bool:
    path = name.replace("\\", "/")
    return (
        path.startswith("/")
        or DRIVE.match(path) is not None
        or ".." in PurePosixPath(path).parts
    )


def check_zip(
    data: bytes, max_entries: int | None = None, max_bytes: int | None = None
) -> None:
    """Raise ExtractionError unless `data` is a ZIP archive safe to inflate.

    Refused: an unreadable archive, more than `max_entries` entries
    (MAX_ARCHIVE_ENTRIES), more than `max_bytes` once inflated
    (MAX_UNCOMPRESSED_BYTES), an entry over 10 MiB compressed more than 100
    to 1, and an
    absolute or `..` path.
    """
    max_entries = settings.max_archive_entries if max_entries is None else max_entries
    max_bytes = settings.max_uncompressed_bytes if max_bytes is None else max_bytes
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError):
        raise ExtractionError("The file is not a readable ZIP archive") from None
    if len(entries) > max_entries:
        raise ExtractionError(f"The archive has more than {max_entries} entries")
    inflated = 0
    for entry in entries:
        if _unsafe_path(entry.filename):
            raise ExtractionError("An archive entry has an absolute or `..` path")
        inflated += entry.file_size
        if inflated > max_bytes:
            raise ExtractionError(
                f"The archive holds more than {max_bytes} bytes once inflated"
            )
        if entry.file_size > RATIO_FLOOR and entry.file_size > MAX_RATIO * max(
            entry.compress_size, 1
        ):
            raise ExtractionError(
                f"An archive entry is compressed more than {MAX_RATIO} to 1"
            )
