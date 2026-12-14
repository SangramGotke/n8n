import hashlib
import json
import os
import re
import sys
import time
from urllib.parse import quote


DRIVE_API = "https://www.googleapis.com/drive/v3"
SHEETS_API = "https://sheets.googleapis.com/v4"
INSTAGRAM_API = "https://graph.facebook.com"
CLOUDINARY_API = "https://api.cloudinary.com/v1_1"
DEFAULT_META_GRAPH_API_VERSION = "v27.0"
GOOGLE_SCOPES = (
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
)
REQUIRED_COLUMNS = (
    "post_id",
    "status",
    "caption",
    "hashtags",
    "ig_media_id",
    "last_error",
    "cloudinary_public_ids",
)
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required GitHub Actions variable or secret: {name}")
    return value


def meta_graph_api_version():
    version = os.environ.get("META_GRAPH_API_VERSION", "").strip()
    return version or DEFAULT_META_GRAPH_API_VERSION


def validate_post_id(post_id):
    if not re.fullmatch(r"\d{1,80}", post_id):
        raise ValueError(f"Invalid post_id {post_id!r}; use 1-80 digits.")
    return post_id


def build_caption(caption, hashtags):
    caption = caption.strip()
    if not caption:
        raise ValueError("The Google Sheet caption is empty.")

    tags = []
    for raw_tag in re.split(r"[\s,]+", hashtags.strip()):
        tag = raw_tag.lstrip("#")
        if tag:
            tags.append(f"#{tag}")

    if len(tags) > 30:
        raise ValueError("Instagram captions may contain at most 30 hashtags.")

    final_caption = "\n\n".join(part for part in (caption, " ".join(tags)) if part)
    if len(re.findall(r"(?<!\w)#[^\s#]+", final_caption)) > 30:
        raise ValueError("Instagram captions may contain at most 30 hashtags.")
    if len(final_caption) > 2200:
        raise ValueError("Caption exceeds Instagram's 2,200-character limit.")
    return final_caption


def parse_public_ids(value):
    if not value.strip():
        return []
    try:
        public_ids = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("cloudinary_public_ids must contain a JSON array.") from error
    if not isinstance(public_ids, list) or not all(
        isinstance(item, str) and item for item in public_ids
    ):
        raise ValueError("cloudinary_public_ids must contain a JSON array of strings.")
    return public_ids


def column_letter(column_number):
    result = ""
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def public_id_for(post_id, file_id):
    return f"ig-posts/{validate_post_id(post_id)}/{file_id}"


def asset_folder_for(row):
    post_id = validate_post_id(row["post_id"])
    title = row.get("caption", "").splitlines()[0].strip()
    title = re.sub(r"[^\w.-]+", "-", title, flags=re.UNICODE).strip(" .-_")
    title = title[:150].rstrip(" .-_") or f"post-{post_id}"
    return f"instagram/{post_id} - {title}"


def ensure_success(response, operation):
    if response.ok:
        return
    try:
        details = response.json()
    except ValueError:
        details = response.text[:1000]
    raise RuntimeError(f"{operation} failed (HTTP {response.status_code}): {details}")


