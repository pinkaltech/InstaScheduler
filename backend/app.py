import logging
import shutil
import threading
import zipfile
from pathlib import Path, PurePosixPath
from uuid import uuid4

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import storage
from .config import is_local_url, settings
from .database import SessionLocal, init_db
from .instagram import publisher as ig_publisher
from .models import Config, JobStatus, Reel
from .scheduler import scheduler as sched_mod
from .video.processor import extract_frame
from .video.thumbnail import generate_thumbnail

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SECRET_CONFIG_KEYS = {"IG_ACCESS_TOKEN", "TAVILY_API_KEY", "LLM_API_KEY"}

app = FastAPI(title="Instagram Reel Scheduler")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

settings.ensure_dirs()

app.mount("/processed", StaticFiles(directory=str(settings.PROCESSED_DIR)), name="processed")
app.mount("/thumbnails", StaticFiles(directory=str(settings.THUMBNAIL_DIR)), name="thumbnails")


def _mask_secret(token: str) -> str:
    if not token:
        return ""
    return token[:8] + "..." + token[-4:] if len(token) > 12 else "***"


def _is_masked_secret(submitted: str, existing: str | None) -> bool:
    if submitted == "***":
        return True
    if existing and submitted == _mask_secret(existing):
        return True
    return "..." in submitted and len(submitted) < 25


def _to_job_dict(reel: Reel) -> dict:
    thumbnail_url = None
    if reel.thumbnail_path and reel.status != JobStatus.PUBLISHED:
        resolved_thumb = storage.ensure_local_file(
            reel.thumbnail_path,
            reel.thumbnail_storage_key,
            fallback_dir=settings.THUMBNAIL_DIR / str(reel.id),
        )
        thumb_path = Path(resolved_thumb or reel.thumbnail_path)
        if thumb_path.is_file():
            try:
                thumbnail_relative_path = thumb_path.relative_to(settings.THUMBNAIL_DIR)
            except ValueError:
                logger.warning("Thumbnail path is outside the thumbnail directory: %s", thumb_path)
            else:
                thumbnail_url = f"/thumbnails/{thumbnail_relative_path.as_posix()}"

    return {
        "id": reel.id,
        "filename": reel.filename,
        "status": reel.status.value if reel.status else None,
        "topic": reel.topic,
        "hook": reel.hook,
        "caption": reel.caption,
        "hashtags": reel.hashtags or [],
        "thumbnail": thumbnail_url,
        "scheduled_at": reel.scheduled_at.isoformat() if reel.scheduled_at else None,
        "published_at": reel.published_at.isoformat() if reel.published_at else None,
        "error": reel.error,
    }


def _process_single_reel_sync(reel_id: int):
    db = SessionLocal()
    should_schedule = False
    try:
        reel = db.query(Reel).filter(Reel.id == reel_id).first()
        if not reel:
            return

        reel.status = JobStatus.RUNNING
        reel.error = None
        db.commit()

        resolved_video = storage.ensure_local_file(
            reel.original_path,
            reel.original_storage_key,
        )
        video_path = Path(resolved_video or reel.original_path)
        if not video_path.exists():
            raise FileNotFoundError(f"Video not found: {video_path}")
        if str(video_path) != reel.original_path:
            reel.original_path = str(video_path)

        processed_dir = settings.PROCESSED_DIR / str(reel_id)
        processed_dir.mkdir(parents=True, exist_ok=True)

        frame_path = processed_dir / "frame.jpg"
        extract_frame(video_path, frame_path, "00:00:02")

        reel.transcript = ""
        reel.topic = "Instagram Reel"
        reel.hook = "Hook"
        reel.caption = reel.caption or "My new Reel"
        reel.hashtags = ["#reels", "#instagram", "#viral"]

        thumb_path = settings.THUMBNAIL_DIR / str(reel_id) / "thumbnail.jpg"
        thumbnail_text = f"{reel.caption or 'REEL'} #{reel_id}"
        generate_thumbnail(str(frame_path), thumbnail_text, str(thumb_path), settings=settings)

        thumb_storage_key = storage.upload_file(
            thumb_path,
            f"thumbnails/{reel_id}/thumbnail.jpg",
            content_type="image/jpeg",
        )
        if thumb_storage_key:
            reel.thumbnail_storage_key = thumb_storage_key

        reel.thumbnail_path = str(thumb_path)
        reel.processed_path = str(processed_dir)
        reel.status = JobStatus.READY
        reel.error = None
        db.commit()
        should_schedule = True

    except Exception as exc:
        logger.exception("[Pipeline] Error for Reel %s", reel_id)
        db.rollback()
        reel = db.query(Reel).filter(Reel.id == reel_id).first()
        if reel:
            reel.status = JobStatus.FAILED
            reel.error = str(exc)
            db.commit()
    finally:
        db.close()

    if should_schedule:
        sched_mod.auto_schedule_reel(reel_id)
        logger.info("[Pipeline] Reel %s fully processed", reel_id)


