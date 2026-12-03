"""Security gate for user-controlled uploads.

The gate combines a product allowlist, signature checks for common binary
formats, executable-file rejection, and an optional ClamAV INSTREAM scan.
Cloud deployments require the AV scanner and fail closed when it is missing.
CLAMAV_TLS_ENABLED opts in to verified TLS, using CLAMAV_TLS_CA_FILE or system
trust and CLAMAV_TLS_SERVER_NAME or CLAMAV_HOST as the expected identity.
Explicit TLS failures always reject the upload; there is no plaintext retry.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import mimetypes
import math
import os
import socket
import ssl
import struct
from pathlib import Path
from typing import BinaryIO

from packages.core.config import get_settings
from packages.core.services.image_formats import heif_mime_from_header


class UploadSecurityError(ValueError):
    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# Product content types. Active web content is allowed for code/website work,
# but every filesystem response forces those extensions to download under a
# sandbox CSP instead of executing them in the authenticated app origin.
ALLOWED_UPLOAD_EXTENSIONS = frozenset({
    ".aac", ".ai", ".avif", ".avi", ".bmp", ".c", ".cpp", ".css",
    ".csv", ".doc", ".docx", ".dps", ".et", ".flac", ".gif", ".go",
    ".heic", ".heif", ".htm", ".html", ".java", ".jpeg", ".jpg",
    ".js", ".json", ".jsonl", ".jsx", ".m4a", ".m4v", ".md", ".mjs",
    ".mkv", ".mov", ".mp3", ".mp4", ".odp", ".ods", ".odt", ".ogg",
    ".opus", ".pdf", ".png", ".ppt", ".pptx", ".py", ".rb", ".rs",
    ".rtf", ".scss", ".sql", ".srt", ".svg", ".swift", ".tar", ".text",
    ".tif", ".tiff", ".toml", ".ts", ".tsv", ".tsx", ".txt", ".wav",
    ".webm", ".webp", ".wps", ".xls", ".xlsx", ".xml", ".xhtml",
    ".yaml", ".yml", ".zip",
})

#: Knowledge documents, whether uploaded or fetched from a link.
DOCUMENT_UPLOAD_EXTENSIONS = ALLOWED_UPLOAD_EXTENSIONS
#: Files a Blueprint package carries for its App and Skills: pictures, video,
#: audio, office documents and plain data. No markup, scripts or archives.
BLUEPRINT_ASSET_EXTENSIONS = frozenset({
    ".avif", ".bmp", ".gif", ".heic", ".heif", ".jpeg", ".jpg", ".png",
    ".tif", ".tiff", ".webp",
    ".m4v", ".mov", ".mp4", ".webm",
    ".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav",
    ".doc", ".docx", ".pdf", ".ppt", ".pptx", ".xls", ".xlsx",
    ".csv", ".json", ".jsonl", ".md", ".tsv", ".txt", ".yaml", ".yml",
})
#: Pictures and video shown on a Blueprint's marketplace listing.
SHOWCASE_MEDIA_EXTENSIONS = frozenset({
    ".avif", ".gif", ".jpeg", ".jpg", ".png", ".webp",
    ".m4v", ".mov", ".mp4", ".webm",
})
#: Screen recordings sent by the Chrome extension and local workers.
RECORDING_UPLOAD_EXTENSIONS = frozenset({".webm"})

_TEXT_EXTENSIONS = frozenset({
    ".c", ".cpp", ".css", ".csv", ".go", ".htm", ".html", ".java",
    ".js", ".json", ".jsonl", ".jsx", ".md", ".mjs", ".py", ".rb",
    ".rs", ".scss", ".sql", ".srt", ".swift", ".text", ".toml", ".ts", ".tsv",
    ".tsx", ".txt", ".xml", ".xhtml", ".yaml", ".yml",
})
_ZIP_EXTENSIONS = frozenset({
    ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".zip",
})
_IMAGE_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (b"RIFF",),
    ".bmp": (b"BM",),
    ".tif": (b"II*\x00", b"MM\x00*"),
    ".tiff": (b"II*\x00", b"MM\x00*"),
}
_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
_EXECUTABLE_SIGNATURES = (
    b"MZ",                    # Windows PE
    b"\x7fELF",               # Linux ELF
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",  # Mach-O 32
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",  # Mach-O 64
    b"\xca\xfe\xba\xbe",    # Java class / Mach-O universal
)

# ISO base media (MP4/QuickTime) files open with one of these top-level boxes.
_ISO_MEDIA_BOXES = frozenset({b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"})
_OLE_COMPOUND = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _is_iso_media(header: bytes) -> bool:
    return len(header) >= 8 and header[4:8] in _ISO_MEDIA_BOXES


def _is_mpeg_audio(header: bytes) -> bool:
    return header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0)


# Content checks a strict context applies to formats the default gate only
# types by name. Under ``strict_signatures`` every non-text extension must
# have a check here or in the image/PDF/archive checks above.
_STRICT_SIGNATURE_CHECKS = {
    # Major or compatible brand: some encoders lead with the generic mif1.
    ".avif": lambda h: h[4:8] == b"ftyp" and (b"avif" in h[8:64] or b"avis" in h[8:64]),
    ".mp4": _is_iso_media,
    ".m4v": _is_iso_media,
    ".m4a": _is_iso_media,
    ".mov": _is_iso_media,
    ".webm": lambda h: h.startswith(b"\x1a\x45\xdf\xa3"),
    ".mkv": lambda h: h.startswith(b"\x1a\x45\xdf\xa3"),
    ".mp3": _is_mpeg_audio,
    ".aac": lambda h: _is_mpeg_audio(h) or _is_iso_media(h),
    ".wav": lambda h: h.startswith(b"RIFF") and h[8:12] == b"WAVE",
    ".avi": lambda h: h.startswith(b"RIFF") and h[8:12] == b"AVI ",
    ".ogg": lambda h: h.startswith(b"OggS"),
    ".opus": lambda h: h.startswith(b"OggS"),
    ".flac": lambda h: h.startswith((b"fLaC", b"ID3")),
    ".doc": lambda h: h.startswith(_OLE_COMPOUND),
    ".xls": lambda h: h.startswith(_OLE_COMPOUND),
    ".ppt": lambda h: h.startswith(_OLE_COMPOUND),
    ".rtf": lambda h: h.startswith(b"{\\rtf"),
}
_CHECKED_BY_DEFAULT = frozenset({*_ZIP_EXTENSIONS, *_IMAGE_SIGNATURES, ".pdf", ".heic", ".heif"})


def _normalise_extension(filename: str | None) -> str:
    safe_name = os.path.basename(str(filename or "").replace("\\", "/"))
    return Path(safe_name).suffix.lower()


def require_supported_upload_extension(
    filename: str | None,
    allowed_extensions: set[str] | frozenset[str] | None = None,
) -> str:
    """The file's extension, or UploadSecurityError when uploads of it are refused.

    Needs only the name, so a caller can refuse a file before receiving it.
    """
    extension = _normalise_extension(filename)
    allowlist = allowed_extensions or ALLOWED_UPLOAD_EXTENSIONS
    if not extension or extension not in allowlist:
        raise UploadSecurityError(f"Unsupported upload file type: {extension or '(none)'}")
    return extension


def validate_upload_header(
    *,
    filename: str | None,
    header: bytes,
    declared_content_type: str | None = None,
    allowed_extensions: set[str] | frozenset[str] | None = None,
    strict_signatures: bool = False,
) -> str:
    """Validate an upload header and return a server-derived media type.

    ``strict_signatures`` also requires audio, video and legacy Office files
    to open with their format's signature, and refuses any non-text
    extension whose content cannot be confirmed that way.
    """
    extension = require_supported_upload_extension(filename, allowed_extensions)
    if any(header.startswith(signature) for signature in _EXECUTABLE_SIGNATURES):
        raise UploadSecurityError("Executable files are not accepted")

    # Some phone exports retain HEIC bytes under a .png/.jpg filename. Detect
    # that specific image container; the full bytes still go through ClamAV.
    heif_mime = heif_mime_from_header(header)
    if heif_mime and extension in {*_IMAGE_SIGNATURES, ".heic", ".heif"}:
        return heif_mime
    if extension in {".heic", ".heif"}:
        raise UploadSecurityError("File content does not match its HEIF extension")

    if extension in _ZIP_EXTENSIONS and not header.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        raise UploadSecurityError("File content does not match its archive/document extension")
    if extension == ".pdf" and not header.startswith(b"%PDF-"):
        raise UploadSecurityError("File content does not match the PDF extension")
    expected_signatures = _IMAGE_SIGNATURES.get(extension)
    if expected_signatures and not any(header.startswith(sig) for sig in expected_signatures):
        raise UploadSecurityError("File content does not match its image extension")
    if extension == ".webp" and (len(header) < 12 or header[8:12] != b"WEBP"):
        raise UploadSecurityError("File content does not match the WebP extension")
    if extension in _TEXT_EXTENSIONS and b"\x00" in header:
        raise UploadSecurityError("Text uploads must not contain binary NUL bytes")
    if strict_signatures and extension not in _TEXT_EXTENSIONS and extension not in _CHECKED_BY_DEFAULT:
        check = _STRICT_SIGNATURE_CHECKS.get(extension)
        if check is None or not check(header):
            raise UploadSecurityError(f"File content does not match its {extension} extension")

    inferred = _IMAGE_MIME_TYPES.get(extension) or mimetypes.guess_type(f"file{extension}")[0] or "application/octet-stream"
    declared = (declared_content_type or "").split(";", 1)[0].strip().lower()
    if declared.startswith("image/") and not inferred.startswith("image/"):
        raise UploadSecurityError("Declared image type does not match the filename")
    return inferred


# Every upload is virus-scanned; when the scan cannot finish, the file is
# fine to send again, so the person is told exactly that.
SCAN_UNAVAILABLE_MESSAGE = "The virus check didn't finish, so the file wasn't added. Try uploading it again."

# clamd is an in-cluster service: a connect that takes longer than this means
# it is unreachable (for example a NetworkPolicy drops the SYN), not busy.
_CLAMAV_CONNECT_TIMEOUT_SECONDS = 10.0


def _av_required() -> bool:
    if get_settings().DEPLOYMENT_MODE.strip().lower() == "cloud":
        return True
    return os.getenv("UPLOAD_AV_REQUIRED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _clamav_scan(stream: BinaryIO) -> None:
    host = os.getenv("CLAMAV_HOST", "").strip()
    required = _av_required()
    # Opt in only once the scanner's TLS listener and trusted CA are ready.
    # An explicit TLS configuration must never silently become an optional
    # plaintext scan, including in self-hosted deployments.
    tls_option = os.getenv("CLAMAV_TLS_ENABLED", "false").strip().lower() or "false"
    tls_enabled = tls_option in {"1", "true", "yes", "on"}
    tls_ca_file = os.getenv("CLAMAV_TLS_CA_FILE", "").strip()
    tls_server_name = os.getenv("CLAMAV_TLS_SERVER_NAME", "").strip()
    if tls_option not in {"0", "false", "no", "off", "1", "true", "yes", "on"} or (
        not tls_enabled and (tls_ca_file or tls_server_name)
    ):
        raise UploadSecurityError("Malware scanner TLS configuration is invalid", status_code=503)
    if not host:
        if required or tls_enabled:
            raise UploadSecurityError(SCAN_UNAVAILABLE_MESSAGE, status_code=503)
        return

    try:
        port = int(os.getenv("CLAMAV_PORT", "3310"))
        timeout = float(os.getenv("CLAMAV_TIMEOUT_SECONDS", "300"))
        if not 0 < port < 65536 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid scanner connection configuration")
    except ValueError as exc:
        raise UploadSecurityError("Malware scanner configuration is invalid", status_code=503) from exc
    try:
        tls_context = None
        if tls_enabled:
            tls_context = ssl.create_default_context(cafile=tls_ca_file or None)
            tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
            tls_context.hostname_checks_common_name = False
        with ExitStack() as resources:
            # An unreachable scanner fails in seconds; only the scan itself
            # may take up to CLAMAV_TIMEOUT_SECONDS.
            client = resources.enter_context(socket.create_connection(
                (host, port), timeout=min(timeout, _CLAMAV_CONNECT_TIMEOUT_SECONDS),
            ))
            client.settimeout(timeout)
            if tls_context is not None:
                client = resources.enter_context(tls_context.wrap_socket(
                    client, server_hostname=tls_server_name or host,
                ))
            client.sendall(b"zINSTREAM\x00")
            while chunk := stream.read(1024 * 256):
                client.sendall(struct.pack(">I", len(chunk)))
                client.sendall(chunk)
            client.sendall(struct.pack(">I", 0))
            response = client.recv(4096).decode("utf-8", errors="replace").strip("\x00\r\n")
    except UploadSecurityError:
        raise
    except Exception as exc:
        if required or tls_enabled:
            raise UploadSecurityError(SCAN_UNAVAILABLE_MESSAGE, status_code=503) from exc
        return

    if response.endswith(" FOUND"):
        raise UploadSecurityError("Upload rejected by malware scanner")
    if not response.endswith(" OK"):
        raise UploadSecurityError(SCAN_UNAVAILABLE_MESSAGE, status_code=503)


async def inspect_upload_content(
    content: bytes,
    *,
    filename: str | None,
    declared_content_type: str | None = None,
    allowed_extensions: set[str] | frozenset[str] | None = None,
    strict_signatures: bool = False,
) -> str:
    import io

    media_type = validate_upload_header(
        filename=filename,
        header=content[:8192],
        declared_content_type=declared_content_type,
        allowed_extensions=allowed_extensions,
        strict_signatures=strict_signatures,
    )
    await asyncio.to_thread(_clamav_scan, io.BytesIO(content))
    return media_type


async def inspect_upload_path(
    path: str,
    *,
    filename: str | None,
    declared_content_type: str | None = None,
    allowed_extensions: set[str] | frozenset[str] | None = None,
    strict_signatures: bool = False,
) -> str:
    with open(path, "rb") as source:
        header = source.read(8192)
    media_type = validate_upload_header(
        filename=filename,
        header=header,
        declared_content_type=declared_content_type,
        allowed_extensions=allowed_extensions,
        strict_signatures=strict_signatures,
    )

    def _scan_path() -> None:
        with open(path, "rb") as source:
            _clamav_scan(source)

    await asyncio.to_thread(_scan_path)
    return media_type


async def inspect_upload_stream(
    source: BinaryIO,
    *,
    filename: str | None,
    declared_content_type: str | None = None,
    allowed_extensions: set[str] | frozenset[str] | None = None,
    strict_signatures: bool = False,
) -> str:
    """Scan a private, seekable upload without materializing its full bytes."""
    def _inspect() -> str:
        try:
            source.seek(0)
            media_type = validate_upload_header(
                filename=filename,
                header=source.read(8192),
                declared_content_type=declared_content_type,
                allowed_extensions=allowed_extensions,
                strict_signatures=strict_signatures,
            )
            source.seek(0)
            _clamav_scan(source)
            return media_type
        finally:
            source.seek(0)

    return await asyncio.to_thread(_inspect)