class GoogleApis:
    def __init__(self, service_account_json, sheet_id, sheet_tab):
        try:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2.service_account import Credentials
        except ImportError as error:
            raise RuntimeError(
                "Google API dependencies are missing; install requirements.txt."
            ) from error

        try:
            service_account_info = json.loads(service_account_json)
        except json.JSONDecodeError as error:
            raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON.") from error

        credentials = Credentials.from_service_account_info(
            service_account_info, scopes=GOOGLE_SCOPES
        )
        self.session = AuthorizedSession(credentials)
        self.sheet_id = sheet_id
        self.sheet_tab = sheet_tab

    def _json_request(self, method, url, operation, **kwargs):
        response = self.session.request(method, url, timeout=60, **kwargs)
        ensure_success(response, operation)
        return response.json()

    def list_children(self, folder_id):
        escaped_folder_id = folder_id.replace("\\", "\\\\").replace("'", "\\'")
        url = f"{DRIVE_API}/files"
        params = {
            "q": f"'{escaped_folder_id}' in parents and trashed = false",
            "fields": "nextPageToken,files(id,name,mimeType,size)",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        files = []
        while True:
            page = self._json_request("GET", url, "List Google Drive folder", params=params)
            files.extend(page.get("files", []))
            token = page.get("nextPageToken")
            if not token:
                return files
            params["pageToken"] = token

    def read_sheet_rows(self):
        escaped_tab = self.sheet_tab.replace("'", "''")
        a1_range = quote(f"'{escaped_tab}'!A:Z", safe="!:$'")
        url = f"{SHEETS_API}/spreadsheets/{quote(self.sheet_id, safe='')}/values/{a1_range}"
        page = self._json_request("GET", url, "Read Google Sheet queue")
        values = page.get("values", [])
        if not values:
            raise ValueError("The Google Sheet is empty; add the queue header row.")

        headers = [str(value).strip() for value in values[0]]
        if len(set(headers)) != len(headers):
            raise ValueError("The Google Sheet contains duplicate column names.")
        missing = [column for column in REQUIRED_COLUMNS if column not in headers]
        if missing:
            raise ValueError(f"Google Sheet is missing required columns: {', '.join(missing)}")

        rows = []
        for sheet_row, cells in enumerate(values[1:], start=2):
            row = {
                header: str(cells[index]).strip() if index < len(cells) else ""
                for index, header in enumerate(headers)
            }
            row["_sheet_row"] = sheet_row
            rows.append(row)

        post_ids = [row["post_id"] for row in rows if row["post_id"]]
        if len(post_ids) != len(set(post_ids)):
            raise ValueError("post_id values in the Google Sheet must be unique.")
        return headers, rows

    def update_row(self, headers, sheet_row, updates):
        ranges = []
        escaped_tab = self.sheet_tab.replace("'", "''")
        for name, value in updates.items():
            column_index = headers.index(name) + 1
            a1_range = quote(
                f"'{escaped_tab}'!"
                f"{column_letter(column_index)}{sheet_row}",
                safe="!:$'",
            )
            ranges.append({"range": a1_range, "values": [[value]]})

        url = (
            f"{SHEETS_API}/spreadsheets/{quote(self.sheet_id, safe='')}"
            "/values:batchUpdate"
        )
        self._json_request(
            "POST",
            url,
            "Update Google Sheet publishing status",
            json={"valueInputOption": "RAW", "data": ranges},
        )

    def download_drive_file(self, file_id):
        url = f"{DRIVE_API}/files/{quote(file_id, safe='')}"
        response = self.session.get(
            url, params={"alt": "media", "supportsAllDrives": "true"}, timeout=120
        )
        ensure_success(response, f"Download Drive image {file_id}")
        if len(response.content) > 25 * 1024 * 1024:
            raise ValueError(f"Drive image {file_id} exceeds the 25 MiB upload limit.")
        return response.content


class Cloudinary:
    def __init__(self, cloud_name, api_key, api_secret):
        self.cloud_name = cloud_name
        self.api_key = api_key
        self.api_secret = api_secret

    def _signature(self, params):
        signed_values = "&".join(
            f"{key}={params[key]}" for key in sorted(params) if params[key] is not None
        )
        return hashlib.sha1(f"{signed_values}{self.api_secret}".encode("utf-8")).hexdigest()

    def upload(self, content, filename, public_id, asset_folder):
        import requests

        params = {
            "public_id": public_id,
            "asset_folder": asset_folder,
            "overwrite": "true",
            "unique_filename": "false",
        }
        url = f"{CLOUDINARY_API}/{quote(self.cloud_name, safe='')}/image/upload"
        response = requests.post(
            url,
            data=params,
            files={"file": (filename, content)},
            auth=(self.api_key, self.api_secret),
            timeout=(15, 120),
        )
        ensure_success(response, f"Upload image {filename} to Cloudinary")
        result = response.json()
        returned_public_id = result.get("public_id")
        if not returned_public_id:
            raise RuntimeError(f"Cloudinary returned no public ID for {filename}.")
        return returned_public_id

    def move_to_asset_folder(self, public_id, asset_folder):
        import requests

        params = {
            "public_id": public_id,
            "type": "upload",
            "asset_folder": asset_folder,
        }
        data = {
            **params,
            "api_key": self.api_key,
            "timestamp": str(int(time.time())),
            "signature": self._signature(params),
        }
        url = f"{CLOUDINARY_API}/{quote(self.cloud_name, safe='')}/image/explicit"
        response = requests.post(url, data=data, timeout=60)
        ensure_success(response, f"Move Cloudinary image {public_id} to asset folder")

    def delivery_url(self, public_id):
        cloud_name = quote(self.cloud_name, safe="")
        escaped_public_id = quote(public_id, safe="/")
        return (
            f"https://res.cloudinary.com/{cloud_name}/image/upload/"
            f"f_jpg/{escaped_public_id}.jpg"
        )

    def delete(self, public_id):
        import requests

        params = {
            "timestamp": str(int(time.time())),
            "public_id": public_id,
            "invalidate": "true",
            "type": "upload",
        }
        data = {
            **params,
            "api_key": self.api_key,
            "signature": self._signature(params),
        }
        url = f"{CLOUDINARY_API}/{quote(self.cloud_name, safe='')}/image/destroy"
        response = requests.post(url, data=data, timeout=60)
        ensure_success(response, f"Delete Cloudinary image {public_id}")
        result = response.json().get("result")
        if result not in {"ok", "not found"}:
            raise RuntimeError(
                f"Cloudinary did not confirm deletion of {public_id}: {result!r}"
            )


class Instagram:
    def __init__(self, user_id, access_token, api_version):
        import requests

        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {access_token}"})
        self.user_id = quote(user_id, safe="")
        self.api_root = f"{INSTAGRAM_API}/{quote(api_version, safe='')}"

    def _request(self, method, path, operation, data=None, params=None):
        response = self.session.request(
            method,
            f"{self.api_root}/{path}",
            data=data,
            params=params,
            timeout=60,
        )
        if response.status_code == 401:
            try:
                details = response.json()
            except ValueError:
                details = {}
            error = details.get("error", {}) if isinstance(details, dict) else {}
            if isinstance(error, dict) and str(error.get("code")) == "190":
                raise RuntimeError(
                    f"{operation} failed (HTTP 401): Meta rejected the Instagram "
                    f"access token (OAuthException code 190, subcode "
                    f"{error.get('error_subcode')!r}). Replace the GitHub Actions "
                    "secret INSTAGRAM_ACCESS_TOKEN with a fresh, valid token."
                )
        ensure_success(response, operation)
        result = response.json()
        if "error" in result:
            raise RuntimeError(f"{operation} failed: {result['error']}")
        return result

    def create_carousel_item(self, image_url):
        result = self._request(
            "POST",
            f"{self.user_id}/media",
            "Create Instagram carousel image",
            data={"image_url": image_url, "is_carousel_item": "true"},
        )
        if not result.get("id"):
            raise RuntimeError("Instagram did not return a carousel image container ID.")
        return result["id"]

    def wait_until_ready(self, container_id):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            result = self._request(
                "GET",
                quote(container_id, safe=""),
                "Check Instagram container status",
                params={"fields": "status_code,status"},
            )
            status = result.get("status_code")
            if status == "FINISHED":
                return
            if status in {"ERROR", "EXPIRED"}:
                raise RuntimeError(
                    f"Instagram container {container_id} status is {status}: "
                    f"{result.get('status', 'no details')}"
                )
            if status not in {"IN_PROGRESS", "PUBLISHED"}:
                raise RuntimeError(
                    f"Instagram returned unexpected container status {status!r}."
                )
            time.sleep(5)
        raise TimeoutError(f"Instagram container {container_id} was not ready in 180 seconds.")

    def create_carousel(self, children, caption):
        result = self._request(
            "POST",
            f"{self.user_id}/media",
            "Create Instagram carousel",
            data={
                "media_type": "CAROUSEL",
                "children": ",".join(children),
                "caption": caption,
            },
        )
        if not result.get("id"):
            raise RuntimeError("Instagram did not return a carousel container ID.")
        return result["id"]

    def publish(self, container_id):
        result = self._request(
            "POST",
            f"{self.user_id}/media_publish",
            "Publish Instagram carousel",
            data={"creation_id": container_id},
        )
        if not result.get("id"):
            raise RuntimeError("Instagram did not return the published media ID.")
        return result["id"]


def validate_images(files, post_id):
    images = [
        item
        for item in files
        if item.get("mimeType") in ALLOWED_IMAGE_TYPES
    ]
    unsupported = [
        item.get("name", item.get("id", "unnamed file"))
        for item in files
        if item.get("mimeType", "").startswith("image/")
        and item.get("mimeType") not in ALLOWED_IMAGE_TYPES
    ]
    if unsupported:
        raise ValueError(
            f"Unsupported image type in Drive post folder {post_id}: "
            f"{', '.join(unsupported)}. Use JPEG, PNG, or WebP."
        )
    if len(images) < 2 or len(images) > 10:
        raise ValueError(
            f"Drive folder {post_id} must contain 2-10 images for one carousel; "
            f"found {len(images)}."
        )
    return sorted(images, key=lambda item: item.get("name", "").casefold())


def build_folder_map(drive_children):
    folders = {}
    for child in drive_children:
        if child.get("mimeType") != "application/vnd.google-apps.folder":
            continue
        match = re.fullmatch(r"(\d+)\s+-\s+(.+)", child.get("name", "").strip())
        if not match:
            continue
        post_id = match.group(1)
        if post_id in folders:
            raise ValueError(
                f"Multiple Drive subfolders match post_id {post_id!r}; "
                "numeric post IDs must be unique."
            )
        folders[post_id] = child
    return folders


def set_status(google, headers, row, status, **updates):
    google.update_row(
        headers,
        row["_sheet_row"],
        {"status": status, **updates},
    )
    row.update({"status": status, **updates})


def cleanup_posted_rows(google, cloudinary, headers, rows):
    for row in rows:
        if row["status"].upper() != "POSTED":
            continue
        public_ids = parse_public_ids(row["cloudinary_public_ids"])
        if not public_ids:
            continue
        try:
            for public_id in public_ids:
                cloudinary.delete(public_id)
        except Exception as error:
            message = f"Cloudinary cleanup failed: {error}"[:1000]
            google.update_row(
                headers, row["_sheet_row"], {"last_error": message}
            )
            raise RuntimeError(
                f"Could not safely finish Cloudinary cleanup for post "
                f"{row['post_id']}; assets remain recorded in the Sheet."
            ) from error
        google.update_row(
            headers,
            row["_sheet_row"],
            {"cloudinary_public_ids": "", "last_error": ""},
        )
        row["cloudinary_public_ids"] = ""
        row["last_error"] = ""
        print(f"Finished Cloudinary cleanup for previously published post {row['post_id']}.")


def staged_public_ids(row, images):
    public_ids = parse_public_ids(row.get("cloudinary_public_ids", ""))
    expected_ids = [public_id_for(row["post_id"], image["id"]) for image in images]
    if len(public_ids) > len(expected_ids) or public_ids != expected_ids[:len(public_ids)]:
        raise ValueError(
            "Saved Cloudinary assets do not match the current Drive image order. "
            "Review the staged IDs before continuing."
        )
    return public_ids, expected_ids


def stage_post(google, cloudinary, headers, row, drive_files):
    post_id = row["post_id"]
    try:
        validate_post_id(post_id)
        images = validate_images(drive_files, post_id)
        build_caption(row["caption"], row["hashtags"])
        asset_folder = asset_folder_for(row)
        public_ids, expected_ids = staged_public_ids(row, images)

        for public_id in public_ids:
            cloudinary.move_to_asset_folder(public_id, asset_folder)

        for index in range(len(public_ids), len(images)):
            image = images[index]
            content = google.download_drive_file(image["id"])
            returned_public_id = cloudinary.upload(
                content, image["name"], expected_ids[index], asset_folder
            )
            public_ids.append(returned_public_id)
            google.update_row(
                headers,
                row["_sheet_row"],
                {
                    "cloudinary_public_ids": json.dumps(public_ids),
                    "last_error": "",
                },
            )
            row["cloudinary_public_ids"] = json.dumps(public_ids)
            row["last_error"] = ""
            if returned_public_id != expected_ids[index]:
                raise RuntimeError(
                    "Cloudinary returned an unexpected public ID; the ID was "
                    "saved to the Sheet for safe recovery."
                )
    except Exception as error:
        message = f"{type(error).__name__}: {error}"[:1000]
        try:
            google.update_row(
                headers, row["_sheet_row"], {"last_error": message}
            )
            row["last_error"] = message
        except Exception as sheet_error:
            raise RuntimeError(
                f"Cloudinary staging failed ({message}); also failed to record "
                f"the error in Google Sheets: {sheet_error}"
            ) from error
        raise

    print(
        f"Staged {len(public_ids)} Cloudinary assets for post {post_id}; "
        "the Sheet row remains READY."
    )


def process_post(google, cloudinary, instagram, headers, row, drive_files):
    post_id = row["post_id"]
    public_ids = parse_public_ids(row.get("cloudinary_public_ids", ""))

    try:
        validate_post_id(post_id)
        images = validate_images(drive_files, post_id)
        caption = build_caption(row["caption"], row["hashtags"])
        asset_folder = asset_folder_for(row)
        public_ids, expected_ids = staged_public_ids(row, images)
        set_status(
            google,
            headers,
            row,
            "PROCESSING",
            ig_media_id="",
            last_error="",
        )

        for public_id in public_ids:
            cloudinary.move_to_asset_folder(public_id, asset_folder)

        image_urls = []
        for index, image in enumerate(images):
            if index < len(public_ids):
                image_url = cloudinary.delivery_url(public_ids[index])
            else:
                content = google.download_drive_file(image["id"])
                returned_public_id = cloudinary.upload(
                    content, image["name"], expected_ids[index], asset_folder
                )
                public_ids.append(returned_public_id)
                google.update_row(
                    headers,
                    row["_sheet_row"],
                    {"cloudinary_public_ids": json.dumps(public_ids)},
                )
                row["cloudinary_public_ids"] = json.dumps(public_ids)
                if returned_public_id != expected_ids[index]:
                    raise RuntimeError(
                        "Cloudinary returned an unexpected public ID; the ID was "
                        "saved to the Sheet for safe recovery."
                    )
                image_url = cloudinary.delivery_url(returned_public_id)
            image_urls.append(image_url)

        children = []
        for image_url in image_urls:
            child_id = instagram.create_carousel_item(image_url)
            instagram.wait_until_ready(child_id)
            children.append(child_id)

        carousel_id = instagram.create_carousel(children, caption)
        instagram.wait_until_ready(carousel_id)
        instagram_media_id = instagram.publish(carousel_id)
    except Exception as error:
        message = f"{type(error).__name__}: {error}"[:1000]
        try:
            set_status(
                google,
                headers,
                row,
                "NEEDS_REVIEW",
                last_error=message,
                cloudinary_public_ids=json.dumps(public_ids),
            )
        except Exception as sheet_error:
            raise RuntimeError(
                f"Publishing failed ({message}); also failed to record "
                f"NEEDS_REVIEW in Google Sheets: {sheet_error}"
            ) from error
        raise RuntimeError(
            f"Post {post_id} was not confirmed published ({message}). Its "
            "Cloudinary assets were retained for review; do not retry until "
            "Instagram is checked."
        ) from error

    # Keep the assets recorded until deletion is confirmed. A later run can safely
    # finish cleanup without publishing this post again.
    set_status(
        google,
        headers,
        row,
        "POSTED",
        ig_media_id=instagram_media_id,
        last_error="",
        cloudinary_public_ids=json.dumps(public_ids),
    )
    cleanup_posted_rows(google, cloudinary, headers, [row])
    print(f"Published post {post_id} as Instagram media {instagram_media_id}.")


def main(mode=None):
    mode = (mode or os.environ.get("PUBLISH_MODE", "")).strip().lower()
    if mode not in {"dev", "prod"}:
        raise ValueError("PUBLISH_MODE must be either 'dev' or 'prod'.")

    service_account_json = required_env("GOOGLE_SERVICE_ACCOUNT_JSON")
    drive_parent_id = required_env("GOOGLE_DRIVE_PARENT_FOLDER_ID")
    sheet_id = required_env("GOOGLE_SHEET_ID")
    sheet_tab = required_env("GOOGLE_SHEET_TAB")
    google = GoogleApis(service_account_json, sheet_id, sheet_tab)
    headers, rows = google.read_sheet_rows()
    ready_rows = [row for row in rows if row["status"].upper() == "READY"]
    ready_ids = ", ".join(row["post_id"] for row in ready_rows) or "(none)"
    print(f"READY post IDs read from Sheet: {ready_ids}")

    drive_children = google.list_children(drive_parent_id)
    folders = build_folder_map(drive_children)

    candidates = []
    for row in ready_rows:
        try:
            validate_post_id(row["post_id"])
        except ValueError as error:
            set_status(
                google,
                headers,
                row,
                "NEEDS_REVIEW",
                last_error=str(error)[:1000],
            )
            continue
        folder = folders.get(row["post_id"])
        if not folder:
            print(
                f"Skipping READY post {row['post_id']}: no matching subfolder "
                "under the configured Drive parent folder."
            )
            continue
        candidates.append((row, folder))

    candidate_ids = ", ".join(row["post_id"] for row, _ in candidates) or "(none)"
    print(f"READY posts with matching Drive folders: {candidate_ids}")

    if not candidates:
        print(
            "No READY Sheet row with a matching Drive subfolder; "
            f"nothing to {'stage' if mode == 'dev' else 'publish'}."
        )
        return

    cloud_name = required_env("CLOUDINARY_CLOUD_NAME")
    cloud_api_key = required_env("CLOUDINARY_API_KEY")
    cloud_api_secret = required_env("CLOUDINARY_API_SECRET")
    cloudinary = Cloudinary(cloud_name, cloud_api_key, cloud_api_secret)

    if mode == "prod":
        instagram_user_id = required_env("INSTAGRAM_USER_ID")
        instagram_access_token = required_env("INSTAGRAM_ACCESS_TOKEN")
        graph_api_version = meta_graph_api_version()
        instagram = Instagram(
            instagram_user_id, instagram_access_token, graph_api_version
        )
        cleanup_posted_rows(google, cloudinary, headers, rows)
    else:
        instagram = None

    failures = []
    for row, folder in candidates:
        try:
            drive_files = google.list_children(folder["id"])
            if mode == "dev":
                stage_post(google, cloudinary, headers, row, drive_files)
            else:
                process_post(google, cloudinary, instagram, headers, row, drive_files)
        except Exception as error:
            failures.append((row["post_id"], error))
            action = "stage" if mode == "dev" else "publish"
            print(
                f"Failed to {action} post {row['post_id']}: {error}",
                file=sys.stderr,
            )

    if failures:
        failed_ids = ", ".join(post_id for post_id, _ in failures)
        raise RuntimeError(
            f"Failed to {action} {len(failures)} READY post(s): {failed_ids}."
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise
