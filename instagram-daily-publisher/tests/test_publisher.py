import json
import os
import unittest
from unittest.mock import Mock, patch

from scripts.publish_instagram import (
    Cloudinary,
    Instagram,
    asset_folder_for,
    build_caption,
    build_folder_map,
    column_letter,
    main,
    meta_graph_api_version,
    parse_public_ids,
    process_post,
    public_id_for,
    stage_post,
    validate_images,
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
        response = Mock(ok=True)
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
        response = Mock(ok=True)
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
        headers = ["status", "last_error", "cloudinary_public_ids", "ig_media_id"]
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
        self.assertEqual(len(cloudinary.deleted), 2)
        self.assertEqual(row["cloudinary_public_ids"], "")

        failed_row = {
            **row,
            "status": "READY",
            "last_error": "",
            "cloudinary_public_ids": "",
        }
        failed_cloudinary = FakeCloudinary()
        with self.assertRaisesRegex(
            RuntimeError,
            "not confirmed published.*publish request timed out",
        ):
            process_post(
                FakeGoogle(),
                failed_cloudinary,
                FakeInstagram(fail_publish=True),
                headers,
                failed_row,
                images,
            )

        self.assertEqual(failed_row["status"], "NEEDS_REVIEW")
        self.assertEqual(len(failed_cloudinary.deleted), 0)
        self.assertTrue(failed_row["cloudinary_public_ids"])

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
            [next(iter(update)) for update in google.updates],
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
