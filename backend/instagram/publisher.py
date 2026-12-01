import hashlib
import logging
import shutil
import time
from pathlib import Path
from urllib.parse import quote

import requests

from .. import storage
from ..config import is_local_url, settings
from ..database import SessionLocal
from ..models import Config

logger = logging.getLogger(__name__)


def _clean_cfg_value(value: str | None) -> str:
    return (value or "").strip().strip('"').strip("'")


def _get_config() -> dict:
    db = SessionLocal()
    try:
        configs = {c.key: c.value for c in db.query(Config).all()}
    finally:
        db.close()

    db_token = _clean_cfg_value(configs.get("IG_ACCESS_TOKEN"))
    if db_token == "***" or ("..." in db_token and len(db_token) < 25):
        db_token = ""

    db_public_url = _clean_cfg_value(configs.get("PUBLIC_BASE_URL")).rstrip("/")
    env_public_url = _clean_cfg_value(settings.PUBLIC_BASE_URL).rstrip("/")
    if db_public_url and (not is_local_url(db_public_url) or is_local_url(env_public_url)):
        public_base_url = db_public_url
    else:
        public_base_url = env_public_url

    return {
        "IG_USER_ID": _clean_cfg_value(configs.get("IG_USER_ID")) or settings.IG_USER_ID,
        "IG_ACCESS_TOKEN": db_token or settings.IG_ACCESS_TOKEN,
        "IG_API_VERSION": _clean_cfg_value(configs.get("IG_API_VERSION")) or settings.IG_API_VERSION,
        "PUBLIC_BASE_URL": public_base_url,
    }


def _public_asset_path(source: Path, target_dir: Path) -> Path:
    identity = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()[:16]
    return target_dir / f"{source.stem}-{identity}{source.suffix}"


def _copy_to_public_dir(local_path: str, target_dir: Path) -> str:
    source = Path(local_path)
    if not source.exists():
        remapped = storage._remap_to_data_dir(local_path)
        if remapped and remapped.exists():
            source = remapped
        else:
            raise FileNotFoundError(f"File not found: {local_path}")

    target_dir.mkdir(parents=True, exist_ok=True)
    destination = _public_asset_path(source, target_dir)
    shutil.copy2(source, destination)

    public_base = _get_config()["PUBLIC_BASE_URL"].rstrip("/")
    return f"{public_base}/{target_dir.name}/{quote(destination.name)}"


def get_video_url(local_path: str) -> str:
    return _copy_to_public_dir(local_path, settings.PROCESSED_DIR)


def get_thumbnail_url(local_path: str) -> str:
    return _copy_to_public_dir(local_path, settings.THUMBNAIL_DIR)


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
    except ValueError:
        return False
    return True


def _prune_empty_parents(path: Path, stop_root: Path) -> None:
    root_resolved = stop_root.resolve()
    current = path.parent
    while _is_within(current, stop_root) and current.resolve() != root_resolved:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _remove_managed_file(path: Path, directory: Path) -> None:
    if not _is_within(path, directory):
        logger.warning("Skipped cleanup for path outside %s: %s", directory, path)
        return
    try:
        path.unlink(missing_ok=True)
        _prune_empty_parents(path, directory)
    except OSError:
        logger.exception("Could not remove published asset: %s", path)


def cleanup_published_files(
    video_path: str,
    thumbnail_path: str | None,
    *,
    processed_dir: str | None = None,
    storage_keys: list[str | None] | None = None,
) -> None:
    """Remove local inputs, public copies, and optional cloud objects after publication."""
    assets = [
        (Path(video_path), settings.UPLOAD_DIR / "extracted", settings.PROCESSED_DIR),
    ]
    if thumbnail_path:
        assets.append((Path(thumbnail_path), settings.THUMBNAIL_DIR, settings.THUMBNAIL_DIR))

    for source, source_root, public_root in assets:
        resolved_source = source
        if not resolved_source.exists():
            remapped = storage._remap_to_data_dir(str(source))
            if remapped and remapped.exists():
                resolved_source = remapped
        public_copy = _public_asset_path(resolved_source, public_root)
        _remove_managed_file(resolved_source, source_root)
        _remove_managed_file(public_copy, public_root)

    if processed_dir:
        proc_path = Path(processed_dir)
        if not proc_path.exists():
            remapped_proc = storage._remap_to_data_dir(processed_dir)
            if remapped_proc and remapped_proc.exists():
                proc_path = remapped_proc
        if _is_within(proc_path, settings.PROCESSED_DIR) and proc_path.resolve() != settings.PROCESSED_DIR.resolve():
            shutil.rmtree(proc_path, ignore_errors=True)

    if storage_keys:
        storage.delete_objects(storage_keys)


