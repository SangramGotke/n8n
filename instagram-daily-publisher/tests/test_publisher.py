import hashlib
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image
from requests.exceptions import Timeout

from scripts.publish_instagram import (
    Cloudinary,
    Instagram,
    JobDiagnostics,
    asset_folder_for,
    build_caption,
    build_folder_map,
    column_letter,
    compress_image,
    load_pipeline_manifest,
    main,
    meta_graph_api_version,
    parse_public_ids,
    prepare_pipeline,
    process_post,
    public_id_for,
    publish_pipeline,
    request_with_retry,
    resolve_pipeline_artifact_path,
    sheet_row_is_eligible,
    stage_post,
    target_post_id_from_environment,
    update_pipeline_stage,
    upload_pipeline,
    validate_images,
    validate_prepared_artifacts,
    validate_post_id,
)


class FakeGoogle:
    def __init__(self, children=None):
        self.updates = []
        self.children = children or {}
        self.downloaded = []

    def update_row(self, headers, sheet_row, updates):
        self.updates.append(updates.copy())

    def list_children(self, folder_id):
        return self.children.get(folder_id, [])

    def download_drive_file(self, file_id):
        self.downloaded.append(file_id)
        return file_id.encode()


class FakeCloudinary:
    def __init__(self, fail_filename=None):
        self.deleted = []
        self.uploaded = []
        self.moved = []
        self.fail_filename = fail_filename

    def upload(self, content, filename, public_id, asset_folder):
        if filename == self.fail_filename:
            raise RuntimeError("simulated Cloudinary outage")
        self.uploaded.append((content, filename, public_id, asset_folder))
        return public_id

    def move_to_asset_folder(self, public_id, asset_folder):
        self.moved.append((public_id, asset_folder))

    def delivery_url(self, public_id):
        return f"https://cloudinary.example/{public_id}.jpg"

    def delete(self, public_id):
        self.deleted.append(public_id)


class FakeInstagram:
    def __init__(self, fail_publish=False):
        self.fail_publish = fail_publish

    def create_carousel_item(self, image_url):
        return image_url.rsplit("/", 1)[-1]

    def wait_until_ready(self, container_id):
        pass

    def create_carousel(self, children, caption):
        self.children = children
        self.caption = caption
        return "carousel-container"

    def publish(self, container_id):
        if self.fail_publish:
            raise TimeoutError("publish request timed out")
        return "published-media"


