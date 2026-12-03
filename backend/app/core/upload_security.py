import os
import re
from typing import Optional, Set
from urllib.parse import urlparse


ALLOWED_IMAGE_EXTENSIONS: Set[str] = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_RECEIPT_EXTENSIONS: Set[str] = {".jpg", ".jpeg", ".png", ".webp", ".pdf"}

LOCAL_SAFE_URL_PREFIXES = (
    "/themes/",
    "/api/v1/auth/avatar/",
)


def validate_file_magic_bytes(content: bytes, ext: str) -> bool:
    """Validate magic bytes for images (JPEG, PNG, WebP) and PDF receipts."""
    if not content:
        return False
    ext_low = ext.lower()
    if ext_low in (".jpg", ".jpeg"):
        return len(content) >= 3 and content.startswith(b"\xff\xd8\xff")
    if ext_low == ".png":
        return len(content) >= 8 and content.startswith(b"\x89PNG\r\n\x1a\n")
    if ext_low == ".webp":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    if ext_low == ".pdf":
        return len(content) >= 5 and content.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF-")
    return False


def resolve_safe_storage_path(storage_dir: str, filename: str) -> str:
    """Resolve a filename inside storage_dir and prevent path traversal outside storage_dir."""
    base_real = os.path.realpath(storage_dir)
    raw_name = (filename or "").strip()
    if (
        not raw_name
        or raw_name in (".", "..")
        or os.path.basename(raw_name) != raw_name
        or re.search(r"[\\/:\x00]", raw_name)
    ):
        raise ValueError("Invalid storage filename.")
    candidate_real = os.path.realpath(os.path.join(base_real, raw_name))
    if candidate_real != os.path.join(base_real, raw_name) or not candidate_real.startswith(base_real + os.sep):
        raise ValueError("Unsafe storage path rejected.")
    return candidate_real


def validate_safe_media_url(url: Optional[str]) -> Optional[str]:
    """
    Validate media/avatar URLs:
    - Allows http:// and https:// URLs with a valid host
    - Allows safe app-local paths under /themes/ or /api/v1/auth/avatar/ without traversal
    - Rejects javascript:, data:, vbscript:, file:, protocol-relative //, and malformed schemes
    """
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    if len(cleaned) > 500:
        raise ValueError("Media URL exceeds maximum length of 500 characters.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("Media URL contains invalid control characters.")

    if cleaned.startswith("//"):
        raise ValueError("Protocol-relative URLs are not allowed.")

    if cleaned.startswith("/"):
        if ".." in cleaned or "\\" in cleaned:
            raise ValueError("Invalid relative media path.")
        if not any(cleaned.startswith(prefix) for prefix in LOCAL_SAFE_URL_PREFIXES):
            raise ValueError("Relative media URL must reference an approved theme or avatar asset.")
        return cleaned

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("Media URL must use http:// or https:// or an approved local asset path.")
    return cleaned

