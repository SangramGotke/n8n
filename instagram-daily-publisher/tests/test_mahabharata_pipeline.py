import asyncio
import hashlib
import json
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from scripts import mahabharata_pipeline as pipeline


class FakeSheet:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.range_updates = []
        self.cell_updates = []

    def get_all_values(self):
        return self.rows

    def row_values(self, row_number):
        return self.rows[row_number - 1]

    def update(self, values=None, range_name=None):
        self.range_updates.append((range_name, values))
        if ":" in range_name:
            start, end = range_name.split(":")
            row_number = int("".join(character for character in start if character.isdigit()))
            start_column = "".join(character for character in start if character.isalpha())
            end_column = "".join(character for character in end if character.isalpha())
            first = pipeline._column_index(start_column)
            last = pipeline._column_index(end_column)
            for offset, value in enumerate(values[0]):
                self._set_cell(row_number, first + offset, value)

    def batch_update(self, updates, value_input_option=None):
        self.range_updates.append((updates, value_input_option))
        for update in updates:
            column = "".join(
                character
                for character in update["range"]
                if character.isalpha()
            )
            row_number = int(
                "".join(
                    character
                    for character in update["range"]
                    if character.isdigit()
                )
            )
            self._set_cell(
                row_number,
                pipeline._column_index(column),
                update["values"][0][0],
            )

    def update_cell(self, row, column, value):
        self.cell_updates.append((row, column, value))
        self._set_cell(row, column - 1, value)

    def _set_cell(self, row_number, column_index, value):
        while len(self.rows) < row_number:
            self.rows.append([])
        row = self.rows[row_number - 1]
        while len(row) <= column_index:
            row.append("")
        row[column_index] = str(value)


def sample_story(story_format="REEL"):
    return {
        "row_idx": 2,
        "story_id": "story-1",
        "title": "Dharma in the Sabha",
        "source_ref": "Mahabharata, Sabha Parva",
        "beats": "A difficult choice tests the meaning of dharma.",
        "format": story_format,
        "taken_at": "2026-12-16 12:00:00 IST",
        "created_at": "",
    }


def sample_plan():
    return {
        "narration_script": "A reverent narration.",
        "slide_prompts": [f"Panel {index}" for index in range(9)],
        "instagram_caption": "A lesson in dharma. #Mahabharata",
    }


def sheet_headers():
    return [
        "Story ID",
        "Title",
        "Authentic Source & Reference",
        "Story Summary / Key Beats",
        "Format",
        "Status",
        "Taken At",
        "Created At",
        "Posted At",
        "Drive Folder URL",
        "Voice Engine Used",
        "Instagram Post URL",
        "generation_status",
        "media_status",
        "cloudinary_status",
        "instagram_status",
        "finalize_status",
        "workflow_run_url",
        "last_error",
    ]


def _story_for_stage(story_format):
    story = sample_story(story_format)
    story["created_at"] = "2026-12-16 13:00:00 IST"
    return story


def _sheet_row_for_run(story, run_url):
    row = [
        story["story_id"],
        story["title"],
        story["source_ref"],
        story["beats"],
        story["format"],
        "CREATED",
        story["taken_at"],
        story["created_at"],
        "",
        "https://drive.example/story",
        "",
        "",
        "SUCCEEDED",
        "",
        "",
        "",
        "",
        run_url,
        "",
    ]
    return row