async def _process_single_reel(reel_id: int):
    await run_in_threadpool(_process_single_reel_sync, reel_id)


def _resume_pending_reels(pending_ids: list[int]) -> None:
    for reel_id in pending_ids:
        try:
            _process_single_reel_sync(reel_id)
        except Exception:
            logger.exception("[Startup] Failed resuming pending reel %s", reel_id)


@app.on_event("startup")
def _start():
    init_db()
    try:
        pending_ids = sched_mod.recover_stale_jobs()
        if pending_ids:
            threading.Thread(
                target=_resume_pending_reels,
                args=(pending_ids,),
                daemon=True,
            ).start()
    except Exception as exc:  # pragma: no cover
        logger.warning("Startup job recovery failed: %s", exc)
    try:
        sched_mod.start_scheduler(interval=15)
    except Exception as exc:  # pragma: no cover
        logger.warning("Scheduler did not start: %s", exc)


def _video_destination(member_name: str, extract_dir: Path) -> Path:
    archive_path = PurePosixPath(member_name.replace("\\", "/"))
    if (
        archive_path.is_absolute()
        or not archive_path.parts
        or any(part in (".", "..") for part in archive_path.parts)
        or ":" in archive_path.parts[0]
    ):
        raise HTTPException(400, f"Unsafe video path in ZIP: {member_name}")

    destination = (extract_dir / Path(*archive_path.parts)).resolve()
    try:
        destination.relative_to(extract_dir.resolve())
    except ValueError as exc:
        raise HTTPException(400, f"Unsafe video path in ZIP: {member_name}") from exc
    return destination


def _extract_zip_videos(file_obj, extract_dir: Path, video_exts: set[str]) -> list[Path]:
    videos = []
    file_obj.seek(0)
    with zipfile.ZipFile(file_obj, "r") as archive:
        for entry in archive.infolist():
            if entry.is_dir() or Path(entry.filename.replace("\\", "/")).suffix.lower() not in video_exts:
                continue
            destination = _video_destination(entry.filename, extract_dir)
            if destination.exists():
                raise HTTPException(400, f"Duplicate video path in ZIP: {entry.filename}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target)
            videos.append(destination)
    return videos


@app.post("/api/upload")
async def upload_zip(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
):
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(400, "Upload a .zip file")

    video_exts = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}
    extract_dir = settings.UPLOAD_DIR / "extracted" / uuid4().hex
    extract_dir.mkdir(parents=True, exist_ok=False)
    try:
        videos = await run_in_threadpool(_extract_zip_videos, file.file, extract_dir, video_exts)
    except zipfile.BadZipFile as exc:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise HTTPException(400, "The uploaded file is not a valid ZIP archive") from exc
    except Exception:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise

    if not videos:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise HTTPException(400, "No video files found in ZIP")

    def _save_and_upload_records() -> list[dict]:
        db = SessionLocal()
        uploaded_keys: list[str] = []
        try:
            reels = []
            for video in videos:
                reel = Reel(
                    filename=video.name,
                    original_path=str(video),
                    status=JobStatus.PENDING,
                    hashtags=[],
                )
                db.add(reel)
                reels.append(reel)
            db.commit()
            for reel in reels:
                db.refresh(reel)

            if storage.is_configured():
                for reel, video in zip(reels, videos):
                    storage_key = f"uploads/{extract_dir.name}/{reel.id}_{video.name}"
                    key = storage.upload_file(video, storage_key)
                    if key:
                        reel.original_storage_key = key
                        uploaded_keys.append(key)
                db.commit()

            return [_to_job_dict(reel) for reel in reels]
        except Exception:
            db.rollback()
            if uploaded_keys:
                storage.delete_objects(uploaded_keys)
            shutil.rmtree(extract_dir, ignore_errors=True)
            raise
        finally:
            db.close()

    jobs = await run_in_threadpool(_save_and_upload_records)
    for job in jobs:
        background_tasks.add_task(_process_single_reel, job["id"])
    return {"ok": True, "count": len(jobs), "processing": len(jobs), "jobs": jobs}