class PublisherHelpersTests(unittest.TestCase):
    def test_compress_image_resizes_and_flattens_transparency(self):
        source = BytesIO()
        image = Image.new("RGBA", (2880, 1440), (0, 0, 0, 0))
        image.putpixel((1440, 720), (255, 0, 0, 255))
        image.save(source, format="PNG")

        compressed = compress_image(source.getvalue(), "transparent.png")

        with Image.open(BytesIO(compressed)) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.size, (1440, 720))
            self.assertTrue(result.info.get("progressive"))
            self.assertGreater(result.convert("RGB").getpixel((0, 0))[0], 240)

    def test_request_with_retry_retries_transient_server_errors(self):
        unavailable = Mock(status_code=503)
        success = Mock(status_code=200)
        send = Mock(side_effect=[unavailable, success])

        with patch("scripts.publish_instagram.time.sleep"):
            response = request_with_retry(send, "test API request")

        self.assertIs(response, success)
        self.assertEqual(send.call_count, 2)

    def test_request_with_retry_caps_retries_and_obeys_retry_after(self):
        unavailable = Mock(status_code=429, headers={"Retry-After": "60"})
        success = Mock(status_code=200)
        send = Mock(side_effect=[unavailable, success])

        with (
            patch("scripts.publish_instagram.time.sleep") as sleep,
            patch("scripts.publish_instagram.random.uniform", return_value=0),
        ):
            response = request_with_retry(send, "test rate-limited request")

        self.assertIs(response, success)
        self.assertEqual(send.call_count, 2)
        sleep.assert_called_once_with(30)

    def test_request_with_retry_stops_after_timeout_attempt_limit(self):
        send = Mock(side_effect=Timeout("simulated network timeout"))
        with (
            patch("scripts.publish_instagram.time.sleep"),
            patch("scripts.publish_instagram.random.uniform", return_value=0),
        ):
            with self.assertRaisesRegex(Timeout, "simulated network timeout"):
                request_with_retry(send, "test timeout", max_attempts=3)

        self.assertEqual(send.call_count, 3)

    def test_request_with_retry_does_not_start_or_backoff_past_deadline(self):
        send = Mock(return_value=Mock(status_code=503, headers={}))
        with patch("scripts.publish_instagram.time.monotonic", return_value=10):
            with self.assertRaisesRegex(TimeoutError, "request deadline"):
                request_with_retry(send, "expired request", deadline=9)
        send.assert_not_called()

        send = Mock(return_value=Mock(status_code=503, headers={}))
        clock = [0.0]
        with (
            patch(
                "scripts.publish_instagram.time.monotonic",
                side_effect=lambda: clock[0],
            ),
            patch("scripts.publish_instagram.random.uniform", return_value=0),
            patch(
                "scripts.publish_instagram.time.sleep",
                side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay),
            ) as sleep,
        ):
            with self.assertRaisesRegex(TimeoutError, "before retry"):
                request_with_retry(send, "bounded retry", deadline=1)
        send.assert_called_once()
        sleep.assert_not_called()

    def test_job_diagnostics_redact_secrets_and_write_action_summary(self):
        with tempfile.TemporaryDirectory() as data_dir:
            summary_path = Path(data_dir) / "summary.md"
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GITHUB_STEP_SUMMARY": str(summary_path),
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "INSTAGRAM_ACCESS_TOKEN": "private-token-value",
                "CLOUDINARY_API_SECRET": "private-cloudinary-secret",
            }
            output = StringIO()
            with (
                patch.dict(os.environ, environment, clear=True),
                redirect_stdout(output),
            ):
                diagnostics = JobDiagnostics("upload", "prod")
                diagnostics.record(
                    "cloudinary_upload_confirmed",
                    post_id="123",
                    public_id="ig-posts/123/image-a",
                    api_secret="private-cloudinary-secret",
                    asset_folder="instagram/123 - confidential caption text",
                )
                diagnostics.set_outputs(uploaded_posts=1, image_count=2)
                diagnostics.finish(
                    "failed",
                    RuntimeError(
                        "Instagram token private-token-value rejected"
                    ),
                )

            report_path = Path(data_dir) / "reports" / "upload.json"
            report_text = report_path.read_text(encoding="utf-8")
            summary_text = summary_path.read_text(encoding="utf-8")
            log_text = output.getvalue()
            self.assertIn("ig-posts/123/image-a", report_text)
            self.assertIn("cloudinary_upload_confirmed", report_text)
            for content in (report_text, summary_text, log_text):
                self.assertNotIn("private-token-value", content)
                self.assertNotIn("private-cloudinary-secret", content)
                self.assertNotIn("confidential caption text", content)
            self.assertEqual(json.loads(report_text)["status"], "failed")
            self.assertIn("Events recorded:", summary_text)
            self.assertIn("[REDACTED]", log_text)

    def test_main_persists_failure_details_when_stage_raises(self):
        with tempfile.TemporaryDirectory() as data_dir:
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GITHUB_STEP_SUMMARY": str(Path(data_dir) / "summary.md"),
            }
            with (
                patch.dict(os.environ, environment, clear=True),
                patch(
                    "scripts.publish_instagram.prepare_pipeline",
                    side_effect=RuntimeError("simulated preparation failure"),
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "simulated preparation failure"
                ):
                    main("prod", "prepare")

            report = json.loads(
                (Path(data_dir) / "reports" / "prepare.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(report["status"], "failed")
            self.assertEqual(
                report["error"]["message"], "simulated preparation failure"
            )
            self.assertEqual(report["events"][-1]["event"], "job_finished")

    def test_missing_handoff_manifest_still_creates_upload_report(self):
        with tempfile.TemporaryDirectory() as data_dir:
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GITHUB_STEP_SUMMARY": str(Path(data_dir) / "summary.md"),
            }
            with patch.dict(os.environ, environment, clear=True):
                with self.assertRaises(FileNotFoundError):
                    main("prod", "upload")

            report = json.loads(
                (Path(data_dir) / "reports" / "upload.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(report["status"], "failed")
            self.assertIn("manifest.json", report["error"]["message"])

    def test_build_caption_formats_hashtags(self):
        self.assertEqual(
            build_caption("A caption", "#one, two"),
            "A caption\n\n#one #two",
        )

    def test_build_caption_rejects_more_than_30_hashtags(self):
        hashtags = " ".join(f"tag{index}" for index in range(31))
        with self.assertRaisesRegex(ValueError, "30 hashtags"):
            build_caption("Caption", hashtags)

    def test_build_caption_counts_hashtags_already_in_caption(self):
        caption = " ".join(f"#caption{index}" for index in range(30))
        with self.assertRaisesRegex(ValueError, "30 hashtags"):
            build_caption(caption, "extra")

    def test_public_ids_and_sheet_columns_are_stable(self):
        self.assertEqual(public_id_for("123", "drive_file"), "ig-posts/123/drive_file")
        self.assertEqual(column_letter(27), "AA")
        self.assertEqual(parse_public_ids('["first","second"]'), ["first", "second"])

    def test_cloudinary_signature_matches_official_reference_vector(self):
        cloudinary = Cloudinary("cloud", "key", "abcd")
        self.assertEqual(
            cloudinary._signature({"timestamp": "1315060510"}),
            "a21ad0f63beb4de2e5575204b79ab90bffb02c10",
        )

    def test_cloudinary_upload_uses_basic_auth_without_manual_signature(self):
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {"public_id": "ig-posts/123/image-id"}
        with patch("requests.post", return_value=response) as post:
            cloudinary = Cloudinary("cloud", "key", "secret")
            public_id = cloudinary.upload(
                b"image-bytes",
                "image.jpg",
                "ig-posts/123/image-id",
                "instagram/123 - Caption",
            )

        self.assertEqual(public_id, "ig-posts/123/image-id")
        _, kwargs = post.call_args
        self.assertEqual(kwargs["auth"], ("key", "secret"))
        self.assertEqual(
            kwargs["data"],
            {
                "public_id": "ig-posts/123/image-id",
                "asset_folder": "instagram/123 - Caption",
                "overwrite": "true",
                "unique_filename": "false",
            },
        )
        self.assertNotIn("signature", kwargs["data"])
        self.assertNotIn("timestamp", kwargs["data"])

    def test_cloudinary_move_uses_explicit_with_signed_asset_folder(self):
        response = Mock(ok=True, status_code=200)
        with (
            patch("requests.post", return_value=response) as post,
            patch("scripts.publish_instagram.time.time", return_value=1234567890),
        ):
            cloudinary = Cloudinary("cloud", "key", "secret")
            cloudinary.move_to_asset_folder(
                "ig-posts/123/image-id",
                "instagram/123 - Caption",
            )

        args, kwargs = post.call_args
        self.assertEqual(
            args[0],
            "https://api.cloudinary.com/v1_1/cloud/image/explicit",
        )
        self.assertEqual(kwargs["data"]["public_id"], "ig-posts/123/image-id")
        self.assertEqual(kwargs["data"]["type"], "upload")
        self.assertEqual(kwargs["data"]["asset_folder"], "instagram/123 - Caption")
        self.assertEqual(kwargs["data"]["api_key"], "key")
        self.assertEqual(kwargs["data"]["timestamp"], "1234567890")
        self.assertEqual(
            kwargs["data"]["signature"],
            cloudinary._signature(
                {
                    "public_id": "ig-posts/123/image-id",
                    "type": "upload",
                    "asset_folder": "instagram/123 - Caption",
                    "timestamp": "1234567890",
                }
            ),
        )

    def test_cloudinary_delivery_url_checks_public_jpeg_response(self):
        response = Mock(
            ok=True,
            status_code=200,
            headers={"Content-Type": "image/jpeg; charset=binary"},
        )
        response.iter_content.return_value = iter([b"\xff\xd8\xff"])
        with patch("requests.get", return_value=response) as get:
            Cloudinary("cloud", "key", "secret").verify_delivery_url(
                "ig-posts/123/image-id"
            )

        get.assert_called_once_with(
            "https://res.cloudinary.com/cloud/image/upload/"
            "f_jpg/ig-posts/123/image-id.jpg",
            stream=True,
            timeout=(15, 60),
        )
        response.close.assert_called_once()

    def test_expired_instagram_token_error_names_required_secret(self):
        response = Mock(ok=False, status_code=401)
        response.json.return_value = {
            "error": {"code": 190, "error_subcode": 463}
        }
        session = Mock()
        session.request.return_value = response
        with patch("requests.Session", return_value=session):
            instagram = Instagram("user-id", "expired-token", "v27.0")

        with self.assertRaisesRegex(
            RuntimeError,
            "OAuthException code 190, subcode 463.*INSTAGRAM_ACCESS_TOKEN",
        ):
            instagram.create_carousel_item("https://cloudinary.example/image.jpg")

    def test_instagram_post_is_not_replayed_after_ambiguous_server_error(self):
        response = Mock(ok=False, status_code=503)
        response.json.return_value = {"error": {"message": "temporary failure"}}
        session = Mock()
        session.request.return_value = response
        with patch("requests.Session", return_value=session):
            instagram = Instagram("user-id", "token", "v27.0")

        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            instagram.create_carousel_item("https://cloudinary.example/image.jpg")

        self.assertEqual(session.request.call_count, 1)

    def test_instagram_container_polls_are_recorded(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(
                os.environ,
                {"PIPELINE_DATA_DIR": data_dir},
                clear=True,
            ):
                diagnostics = JobDiagnostics("publish", "prod")
                instagram = Instagram.__new__(Instagram)
                instagram.diagnostics = diagnostics
                instagram._request = Mock(
                    return_value={
                        "status_code": "FINISHED",
                        "status": "Media is ready",
                    }
                )

                instagram.wait_until_ready("child-container")

                poll_events = [
                    event
                    for event in diagnostics.report["events"]
                    if event["event"] == "instagram_container_status"
                ]
                self.assertEqual(len(poll_events), 1)
                self.assertEqual(
                    poll_events[0]["container_id"], "child-container"
                )
                self.assertEqual(poll_events[0]["status_code"], "FINISHED")

    def test_instagram_container_poll_deadline_bounds_the_final_wait(self):
        clock = [0.0]
        instagram = Instagram.__new__(Instagram)

        def delayed_processing(*args, **kwargs):
            clock[0] = 179.0
            return {"status_code": "IN_PROGRESS", "status": "Still processing"}

        instagram._request = Mock(side_effect=delayed_processing)
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(
                os.environ,
                {"PIPELINE_DATA_DIR": data_dir},
                clear=True,
            ):
                diagnostics = JobDiagnostics("publish", "prod")
                instagram.diagnostics = diagnostics
                with (
                    patch(
                        "scripts.publish_instagram.time.monotonic",
                        side_effect=lambda: clock[0],
                    ),
                    patch(
                        "scripts.publish_instagram.time.sleep",
                        side_effect=lambda delay: clock.__setitem__(
                            0, clock[0] + delay
                        ),
                    ) as sleep,
                ):
                    with self.assertRaisesRegex(
                        TimeoutError, "not ready within 180 seconds"
                    ) as error:
                        instagram.wait_until_ready("slow-container")
                    diagnostics.finish("failed", error.exception)

                sleep.assert_called_once_with(1)
                self.assertEqual(
                    instagram._request.call_args.kwargs["deadline"],
                    180,
                )
                timeout_events = [
                    event
                    for event in diagnostics.report["events"]
                    if event["event"] == "instagram_container_status_timeout"
                ]
                self.assertEqual(timeout_events[0]["last_status"], "IN_PROGRESS")

    def test_instagram_status_request_timeout_uses_remaining_deadline(self):
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {"status_code": "FINISHED"}
        session = Mock()
        session.request.return_value = response
        with patch("requests.Session", return_value=session):
            instagram = Instagram("user-id", "token", "v27.0")

        with patch("scripts.publish_instagram.time.monotonic", return_value=100):
            result = instagram._request(
                "GET",
                "container-id",
                "Check container",
                deadline=120,
            )

        self.assertEqual(result["status_code"], "FINISHED")
        timeout = session.request.call_args.kwargs["timeout"]
        self.assertEqual(len(timeout), 2)
        self.assertGreater(timeout[0], 0)
        self.assertGreater(timeout[1], 0)
        self.assertLessEqual(sum(timeout), 20)

    def test_asset_folder_uses_post_id_and_sanitized_caption_first_line(self):
        self.assertEqual(
            asset_folder_for(
                {
                    "post_id": "123",
                    "caption": "#Breaking News: Today/Weather?\nSecond line",
                }
            ),
            "instagram/123 - Breaking-News-Today-Weather",
        )
        self.assertEqual(
            asset_folder_for({"post_id": "123", "caption": "🔥\nBody"}),
            "instagram/123 - post-123",
        )

    def test_post_id_must_be_numeric(self):
        with self.assertRaisesRegex(ValueError, "Invalid post_id"):
            validate_post_id("../outside")
        self.assertEqual(validate_post_id("00123"), "00123")

    def test_targeted_dispatch_accepts_only_matching_ready_or_dispatched_rows(self):
        with patch.dict(os.environ, {"TARGET_POST_ID": " 123 "}, clear=True):
            target_post_id = target_post_id_from_environment()
            self.assertEqual(target_post_id, "123")
            self.assertTrue(
                sheet_row_is_eligible(
                    {"post_id": "123", "status": "DISPATCHED"},
                    target_post_id,
                )
            )
            self.assertTrue(
                sheet_row_is_eligible(
                    {"post_id": "123", "status": "ready"},
                    target_post_id,
                )
            )
            self.assertFalse(
                sheet_row_is_eligible(
                    {"post_id": "124", "status": "READY"},
                    target_post_id,
                )
            )
            self.assertFalse(
                sheet_row_is_eligible(
                    {"post_id": "123", "status": "POSTED"},
                    target_post_id,
                )
            )

        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(target_post_id_from_environment())
            self.assertTrue(
                sheet_row_is_eligible(
                    {"post_id": "124", "status": "READY"}
                )
            )
            self.assertFalse(
                sheet_row_is_eligible(
                    {"post_id": "123", "status": "DISPATCHED"}
                )
            )

    def test_targeted_post_id_must_be_numeric(self):
        with patch.dict(os.environ, {"TARGET_POST_ID": "../outside"}, clear=True):
            with self.assertRaisesRegex(ValueError, "Invalid post_id"):
                target_post_id_from_environment()

    def test_pipeline_stage_checkpoint_records_status_and_workflow_reference(self):
        google = Mock()
        row = {"_sheet_row": 6}
        with patch.dict(
            os.environ,
            {
                "GITHUB_REPOSITORY": "SangramGotke/n8n",
                "GITHUB_RUN_ID": "123456",
                "GITHUB_SERVER_URL": "https://github.com",
            },
            clear=True,
        ):
            update_pipeline_stage(
                google, ["prepare_status", "workflow_run_url"], row, "prepare",
                "SUCCEEDED",
            )

        updates = google.update_row.call_args.args[2]
        self.assertEqual(updates["prepare_status"], "SUCCEEDED")
        self.assertEqual(
            updates["workflow_run_url"],
            "https://github.com/SangramGotke/n8n/actions/runs/123456",
        )
        self.assertEqual(row["prepare_status"], "SUCCEEDED")

    def test_prepare_pipeline_fails_clearly_for_ineligible_target(self):
        with tempfile.TemporaryDirectory() as data_dir:
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "TARGET_POST_ID": "123",
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Prompts",
            }
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
            ):
                google_class.return_value.read_sheet_rows.return_value = (
                    ["post_id", "status"],
                    [{"post_id": "123", "status": "NEEDS_REVIEW", "_sheet_row": 2}],
                )
                with self.assertRaisesRegex(
                    ValueError, "Target post 123 is not eligible.*NEEDS_REVIEW"
                ):
                    prepare_pipeline()
                google_class.return_value.list_children.assert_not_called()

    def test_prepare_empty_queue_does_not_index_unrelated_drive_folders(self):
        with tempfile.TemporaryDirectory() as data_dir:
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Prompts",
            }
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
            ):
                google_class.return_value.read_sheet_rows.return_value = (
                    ["post_id", "status"],
                    [{"post_id": "8", "status": "DISPATCHED", "_sheet_row": 2}],
                )
                prepare_pipeline()
                google_class.return_value.list_children.assert_not_called()

    def test_drive_folder_map_uses_leading_numeric_post_id(self):
        matching = {
            "id": "folder-id",
            "name": "123 - Election Update",
            "mimeType": "application/vnd.google-apps.folder",
        }
        unrelated = {
            "id": "archive-id",
            "name": "Archive",
            "mimeType": "application/vnd.google-apps.folder",
        }
        self.assertEqual(build_folder_map([matching, unrelated]), {"123": matching})

    def test_drive_folder_map_rejects_duplicate_post_ids(self):
        folders = [
            {
                "id": "first",
                "name": "123 - Election Update",
                "mimeType": "application/vnd.google-apps.folder",
            },
            {
                "id": "second",
                "name": "123 - Follow-up",
                "mimeType": "application/vnd.google-apps.folder",
            },
        ]
        with self.assertRaisesRegex(ValueError, "Multiple Drive subfolders"):
            build_folder_map(folders)

    def test_drive_folder_map_ignores_duplicates_for_unselected_posts(self):
        folders = [
            {
                "id": "selected",
                "name": "123 - Selected",
                "mimeType": "application/vnd.google-apps.folder",
            },
            {
                "id": "duplicate-a",
                "name": "8 - Old",
                "mimeType": "application/vnd.google-apps.folder",
            },
            {
                "id": "duplicate-b",
                "name": "8 - New",
                "mimeType": "application/vnd.google-apps.folder",
            },
        ]

        self.assertEqual(
            build_folder_map(folders, {"123"}),
            {"123": folders[0]},
        )

    def test_carousel_requires_two_through_ten_supported_images(self):
        files = [
            {"id": str(index), "name": f"{index:02}.png", "mimeType": "image/png"}
            for index in range(2)
        ]
        self.assertEqual(len(validate_images(files, "123")), 2)
        with self.assertRaisesRegex(ValueError, "2-10 images"):
            validate_images(files[:1], "123")
        with self.assertRaisesRegex(ValueError, "2-10 images"):
            validate_images(files * 6, "123")
        with self.assertRaisesRegex(ValueError, "Unsupported image type"):
            validate_images(
                files + [{"id": "gif", "name": "animated.gif", "mimeType": "image/gif"}],
                "123",
            )

    def test_assets_are_deleted_only_after_confirmed_publish(self):
        headers = [
            "status",
            "last_error",
            "cloudinary_public_ids",
            "ig_media_id",
            "cloudinary_status",
            "instagram_status",
            "workflow_run_url",
        ]
        images = [
            {"id": "one", "name": "01.png", "mimeType": "image/png"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        row = {
            "post_id": "123",
            "caption": "Caption",
            "hashtags": "#tag",
            "_sheet_row": 2,
            "status": "READY",
            "last_error": "",
            "cloudinary_public_ids": "",
        }
        google = FakeGoogle()
        cloudinary = FakeCloudinary()

        process_post(google, cloudinary, FakeInstagram(), headers, row, images)

        self.assertEqual(row["status"], "POSTED")
        self.assertEqual(row["ig_media_id"], "published-media")
        self.assertTrue(
            any(
                update.get("status") == "POSTED"
                and update.get("ig_media_id") == "published-media"
                for update in google.updates
            )
        )
        self.assertEqual(
            [
                update["cloudinary_status"]
                for update in google.updates
                if "cloudinary_status" in update
            ],
            ["RUNNING", "SUCCEEDED"],
        )
        self.assertEqual(
            [
                update.get("instagram_status")
                for update in google.updates
                if "instagram_status" in update
            ],
            ["RUNNING", "SUCCEEDED"],
        )
        self.assertEqual(len(cloudinary.deleted), 2)
        self.assertEqual(row["cloudinary_public_ids"], "")

        failed_row = {
            **row,
            "status": "READY",
            "last_error": "",
            "cloudinary_public_ids": "",
        }
        failed_cloudinary = FakeCloudinary()
        failed_google = FakeGoogle()
        with self.assertRaisesRegex(
            RuntimeError,
            "not confirmed published.*publish request timed out",
        ):
            process_post(
                failed_google,
                failed_cloudinary,
                FakeInstagram(fail_publish=True),
                headers,
                failed_row,
                images,
            )

        self.assertEqual(failed_row["status"], "NEEDS_REVIEW")
        self.assertEqual(len(failed_cloudinary.deleted), 0)
        self.assertTrue(failed_row["cloudinary_public_ids"])
        self.assertEqual(
            [
                update["cloudinary_status"]
                for update in failed_google.updates
                if "cloudinary_status" in update
            ],
            ["RUNNING", "SUCCEEDED"],
        )
        self.assertEqual(
            [
                update["instagram_status"]
                for update in failed_google.updates
                if "instagram_status" in update
            ],
            ["RUNNING", "FAILED"],
        )

    def test_dev_stages_cloudinary_assets_and_leaves_sheet_row_ready(self):
        images = [
            {"id": "one", "name": "01.jpg", "mimeType": "image/jpeg"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        headers = ["status", "last_error", "cloudinary_public_ids"]
        row = {
            "post_id": "123",
            "status": "READY",
            "caption": "Caption",
            "hashtags": "#tag",
            "cloudinary_public_ids": "",
            "_sheet_row": 2,
        }
        google = FakeGoogle()
        cloudinary = FakeCloudinary()

        stage_post(google, cloudinary, headers, row, images)

        self.assertEqual(row["status"], "READY")
        self.assertEqual(
            parse_public_ids(row["cloudinary_public_ids"]),
            [public_id_for("123", "one"), public_id_for("123", "two")],
        )
        self.assertEqual(len(cloudinary.uploaded), 2)
        self.assertEqual(google.downloaded, ["one", "two"])
        self.assertEqual(
            [
                next(iter(update))
                for update in google.updates
                if "cloudinary_public_ids" in update
            ],
            ["cloudinary_public_ids", "cloudinary_public_ids"],
        )

    def test_dev_resumes_partial_staging_without_reuploading_saved_assets(self):
        images = [
            {"id": "one", "name": "01.jpg", "mimeType": "image/jpeg"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        row = {
            "post_id": "123",
            "status": "READY",
            "caption": "Caption",
            "hashtags": "",
            "cloudinary_public_ids": json.dumps([public_id_for("123", "one")]),
            "_sheet_row": 2,
        }
        cloudinary = FakeCloudinary()

        stage_post(
            FakeGoogle(),
            cloudinary,
            ["status", "last_error", "cloudinary_public_ids"],
            row,
            images,
        )

        self.assertEqual(len(cloudinary.uploaded), 1)
        self.assertEqual(cloudinary.uploaded[0][2], public_id_for("123", "two"))
        self.assertEqual(
            cloudinary.moved,
            [(public_id_for("123", "one"), "instagram/123 - Caption")],
        )
        self.assertEqual(row["status"], "READY")

    def test_dev_failure_retains_saved_assets_and_ready_status(self):
        images = [
            {"id": "one", "name": "01.jpg", "mimeType": "image/jpeg"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        row = {
            "post_id": "123",
            "status": "READY",
            "caption": "Caption",
            "hashtags": "",
            "cloudinary_public_ids": "",
            "_sheet_row": 2,
        }

        with self.assertRaisesRegex(RuntimeError, "simulated Cloudinary outage"):
            stage_post(
                FakeGoogle(),
                FakeCloudinary(fail_filename="02.png"),
                ["status", "last_error", "cloudinary_public_ids"],
                row,
                images,
            )

        self.assertEqual(row["status"], "READY")
        self.assertEqual(
            parse_public_ids(row["cloudinary_public_ids"]),
            [public_id_for("123", "one")],
        )
        self.assertIn("simulated Cloudinary outage", row["last_error"])

    def test_prod_reuses_staged_assets_and_uploads_only_missing_images(self):
        images = [
            {"id": "one", "name": "01.jpg", "mimeType": "image/jpeg"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        headers = ["status", "last_error", "cloudinary_public_ids", "ig_media_id"]
        staged_id = public_id_for("123", "one")
        row = {
            "post_id": "123",
            "caption": "Caption",
            "hashtags": "",
            "_sheet_row": 2,
            "status": "READY",
            "last_error": "",
            "cloudinary_public_ids": json.dumps([staged_id]),
        }
        cloudinary = FakeCloudinary()
        instagram = FakeInstagram()

        process_post(FakeGoogle(), cloudinary, instagram, headers, row, images)

        self.assertEqual(len(cloudinary.uploaded), 1)
        self.assertEqual(cloudinary.uploaded[0][2], public_id_for("123", "two"))
        self.assertEqual(cloudinary.uploaded[0][3], "instagram/123 - Caption")
        self.assertEqual(cloudinary.moved, [(staged_id, "instagram/123 - Caption")])
        self.assertEqual(instagram.children[0], "one.jpg")
        self.assertEqual(row["status"], "POSTED")

    def test_stage_rejects_ids_that_do_not_match_current_drive_images(self):
        row = {
            "post_id": "123",
            "status": "READY",
            "caption": "Caption",
            "hashtags": "",
            "cloudinary_public_ids": json.dumps(["ig-posts/123/old-file"]),
            "_sheet_row": 2,
        }
        images = [
            {"id": "one", "name": "01.jpg", "mimeType": "image/jpeg"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        with self.assertRaisesRegex(ValueError, "do not match"):
            stage_post(
                FakeGoogle(),
                FakeCloudinary(),
                ["status", "last_error", "cloudinary_public_ids"],
                row,
                images,
            )

    def test_prepare_pipeline_compresses_images_and_writes_manifest(self):
        source = BytesIO()
        Image.new("RGB", (2880, 1440), "blue").save(source, format="PNG")
        row = {
            "post_id": "123",
            "status": "READY",
            "caption": "Caption",
            "hashtags": "#tag",
            "ig_media_id": "",
            "last_error": "",
            "cloudinary_public_ids": "",
            "_sheet_row": 2,
        }
        folder = {
            "id": "post-folder",
            "name": "123 - Topic",
            "mimeType": "application/vnd.google-apps.folder",
        }
        images = [
            {"id": "file-a", "name": "01.png", "mimeType": "image/png"},
            {"id": "file-b", "name": "02.png", "mimeType": "image/png"},
        ]
        environment = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
            "GOOGLE_DRIVE_PARENT_FOLDER_ID": "drive-parent",
            "GOOGLE_SHEET_ID": "sheet-id",
            "GOOGLE_SHEET_TAB": "Posts",
            "PIPELINE_DATA_DIR": tempfile.mkdtemp(),
        }
        try:
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
            ):
                google = google_class.return_value
                google.read_sheet_rows.return_value = (
                    [
                        "post_id",
                        "status",
                        "caption",
                        "hashtags",
                        "ig_media_id",
                        "last_error",
                        "cloudinary_public_ids",
                    ],
                    [row],
                )
                google.list_children.side_effect = [[folder], images]
                google.download_drive_file.return_value = source.getvalue()

                diagnostics = JobDiagnostics("prepare", "prod")
                prepare_pipeline(diagnostics)
                diagnostics.finish("succeeded")
                manifest = json.loads(
                    (
                        Path(environment["PIPELINE_DATA_DIR"])
                        / "manifest.json"
                    ).read_text(encoding="utf-8")
                )

            post = manifest["posts"][0]
            self.assertEqual(post["status"], "prepared")
            self.assertEqual(len(post["images"]), 2)
            report = json.loads(
                (
                    Path(environment["PIPELINE_DATA_DIR"])
                    / "reports"
                    / "prepare.json"
                ).read_text(encoding="utf-8")
            )
            compressed_events = [
                event
                for event in report["events"]
                if event["event"] == "image_compressed"
            ]
            self.assertEqual(len(compressed_events), 2)
            self.assertGreater(
                compressed_events[0]["source_bytes"],
                compressed_events[0]["compressed_bytes"],
            )
            self.assertEqual(report["outputs"]["prepared_posts"], 1)
            prepare_stage_updates = [
                call.args[2]["prepare_status"]
                for call in google.update_row.call_args_list
                if "prepare_status" in call.args[2]
            ]
            self.assertEqual(
                prepare_stage_updates,
                ["RUNNING", "SUCCEEDED"],
            )
            output_path = Path(environment["PIPELINE_DATA_DIR"]) / post["images"][0][
                "artifact_path"
            ]
            with Image.open(output_path) as compressed:
                self.assertEqual(compressed.size, (1440, 720))
                self.assertEqual(compressed.format, "JPEG")
        finally:
            import shutil

            shutil.rmtree(environment["PIPELINE_DATA_DIR"])

    def test_prepare_pipeline_writes_manifest_before_google_api_failure(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with (
                patch.dict(
                    os.environ,
                    {"PIPELINE_DATA_DIR": data_dir},
                    clear=True,
                ),
                patch(
                    "scripts.publish_instagram.google_from_environment",
                    side_effect=RuntimeError("simulated Google API setup failure"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated Google API"):
                    prepare_pipeline()

                self.assertEqual(
                    load_pipeline_manifest(), {"version": 2, "posts": []}
                )

    def test_pipeline_manifest_rejects_wrong_version_and_invalid_post_shape(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with patch.dict(
                os.environ,
                {"PIPELINE_DATA_DIR": data_dir},
                clear=True,
            ):
                manifest_path = Path(data_dir) / "manifest.json"
                for content in (
                    {"version": 1, "posts": []},
                    {"version": 2, "posts": [None]},
                    {"version": 2, "posts": [{"post_id": "123"}]},
                ):
                    with manifest_path.open("w", encoding="utf-8") as file:
                        json.dump(content, file)
                    with self.assertRaises(ValueError):
                        load_pipeline_manifest()

    def test_prepared_artifact_path_and_checksum_validation(self):
        with tempfile.TemporaryDirectory() as data_dir:
            image_data = b"prepared-image"
            image_path = Path(data_dir) / "images" / "post-123" / "image.jpg"
            image_path.parent.mkdir(parents=True)
            image_path.write_bytes(image_data)
            image = {
                "id": "drive-file",
                "artifact_path": "images/post-123/image.jpg",
                "compressed_bytes": len(image_data),
                "sha256": hashlib.sha256(image_data).hexdigest(),
            }
            with patch.dict(
                os.environ,
                {"PIPELINE_DATA_DIR": data_dir},
                clear=True,
            ):
                self.assertEqual(
                    validate_prepared_artifacts([image], "123")["drive-file"],
                    image_path.resolve(),
                )
                with self.assertRaisesRegex(ValueError, "escapes"):
                    resolve_pipeline_artifact_path(
                        os.path.join("..", "outside.jpg")
                    )
                with self.assertRaisesRegex(FileNotFoundError, "missing"):
                    resolve_pipeline_artifact_path("images/missing.jpg")

                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    validate_prepared_artifacts(
                        [{**image, "sha256": "0" * 64}], "123"
                    )
                with self.assertRaisesRegex(ValueError, "byte count"):
                    validate_prepared_artifacts(
                        [{**image, "compressed_bytes": len(image_data) + 1}],
                        "123",
                    )

    def test_upload_preflights_every_artifact_before_cloudinary_side_effects(self):
        image_bytes = b"first-compressed-image"
        image2_bytes = b"second-compressed-image"
        with tempfile.TemporaryDirectory() as data_dir:
            image_path = Path(data_dir) / "image-1.jpg"
            image_path.write_bytes(image_bytes)
            post = {
                "post_id": "123",
                "status": "prepared",
                "images": [
                    {
                        "id": "file-a",
                        "name": "01.jpg",
                        "mimeType": "image/jpeg",
                        "artifact_path": "image-1.jpg",
                        "compressed_bytes": len(image_bytes),
                        "sha256": hashlib.sha256(image_bytes).hexdigest(),
                    },
                    {
                        "id": "file-b",
                        "name": "02.jpg",
                        "mimeType": "image/jpeg",
                        "artifact_path": "image-2.jpg",
                        "compressed_bytes": len(image2_bytes),
                        "sha256": hashlib.sha256(image2_bytes).hexdigest(),
                    },
                ],
            }
            with (Path(data_dir) / "manifest.json").open("w", encoding="utf-8") as file:
                json.dump({"version": 2, "posts": [post]}, file)
            row = {
                "post_id": "123",
                "status": "READY",
                "caption": "Caption",
                "hashtags": "",
                "cloudinary_public_ids": "",
                "_sheet_row": 2,
            }
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Posts",
                "CLOUDINARY_CLOUD_NAME": "cloud",
                "CLOUDINARY_API_KEY": "key",
                "CLOUDINARY_API_SECRET": "secret",
            }
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
                patch("scripts.publish_instagram.Cloudinary") as cloudinary_class,
            ):
                google_class.return_value.read_sheet_rows.return_value = (
                    ["post_id", "status", "caption", "hashtags", "cloudinary_public_ids"],
                    [row],
                )
                diagnostics = JobDiagnostics("upload", "prod")
                with self.assertRaisesRegex(RuntimeError, "upload failed") as error:
                    upload_pipeline(diagnostics)
                diagnostics.finish("failed", error.exception)

            cloudinary_class.return_value.upload.assert_not_called()
            self.assertEqual(row["status"], "READY")
            report = json.loads(
                (Path(data_dir) / "reports" / "upload.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(report["outputs"]["failed_posts"], 1)
            self.assertEqual(report["outputs"]["image_count"], 0)
            self.assertTrue(
                any(
                    "image-2.jpg" in event.get("error", "")
                    for event in report["events"]
                )
            )

    def test_prepare_report_keeps_successes_and_partial_failure_details(self):
        source = BytesIO()
        Image.new("RGB", (20, 20), "purple").save(source, format="PNG")
        image_bytes = source.getvalue()
        rows = [
            {
                "post_id": post_id,
                "status": "READY",
                "caption": "Caption",
                "hashtags": "",
                "ig_media_id": "",
                "last_error": "",
                "cloudinary_public_ids": "",
                "_sheet_row": index + 2,
            }
            for index, post_id in enumerate(("123", "124"))
        ]
        folders = [
            {
                "id": f"folder-{row['post_id']}",
                "name": f"{row['post_id']} - Topic",
                "mimeType": "application/vnd.google-apps.folder",
            }
            for row in rows
        ]
        images = [
            [
                {"id": f"{post_id}-a", "name": "01.png", "mimeType": "image/png"},
                {"id": f"{post_id}-b", "name": "02.png", "mimeType": "image/png"},
            ]
            for post_id in ("123", "124")
        ]

        with tempfile.TemporaryDirectory() as data_dir:
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_DRIVE_PARENT_FOLDER_ID": "parent",
                "GOOGLE_SHEET_ID": "sheet",
                "GOOGLE_SHEET_TAB": "Posts",
            }
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
            ):
                google = google_class.return_value
                google.read_sheet_rows.return_value = ([], rows)
                google.list_children.side_effect = [folders, *images]
                google.download_drive_file.side_effect = [
                    image_bytes,
                    b"not-an-image",
                    image_bytes,
                    image_bytes,
                ]
                diagnostics = JobDiagnostics("prepare", "prod")
                try:
                    prepare_pipeline(diagnostics)
                except RuntimeError as error:
                    diagnostics.finish("failed", error)
                else:
                    self.fail("Expected one invalid image to fail preparation")

            manifest = json.loads(
                (Path(data_dir) / "manifest.json").read_text(encoding="utf-8")
            )
            report = json.loads(
                (Path(data_dir) / "reports" / "prepare.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                [post["status"] for post in manifest["posts"]],
                ["prepare_failed", "prepared"],
            )
            stage_statuses = {}
            for row in rows:
                stage_statuses[row["post_id"]] = [
                    call.args[2]["prepare_status"]
                    for call in google.update_row.call_args_list
                    if call.args[1] == row["_sheet_row"]
                    and "prepare_status" in call.args[2]
                ]
            self.assertEqual(
                stage_statuses,
                {
                    "123": ["RUNNING", "FAILED"],
                    "124": ["RUNNING", "SUCCEEDED"],
                },
            )
            self.assertEqual(report["outputs"]["prepared_posts"], 1)
            self.assertEqual(report["outputs"]["failed_posts"], 1)
            self.assertIn(
                "eligible_post_preparation_failed",
                [event["event"] for event in report["events"]],
            )
            self.assertEqual(report["status"], "failed")

    def test_prepare_to_cloudinary_artifact_handoff_round_trips_with_checksums(self):
        source = BytesIO()
        Image.new("RGB", (240, 160), "teal").save(source, format="PNG")
        image_bytes = source.getvalue()
        row = {
            "post_id": "123",
            "status": "DISPATCHED",
            "caption": "Caption",
            "hashtags": "#tag",
            "ig_media_id": "",
            "last_error": "",
            "cloudinary_public_ids": "",
            "_sheet_row": 2,
        }
        folder = {
            "id": "post-folder",
            "name": "123 - Topic",
            "mimeType": "application/vnd.google-apps.folder",
        }
        images = [
            {"id": "file-a", "name": "01.png", "mimeType": "image/png"},
            {"id": "file-b", "name": "02.png", "mimeType": "image/png"},
        ]
        environment = {
            "PIPELINE_DATA_DIR": "",
            "TARGET_POST_ID": "123",
            "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
            "GOOGLE_DRIVE_PARENT_FOLDER_ID": "parent",
            "GOOGLE_SHEET_ID": "sheet",
            "GOOGLE_SHEET_TAB": "Posts",
            "CLOUDINARY_CLOUD_NAME": "cloud",
            "CLOUDINARY_API_KEY": "key",
            "CLOUDINARY_API_SECRET": "secret",
        }
        expected_ids = [
            public_id_for("123", "file-a"),
            public_id_for("123", "file-b"),
        ]

        with tempfile.TemporaryDirectory() as data_dir:
            environment["PIPELINE_DATA_DIR"] = data_dir
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
                patch("scripts.publish_instagram.Cloudinary") as cloudinary_class,
            ):
                google = google_class.return_value
                google.read_sheet_rows.return_value = (
                    [
                        "post_id",
                        "status",
                        "caption",
                        "hashtags",
                        "ig_media_id",
                        "last_error",
                        "cloudinary_public_ids",
                    ],
                    [row],
                )
                google.list_children.side_effect = [[folder], images]
                google.download_drive_file.return_value = image_bytes
                cloudinary = cloudinary_class.return_value
                cloudinary.upload.side_effect = expected_ids
                cloudinary.last_upload_http_status = 200
                cloudinary.verify_delivery_url.return_value = {
                    "http_status": 200,
                    "content_type": "image/jpeg",
                    "jpeg_signature_bytes_read": 3,
                }

                prepare_diagnostics = JobDiagnostics("prepare", "prod")
                prepare_pipeline(prepare_diagnostics)
                prepare_diagnostics.finish("succeeded")

                handoff_manifest = load_pipeline_manifest()
                self.assertEqual(handoff_manifest["version"], 2)
                for image in handoff_manifest["posts"][0]["images"]:
                    artifact = resolve_pipeline_artifact_path(
                        image["artifact_path"]
                    )
                    self.assertEqual(artifact.stat().st_size, image["compressed_bytes"])

                upload_diagnostics = JobDiagnostics("upload", "prod")
                upload_pipeline(upload_diagnostics)
                upload_diagnostics.finish("succeeded")

            final_manifest = json.loads(
                (Path(data_dir) / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(final_manifest["posts"][0]["status"], "uploaded")
            self.assertEqual(final_manifest["posts"][0]["public_ids"], expected_ids)
            self.assertEqual(cloudinary.upload.call_count, 2)

    def test_upload_pipeline_records_ids_and_verifies_delivery_urls(self):
        with tempfile.TemporaryDirectory() as data_dir:
            image_path = Path(data_dir) / "image.jpg"
            image_path.write_bytes(b"compressed-jpeg")
            second_image_path = Path(data_dir) / "image-2.jpg"
            second_image_path.write_bytes(b"compressed-jpeg-2")
            post = {
                "post_id": "123",
                "status": "prepared",
                "images": [
                    {
                        "id": "file-a",
                        "name": "01.png",
                        "mimeType": "image/png",
                        "artifact_path": "image.jpg",
                        "compressed_bytes": len(b"compressed-jpeg"),
                        "sha256": hashlib.sha256(
                            b"compressed-jpeg"
                        ).hexdigest(),
                    },
                    {
                        "id": "file-b",
                        "name": "02.png",
                        "mimeType": "image/png",
                        "artifact_path": "image-2.jpg",
                        "compressed_bytes": len(b"compressed-jpeg-2"),
                        "sha256": hashlib.sha256(
                            b"compressed-jpeg-2"
                        ).hexdigest(),
                    },
                ],
            }
            manifest = {"version": 2, "posts": [post]}
            with (Path(data_dir) / "manifest.json").open("w", encoding="utf-8") as file:
                json.dump(manifest, file)
            row = {
                "post_id": "123",
                "status": "READY",
                "caption": "Caption",
                "hashtags": "#tag",
                "cloudinary_public_ids": "",
                "_sheet_row": 2,
            }
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Posts",
                "CLOUDINARY_CLOUD_NAME": "cloud",
                "CLOUDINARY_API_KEY": "key",
                "CLOUDINARY_API_SECRET": "secret",
            }
            expected_ids = [
                public_id_for("123", "file-a"),
                public_id_for("123", "file-b"),
            ]
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
                patch("scripts.publish_instagram.Cloudinary") as cloudinary_class,
            ):
                google = google_class.return_value
                google.read_sheet_rows.return_value = (
                    ["post_id", "status", "caption", "hashtags", "cloudinary_public_ids"],
                    [row],
                )
                cloudinary = cloudinary_class.return_value
                cloudinary.upload.side_effect = expected_ids
                cloudinary.last_upload_http_status = 200
                cloudinary.verify_delivery_url.return_value = {
                    "http_status": 200,
                    "content_type": "image/jpeg",
                    "jpeg_signature_bytes_read": 3,
                }

                diagnostics = JobDiagnostics("upload", "prod")
                upload_pipeline(diagnostics)
                diagnostics.finish("succeeded")
                output_manifest = load_pipeline_manifest()

            self.assertEqual(output_manifest["posts"][0]["status"], "uploaded")
            self.assertEqual(output_manifest["posts"][0]["public_ids"], expected_ids)
            upload_report = json.loads(
                (
                    Path(data_dir) / "reports" / "upload.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(upload_report["outputs"]["uploaded_posts"], 1)
            self.assertEqual(
                sum(
                    event["event"] == "cloudinary_delivery_verified"
                    for event in upload_report["events"]
                ),
                2,
            )
            self.assertEqual(
                cloudinary.verify_delivery_url.call_args_list,
                [unittest.mock.call(public_id) for public_id in expected_ids],
            )
            cloudinary_stage_updates = [
                call.args[2]["cloudinary_status"]
                for call in google.update_row.call_args_list
                if "cloudinary_status" in call.args[2]
            ]
            self.assertEqual(cloudinary_stage_updates, ["RUNNING", "SUCCEEDED"])
            self.assertEqual(
                json.loads(
                    next(
                        call.args[2]
                        for call in reversed(google.update_row.call_args_list)
                        if "cloudinary_public_ids" in call.args[2]
                    )["cloudinary_public_ids"]
                ),
                expected_ids,
            )

    def test_upload_pipeline_keeps_confirmed_ids_when_later_image_fails(self):
        with tempfile.TemporaryDirectory() as data_dir:
            for name in ("image.jpg", "image-2.jpg"):
                (Path(data_dir) / name).write_bytes(b"compressed-jpeg")
            post = {
                "post_id": "123",
                "status": "prepared",
                "images": [
                    {
                        "id": file_id,
                        "name": f"{index:02}.png",
                        "mimeType": "image/png",
                        "artifact_path": artifact_path,
                        "compressed_bytes": len(b"compressed-jpeg"),
                        "sha256": hashlib.sha256(
                            b"compressed-jpeg"
                        ).hexdigest(),
                    }
                    for index, (file_id, artifact_path) in enumerate(
                        (("file-a", "image.jpg"), ("file-b", "image-2.jpg")),
                        start=1,
                    )
                ],
            }
            with (Path(data_dir) / "manifest.json").open("w", encoding="utf-8") as file:
                json.dump({"version": 2, "posts": [post]}, file)
            row = {
                "post_id": "123",
                "status": "READY",
                "caption": "Caption",
                "hashtags": "",
                "cloudinary_public_ids": "",
                "_sheet_row": 2,
            }
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Posts",
                "CLOUDINARY_CLOUD_NAME": "cloud",
                "CLOUDINARY_API_KEY": "key",
                "CLOUDINARY_API_SECRET": "secret",
            }
            first_id = public_id_for("123", "file-a")
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
                patch("scripts.publish_instagram.Cloudinary") as cloudinary_class,
            ):
                google = google_class.return_value
                google.read_sheet_rows.return_value = (
                    ["post_id", "status", "caption", "hashtags", "cloudinary_public_ids"],
                    [row],
                )
                cloudinary = cloudinary_class.return_value
                cloudinary.upload.side_effect = [
                    first_id,
                    RuntimeError("simulated Cloudinary outage"),
                ]
                cloudinary.last_upload_http_status = 200
                cloudinary.verify_delivery_url.return_value = {
                    "http_status": 200,
                    "content_type": "image/jpeg",
                    "jpeg_signature_bytes_read": 3,
                }

                diagnostics = JobDiagnostics("upload", "prod")
                with self.assertRaisesRegex(RuntimeError, "upload failed") as error:
                    upload_pipeline(diagnostics)
                diagnostics.finish("failed", error.exception)
                output_manifest = load_pipeline_manifest()

            report = json.loads(
                (Path(data_dir) / "reports" / "upload.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                json.loads(
                    next(
                        call.args[2]
                        for call in google.update_row.call_args_list
                        if "cloudinary_public_ids" in call.args[2]
                    )["cloudinary_public_ids"]
                ),
                [first_id],
            )
            self.assertEqual(
                output_manifest["posts"][0]["status"],
                "upload_failed",
            )
            self.assertEqual(row["last_error"], "RuntimeError: simulated Cloudinary outage")
            self.assertEqual(
                [
                    call.args[2]["cloudinary_status"]
                    for call in google.update_row.call_args_list
                    if "cloudinary_status" in call.args[2]
                ],
                ["RUNNING", "FAILED"],
            )
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["outputs"]["failed_posts"], 1)
            self.assertEqual(report["outputs"]["image_count"], 1)
            self.assertIn(
                "cloudinary_post_upload_failed",
                [event["event"] for event in report["events"]],
            )

    def test_publish_pipeline_waits_and_uses_sheet_caption_and_hashtags(self):
        with tempfile.TemporaryDirectory() as data_dir:
            post = {
                "post_id": "123",
                "status": "uploaded",
                "images": [
                    {"id": "file-a", "name": "01.jpg", "mimeType": "image/jpeg"},
                    {"id": "file-b", "name": "02.jpg", "mimeType": "image/jpeg"},
                ],
            }
            with (Path(data_dir) / "manifest.json").open("w", encoding="utf-8") as file:
                json.dump({"version": 2, "posts": [post]}, file)
            row = {
                "post_id": "123",
                "status": "DISPATCHED",
                "caption": "Live sheet caption",
                "hashtags": "#live",
                "ig_media_id": "",
                "last_error": "",
                "cloudinary_public_ids": json.dumps(
                    [public_id_for("123", "file-a"), public_id_for("123", "file-b")]
                ),
                "_sheet_row": 2,
            }
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "TARGET_POST_ID": "123",
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Posts",
                "CLOUDINARY_CLOUD_NAME": "cloud",
                "CLOUDINARY_API_KEY": "key",
                "CLOUDINARY_API_SECRET": "secret",
                "INSTAGRAM_USER_ID": "ig-user",
                "INSTAGRAM_ACCESS_TOKEN": "token",
            }

            def mark_posted(*args, **kwargs):
                args[4]["status"] = "POSTED"
                args[4]["ig_media_id"] = "published-id"

            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
                patch("scripts.publish_instagram.Cloudinary"),
                patch("scripts.publish_instagram.Instagram"),
                patch(
                    "scripts.publish_instagram.process_post",
                    side_effect=mark_posted,
                ) as process_post_mock,
                patch("scripts.publish_instagram.time.sleep") as sleep,
            ):
                google = google_class.return_value
                google.read_sheet_rows.return_value = (
                    [
                        "post_id",
                        "status",
                        "caption",
                        "hashtags",
                        "ig_media_id",
                        "last_error",
                        "cloudinary_public_ids",
                    ],
                    [row],
                )

                diagnostics = JobDiagnostics("publish", "prod")
                publish_pipeline(diagnostics)
                diagnostics.finish("succeeded")
                output_manifest = load_pipeline_manifest()

            sleep.assert_called_once_with(7)
            self.assertEqual(process_post_mock.call_args.args[4]["caption"], "Live sheet caption")
            self.assertEqual(process_post_mock.call_args.args[4]["hashtags"], "#live")
            self.assertTrue(process_post_mock.call_args.kwargs["assets_in_target_folder"])
            self.assertEqual(output_manifest["posts"][0]["status"], "posted")
            self.assertEqual(
                output_manifest["posts"][0]["instagram_media_id"], "published-id"
            )
            publish_report = json.loads(
                (Path(data_dir) / "reports" / "publish.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                publish_report["outputs"]["instagram_media_ids"],
                [
                    {
                        "post_id": "123",
                        "instagram_media_id": "published-id",
                        "cleanup_status": "posted",
                    }
                ],
            )
            self.assertIn(
                "instagram_post_published",
                [event["event"] for event in publish_report["events"]],
            )

    def test_publish_pipeline_attempts_later_posts_after_one_post_fails(self):
        with tempfile.TemporaryDirectory() as data_dir:
            posts = [
                {"post_id": "101", "status": "uploaded", "images": []},
                {"post_id": "102", "status": "uploaded", "images": []},
            ]
            (Path(data_dir) / "manifest.json").write_text(
                json.dumps({"version": 2, "posts": posts}),
                encoding="utf-8",
            )
            rows = [
                {
                    "post_id": post_id,
                    "status": "READY",
                    "caption": f"Caption {post_id}",
                    "hashtags": "",
                    "ig_media_id": "",
                    "last_error": "",
                    "cloudinary_public_ids": "[]",
                    "_sheet_row": row_number,
                }
                for post_id, row_number in (("101", 2), ("102", 3))
            ]
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Posts",
                "CLOUDINARY_CLOUD_NAME": "cloud",
                "CLOUDINARY_API_KEY": "key",
                "CLOUDINARY_API_SECRET": "secret",
                "INSTAGRAM_USER_ID": "ig-user",
                "INSTAGRAM_ACCESS_TOKEN": "token",
            }

            def publish_post(*args, **kwargs):
                row = args[4]
                if row["post_id"] == "101":
                    row["status"] = "NEEDS_REVIEW"
                    raise RuntimeError("simulated Instagram failure")
                row["status"] = "POSTED"
                row["ig_media_id"] = "published-102"

            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
                patch("scripts.publish_instagram.Cloudinary"),
                patch("scripts.publish_instagram.Instagram"),
                patch(
                    "scripts.publish_instagram.process_post",
                    side_effect=publish_post,
                ) as process_post_mock,
                patch("scripts.publish_instagram.time.sleep"),
            ):
                google_class.return_value.read_sheet_rows.return_value = (
                    ["post_id", "status"],
                    rows,
                )
                diagnostics = JobDiagnostics("publish", "prod")
                with self.assertRaisesRegex(
                    RuntimeError,
                    "Publishing pipeline errors: 101: RuntimeError: "
                    "simulated Instagram failure",
                ) as error:
                    publish_pipeline(diagnostics)
                diagnostics.finish("failed", error.exception)
                output_manifest = load_pipeline_manifest()

            attempted_post_ids = [
                call.args[4]["post_id"] for call in process_post_mock.call_args_list
            ]
            self.assertEqual(attempted_post_ids, ["101", "102"])
            self.assertEqual(
                [post["status"] for post in output_manifest["posts"]],
                ["publish_failed", "posted"],
            )
            report = json.loads(
                (Path(data_dir) / "reports" / "publish.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(report["outputs"]["published_posts"], 1)
            self.assertEqual(report["outputs"]["failed_posts"], 1)
            self.assertEqual(
                report["outputs"]["instagram_media_ids"][0]["post_id"],
                "102",
            )

    def test_publish_pipeline_retries_posted_asset_cleanup_without_new_posts(self):
        with tempfile.TemporaryDirectory() as data_dir:
            with (Path(data_dir) / "manifest.json").open("w", encoding="utf-8") as file:
                json.dump({"version": 2, "posts": []}, file)
            row = {
                "post_id": "123",
                "status": "POSTED",
                "caption": "Caption",
                "hashtags": "",
                "ig_media_id": "published-id",
                "last_error": "",
                "cloudinary_public_ids": json.dumps(["ig-posts/123/image-a"]),
                "_sheet_row": 2,
            }
            environment = {
                "PIPELINE_DATA_DIR": data_dir,
                "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                "GOOGLE_SHEET_ID": "sheet-id",
                "GOOGLE_SHEET_TAB": "Posts",
                "CLOUDINARY_CLOUD_NAME": "cloud",
                "CLOUDINARY_API_KEY": "key",
                "CLOUDINARY_API_SECRET": "secret",
            }
            with (
                patch.dict(os.environ, environment, clear=True),
                patch("scripts.publish_instagram.GoogleApis") as google_class,
                patch("scripts.publish_instagram.Cloudinary") as cloudinary_class,
                patch("scripts.publish_instagram.Instagram") as instagram_class,
            ):
                google = google_class.return_value
                google.read_sheet_rows.return_value = (
                    [
                        "post_id",
                        "status",
                        "caption",
                        "hashtags",
                        "ig_media_id",
                        "last_error",
                        "cloudinary_public_ids",
                    ],
                    [row],
                )

                publish_pipeline()

            cloudinary_class.return_value.delete.assert_called_once_with(
                "ig-posts/123/image-a"
            )
            instagram_class.assert_not_called()

    def test_publish_report_counts_confirmed_post_when_asset_cleanup_fails(self):
            with tempfile.TemporaryDirectory() as data_dir:
                post = {
                    "post_id": "123",
                    "status": "uploaded",
                    "images": [
                        {"id": "file-a", "name": "01.jpg", "mimeType": "image/jpeg"},
                        {"id": "file-b", "name": "02.jpg", "mimeType": "image/jpeg"},
                    ],
                }
                with (Path(data_dir) / "manifest.json").open("w", encoding="utf-8") as file:
                    json.dump({"version": 2, "posts": [post]}, file)
                row = {
                    "post_id": "123",
                    "status": "READY",
                    "caption": "Caption",
                    "hashtags": "",
                    "ig_media_id": "",
                    "last_error": "",
                    "cloudinary_public_ids": json.dumps(
                        [public_id_for("123", "file-a"), public_id_for("123", "file-b")]
                    ),
                    "_sheet_row": 2,
                }
                environment = {
                    "PIPELINE_DATA_DIR": data_dir,
                    "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
                    "GOOGLE_SHEET_ID": "sheet-id",
                    "GOOGLE_SHEET_TAB": "Posts",
                    "CLOUDINARY_CLOUD_NAME": "cloud",
                    "CLOUDINARY_API_KEY": "key",
                    "CLOUDINARY_API_SECRET": "secret",
                    "INSTAGRAM_USER_ID": "ig-user",
                    "INSTAGRAM_ACCESS_TOKEN": "token",
                }

                def post_then_cleanup_fails(*args, **kwargs):
                    args[4]["status"] = "POSTED"
                    args[4]["ig_media_id"] = "confirmed-media-id"
                    raise RuntimeError("simulated cleanup failure")

                with (
                    patch.dict(os.environ, environment, clear=True),
                    patch("scripts.publish_instagram.GoogleApis") as google_class,
                    patch("scripts.publish_instagram.Cloudinary"),
                    patch("scripts.publish_instagram.Instagram"),
                    patch(
                        "scripts.publish_instagram.process_post",
                        side_effect=post_then_cleanup_fails,
                    ),
                    patch("scripts.publish_instagram.time.sleep"),
                ):
                    google_class.return_value.read_sheet_rows.return_value = (
                        [
                            "post_id",
                            "status",
                            "caption",
                            "hashtags",
                            "ig_media_id",
                            "last_error",
                            "cloudinary_public_ids",
                        ],
                        [row],
                    )
                    diagnostics = JobDiagnostics("publish", "prod")
                    try:
                        publish_pipeline(diagnostics)
                    except RuntimeError as error:
                        diagnostics.finish("failed", error)
                    else:
                        self.fail("Expected cleanup failure to fail the publishing stage")

                report = json.loads(
                    (Path(data_dir) / "reports" / "publish.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(report["outputs"]["published_posts"], 1)
                self.assertEqual(report["outputs"]["failed_posts"], 0)
                self.assertEqual(report["outputs"]["cleanup_failed_posts"], 1)
                self.assertEqual(
                    report["outputs"]["instagram_media_ids"][0][
                        "instagram_media_id"
                    ],
                    "confirmed-media-id",
                )

    def test_poll_without_matching_folder_does_not_require_publish_credentials(self):
        environment = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
            "GOOGLE_DRIVE_PARENT_FOLDER_ID": "drive-parent",
            "GOOGLE_SHEET_ID": "sheet-id",
            "GOOGLE_SHEET_TAB": "Posts",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("scripts.publish_instagram.GoogleApis") as google_class,
            patch("scripts.publish_instagram.Cloudinary") as cloudinary_class,
            patch("scripts.publish_instagram.Instagram") as instagram_class,
        ):
            google_class.return_value.read_sheet_rows.return_value = (
                ["post_id", "status"],
                [{"post_id": "123", "status": "READY", "_sheet_row": 2}],
            )
            google_class.return_value.list_children.return_value = []

            main("prod")

        cloudinary_class.assert_not_called()
        instagram_class.assert_not_called()

    def test_dev_stages_every_ready_post_with_a_matching_folder(self):
        environment = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
            "GOOGLE_DRIVE_PARENT_FOLDER_ID": "drive-parent",
            "GOOGLE_SHEET_ID": "sheet-id",
            "GOOGLE_SHEET_TAB": "Posts",
            "CLOUDINARY_CLOUD_NAME": "cloud",
            "CLOUDINARY_API_KEY": "key",
            "CLOUDINARY_API_SECRET": "secret",
        }
        rows = [
            {"post_id": "1", "status": "READY", "_sheet_row": 2},
            {"post_id": "2", "status": "posted", "_sheet_row": 3},
            {"post_id": "3", "status": "ready", "_sheet_row": 4},
        ]
        folders = [
            {
                "id": "folder-1",
                "name": "1 - First",
                "mimeType": "application/vnd.google-apps.folder",
            },
            {
                "id": "folder-3",
                "name": "3 - Third",
                "mimeType": "application/vnd.google-apps.folder",
            },
        ]
        images = [{"id": "image", "name": "image.jpg", "mimeType": "image/jpeg"}]

        with (
            patch.dict(os.environ, environment, clear=True),
            patch("scripts.publish_instagram.GoogleApis") as google_class,
            patch("scripts.publish_instagram.Cloudinary"),
            patch("scripts.publish_instagram.stage_post") as stage_post_mock,
        ):
            google = google_class.return_value
            google.read_sheet_rows.return_value = (
                ["post_id", "status"],
                rows,
            )
            google.list_children.side_effect = [folders, images, images]

            main("dev")

        self.assertEqual(
            [call.args[3]["post_id"] for call in stage_post_mock.call_args_list],
            ["1", "3"],
        )

    def test_dev_continues_after_a_post_staging_failure(self):
        environment = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
            "GOOGLE_DRIVE_PARENT_FOLDER_ID": "drive-parent",
            "GOOGLE_SHEET_ID": "sheet-id",
            "GOOGLE_SHEET_TAB": "Posts",
            "CLOUDINARY_CLOUD_NAME": "cloud",
            "CLOUDINARY_API_KEY": "key",
            "CLOUDINARY_API_SECRET": "secret",
        }
        rows = [
            {"post_id": "1", "status": "READY", "_sheet_row": 2},
            {"post_id": "2", "status": "READY", "_sheet_row": 3},
        ]
        folders = [
            {
                "id": "folder-1",
                "name": "1 - First",
                "mimeType": "application/vnd.google-apps.folder",
            },
            {
                "id": "folder-2",
                "name": "2 - Second",
                "mimeType": "application/vnd.google-apps.folder",
            },
        ]
        images = [{"id": "image", "name": "image.jpg", "mimeType": "image/jpeg"}]

        with (
            patch.dict(os.environ, environment, clear=True),
            patch("scripts.publish_instagram.GoogleApis") as google_class,
            patch("scripts.publish_instagram.Cloudinary"),
            patch(
                "scripts.publish_instagram.stage_post",
                side_effect=[RuntimeError("simulated staging failure"), None],
            ) as stage_post_mock,
        ):
            google = google_class.return_value
            google.read_sheet_rows.return_value = (
                ["post_id", "status"],
                rows,
            )
            google.list_children.side_effect = [folders, images, images]

            with self.assertRaisesRegex(RuntimeError, "Failed to stage 1 READY post"):
                main("dev")

        self.assertEqual(stage_post_mock.call_count, 2)

    def test_prod_uses_default_graph_api_version_when_not_configured(self):
        environment = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": "{}",
            "GOOGLE_DRIVE_PARENT_FOLDER_ID": "drive-parent",
            "GOOGLE_SHEET_ID": "sheet-id",
            "GOOGLE_SHEET_TAB": "Posts",
            "CLOUDINARY_CLOUD_NAME": "cloud",
            "CLOUDINARY_API_KEY": "key",
            "CLOUDINARY_API_SECRET": "secret",
            "INSTAGRAM_USER_ID": "ig-user",
            "INSTAGRAM_ACCESS_TOKEN": "token",
        }
        row = {
            "post_id": "123",
            "status": "READY",
            "caption": "Caption",
            "hashtags": "",
            "cloudinary_public_ids": "",
            "_sheet_row": 2,
        }
        drive_folder = {
            "id": "post-folder",
            "name": "123 - Topic",
            "mimeType": "application/vnd.google-apps.folder",
        }
        next_drive_folder = {
            "id": "next-post-folder",
            "name": "124 - Next topic",
            "mimeType": "application/vnd.google-apps.folder",
        }
        images = [
            {"id": "one", "name": "01.jpg", "mimeType": "image/jpeg"},
            {"id": "two", "name": "02.jpg", "mimeType": "image/jpeg"},
        ]
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("scripts.publish_instagram.GoogleApis") as google_class,
            patch("scripts.publish_instagram.Cloudinary"),
            patch("scripts.publish_instagram.Instagram") as instagram_class,
            patch("scripts.publish_instagram.process_post") as process_post_mock,
        ):
            google = google_class.return_value
            google.read_sheet_rows.return_value = (
                ["post_id", "status", "caption", "hashtags", "cloudinary_public_ids"],
                [
                    row,
                    {
                        **row,
                        "post_id": "124",
                        "_sheet_row": 3,
                    },
                ],
            )
            google.list_children.side_effect = [
                [drive_folder, next_drive_folder],
                images,
                images,
            ]

            main("prod")

        instagram_class.assert_called_once_with("ig-user", "token", "v27.0")
        self.assertEqual(
            process_post_mock.call_args_list,
            [
                unittest.mock.call(
                    google,
                    unittest.mock.ANY,
                    instagram_class.return_value,
                    [
                        "post_id",
                        "status",
                        "caption",
                        "hashtags",
                        "cloudinary_public_ids",
                    ],
                    row,
                    images,
                ),
                unittest.mock.call(
                    google,
                    unittest.mock.ANY,
                    instagram_class.return_value,
                    [
                        "post_id",
                        "status",
                        "caption",
                        "hashtags",
                        "cloudinary_public_ids",
                    ],
                    {
                        **row,
                        "post_id": "124",
                        "_sheet_row": 3,
                    },
                    images,
                ),
            ],
        )

    def test_meta_graph_api_version_uses_configured_override(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(meta_graph_api_version(), "v27.0")
        with patch.dict(os.environ, {"META_GRAPH_API_VERSION": " v26.0 "}, clear=True):
            self.assertEqual(meta_graph_api_version(), "v26.0")


if __name__ == "__main__":
    unittest.main()
