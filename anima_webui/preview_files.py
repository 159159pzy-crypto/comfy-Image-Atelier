"""Local preview encoding and publication. Paths never contain a remote filename."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import struct
import tempfile
import uuid

from PIL import Image

from .asset_files import file_stamp, move_exclusive, native_file_path, validate_directory
from .thumbnails import MAX_SOURCE_BYTES, MAX_SOURCE_PIXELS, encode_webp
from .workflow import WorkflowError


MAX_EDGE = 1280
MAX_BYTES = 8 * 1024**2
# Different Pillow plugins report a bad frame, color mode or truncated
# header differently. These errors belong to the current image only.
_DECODE_ERRORS = (OSError, ValueError, SyntaxError, LookupError, EOFError, RuntimeError,
                  OverflowError, struct.error, Image.DecompressionBombError)


class PreviewError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class PreviewFile:
    token: str
    image_id: int | None
    artwork_ref: str
    sha256: str
    size: int
    source_width: int
    source_height: int

    @property
    def asset_id(self) -> str:
        # An independent nonce for each publication prevents a retry from
        # overwriting a damaged or externally restored file.
        return hashlib.sha256(f"v1:{self.artwork_ref}:{self.token}".encode()).hexdigest()

    def path(self, directory: Path) -> Path:
        if directory.parent.resolve(strict=True) != directory.parent:
            raise WorkflowError("本地预览所在的资料目录已变化")
        validate_directory(directory)
        return native_file_path(directory / f"{self.asset_id}.webp")


def encode(record: dict, body: bytes, session: str) -> tuple[PreviewFile, bytes]:
    if len(body) > MAX_SOURCE_BYTES:
        raise PreviewError("oversize")
    try:
        with Image.open(io.BytesIO(body)) as source:
            width, height = source.size
            if width * height > MAX_SOURCE_PIXELS:
                raise PreviewError("oversize")
            if source.getexif().get(274) in (5, 6, 7, 8):
                width, height = height, width
        output = encode_webp(body, edge=MAX_EDGE, quality=86)
    except Image.DecompressionBombError as error:
        raise PreviewError("oversize") from error
    except _DECODE_ERRORS as error:
        raise PreviewError("invalid") from error
    if len(output) > MAX_BYTES:
        raise PreviewError("oversize")
    return PreviewFile(f"{session}.{uuid.uuid4().hex}", record["id"], record["artwork_ref"],
                       hashlib.sha256(output).hexdigest(), len(output), width, height), output


def _checked_bytes(path: Path, expected: PreviewFile) -> bytes:
    stamp = file_stamp(path)
    if stamp[2] != expected.size or not 0 < stamp[2] <= MAX_BYTES:
        raise PreviewError("damaged")
    with path.open("rb") as source:
        body = source.read(MAX_BYTES + 1)
    if file_stamp(path) != stamp or hashlib.sha256(body).hexdigest() != expected.sha256:
        raise PreviewError("damaged")
    try:
        with Image.open(io.BytesIO(body), formats=["WEBP"]) as image:
            if max(image.size) > MAX_EDGE or getattr(image, "n_frames", 1) != 1:
                raise PreviewError("damaged")
            image.load()
    except _DECODE_ERRORS as error:
        raise PreviewError("damaged") from error
    return body


def read(directory: Path, expected: PreviewFile) -> bytes:
    try:
        path = expected.path(directory)
        body = _checked_bytes(path, expected)
        validate_directory(directory)
        return body
    except (OSError, WorkflowError, RuntimeError) as error:
        raise PreviewError("damaged") from error


def publish(directory: Path, expected: PreviewFile, body: bytes) -> None:
    """Only a fresh, completely validated temporary file can be published."""
    if directory.parent.resolve(strict=True) != directory.parent:
        raise WorkflowError("本地预览所在的资料目录已变化")
    directory.mkdir(exist_ok=True)
    target = expected.path(directory)
    fd, filename = tempfile.mkstemp(dir=target.parent, prefix=".preview-", suffix=".tmp")
    temporary = Path(filename)
    original = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        validate_directory(directory)
        _checked_bytes(temporary, expected)
        # Atomic on the owning volume, without clobbering another writer.
        move_exclusive(temporary, target)
        read(directory, expected)
    finally:
        try:
            validate_directory(directory)
            if os.path.samestat(original, temporary.lstat()):
                temporary.unlink()
        except FileNotFoundError:
            pass
