import asyncio
import io
import tempfile
import zipfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from fastapi import BackgroundTasks, HTTPException, UploadFile
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend import app as app_module
from backend import database
from backend.instagram import publisher
from backend.models import Base, Config, JobStatus, Reel


class UploadAutomationTests(TestCase):
    def test_upload_extracts_only_videos_and_queues_processing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            engine = create_engine(f"sqlite:///{root / 'test.db'}")
            Base.metadata.create_all(engine)
            test_session = sessionmaker(bind=engine, expire_on_commit=False)

            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("reels/first.mp4", b"video data")
                archive.writestr("reels/second.mp4", b"second video data")
                archive.writestr("notes.txt", b"not a video")
            upload = UploadFile(
                filename="reels.zip",
                file=io.BytesIO(buffer.getvalue()),
            )
            background_tasks = BackgroundTasks()

            with (
                patch.object(app_module, "SessionLocal", test_session),
                patch.object(app_module.settings, "UPLOAD_DIR", root / "uploads"),
            ):
                result = asyncio.run(
                    app_module.upload_zip(background_tasks, upload)
                )

            self.assertEqual(result["count"], 2)
            self.assertEqual(result["processing"], 2)
            extracted = list((root / "uploads" / "extracted").rglob("*"))
            self.assertEqual(
                sorted(path.name for path in extracted if path.is_file()),
                ["first.mp4", "second.mp4"],
            )
            self.assertEqual(len(background_tasks.tasks), 2)
            self.assertIs(background_tasks.tasks[0].func, app_module._process_single_reel)
            self.assertEqual(background_tasks.tasks[0].args, (result["jobs"][0]["id"],))
            self.assertFalse(list((root / "uploads").glob("*.zip")))
            thumbnail_texts = []

            def extract_frame(video_path, output_path, timestamp):
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"frame")
                return output_path

            def generate_thumbnail(frame_path, text, output_path, settings=None):
                thumbnail_texts.append(text)
                thumbnail = Path(output_path)
                thumbnail.parent.mkdir(parents=True, exist_ok=True)
                thumbnail.write_bytes(b"thumbnail")
                return str(thumbnail)

            with (
                patch.object(app_module, "SessionLocal", test_session),
                patch.object(app_module.sched_mod, "SessionLocal", test_session),
                patch.object(app_module.settings, "PROCESSED_DIR", root / "processed"),
                patch.object(app_module.settings, "THUMBNAIL_DIR", root / "thumbnails"),
                patch.object(app_module, "extract_frame", side_effect=extract_frame),
                patch.object(app_module, "generate_thumbnail", side_effect=generate_thumbnail),
            ):
                for task in background_tasks.tasks:
                    asyncio.run(task.func(*task.args))

            with test_session() as db:
                reels = db.query(Reel).order_by(Reel.id).all()
                self.assertEqual([reel.status for reel in reels], [JobStatus.SCHEDULED] * 2)
                self.assertTrue(all(Path(reel.thumbnail_path).is_file() for reel in reels))
                self.assertEqual(len({reel.thumbnail_path for reel in reels}), 2)
            self.assertEqual(len(set(thumbnail_texts)), 2)
            engine.dispose()

    def test_upload_rejects_traversal_video_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("../outside.mp4", b"video data")
            upload = UploadFile(
                filename="reels.zip",
                file=io.BytesIO(buffer.getvalue()),
            )

            with patch.object(app_module.settings, "UPLOAD_DIR", root / "uploads"):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(app_module.upload_zip(BackgroundTasks(), upload))

            self.assertEqual(raised.exception.status_code, 400)
            self.assertFalse((root / "outside.mp4").exists())
            self.assertFalse(list((root / "uploads" / "extracted").iterdir()))


class PublishedAssetTests(TestCase):
    def test_thumbnail_urls_are_distinct_and_published_assets_are_removed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            upload_root = root / "uploads"
            extracted = upload_root / "extracted" / "batch"
            thumbnail_root = root / "thumbnails"
            public_video_root = root / "processed"
            video = extracted / "reel.mp4"
            thumbnail_one = thumbnail_root / "1" / "thumbnail.jpg"
            thumbnail_two = thumbnail_root / "2" / "thumbnail.jpg"
            for path, content in (
                (video, b"video"),
                (thumbnail_one, b"thumb one"),
                (thumbnail_two, b"thumb two"),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)

            with (
                patch.object(publisher.settings, "UPLOAD_DIR", upload_root),
                patch.object(publisher.settings, "THUMBNAIL_DIR", thumbnail_root),
                patch.object(publisher.settings, "PROCESSED_DIR", public_video_root),
                patch.object(
                    publisher,
                    "_get_config",
                    return_value={"PUBLIC_BASE_URL": "https://example.test"},
                ),
            ):
                url_one = publisher.get_thumbnail_url(str(thumbnail_one))
                url_two = publisher.get_thumbnail_url(str(thumbnail_two))
                video_url = publisher.get_video_url(str(video))
                public_thumbnail_one = thumbnail_root / url_one.rsplit("/", 1)[1]
                public_thumbnail_two = thumbnail_root / url_two.rsplit("/", 1)[1]
                public_video = public_video_root / video_url.rsplit("/", 1)[1]

                self.assertNotEqual(url_one, url_two)
                self.assertEqual(public_thumbnail_one.read_bytes(), b"thumb one")
                self.assertEqual(public_thumbnail_two.read_bytes(), b"thumb two")

                publisher.cleanup_published_files(str(video), str(thumbnail_one))

            self.assertFalse(video.exists())
            self.assertFalse(thumbnail_one.exists())
            self.assertFalse(public_thumbnail_one.exists())
            self.assertTrue(thumbnail_two.exists())
            self.assertFalse(public_video.exists())


class DatabasePersistenceTests(TestCase):
    def test_init_db_preserves_existing_rows(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            engine = create_engine(f"sqlite:///{Path(temp_dir) / 'app.db'}")
            Base.metadata.create_all(engine)
            with engine.begin() as connection:
                connection.execute(
                    Config.__table__.insert().values(key="keep", value="yes")
                )

            with patch.object(database, "engine", engine):
                database.init_db()

            with engine.connect() as connection:
                value = connection.execute(
                    select(Config.value).where(Config.key == "keep")
                ).scalar_one()
            self.assertEqual(value, "yes")
            engine.dispose()
