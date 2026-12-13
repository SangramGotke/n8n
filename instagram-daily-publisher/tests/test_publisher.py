import unittest

from scripts.publish_instagram import (
    build_caption,
    build_folder_map,
    column_letter,
    parse_public_ids,
    preflight_drive,
    process_post,
    public_id_for,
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
    def __init__(self):
        self.deleted = []

    def upload(self, content, filename, public_id):
        return public_id, f"https://cloudinary.example/{public_id}.jpg"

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
        self.assertEqual(public_id_for("post-01", "drive_file"), "ig-posts/post-01/drive_file")
        self.assertEqual(column_letter(27), "AA")
        self.assertEqual(parse_public_ids('["first","second"]'), ["first", "second"])

    def test_invalid_post_id_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Invalid post_id"):
            validate_post_id("../outside")

    def test_carousel_requires_two_through_ten_supported_images(self):
        files = [
            {"id": str(index), "name": f"{index:02}.png", "mimeType": "image/png"}
            for index in range(2)
        ]
        self.assertEqual(len(validate_images(files, "post-01")), 2)
        with self.assertRaisesRegex(ValueError, "2-10 images"):
            validate_images(files[:1], "post-01")
        with self.assertRaisesRegex(ValueError, "2-10 images"):
            validate_images(files * 6, "post-01")
        with self.assertRaisesRegex(ValueError, "Unsupported image type"):
            validate_images(
                files + [{"id": "gif", "name": "animated.gif", "mimeType": "image/gif"}],
                "post-01",
            )

    def test_assets_are_deleted_only_after_confirmed_publish(self):
        headers = [
            "status",
            "last_error",
            "cloudinary_public_ids",
            "ig_media_id",
        ]
        images = [
            {"id": "one", "name": "01.png", "mimeType": "image/png"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        row = {
            "post_id": "post-01",
            "caption": "Caption",
            "hashtags": "#tag",
            "_sheet_row": 2,
            "status": "READY",
            "last_error": "",
            "cloudinary_public_ids": "",
        }
        google = FakeGoogle()
        cloudinary = FakeCloudinary()

        process_post(
            google, cloudinary, FakeInstagram(), headers, row, images
        )

        self.assertEqual(row["status"], "POSTED")
        self.assertEqual(row["ig_media_id"], "published-media")
        self.assertEqual(len(cloudinary.deleted), 2)
        self.assertEqual(row["cloudinary_public_ids"], "")

        failed_row = {
            **row,
            "status": "READY",
            "last_error": "",
            "cloudinary_public_ids": "",
        }
        failed_cloudinary = FakeCloudinary()
        with self.assertRaisesRegex(RuntimeError, "not confirmed published"):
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

    def test_preflight_downloads_images_from_the_matching_ready_folder(self):
        images = [
            {"id": "one", "name": "01.jpg", "mimeType": "image/jpeg"},
            {"id": "two", "name": "02.png", "mimeType": "image/png"},
        ]
        google = FakeGoogle({"folder-id": images})
        folders = build_folder_map(
            [
                {
                    "id": "folder-id",
                    "name": "post-01",
                    "mimeType": "application/vnd.google-apps.folder",
                }
            ]
        )

        preflight_drive(
            google,
            [{"post_id": "post-01", "status": "READY"}],
            folders,
        )

        self.assertEqual(google.downloaded, ["one", "two"])

    def test_preflight_fails_when_ready_folder_is_missing(self):
        with self.assertRaisesRegex(RuntimeError, "No Drive subfolder"):
            preflight_drive(
                FakeGoogle(),
                [{"post_id": "post-01", "status": "READY"}],
                {},
            )


if __name__ == "__main__":
    unittest.main()
