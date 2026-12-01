"""
Background Scheduler — polls DB every interval and publishes due reels.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import func

from .. import storage
from ..config import settings
from ..database import SessionLocal
from ..instagram import publisher as ig_publisher
from ..models import JobStatus, Reel

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_HOURS = 3
_scheduler_lock = threading.Lock()
_scheduler_thread: threading.Thread | None = None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build_caption(caption: str | None, hashtags: list | None) -> str:
    text = caption or ""
    if hashtags:
        text = (text + "\n\n" + " ".join(hashtags)).strip()
    return text


def auto_schedule_reel(reel_id: int) -> datetime | None:
    """Schedule a newly processed reel in the automatic publishing queue."""
    db = SessionLocal()
    try:
        reel = db.query(Reel).filter(Reel.id == reel_id).first()
        if not reel or reel.status != JobStatus.READY or reel.scheduled_at is not None:
            return None

        latest_scheduled = db.query(func.max(Reel.scheduled_at)).filter(
            Reel.scheduled_at.isnot(None),
            Reel.status.in_([JobStatus.SCHEDULED, JobStatus.PUBLISHING]),
        ).scalar()
        latest_published = db.query(func.max(Reel.published_at)).filter(
            Reel.published_at.isnot(None),
            Reel.status == JobStatus.PUBLISHED,
        ).scalar()

        last_publish_time = max(
            (_as_utc(value) for value in (latest_scheduled, latest_published) if value),
            default=None,
        )
        now = datetime.now(timezone.utc)
        publish_time = (
            max(now, last_publish_time + timedelta(hours=DEFAULT_INTERVAL_HOURS))
            if last_publish_time
            else now
        )

        reel.scheduled_at = publish_time
        reel.status = JobStatus.SCHEDULED
        db.commit()
        print(f"[Scheduler] Reel {reel_id} automatically scheduled for {publish_time}")
        return publish_time
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def auto_schedule_ready_reels() -> list[int]:
    """Add every ready, unscheduled reel to the automatic queue."""
    db = SessionLocal()
    try:
        reel_ids = [
            reel_id
            for (reel_id,) in db.query(Reel.id)
            .filter(Reel.status == JobStatus.READY, Reel.scheduled_at.is_(None))
            .order_by(Reel.id)
            .all()
        ]
    finally:
        db.close()

    scheduled_ids = []
    for reel_id in reel_ids:
        if auto_schedule_reel(reel_id) is not None:
            scheduled_ids.append(reel_id)
    return scheduled_ids


def schedule_reel(reel_id: int, publish_time: datetime):
    """Schedule a reel to be published at publish_time."""
    db = SessionLocal()
    try:
        reel = db.query(Reel).filter(Reel.id == reel_id).first()
        if reel:
            reel.scheduled_at = _as_utc(publish_time)
            reel.status = JobStatus.SCHEDULED
            db.commit()
            print(f"[Scheduler] Reel {reel_id} scheduled for {publish_time}")
    finally:
        db.close()


def schedule_batch(reel_ids: list, base_time: datetime, interval_hours: float = 3):
    """Schedule multiple reels across a day."""
    for i, rid in enumerate(reel_ids):
        publish_time = base_time + timedelta(hours=interval_hours * i)
        print(f"[Scheduler] Publish Time for Reel {rid}: {publish_time}")
        schedule_reel(rid, publish_time)


def claim_reel_for_publish(
    reel_id: int,
    allowed_statuses: tuple[JobStatus, ...] = (JobStatus.SCHEDULED, JobStatus.READY),
) -> dict | None:
    """Atomically transition a reel to PUBLISHING and return a detached snapshot."""
    db = SessionLocal()
    try:
        claimed = (
            db.query(Reel)
            .filter(Reel.id == reel_id, Reel.status.in_(allowed_statuses))
            .update(
                {"status": JobStatus.PUBLISHING, "error": None},
                synchronize_session=False,
            )
        )
        db.commit()
        if not claimed:
            return None

        reel = db.query(Reel).filter(Reel.id == reel_id).first()
        if not reel:
            return None
        return {
            "id": reel.id,
            "original_path": reel.original_path,
            "thumbnail_path": reel.thumbnail_path,
            "processed_path": reel.processed_path,
            "original_storage_key": reel.original_storage_key,
            "thumbnail_storage_key": reel.thumbnail_storage_key,
            "caption": reel.caption,
            "hashtags": list(reel.hashtags or []),
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def publish_claimed_reel(snapshot: dict) -> dict:
    """Publish an already-claimed reel snapshot without holding a DB session open."""
    reel_id = snapshot["id"]
    video_path = snapshot["original_path"]
    thumbnail_path = snapshot["thumbnail_path"]

    try:
        video_path = (
            storage.ensure_local_file(
                snapshot["original_path"],
                snapshot["original_storage_key"],
            )
            or snapshot["original_path"]
        )
        if snapshot["thumbnail_path"] or snapshot["thumbnail_storage_key"]:
            thumbnail_path = (
                storage.ensure_local_file(
                    snapshot["thumbnail_path"],
                    snapshot["thumbnail_storage_key"],
                    fallback_dir=settings.THUMBNAIL_DIR / str(reel_id),
                )
                or snapshot["thumbnail_path"]
            )

        caption = build_caption(snapshot["caption"], snapshot["hashtags"])
        result = ig_publisher.publish_reel(
            video_path,
            caption,
            thumbnail_path=thumbnail_path,
        )

        db = SessionLocal()
        try:
            reel = db.query(Reel).filter(Reel.id == reel_id).first()
            if reel:
                reel.status = JobStatus.PUBLISHED
                reel.published_at = datetime.now(timezone.utc)
                reel.instagram_media_id = result.get("id")
                reel.error = None
                db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

        ig_publisher.cleanup_published_files(
            video_path,
            thumbnail_path,
            processed_dir=snapshot.get("processed_path"),
            storage_keys=[
                snapshot.get("original_storage_key"),
                snapshot.get("thumbnail_storage_key"),
            ],
        )
        return result

    except Exception as exc:
        db = SessionLocal()
        try:
            reel = db.query(Reel).filter(Reel.id == reel_id).first()
            if reel:
                reel.status = JobStatus.FAILED
                reel.error = str(exc)
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("[Scheduler] Failed updating error state for Reel %s", reel_id)
        finally:
            db.close()
        raise


def recover_stale_jobs(stale_after_seconds: int = 30) -> list[int]:
    """Recover jobs interrupted by a server restart and return pending reel IDs."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
    db = SessionLocal()
    try:
        in_flight = (
            db.query(Reel)
            .filter(Reel.status.in_([JobStatus.RUNNING, JobStatus.PUBLISHING]))
            .all()
        )
        for reel in in_flight:
            if reel.updated_at and _as_utc(reel.updated_at) > cutoff:
                continue
            if reel.status == JobStatus.RUNNING:
                reel.status = JobStatus.PENDING
            elif reel.status == JobStatus.PUBLISHING and reel.instagram_media_id is None:
                reel.status = JobStatus.SCHEDULED if reel.scheduled_at else JobStatus.READY

        db.commit()

        pending_ids = [
            reel_id
            for (reel_id,) in db.query(Reel.id)
            .filter(Reel.status == JobStatus.PENDING)
            .order_by(Reel.id)
            .all()
        ]
        return pending_ids
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _process_due_reels():
    """Check DB for due reels and publish them."""
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        due_ids = [
            reel_id
            for (reel_id,) in db.query(Reel.id)
            .filter(
                Reel.scheduled_at <= now,
                Reel.status.in_([JobStatus.SCHEDULED, JobStatus.READY]),
            )
            .order_by(Reel.scheduled_at, Reel.id)
            .all()
        ]
    finally:
        db.close()

    for reel_id in due_ids:
        snapshot = claim_reel_for_publish(reel_id)
        if not snapshot:
            continue
        try:
            print(f"[Scheduler] Publishing Reel {reel_id}...")
            publish_claimed_reel(snapshot)
            print(f"[Scheduler] Reel {reel_id} published successfully!")
        except Exception as exc:
            print(f"[Scheduler] Failed Reel {reel_id}: {exc}")


def scheduler_loop(interval_seconds: int = 15):
    """Background loop: check for due reels every N seconds."""
    print(f"[Scheduler] Started. Checking every {interval_seconds}s...")
    while True:
        try:
            _process_due_reels()
        except Exception as e:
            print(f"[Scheduler] Error: {e}")
        time.sleep(interval_seconds)


def start_scheduler(interval: int = 15):
    """Start scheduler in background thread (idempotent per process)."""
    global _scheduler_thread
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return _scheduler_thread
        _scheduler_thread = threading.Thread(
            target=scheduler_loop, args=(interval,), daemon=True
        )
        _scheduler_thread.start()
        print("[Scheduler] Background thread started.")
        return _scheduler_thread


__all__ = [
    "auto_schedule_ready_reels",
    "auto_schedule_reel",
    "build_caption",
    "claim_reel_for_publish",
    "publish_claimed_reel",
    "recover_stale_jobs",
    "schedule_reel",
    "schedule_batch",
    "start_scheduler",
    "_process_due_reels",
]