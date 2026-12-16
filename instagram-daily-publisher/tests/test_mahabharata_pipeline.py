import asyncio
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

    def update(self, cell_range, values):
        self.range_updates.append((cell_range, values))

    def batch_update(self, updates, value_input_option=None):
        self.range_updates.append((updates, value_input_option))

    def update_cell(self, row, column, value):
        self.cell_updates.append((row, column, value))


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
        with (
            patch.object(pipeline, "get_google_clients", return_value=(sheet, Mock())),
            patch.object(pipeline, "generate_story_plan") as generate,
        ):
            self.assertEqual(pipeline.main(), 0)
        generate.assert_not_called()

    def test_story_plan_requires_exactly_nine_nonempty_prompts(self):
        plan = sample_plan()
        plan["slide_prompts"][4] = " "
        with self.assertRaisesRegex(ValueError, "exactly 9"):
            pipeline.validate_story_plan(plan)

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
