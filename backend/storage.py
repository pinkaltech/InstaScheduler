import logging
import mimetypes
import threading
from pathlib import Path
from urllib.parse import quote

import requests

from .config import settings

logger = logging.getLogger(__name__)

_bucket_lock = threading.Lock()
_verified_buckets: set[str] = set()


def is_configured() -> bool:
    """Return True when Supabase Storage credentials are present."""
    return bool(settings.SUPABASE_URL and settings.SUPABASE_SERVICE_ROLE_KEY)


def _headers() -> dict[str, str]:
    key = settings.SUPABASE_SERVICE_ROLE_KEY
    return {
        "Authorization": f"Bearer {key}",
        "apikey": key,
    }


def _encoded_key(storage_key: str) -> str:
    return quote(storage_key.lstrip("/"), safe="/")


def _ensure_bucket() -> str:
    bucket = settings.SUPABASE_STORAGE_BUCKET
    if bucket in _verified_buckets:
        return bucket

    with _bucket_lock:
        if bucket in _verified_buckets:
            return bucket

        base = settings.SUPABASE_URL.rstrip("/")
        resp = requests.get(
            f"{base}/storage/v1/bucket/{quote(bucket, safe='')}",
            headers=_headers(),
            timeout=15,
        )
        if resp.status_code == 404 or (
            resp.status_code == 400 and "not found" in resp.text.lower()
        ):
            create_resp = requests.post(
                f"{base}/storage/v1/bucket",
                headers={**_headers(), "Content-Type": "application/json"},
                json={"id": bucket, "name": bucket, "public": False},
                timeout=15,
            )
            if create_resp.status_code not in (200, 201, 409):
                raise RuntimeError(
                    f"Could not create Supabase bucket '{bucket}': "
                    f"{create_resp.status_code} {create_resp.text}"
                )
        elif resp.status_code >= 400:
            raise RuntimeError(
                f"Could not access Supabase bucket '{bucket}': "
                f"{resp.status_code} {resp.text}"
            )

        _verified_buckets.add(bucket)
        return bucket


def upload_file(
    local_path: Path, storage_key: str, content_type: str | None = None
) -> str | None:
    """Upload a local file to Supabase Storage and return its storage key."""
    if not is_configured():
        return None
    if not local_path.is_file():
        return None

    bucket = _ensure_bucket()
    guessed_type, _ = mimetypes.guess_type(local_path.name)
    mime = content_type or guessed_type or "application/octet-stream"
    url = f"{settings.SUPABASE_URL}/storage/v1/object/{quote(bucket, safe='')}/{_encoded_key(storage_key)}"
    headers = {
        **_headers(),
        "Content-Type": mime,
        "x-upsert": "true",
    }

    with local_path.open("rb") as handle:
        resp = requests.post(url, headers=headers, data=handle, timeout=300)

    if resp.status_code >= 400:
        raise RuntimeError(
            f"Supabase upload failed for {storage_key}: {resp.status_code} {resp.text}"
        )

    logger.info("[Storage] Uploaded %s to bucket '%s'", storage_key, bucket)
    return storage_key


def download_file(storage_key: str, destination: Path) -> bool:
    """Download an object from Supabase Storage to destination."""
    if not is_configured() or not storage_key:
        return False

    bucket = settings.SUPABASE_STORAGE_BUCKET
    url = (
        f"{settings.SUPABASE_URL}/storage/v1/object/authenticated/"
        f"{quote(bucket, safe='')}/{_encoded_key(storage_key)}"
    )
    resp = requests.get(url, headers=_headers(), stream=True, timeout=300)
    if resp.status_code == 404:
        return False
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Supabase download failed for {storage_key}: {resp.status_code} {resp.text}"
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = destination.with_name(f".{destination.name}.tmp")
    try:
        with tmp_path.open("wb") as handle:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    handle.write(chunk)
        tmp_path.replace(destination)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    logger.info("[Storage] Restored %s -> %s", storage_key, destination)
    return True


def _remap_to_data_dir(local_path: str) -> Path | None:
    """If an absolute path came from a previous DATA_DIR, map its relative tail to current DATA_DIR."""
    normalized = local_path.replace("\\", "/")
    for folder, target_dir in (
        ("/uploads/", settings.UPLOAD_DIR),
        ("/thumbnails/", settings.THUMBNAIL_DIR),
        ("/processed/", settings.PROCESSED_DIR),
    ):
        idx = normalized.find(folder)
        if idx != -1:
            rel = normalized[idx + len(folder):].lstrip("/")
            if rel and ".." not in Path(rel).parts:
                return target_dir / Path(rel)
    return None


def ensure_local_file(
    local_path: str | None,
    storage_key: str | None,
    fallback_dir: Path | None = None,
) -> str | None:
    """Ensure a reel asset exists on local disk, restoring from Supabase Storage if needed."""
    if local_path:
        candidate = Path(local_path)
        if candidate.is_file():
            return str(candidate)

        remapped = _remap_to_data_dir(local_path)
        if remapped and remapped.is_file():
            return str(remapped)
    else:
        remapped = None

    if not storage_key or not is_configured():
        return local_path

    if remapped is not None:
        destination = remapped
    elif local_path:
        destination = Path(local_path)
    else:
        base_dir = fallback_dir or settings.UPLOAD_DIR / "restored"
        destination = base_dir / Path(storage_key).name

    try:
        if download_file(storage_key, destination):
            return str(destination)
    except Exception:
        logger.exception("[Storage] Failed restoring %s from storage", storage_key)
    return str(destination) if destination.is_file() else local_path


def delete_objects(keys: list[str | None]) -> None:
    """Delete one or more keys from Supabase Storage."""
    valid_keys = [k.lstrip("/") for k in keys if k]
    if not valid_keys or not is_configured():
        return

    bucket = settings.SUPABASE_STORAGE_BUCKET
    url = f"{settings.SUPABASE_URL}/storage/v1/object/{quote(bucket, safe='')}"
    try:
        resp = requests.delete(
            url,
            headers={**_headers(), "Content-Type": "application/json"},
            json={"prefixes": valid_keys},
            timeout=30,
        )
        if resp.status_code >= 400 and resp.status_code != 404:
            logger.warning(
                "[Storage] Failed to delete %s: %s %s",
                valid_keys,
                resp.status_code,
                resp.text,
            )
    except Exception:
        logger.exception("[Storage] Error deleting objects: %s", valid_keys)