def create_container(video_path: str, caption: str, thumbnail_path: str | None = None) -> str:
    cfg = _get_config()
    uid = cfg["IG_USER_ID"]
    token = cfg["IG_ACCESS_TOKEN"]
    api_version = cfg["IG_API_VERSION"] or "v26.0"
    public_base = cfg["PUBLIC_BASE_URL"].rstrip("/")

    if not uid or not token:
        raise RuntimeError(
            "Instagram credentials not configured. Set IG_USER_ID and IG_ACCESS_TOKEN in .env or via /api/config"
        )

    if is_local_url(public_base):
        raise RuntimeError(
            f"PUBLIC_BASE_URL ({public_base or 'unset'}) is not publicly reachable by Instagram. "
            "Set PUBLIC_BASE_URL to your deployed HTTPS URL (e.g. https://your-app.onrender.com)."
        )

    if thumbnail_path is None:
        candidate = Path(video_path).with_suffix(".jpg")
        if not candidate.exists():
            candidate = Path(video_path).with_suffix(".png")
        if candidate.exists():
            thumbnail_path = str(candidate)

    if not thumbnail_path:
        raise ValueError("A thumbnail path is required for Instagram Reel publishing.")

    video_url = get_video_url(video_path)
    thumbnail_url = get_thumbnail_url(thumbnail_path)

    data = {
        "media_type": "REELS",
        "video_url": video_url,
        "cover_url": thumbnail_url,
        "caption": caption,
        "share_to_feed": "true",
    }

    logger.info("[Instagram] Creating container with video_url=%s thumbnail_url=%s", video_url, thumbnail_url)
    resp = requests.post(
        f"https://graph.instagram.com/{api_version}/{uid}/media",
        data=data,
        params={"access_token": token},
        timeout=180,
    )

    logger.info("[Instagram] Create response %s: %s", resp.status_code, resp.text)

    if resp.status_code >= 400:
        raise RuntimeError(f"Instagram container creation failed: {resp.status_code} {resp.text}")

    container_id = resp.json().get("id")
    if not container_id:
        raise RuntimeError(f"Instagram did not return a container ID: {resp.text}")

    logger.info("[Instagram] Container created: %s", container_id)
    return container_id


def get_container_status(container_id: str) -> dict:
    cfg = _get_config()
    api_version = cfg["IG_API_VERSION"] or "v26.0"
    resp = requests.get(
        f"https://graph.instagram.com/{api_version}/{container_id}",
        params={"fields": "status_code,status", "access_token": cfg["IG_ACCESS_TOKEN"]},
        timeout=60,
    )
    logger.info("[Instagram] Status %s: %s", resp.status_code, resp.text)
    resp.raise_for_status()
    return resp.json()


def publish_container(container_id: str) -> dict:
    cfg = _get_config()
    api_version = cfg["IG_API_VERSION"] or "v26.0"
    resp = requests.post(
        f"https://graph.instagram.com/{api_version}/{cfg['IG_USER_ID']}/media_publish",
        data={"creation_id": container_id},
        params={"access_token": cfg["IG_ACCESS_TOKEN"]},
        timeout=180,
    )

    logger.info("[Instagram] Publish %s: %s", resp.status_code, resp.text)

    if resp.status_code >= 400:
        raise RuntimeError(f"Instagram publish failed: {resp.status_code} {resp.text}")

    return resp.json()


def publish_reel(video_path: str, caption: str, thumbnail_path: str | None = None, max_wait: int = 300) -> dict:
    container_id = create_container(video_path, caption, thumbnail_path=thumbnail_path)
    deadline = time.time() + max_wait
    consecutive_errors = 0

    while time.time() < deadline:
        try:
            status = get_container_status(container_id)
            consecutive_errors = 0
        except requests.RequestException as exc:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                raise RuntimeError(f"Instagram status polling failed: {exc}") from exc
            time.sleep(5)
            continue

        code = status.get("status_code", "")
        logger.info("[Instagram] Container %s status: %s", container_id, code)

        if code == "FINISHED":
            return publish_container(container_id)
        if code == "PUBLISHED":
            return {"id": container_id}
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container failed: {status}")
        time.sleep(5)

    raise TimeoutError(f"Timed out waiting for container {container_id}")


__all__ = [
    "create_container",
    "cleanup_published_files",
    "get_container_status",
    "get_thumbnail_url",
    "get_video_url",
    "publish_container",
    "publish_reel",
]