class MahabharataPipelineTests(unittest.TestCase):
    def test_claims_first_trimmed_case_insensitive_pending_row(self):
        sheet = FakeSheet(
            [
                ["Story ID", "Title", "Source", "Beats", "Format", "Status"],
                ["older", "Already ready", "source", "beats", "REEL", "READY"],
                ["story-2", "Second story", "source", "beats", "CAROUSEL", " pending "],
                ["story-3", "Later story", "source", "beats", "BOTH", "PENDING"],
            ]
        )

        story = pipeline.claim_next_pending_row(sheet)

        self.assertEqual(story["story_id"], "story-2")
        self.assertEqual(story["row_idx"], 3)
        self.assertEqual(sheet.range_updates[0][0], "F3:G3")
        self.assertEqual(sheet.range_updates[0][1][0][0], "TAKEN")
        self.assertTrue(sheet.range_updates[0][1][0][1])

    def test_no_pending_row_exits_successfully_without_starting_generation(self):
        sheet = FakeSheet(
            [
                ["Story ID", "Title", "Source", "Beats", "Format", "Status"],
                ["story-1", "Already taken", "source", "beats", "REEL", "TAKEN"],
            ]
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            with (
                patch.dict(os.environ, {"PIPELINE_DATA_DIR": temp_dir}),
                patch.object(pipeline, "get_google_clients", return_value=(sheet, Mock())),
                patch.object(pipeline, "generate_story_plan") as generate,
            ):
                self.assertEqual(pipeline.main("generate"), 0)
                manifest = json.loads((Path(temp_dir) / "manifest.json").read_text())
            generate.assert_not_called()
        self.assertFalse(manifest["story_found"])

    def test_trace_columns_are_validated_before_claiming_a_row(self):
        sheet = FakeSheet(
            [
                ["Story ID", "Title", "Source", "Beats", "Format", "Status"],
                ["story-1", "Story", "source", "beats", "REEL", "PENDING"],
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "generation_status"):
            pipeline.claim_next_pending_row(sheet, require_trace_headers=True)

        self.assertEqual(sheet.range_updates, [])

    def test_generate_stage_records_claim_drive_and_artifact_trace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            row = [
                "story-1",
                "Dharma in the Sabha",
                "Mahabharata, Sabha Parva",
                "A choice tests dharma.",
                "CAROUSEL",
                "PENDING",
                "",
                "",
            ]
            sheet = FakeSheet([sheet_headers(), row])
            drive = Mock()

            def create_slides(prompts, output_dir):
                output_dir = Path(output_dir)
                output_dir.mkdir(parents=True, exist_ok=True)
                files = []
                for index in range(9):
                    image_path = output_dir / f"slide_{index + 1:02d}.jpg"
                    image_path.write_bytes(f"slide-{index}".encode())
                    files.append(str(image_path))
                return files

            with (
                patch.dict(
                    os.environ,
                    {
                        "PIPELINE_DATA_DIR": temp_dir,
                        "GITHUB_REPOSITORY": "SangramGotke/n8n",
                        "GITHUB_RUN_ID": "789",
                    },
                ),
                patch.object(pipeline, "get_google_clients", return_value=(sheet, drive)),
                patch.object(pipeline, "generate_story_plan", return_value=sample_plan()),
                patch.object(pipeline, "generate_comic_slides", side_effect=create_slides),
                patch.object(
                    pipeline,
                    "upload_assets_to_drive",
                    return_value="https://drive.example/story",
                ) as upload_assets,
            ):
                self.assertEqual(pipeline.run_generate_stage(), 0)
                self.assertEqual(pipeline.run_generate_stage(), 0)
                self.assertEqual(sheet.range_updates[0][0], "F2:G2")
                self.assertEqual(
                    sum(cell_range == "F2:G2" for cell_range, _ in sheet.range_updates),
                    1,
                )
                self.assertEqual(upload_assets.call_count, 2)
                writes = [
                    update
                    for updates, _ in sheet.range_updates[1:]
                    for update in updates
                ]
                generated_values = {
                    update["range"]: update["values"][0][0]
                    for update in writes
                }
                self.assertEqual(generated_values["F2"], "CREATED")
                self.assertEqual(generated_values["M2"], "SUCCEEDED")
                self.assertEqual(generated_values["J2"], "https://drive.example/story")
                manifest = pipeline.load_pipeline_manifest()
                self.assertEqual(len(manifest["artifacts"]["slides"]), 9)
                self.assertTrue(
                    all(
                        len(record["sha256"]) == 64
                        for record in manifest["artifacts"]["slides"]
                    )
                )
                report = json.loads(
                    (Path(temp_dir) / "reports" / "generate.json").read_text()
                )
                self.assertEqual(report["status"], "SUCCEEDED")
                self.assertEqual(report["outputs"]["slide_count"], 9)

    def test_artifact_checksum_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {"PIPELINE_DATA_DIR": temp_dir},
        ):
            artifact = Path(temp_dir) / "slide.jpg"
            artifact.write_bytes(b"original")
            record = pipeline._artifact_record(artifact)
            artifact.write_bytes(b"tampered")

            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                pipeline._resolve_artifact(record)

    def test_media_stage_skips_audio_for_carousel_and_records_checkpoint(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                "PIPELINE_DATA_DIR": temp_dir,
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "789",
            },
        ):
            row = ["story-1", "Title", "Source", "Beats", "CAROUSEL", "CREATED"]
            row.extend([""] * (len(sheet_headers()) - len(row)))
            row[17] = "https://github.com/SangramGotke/n8n/actions/runs/789"
            sheet = FakeSheet([sheet_headers(), row])
            slides_dir = Path(temp_dir) / "slides"
            slides_dir.mkdir()
            slides = []
            for index in range(9):
                image_path = slides_dir / f"slide_{index + 1:02d}.jpg"
                image_path.write_bytes(f"slide-{index}".encode())
                slides.append(pipeline._artifact_record(image_path))
            manifest = {
                "schema_version": pipeline.MANIFEST_VERSION,
                "story_found": True,
                "story": _story_for_stage("CAROUSEL"),
                "story_plan": sample_plan(),
                "stages": {"generate": "SUCCEEDED"},
                "artifacts": {"slides": slides},
                "published_urls": [],
            }
            pipeline.save_pipeline_manifest(manifest)

            with (
                patch.object(pipeline, "get_google_clients", return_value=(sheet, Mock())),
                patch.object(pipeline, "generate_voiceover") as voiceover,
            ):
                self.assertEqual(pipeline.run_existing_stage("media"), 0)
                updated_manifest = pipeline.load_pipeline_manifest()

            voiceover.assert_not_called()
            self.assertEqual(sheet.rows[1][10], "N/A (Carousel Only)")
            self.assertEqual(sheet.rows[1][13], "SKIPPED")
            self.assertEqual(updated_manifest["stages"]["media"], "SKIPPED")
            report = json.loads(
                (Path(temp_dir) / "reports" / "media.json").read_text()
            )
            self.assertEqual(report["outputs"]["video_created"], False)

    def test_media_failure_marks_sheet_and_keeps_created_timestamp(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                "PIPELINE_DATA_DIR": temp_dir,
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "789",
            },
        ):
            story = _story_for_stage("REEL")
            row = _sheet_row_for_run(
                story,
                "https://github.com/SangramGotke/n8n/actions/runs/789",
            )
            sheet = FakeSheet([sheet_headers(), row])
            slides_dir = Path(temp_dir) / "slides"
            slides_dir.mkdir()
            slides = []
            for index in range(9):
                image_path = slides_dir / f"slide_{index + 1:02d}.jpg"
                image_path.write_bytes(f"slide-{index}".encode())
                slides.append(pipeline._artifact_record(image_path))
            manifest = {
                "schema_version": pipeline.MANIFEST_VERSION,
                "story_found": True,
                "story": story,
                "story_plan": sample_plan(),
                "stages": {"generate": "SUCCEEDED"},
                "artifacts": {"slides": slides},
                "published_urls": [],
            }
            pipeline.save_pipeline_manifest(manifest)

            with (
                patch.object(pipeline, "get_google_clients", return_value=(sheet, Mock())),
                patch.object(
                    pipeline,
                    "generate_voiceover",
                    side_effect=RuntimeError("simulated TTS error"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated TTS error"):
                    pipeline.run_existing_stage("media")

            self.assertTrue(sheet.rows[1][5].startswith("FAILED:"))
            self.assertEqual(sheet.rows[1][7], story["created_at"])
            self.assertEqual(sheet.rows[1][13], "FAILED")
            self.assertEqual(sheet.rows[1][18], "simulated TTS error")

    def test_finalize_marks_posted_only_after_required_permalinks_exist(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                "PIPELINE_DATA_DIR": temp_dir,
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "789",
            },
        ):
            story = _story_for_stage("BOTH")
            run_url = "https://github.com/SangramGotke/n8n/actions/runs/789"
            sheet = FakeSheet([sheet_headers(), _sheet_row_for_run(story, run_url)])
            manifest = {
                "schema_version": pipeline.MANIFEST_VERSION,
                "story_found": True,
                "story": story,
                "voice_engine": "edge-tts",
                "stages": {"generate": "SUCCEEDED", "publish": "SUCCEEDED"},
                "artifacts": {},
                "published_urls": [
                    "https://instagram.example/reel",
                    "https://instagram.example/carousel",
                ],
            }
            pipeline.save_pipeline_manifest(manifest)
            with (
                patch.object(pipeline, "get_google_clients", return_value=(sheet, Mock())),
            ):
                self.assertEqual(pipeline.run_existing_stage("finalize"), 0)

            self.assertEqual(sheet.rows[1][5], "POSTED")
            self.assertTrue(sheet.rows[1][8])
            self.assertEqual(sheet.rows[1][10], "edge-tts")
            self.assertEqual(
                sheet.rows[1][11],
                "https://instagram.example/reel | https://instagram.example/carousel",
            )
            self.assertEqual(sheet.rows[1][16], "SUCCEEDED")

    def test_finalize_failure_does_not_mark_story_posted_without_permalink(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                "PIPELINE_DATA_DIR": temp_dir,
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "789",
            },
        ):
            story = _story_for_stage("REEL")
            run_url = "https://github.com/SangramGotke/n8n/actions/runs/789"
            sheet = FakeSheet([sheet_headers(), _sheet_row_for_run(story, run_url)])
            manifest = {
                "schema_version": pipeline.MANIFEST_VERSION,
                "story_found": True,
                "story": story,
                "stages": {"generate": "SUCCEEDED", "publish": "SUCCEEDED"},
                "artifacts": {},
                "published_urls": [],
            }
            pipeline.save_pipeline_manifest(manifest)
            with patch.object(
                pipeline,
                "get_google_clients",
                return_value=(sheet, Mock()),
            ):
                with self.assertRaisesRegex(RuntimeError, "permalink"):
                    pipeline.run_existing_stage("finalize")

            self.assertNotEqual(sheet.rows[1][5], "POSTED")
            self.assertEqual(sheet.rows[1][16], "FAILED")

    def test_interrupted_publish_rerun_is_blocked_for_duplicate_safety(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                "PIPELINE_DATA_DIR": temp_dir,
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "789",
            },
        ):
            story = _story_for_stage("REEL")
            run_url = "https://github.com/SangramGotke/n8n/actions/runs/789"
            row = _sheet_row_for_run(story, run_url)
            row[15] = "RUNNING"
            sheet = FakeSheet([sheet_headers(), row])
            manifest = {
                "schema_version": pipeline.MANIFEST_VERSION,
                "story_found": True,
                "story": story,
                "story_plan": sample_plan(),
                "cloudinary": {"video_url": "https://cloud.example/video.mp4"},
                "stages": {"publish": "RUNNING"},
                "artifacts": {},
                "published_urls": [],
            }
            pipeline.save_pipeline_manifest(manifest)
            with (
                patch.object(pipeline, "get_google_clients", return_value=(sheet, Mock())),
                patch.object(pipeline, "publish_reel") as publish,
            ):
                with self.assertRaisesRegex(RuntimeError, "blocked for safety"):
                    pipeline.run_existing_stage("publish")

            publish.assert_not_called()
            self.assertEqual(sheet.rows[1][15], "NEEDS_REVIEW")
            self.assertTrue(sheet.rows[1][5].startswith("FAILED:"))

    def test_completed_publish_restores_permalinks_from_sheet_for_finalize_retry(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                "PIPELINE_DATA_DIR": temp_dir,
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "789",
            },
        ):
            story = _story_for_stage("BOTH")
            run_url = "https://github.com/SangramGotke/n8n/actions/runs/789"
            row = _sheet_row_for_run(story, run_url)
            row[11] = "https://instagram.example/reel | https://instagram.example/carousel"
            row[15] = "SUCCEEDED"
            sheet = FakeSheet([sheet_headers(), row])
            manifest = {
                "schema_version": pipeline.MANIFEST_VERSION,
                "story_found": True,
                "story": story,
                "stages": {"publish": "SUCCEEDED"},
                "artifacts": {},
                "published_urls": [],
            }
            pipeline.save_pipeline_manifest(manifest)
            with patch.object(
                pipeline,
                "get_google_clients",
                return_value=(sheet, Mock()),
            ):
                self.assertEqual(pipeline.run_existing_stage("publish"), 0)

            self.assertEqual(
                pipeline.load_pipeline_manifest()["published_urls"],
                [
                    "https://instagram.example/reel",
                    "https://instagram.example/carousel",
                ],
            )

    def test_reconcile_marks_first_failed_job_in_sheet(self):
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ,
            {
                "PIPELINE_DATA_DIR": temp_dir,
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "789",
            },
        ):
            story = _story_for_stage("REEL")
            run_url = "https://github.com/SangramGotke/n8n/actions/runs/789"
            sheet = FakeSheet([sheet_headers(), _sheet_row_for_run(story, run_url)])
            with patch.object(
                pipeline,
                "get_google_clients",
                return_value=(sheet, Mock()),
            ):
                self.assertEqual(
                    pipeline.run_reconcile_stage(
                        {
                            "generate": "success",
                            "media": "failure",
                            "cloudinary": "skipped",
                            "publish": "skipped",
                        },
                        story_found=True,
                    ),
                    0,
                )

            self.assertEqual(sheet.rows[1][13], "FAILED")
            self.assertIn("media job ended", sheet.rows[1][18])

    def test_story_plan_requires_exactly_nine_nonempty_prompts(self):
        plan = sample_plan()
        plan["slide_prompts"][4] = " "
        with self.assertRaisesRegex(ValueError, "exactly 9"):
            pipeline.validate_story_plan(plan)

    def test_story_plan_uses_current_stable_gemini_text_model(self):
        client = Mock()
        client.models.generate_content.return_value = SimpleNamespace(
            text=json.dumps(sample_plan())
        )

        self.assertEqual(
            pipeline.generate_story_plan(sample_story(), client=client),
            sample_plan(),
        )
        self.assertEqual(
            client.models.generate_content.call_args.kwargs["model"],
            "gemini-3.8-flash",
        )

    def test_elevenlabs_success_keeps_audio_for_reel_assembly(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            audio_path = Path(temp_dir) / "voice.mp3"
            response = Mock(status_code=200, content=b"valid-audio")
            with (
                patch.dict(os.environ, {"ELEVENLABS_API_KEY": "test-key"}),
                patch.object(pipeline.requests, "post", return_value=response),
                patch.object(pipeline, "_probe_media_duration", return_value=42.0),
            ):
                duration, engine = pipeline.generate_voiceover(
                    "Narration",
                    audio_path,
                    Path(temp_dir) / "voice.srt",
                )

            self.assertEqual((duration, engine), (42.0, "ElevenLabs"))
            self.assertEqual(audio_path.read_bytes(), b"valid-audio")

    def test_elevenlabs_rate_limit_falls_back_to_edge_tts(self):
        async def fake_edge_tts(script_text, mp3_path, srt_path):
            Path(mp3_path).write_bytes(b"edge-audio")

        with tempfile.TemporaryDirectory() as temp_dir:
            audio_path = Path(temp_dir) / "voice.mp3"
            response = Mock(status_code=429, content=b"")
            with (
                patch.dict(os.environ, {"ELEVENLABS_API_KEY": "test-key"}),
                patch.object(pipeline.requests, "post", return_value=response),
                patch.object(
                    pipeline,
                    "_save_edge_tts_with_retries",
                    side_effect=fake_edge_tts,
                ) as edge_tts,
                patch.object(pipeline, "_probe_media_duration", return_value=51.0),
            ):
                duration, engine = pipeline.generate_voiceover(
                    "Narration",
                    audio_path,
                    Path(temp_dir) / "voice.srt",
                )

            edge_tts.assert_called_once()
            self.assertEqual((duration, engine), (51.0, "edge-tts"))
            self.assertEqual(audio_path.read_bytes(), b"edge-audio")

    def test_missing_elevenlabs_key_uses_edge_tts(self):
        async def fake_edge_tts(script_text, mp3_path, srt_path):
            Path(mp3_path).write_bytes(b"edge-audio")

        with tempfile.TemporaryDirectory() as temp_dir:
            audio_path = Path(temp_dir) / "voice.mp3"
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(pipeline.requests, "post") as elevenlabs,
                patch.object(
                    pipeline,
                    "_save_edge_tts_with_retries",
                    side_effect=fake_edge_tts,
                ),
                patch.object(pipeline, "_probe_media_duration", return_value=51.0),
            ):
                duration, engine = pipeline.generate_voiceover(
                    "Narration",
                    audio_path,
                    Path(temp_dir) / "voice.srt",
                )

        elevenlabs.assert_not_called()
        self.assertEqual((duration, engine), (51.0, "edge-tts"))

    def test_edge_tts_retries_transient_failures_three_times(self):
        communicator = SimpleNamespace(save=AsyncMock(side_effect=RuntimeError("busy")))
        edge_module = SimpleNamespace(
            Communicate=Mock(return_value=communicator),
        )
        with (
            patch.dict(sys.modules, {"edge_tts": edge_module}),
            patch.object(pipeline.asyncio, "sleep", new=AsyncMock()),
            tempfile.TemporaryDirectory() as temp_dir,
        ):
            with self.assertRaisesRegex(RuntimeError, "failed after 3 attempts"):
                asyncio.run(
                    pipeline._save_edge_tts_with_retries(
                        "Narration",
                        Path(temp_dir) / "voice.mp3",
                        Path(temp_dir) / "voice.srt",
                    )
                )

        self.assertEqual(communicator.save.await_count, 3)

    def _patch_successful_pipeline(self):
        plan = sample_plan()
        slide_paths = [f"slide-{index}.jpg" for index in range(9)]
        mocks = [
            patch.object(pipeline, "generate_story_plan", return_value=plan),
            patch.object(pipeline, "generate_comic_slides", return_value=slide_paths),
            patch.object(
                pipeline,
                "upload_assets_to_drive",
                return_value="https://drive.example/folder",
            ),
            patch.object(pipeline, "generate_voiceover", return_value=(60, "edge-tts")),
            patch.object(pipeline, "render_reel_mp4"),
            patch.object(pipeline, "publish_reel", return_value="https://ig.example/reel"),
            patch.object(
                pipeline,
                "publish_carousel",
                return_value="https://ig.example/carousel",
            ),
            patch.object(pipeline, "configure_cloudinary", return_value=Mock(
                upload=Mock(return_value={"secure_url": "https://cloud.example/video"})
            )),
        ]
        started = [mock.start() for mock in mocks]
        self.addCleanup(lambda: [mock.stop() for mock in reversed(mocks)])
        return started

    def test_success_records_created_posted_voice_and_both_permalinks(self):
        sheet = FakeSheet()
        self._patch_successful_pipeline()

        pipeline.process_claimed_story(sheet, Mock(), sample_story("BOTH"))

        updates = [
            update
            for entry in sheet.range_updates
            if isinstance(entry[0], list)
            for update in entry[0]
        ]
        written_values = {
            entry["range"]: entry["values"][0][0]
            for entry in updates
        }
        self.assertEqual(written_values["F2"], "POSTED")
        self.assertTrue(written_values["H2"])
        self.assertEqual(written_values["J2"], "https://drive.example/folder")
        self.assertEqual(written_values["I2"] != "", True)
        self.assertEqual(written_values["K2"], "edge-tts")
        self.assertEqual(
            written_values["L2"],
            "https://ig.example/reel | https://ig.example/carousel",
        )

    def test_failure_after_reel_keeps_permalink_and_marks_only_status_failed(self):
        sheet = FakeSheet()
        self._patch_successful_pipeline()
        with patch.object(
            pipeline,
            "publish_carousel",
            side_effect=RuntimeError("simulated carousel failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "FAILED: simulated carousel failure"):
                pipeline.process_claimed_story(sheet, Mock(), sample_story("BOTH"))

        self.assertIn(
            (
                [
                    {"range": "L2", "values": [["https://ig.example/reel"]]}
                ],
                "RAW",
            ),
            sheet.range_updates,
        )
        self.assertEqual(sheet.cell_updates[0][0:2], (2, 6))
        self.assertIn("FAILED: simulated carousel failure", sheet.cell_updates[0][2])
        self.assertFalse(
            any(
                "I2" in update.get("range", "")
                for entry in sheet.range_updates
                if isinstance(entry[0], list)
                for update in entry[0]
            )
        )

    def test_story_format_validation_marks_claimed_row_failed(self):
        for story_format in ("UNKNOWN", ""):
            with self.subTest(story_format=story_format):
                sheet = FakeSheet()
                story = sample_story(story_format)

                with self.assertRaisesRegex(RuntimeError, "Format in column E"):
                    pipeline.process_claimed_story(sheet, Mock(), story)

                self.assertEqual(sheet.cell_updates[0][0:2], (2, 6))
                self.assertTrue(sheet.cell_updates[0][2].startswith("FAILED:"))
                self.assertEqual(sheet.range_updates, [])

    def test_reel_container_must_finish_before_media_publish(self):
        order = []

        def fake_graph_request(method, url, **kwargs):
            order.append("create-container")
            return {"id": "container-1"}

        def fake_wait(container_id):
            order.append(f"wait-{container_id}")

        def fake_publish(container_id):
            order.append(f"publish-{container_id}")
            return "https://ig.example/reel"

        with (
            patch.dict(
                os.environ,
                {
                    "META_GRAPH_API_VERSION": "v27.0",
                    "INSTAGRAM_USER_ID": "user-1",
                    "INSTAGRAM_ACCESS_TOKEN": "token",
                },
            ),
            patch.object(pipeline, "graph_request", side_effect=fake_graph_request),
            patch.object(pipeline, "wait_for_container", side_effect=fake_wait),
            patch.object(pipeline, "_publish_container", side_effect=fake_publish),
        ):
            result = pipeline.publish_reel("https://cdn.example/reel.mp4", "caption")

        self.assertEqual(result, "https://ig.example/reel")
        self.assertEqual(
            order,
            ["create-container", "wait-container-1", "publish-container-1"],
        )

    def test_reel_timeout_does_not_publish_container(self):
        with (
            patch.dict(
                os.environ,
                {
                    "META_GRAPH_API_VERSION": "v27.0",
                    "INSTAGRAM_USER_ID": "user-1",
                    "INSTAGRAM_ACCESS_TOKEN": "token",
                },
            ),
            patch.object(
                pipeline,
                "graph_request",
                return_value={"id": "container-1"},
            ),
            patch.object(
                pipeline,
                "wait_for_container",
                side_effect=TimeoutError("container did not finish"),
            ),
            patch.object(pipeline, "_publish_container") as publish,
        ):
            with self.assertRaisesRegex(TimeoutError, "did not finish"):
                pipeline.publish_reel("https://cdn.example/reel.mp4", "caption")

        publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