@app.post("/api/process/{reel_id}")
async def process_reel(reel_id: int, background_tasks: BackgroundTasks):
    db = SessionLocal()
    try:
        reel = db.query(Reel).filter(Reel.id == reel_id).first()
    finally:
        db.close()
    if not reel:
        raise HTTPException(404, "Reel not found")
    background_tasks.add_task(_process_single_reel, reel_id)
    return {"ok": True, "reel_id": reel_id, "message": "Processing started"}


@app.post("/api/process-all")
async def process_all(background_tasks: BackgroundTasks):
    db = SessionLocal()
    try:
        pending = (
            db.query(Reel)
            .filter(Reel.status.in_([JobStatus.PENDING, JobStatus.FAILED]))
            .order_by(Reel.id)
            .all()
        )
        ids = [reel.id for reel in pending]
    finally:
        db.close()
    for reel_id in ids:
        background_tasks.add_task(_process_single_reel, reel_id)
    return {"ok": True, "processing": len(ids), "ids": ids}


@app.post("/api/schedule")
async def schedule_reels():
    scheduled_ids = await run_in_threadpool(sched_mod.auto_schedule_ready_reels)
    return {"ok": True, "scheduled": len(scheduled_ids), "reel_ids": scheduled_ids}


def _publish_now_sync(reel_id: int) -> dict:
    snapshot = sched_mod.claim_reel_for_publish(
        reel_id,
        allowed_statuses=(JobStatus.READY, JobStatus.SCHEDULED),
    )
    if not snapshot:
        db = SessionLocal()
        try:
            reel = db.query(Reel).filter(Reel.id == reel_id).first()
        finally:
            db.close()
        if not reel:
            raise HTTPException(404, "Reel not found")
        raise HTTPException(400, f"Cannot publish (status={reel.status.value if reel.status else None})")

    try:
        result = sched_mod.publish_claimed_reel(snapshot)
        return {"ok": True, "ig_post_id": result.get("id")}
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc


@app.post("/api/publish/{reel_id}")
async def publish_now(reel_id: int):
    return await run_in_threadpool(_publish_now_sync, reel_id)


@app.get("/api/jobs")
async def list_jobs():
    def _fetch():
        db = SessionLocal()
        try:
            reels = db.query(Reel).order_by(Reel.id).all()
            return {"reels": [_to_job_dict(reel) for reel in reels]}
        finally:
            db.close()

    return await run_in_threadpool(_fetch)


@app.post("/api/config")
async def save_config(request: Request):
    body = await request.json()
    db = SessionLocal()
    try:
        for key, raw_value in body.items():
            value = ("" if raw_value is None else str(raw_value)).strip()
            existing = db.query(Config).filter(Config.key == key).first()

            if key in SECRET_CONFIG_KEYS:
                if not value or _is_masked_secret(value, existing.value if existing else None):
                    continue

            if key == "PUBLIC_BASE_URL":
                value = value.rstrip("/")
                if not value:
                    if existing:
                        db.delete(existing)
                    continue

            if existing:
                existing.value = value
            else:
                db.add(Config(key=key, value=value))
        db.commit()
        return {"ok": True}
    finally:
        db.close()


@app.get("/api/config")
async def get_config():
    db = SessionLocal()
    try:
        configs = {item.key: item.value for item in db.query(Config).all()}
    finally:
        db.close()

    result = dict(configs)
    db_public = (configs.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if db_public and (not is_local_url(db_public) or is_local_url(settings.PUBLIC_BASE_URL)):
        result["PUBLIC_BASE_URL"] = db_public
    else:
        result["PUBLIC_BASE_URL"] = settings.PUBLIC_BASE_URL

    if not (result.get("IG_USER_ID") or "").strip() and settings.IG_USER_ID:
        result["IG_USER_ID"] = settings.IG_USER_ID
    if not (result.get("IG_ACCESS_TOKEN") or "").strip() and settings.IG_ACCESS_TOKEN:
        result["IG_ACCESS_TOKEN"] = settings.IG_ACCESS_TOKEN
    if not (result.get("LLM_BASE_URL") or "").strip():
        result["LLM_BASE_URL"] = settings.LLM_BASE_URL
    if not (result.get("LLM_MODEL") or "").strip():
        result["LLM_MODEL"] = settings.LLM_MODEL

    for secret_key in SECRET_CONFIG_KEYS:
        if result.get(secret_key):
            result[secret_key] = _mask_secret(result[secret_key])

    return result


@app.get("/", response_class=HTMLResponse)
async def root():
    index_path = Path(__file__).parent.parent / "frontend" / "index.html"
    with open(index_path, encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/health")
async def health():
    return {"status": "ok"}