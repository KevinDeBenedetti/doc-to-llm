from dataclasses import dataclass
from typing import Annotated

from fastapi import File, UploadFile, status

from src.core.config import settings
from src.core.errors import ApiError
from src.domain.document import Document
from src.extractors.detect import MARKDOWN, TypeMismatch, UnsupportedType, claimed_type
from src.services.extraction import extract_markdown, extractor_of

READ_BLOCK_BYTES = 64 * 1024


@dataclass
class BinaryUpload:
    filename: str
    data: bytes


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


def refused_type(error: UnsupportedType) -> ApiError:
    """The 415 of a file whose type is not read, or is not the one it names."""
    code = "type_mismatch" if isinstance(error, TypeMismatch) else "unsupported_type"
    return ApiError(415, code, str(error))


async def read_text_document(file: Annotated[UploadFile, File()]) -> Document:
    """The document of an uploaded Markdown or plain text file.

    A file named as text is Markdown, and 400 when it is not UTF-8; another is
    typed from its content, and 415 when that is not Markdown. 413 past the
    size limits.
    """
    upload = await read_binary_upload(file)
    if claimed_type(upload.filename) != MARKDOWN:
        try:
            mime, _ = extractor_of(upload.data, upload.filename)
        except UnsupportedType as error:
            raise refused_type(error) from None
        if mime != MARKDOWN:
            raise refused_type(
                UnsupportedType(f"Only Markdown is read here, not {mime}")
            )
    try:
        content = upload.data.decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(400, "not_utf8", "The file must be UTF-8 encoded") from None
    if len(content) > settings.max_content_chars:
        raise _too_large()
    return await extract_markdown(content, upload.filename)


async def read_markdown_document(file: Annotated[UploadFile, File()]) -> Document:
    """The document of an uploaded `.md` file: 400 for any other name."""
    if not (file.filename or "").endswith(".md"):
        raise ApiError(400, "not_markdown", "The file must be a Markdown (.md) file")
    return await read_text_document(file)
