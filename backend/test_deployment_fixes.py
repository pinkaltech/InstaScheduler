import asyncio
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from backend import app as app_module
from backend import database, storage
from backend.instagram import publisher
from backend.models import Base, Config, JobStatus, Reel
from backend.scheduler import scheduler as sched_mod
from backend.video import processor


def _make_json_request(payload: dict) -> Request:
    body = json.dumps(payload).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "headers": []}, receive)


class DeploymentFixesTests(TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self._temp_dir.name)
        self.engine = create_engine(f"sqlite:///{self.root / 'test.db'}")
        Base.metadata.create_all(self.engine)
        self.TestSession = sessionmaker(bind=self.engine, expire_on_commit=False)

    def tearDown(self):
        self.engine.dispose()
        self._temp_dir.cleanup()

    def test_database_url_normalization(self):
        self.assertEqual(
            database._normalize_database_url("postgres://user:pass@host/db"),
            "postgresql+psycopg://user:pass@host/db",
        )
        self.assertEqual(
            database._normalize_database_url("postgresql://user:pass@host/db"),
            "postgresql+psycopg://user:pass@host/db",
        )
        self.assertEqual(
            database._normalize_database_url("postgresql+pg8000://user:pass@host/db"),
            "postgresql+pg8000://user:pass@host/db",
        )

    def test_stale_localhost_db_public_url_does_not_override_render_url(self):
        with self.TestSession() as db:
            db.add(Config(key="PUBLIC_BASE_URL", value="http://localhost:8000"))
            db.commit()

        with (
            patch.object(publisher, "SessionLocal", self.TestSession),
            patch.object(app_module, "SessionLocal", self.TestSession),
            patch.object(publisher.settings, "PUBLIC_BASE_URL", "https://insta-app.onrender.com"),
            patch.object(app_module.settings, "PUBLIC_BASE_URL", "https://insta-app.onrender.com"),
        ):
            cfg = publisher._get_config()
            api_cfg = asyncio.run(app_module.get_config())

        self.assertEqual(cfg["PUBLIC_BASE_URL"], "https://insta-app.onrender.com")
        self.assertEqual(api_cfg["PUBLIC_BASE_URL"], "https://insta-app.onrender.com")

    def test_save_config_preserves_secret_when_masked_or_blank(self):
        real_token = "IGAA_REAL_SECRET_TOKEN_123456"
        with (
            patch.object(app_module, "SessionLocal", self.TestSession),
            patch.object(publisher, "SessionLocal", self.TestSession),
        ):
            asyncio.run(app_module.save_config(_make_json_request({"IG_ACCESS_TOKEN": real_token})))
            masked = asyncio.run(app_module.get_config())["IG_ACCESS_TOKEN"]
            self.assertIn("...", masked)

            asyncio.run(app_module.save_config(_make_json_request({"IG_ACCESS_TOKEN": masked})))
            asyncio.run(app_module.save_config(_make_json_request({"IG_ACCESS_TOKEN": ""})))
            cfg = publisher._get_config()

        self.assertEqual(cfg["IG_ACCESS_TOKEN"], real_token)

    def test_create_container_rejects_localhost_and_honors_api_version(self):
        video = self.root / "clip.mp4"
        thumb = self.root / "clip.jpg"
        video.write_bytes(b"video")
        thumb.write_bytes(b"thumb")

        with patch.object(
            publisher,
            "_get_config",
            return_value={
                "IG_USER_ID": "123",
                "IG_ACCESS_TOKEN": "tok",
                "IG_API_VERSION": "v20.0",
                "PUBLIC_BASE_URL": "http://localhost:8000",
            },
        ):
            with self.assertRaises(RuntimeError) as ctx:
                publisher.create_container(str(video), "caption", str(thumb))
            self.assertIn("not publicly reachable", str(ctx.exception))

        mock_resp = MagicMock(status_code=200, text='{"id":"c1"}')
        mock_resp.json.return_value = {"id": "c1"}
        with (
            patch.object(
                publisher,
                "_get_config",
                return_value={
                    "IG_USER_ID": "123",
                    "IG_ACCESS_TOKEN": "tok",
                    "IG_API_VERSION": "v20.0",
                    "PUBLIC_BASE_URL": "https://insta-app.onrender.com",
                },
            ),
            patch.object(publisher.settings, "PROCESSED_DIR", self.root / "processed"),
            patch.object(publisher.settings, "THUMBNAIL_DIR", self.root / "thumbnails"),
            patch.object(publisher.requests, "post", return_value=mock_resp) as post_mock,
        ):
            cid = publisher.create_container(str(video), "caption", str(thumb))

        self.assertEqual(cid, "c1")
        self.assertTrue(post_mock.call_args[0][0].startswith("https://graph.instagram.com/v20.0/123/media"))

    def test_scheduler_restores_ephemeral_files_from_storage_and_cleans_up(self):
        missing_video = self.root / "uploads" / "extracted" / "batch" / "reel3.mp4"
        missing_thumb = self.root / "thumbnails" / "1" / "thumbnail.jpg"
        processed_dir = self.root / "processed" / "1"
        processed_dir.mkdir(parents=True, exist_ok=True)
        (processed_dir / "frame.jpg").write_bytes(b"frame")

        with self.TestSession() as db:
            reel = Reel(
                filename="reel3.mp4",
                original_path=str(missing_video),
                thumbnail_path=str(missing_thumb),
                processed_path=str(processed_dir),
                original_storage_key="uploads/batch/1_reel3.mp4",
                thumbnail_storage_key="thumbnails/1/thumbnail.jpg",
                caption="Hello",
                hashtags=["#reels"],
                status=JobStatus.SCHEDULED,
                scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
            db.add(reel)
            db.commit()
            reel_id = reel.id

        def fake_ensure_local(local_path, storage_key, fallback_dir=None):
            target = Path(local_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"restored-" + storage_key.encode("utf-8"))
            return str(target)

        deleted_keys = []

        def fake_publish(video_path, caption, thumbnail_path=None):
            self.assertTrue(Path(video_path).is_file())
            self.assertTrue(Path(thumbnail_path).is_file())
            self.assertEqual(caption, "Hello\n\n#reels")
            return {"id": "ig_999"}

        with (
            patch.object(sched_mod, "SessionLocal", self.TestSession),
            patch.object(sched_mod.storage, "ensure_local_file", side_effect=fake_ensure_local),
            patch.object(sched_mod.ig_publisher, "publish_reel", side_effect=fake_publish),
            patch.object(publisher.settings, "UPLOAD_DIR", self.root / "uploads"),
            patch.object(publisher.settings, "PROCESSED_DIR", self.root / "processed"),
            patch.object(publisher.settings, "THUMBNAIL_DIR", self.root / "thumbnails"),
            patch.object(storage, "delete_objects", side_effect=lambda keys: deleted_keys.extend(keys)),
        ):
            sched_mod._process_due_reels()

        with self.TestSession() as db:
            reel = db.query(Reel).filter(Reel.id == reel_id).first()
            self.assertEqual(reel.status, JobStatus.PUBLISHED)
            self.assertEqual(reel.instagram_media_id, "ig_999")

        self.assertFalse(missing_video.exists())
        self.assertFalse(missing_thumb.exists())
        self.assertFalse(processed_dir.exists())
        self.assertEqual(
            deleted_keys,
            ["uploads/batch/1_reel3.mp4", "thumbnails/1/thumbnail.jpg"],
        )

    def test_publish_now_marks_failed_cleanly_when_file_missing(self):
        with self.TestSession() as db:
            reel = Reel(
                filename="missing.mp4",
                original_path=str(self.root / "missing.mp4"),
                thumbnail_path=str(self.root / "missing.jpg"),
                status=JobStatus.READY,
                hashtags=[],
            )
            db.add(reel)
            db.commit()
            reel_id = reel.id

        with (
            patch.object(app_module, "SessionLocal", self.TestSession),
            patch.object(app_module.sched_mod, "SessionLocal", self.TestSession),
            patch.object(
                publisher,
                "_get_config",
                return_value={
                    "IG_USER_ID": "123",
                    "IG_ACCESS_TOKEN": "tok",
                    "IG_API_VERSION": "v20.0",
                    "PUBLIC_BASE_URL": "https://insta-app.onrender.com",
                },
            ),
        ):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(app_module.publish_now(reel_id))
            self.assertEqual(ctx.exception.status_code, 500)
            self.assertIn("File not found", ctx.exception.detail)

            with self.assertRaises(HTTPException) as second_ctx:
                asyncio.run(app_module.publish_now(reel_id))
            self.assertEqual(second_ctx.exception.status_code, 400)

        with self.TestSession() as db:
            reel = db.query(Reel).filter(Reel.id == reel_id).first()
            self.assertEqual(reel.status, JobStatus.FAILED)
            self.assertIn("File not found", reel.error)

    def test_recover_stale_jobs_resets_interrupted_rows(self):
        with self.TestSession() as db:
            r1 = Reel(filename="a.mp4", original_path="a.mp4", status=JobStatus.RUNNING, hashtags=[])
            r2 = Reel(
                filename="b.mp4",
                original_path="b.mp4",
                status=JobStatus.PUBLISHING,
                scheduled_at=datetime.now(timezone.utc),
                hashtags=[],
            )
            r3 = Reel(filename="c.mp4", original_path="c.mp4", status=JobStatus.PUBLISHING, hashtags=[])
            db.add_all([r1, r2, r3])
            db.commit()
            ids = (r1.id, r2.id, r3.id)

        with patch.object(sched_mod, "SessionLocal", self.TestSession):
            pending_ids = sched_mod.recover_stale_jobs(stale_after_seconds=-60)

        self.assertEqual(pending_ids, [ids[0]])
        with self.TestSession() as db:
            self.assertEqual(db.query(Reel).filter(Reel.id == ids[0]).first().status, JobStatus.PENDING)
            self.assertEqual(db.query(Reel).filter(Reel.id == ids[1]).first().status, JobStatus.SCHEDULED)
            self.assertEqual(db.query(Reel).filter(Reel.id == ids[2]).first().status, JobStatus.READY)

    def test_extract_frame_falls_back_to_zero_timestamp_for_short_clips(self):
        video = self.root / "short.mp4"
        video.write_bytes(b"video")
        output = self.root / "frame.jpg"

        calls = []

        def fake_run(cmd, capture_output=True, text=True):
            calls.append(cmd)
            ts = cmd[cmd.index("-ss") + 1]
            if ts == "00:00:00":
                output.write_bytes(b"jpeg-bytes")
            return MagicMock(returncode=0, stderr="")

        with (
            patch.object(processor, "_ffmpeg_executable", return_value="ffmpeg"),
            patch.object(processor.subprocess, "run", side_effect=fake_run),
        ):
            result = processor.extract_frame(video, output, "00:00:02")

        self.assertEqual(result, output)
        self.assertEqual(len(calls), 2)
        self.assertTrue(output.is_file())
