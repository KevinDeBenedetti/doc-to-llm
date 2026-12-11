from dataclasses import dataclass
from typing import Annotated

from fastapi import File, UploadFile, status

from src.core.config import settings
from src.core.errors import ApiError
from src.schemas.content import normalize_newlines

READ_BLOCK_BYTES = 64 * 1024


@dataclass
class TextUpload:
    filename: str
    content: str


@dataclass
class BinaryUpload:
    filename: str
    data: bytes


async def _read_utf8(file: UploadFile) -> TextUpload:
    upload = await read_binary_upload(file)
    try:
        content = upload.data.decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(400, "not_utf8", "The file must be UTF-8 encoded") from None
    if len(content) > settings.max_content_chars:
        raise _too_large()
    return TextUpload(filename=upload.filename, content=normalize_newlines(content))


async def _read_capped(file: UploadFile, limit: int) -> bytes:
    """Read the upload block by block, refusing it as soon as it passes `limit`."""
    if file.size is not None and file.size > limit:
        raise _too_large()
    blocks, total = [], 0
    while block := await file.read(READ_BLOCK_BYTES):
        total += len(block)
        if total > limit:
            raise _too_large()
        blocks.append(block)
    return b"".join(blocks)


def _too_large() -> ApiError:
    return ApiError(
        status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large", "File too large"
    )


async def read_binary_upload(file: Annotated[UploadFile, File()]) -> BinaryUpload:
    """Read an uploaded file of any type: 400 without a name, 413 past MAX_UPLOAD_BYTES."""
    if not file.filename:
        raise ApiError(400, "missing_filename", "The file must have a name")
    data = await _read_capped(file, settings.max_upload_bytes)
    return BinaryUpload(filename=file.filename, data=data)


async def read_text_upload(file: Annotated[UploadFile, File()]) -> TextUpload:
    """Read an uploaded text file: 400 when it is not UTF-8, 413 past the size limits."""
    return await _read_utf8(file)


async def read_markdown_upload(file: Annotated[UploadFile, File()]) -> TextUpload:
    """Read an uploaded Markdown file: 400 unless UTF-8 `.md`, 413 past the size limits."""
    if not (file.filename or "").endswith(".md"):
        raise ApiError(400, "not_markdown", "The file must be a Markdown (.md) file")
    return await _read_utf8(file)
