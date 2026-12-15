import io
import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests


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
    "prepare_status",
    "cloudinary_status",
    "instagram_status",
    "workflow_run_url",
)
PIPELINE_STAGE_COLUMNS = {
    "prepare": "prepare_status",
    "cloudinary": "cloudinary_status",
    "instagram": "instagram_status",
}
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_IMAGE_DIMENSION = 1440
MAX_IMAGE_PIXELS = 50_000_000
JPEG_QUALITY = 85
PIPELINE_MANIFEST_VERSION = 2


SECRET_ENVIRONMENT_VARIABLES = (
    "GOOGLE_SERVICE_ACCOUNT_JSON",
    "CLOUDINARY_API_KEY",
    "CLOUDINARY_API_SECRET",
    "INSTAGRAM_ACCESS_TOKEN",
)
REQUIRED_ENVIRONMENT_VARIABLES = {
    "prepare": (
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_DRIVE_PARENT_FOLDER_ID",
        "GOOGLE_SHEET_ID",
        "GOOGLE_SHEET_TAB",
    ),
    "upload": (
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_SHEET_ID",
        "GOOGLE_SHEET_TAB",
        "CLOUDINARY_CLOUD_NAME",
        "CLOUDINARY_API_KEY",
        "CLOUDINARY_API_SECRET",
    ),
    "publish": (
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "GOOGLE_SHEET_ID",
        "GOOGLE_SHEET_TAB",
        "CLOUDINARY_CLOUD_NAME",
        "CLOUDINARY_API_KEY",
        "CLOUDINARY_API_SECRET",
        "INSTAGRAM_USER_ID",
        "INSTAGRAM_ACCESS_TOKEN",
    ),
}


def redact_diagnostic_text(value):
    text = str(value)
    for name in SECRET_ENVIRONMENT_VARIABLES:
        secret = os.environ.get(name, "")
        if secret:
            text = text.replace(secret, "[REDACTED]")
    try:
        service_account = json.loads(
            os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
        )
    except json.JSONDecodeError:
        service_account = {}
    private_key = (
        service_account.get("private_key", "")
        if isinstance(service_account, dict)
        else ""
    )
    if private_key:
        text = text.replace(private_key, "[REDACTED]")
    text = re.sub(
        r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+",
        r"\1[REDACTED]",
        text,
    )
    text = re.sub(
        r"(?i)([?&](?:access_token|oauth_token|api_key|api_secret|signature)=)[^&\s]+",
        r"\1[REDACTED]",
        text,
    )
    text = re.sub(
        r'(?i)("(?:access_token|oauth_token|api_key|api_secret|signature|token|private_key)"\s*:\s*")[^"]*(")',
        r"\1[REDACTED]\2",
        text,
    )
    return text


def sanitize_diagnostic_value(value, key=""):
    key_text = str(key).lower()
    if key_text in {
        "caption",
        "hashtags",
        "authorization",
        "private_key",
        "asset_folder",
    } or any(
        sensitive in key_text
        for sensitive in (
            "access_token",
            "api_key",
            "api_secret",
            "credential",
        )
    ):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(item_key): sanitize_diagnostic_value(item_value, item_key)
            for item_key, item_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_diagnostic_value(item) for item in value]
    if isinstance(value, str):
        return redact_diagnostic_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_diagnostic_text(value)


def markdown_inline(value):
    return json.dumps(str(value), ensure_ascii=True).replace("`", "\\u0060")


def masked_identifier(value):
    if not value:
        return ""
    if len(value) <= 8:
        return "[configured]"
    return f"{value[:4]}...{value[-4:]}"


class JobDiagnostics:
    def __init__(self, stage, mode):
        self.stage = stage
        self.report_path = (
            pipeline_data_dir() / "reports" / f"{stage}.json"
        )
        self.report = {
            "schema_version": 1,
            "stage": stage,
            "status": "running",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "workflow": {
                "event": os.environ.get("GITHUB_EVENT_NAME", ""),
                "run_id": os.environ.get("GITHUB_RUN_ID", ""),
                "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
            },
            "inputs": {
                "mode": mode,
                "target_post_id": os.environ.get("TARGET_POST_ID", "").strip()
                or None,
                "settings": {
                    "PUBLISH_MODE": mode,
                    "PUBLISH_STAGE": stage,
                    "GOOGLE_DRIVE_PARENT_FOLDER_ID": masked_identifier(
                        os.environ.get("GOOGLE_DRIVE_PARENT_FOLDER_ID", "")
                    ),
                    "GOOGLE_SHEET_ID": masked_identifier(
                        os.environ.get("GOOGLE_SHEET_ID", "")
                    ),
                    "GOOGLE_SHEET_TAB": os.environ.get("GOOGLE_SHEET_TAB", ""),
                    "CLOUDINARY_CLOUD_NAME": os.environ.get(
                        "CLOUDINARY_CLOUD_NAME", ""
                    ),
                    "INSTAGRAM_USER_ID": masked_identifier(
                        os.environ.get("INSTAGRAM_USER_ID", "")
                    ),
                    "META_GRAPH_API_VERSION": meta_graph_api_version(),
                },
                "required_configuration": {
                    name: (
                        "configured"
                        if os.environ.get(name, "").strip()
                        else "missing"
                    )
                    for name in REQUIRED_ENVIRONMENT_VARIABLES[stage]
                },
            },
            "outputs": {},
            "events": [],
            "error": None,
        }
        self.record("job_started")

    def _persist(self):
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.report_path.with_suffix(".json.tmp")
        with temporary_path.open("w", encoding="utf-8") as output:
            json.dump(self.report, output, indent=2)
        temporary_path.replace(self.report_path)

    def record(self, event, **details):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **sanitize_diagnostic_value(details),
        }
        self.report["events"].append(entry)
        self._persist()
        print(
            "[job-diagnostics] "
            + json.dumps(
                {"stage": self.stage, **entry},
                ensure_ascii=True,
                sort_keys=True,
            ),
            flush=True,
        )

    def set_outputs(self, **outputs):
        self.report["outputs"] = sanitize_diagnostic_value(outputs)
        self.record("job_outputs", **self.report["outputs"])

    def finish(self, status, error=None):
        self.report["status"] = status
        self.report["finished_at"] = datetime.now(timezone.utc).isoformat()
        if error is not None:
            self.report["error"] = {
                "type": type(error).__name__,
                "message": redact_diagnostic_text(error),
            }
        self.record("job_finished", status=status, error=self.report["error"])
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            self._write_summary(Path(summary_path))

    def _write_summary(self, summary_path):
        settings = self.report["inputs"]["settings"]
        required = self.report["inputs"]["required_configuration"]
        configured = ", ".join(
            f"`{name}` {status}" for name, status in required.items()
        )
        lines = [
            f"## {self.stage.title()} job diagnostics",
            "",
            f"- Result: **{self.report['status']}**",
            f"- Mode: {markdown_inline(self.report['inputs']['mode'])}",
            f"- Event: {markdown_inline(self.report['workflow']['event'] or 'local')}",
            f"- Configuration: mode {markdown_inline(settings['PUBLISH_MODE'])}, "
            f"stage {markdown_inline(settings['PUBLISH_STAGE'])}, sheet tab "
            f"{markdown_inline(settings['GOOGLE_SHEET_TAB'] or 'unset')}, "
            f"Cloudinary cloud "
            f"{markdown_inline(settings['CLOUDINARY_CLOUD_NAME'] or 'unset')}, "
            f"Meta API {markdown_inline(settings['META_GRAPH_API_VERSION'])}",
            f"- Required settings: {configured}",
            f"- Report artifact path: `reports/{self.stage}.json`",
            f"- Events recorded: {len(self.report['events'])}",
        ]
        if self.report["outputs"]:
            lines.append(
                "- Outputs: "
                + markdown_inline(
                    json.dumps(self.report["outputs"], sort_keys=True)
                )
            )
        if self.report["error"]:
            lines.append(
                "- Failure: "
                + markdown_inline(
                    f"{self.report['error']['type']}: "
                    f"{self.report['error']['message']}"
                )
            )
        with summary_path.open("a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n\n")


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


def workflow_run_url():
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if not repository or not run_id:
        return ""
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    return f"{server}/{repository}/actions/runs/{run_id}"


def update_pipeline_stage(google, headers, row, stage, status, error=None):
    updates = {
        PIPELINE_STAGE_COLUMNS[stage]: status,
        "workflow_run_url": workflow_run_url(),
    }
    if error is not None:
        message = (
            f"{type(error).__name__}: {error}"
            if isinstance(error, BaseException)
            else str(error)
        )
        updates["last_error"] = redact_diagnostic_text(message)[:1000]
    google.update_row(headers, row["_sheet_row"], updates)
    row.update(updates)


def target_post_id_from_environment():
    post_id = os.environ.get("TARGET_POST_ID", "").strip()
    return validate_post_id(post_id) if post_id else None


def sheet_row_is_eligible(row, target_post_id=None):
    status = row["status"].upper()
    if target_post_id:
        return (
            row["post_id"] == target_post_id
            and status in {"READY", "DISPATCHED"}
        )
    return status == "READY"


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


def request_with_retry(send, operation, max_attempts=4, deadline=None):
    def retry_delay(attempt, response=None):
        delay = min(2 ** (attempt - 1), 8)
        if response is not None:
            retry_after = response.headers.get("Retry-After", "")
            try:
                delay = max(delay, min(float(retry_after), 30))
            except (TypeError, ValueError):
                pass
        return delay + random.uniform(0, 0.25)

    for attempt in range(1, max_attempts + 1):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(f"{operation} exceeded its request deadline.")
        try:
            response = send()
        except requests.RequestException as error:
            if attempt == max_attempts:
                raise
            delay = retry_delay(attempt)
            print(
                f"{operation} network error on attempt {attempt}/{max_attempts}; "
                f"retrying in {delay:.1f}s: {redact_diagnostic_text(error)}",
                file=sys.stderr,
            )
        else:
            if (
                response.status_code not in {408, 425, 429}
                and response.status_code < 500
            ) or attempt == max_attempts:
                return response
            delay = retry_delay(attempt, response)
            print(
                f"{operation} returned HTTP {response.status_code} on attempt "
                f"{attempt}/{max_attempts}; retrying in {delay:.1f}s.",
                file=sys.stderr,
            )
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= delay:
                raise TimeoutError(
                    f"{operation} exceeded its request deadline before retry."
                )
        time.sleep(delay)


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
        response = request_with_retry(
            lambda: self.session.request(method, url, timeout=60, **kwargs),
            operation,
        )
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
        response = request_with_retry(
            lambda: self.session.get(
                url,
                params={"alt": "media", "supportsAllDrives": "true"},
                timeout=120,
            ),
            f"Download Drive image {file_id}",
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
        response = request_with_retry(
            lambda: requests.post(
                url,
                data=params,
                files={"file": (filename, content)},
                auth=(self.api_key, self.api_secret),
                timeout=(15, 120),
            ),
            f"Upload image {filename} to Cloudinary",
        )
        ensure_success(response, f"Upload image {filename} to Cloudinary")
        self.last_upload_http_status = response.status_code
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
            "timestamp": str(int(time.time())),
        }
        data = {
            **params,
            "api_key": self.api_key,
            "signature": self._signature(params),
        }
        url = f"{CLOUDINARY_API}/{quote(self.cloud_name, safe='')}/image/explicit"
        response = request_with_retry(
            lambda: requests.post(url, data=data, timeout=60),
            f"Move Cloudinary image {public_id} to asset folder",
        )
        ensure_success(response, f"Move Cloudinary image {public_id} to asset folder")

    def delivery_url(self, public_id):
        cloud_name = quote(self.cloud_name, safe="")
        escaped_public_id = quote(public_id, safe="/")
        return (
            f"https://res.cloudinary.com/{cloud_name}/image/upload/"
            f"f_jpg/{escaped_public_id}.jpg"
        )

    def verify_delivery_url(self, public_id):
        url = self.delivery_url(public_id)
        response = request_with_retry(
            lambda: requests.get(url, stream=True, timeout=(15, 60)),
            f"Verify Cloudinary delivery URL for {public_id}",
        )
        try:
            ensure_success(response, f"Verify Cloudinary delivery URL for {public_id}")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
            if content_type.lower() != "image/jpeg":
                raise RuntimeError(
                    f"Cloudinary delivery URL for {public_id} returned "
                    f"Content-Type {content_type!r}, expected 'image/jpeg'."
                )
            first_bytes = next(response.iter_content(chunk_size=3), b"")
            if not first_bytes.startswith(b"\xff\xd8\xff"):
                raise RuntimeError(
                    f"Cloudinary delivery URL for {public_id} did not return "
                    "valid JPEG image data."
                )
            return {
                "http_status": response.status_code,
                "content_type": content_type,
                "content_length": response.headers.get("Content-Length", ""),
                "jpeg_signature_bytes_read": len(first_bytes),
            }
        finally:
            response.close()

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
        response = request_with_retry(
            lambda: requests.post(url, data=data, timeout=60),
            f"Delete Cloudinary image {public_id}",
        )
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
        self.diagnostics = None

    def _request(self, method, path, operation, data=None, params=None, deadline=None):
        def send():
            timeout = 60
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{operation} exceeded its request deadline.")
                bounded_timeout = max(0.01, min(15, remaining / 3))
                timeout = (bounded_timeout, bounded_timeout)
            return self.session.request(
                method,
                f"{self.api_root}/{path}",
                data=data,
                params=params,
                timeout=timeout,
            )

        response = (
            request_with_retry(send, operation, deadline=deadline)
            if method.upper() == "GET"
            else send()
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
        last_status = None
        while time.monotonic() < deadline:
            try:
                result = self._request(
                    "GET",
                    quote(container_id, safe=""),
                    "Check Instagram container status",
                    params={"fields": "status_code,status"},
                    deadline=deadline,
                )
            except (requests.RequestException, TimeoutError) as error:
                if self.diagnostics:
                    self.diagnostics.record(
                        "instagram_container_status_timeout",
                        container_id=container_id,
                        timeout_seconds=180,
                        error=f"{type(error).__name__}: {error}",
                    )
                raise TimeoutError(
                    f"Instagram container {container_id} status was not confirmed "
                    "within 180 seconds."
                ) from error
            status = result.get("status_code")
            last_status = status
            if self.diagnostics:
                self.diagnostics.record(
                    "instagram_container_status",
                    container_id=container_id,
                    status_code=status,
                    status_detail=result.get("status", ""),
                )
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
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(5, remaining))
        if self.diagnostics:
            self.diagnostics.record(
                "instagram_container_status_timeout",
                container_id=container_id,
                timeout_seconds=180,
                last_status=last_status,
            )
        raise TimeoutError(
            f"Instagram container {container_id} was not ready within 180 seconds."
        )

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


def compress_image(content, filename):
    import warnings

    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError as error:
        raise RuntimeError(
            "Image compression dependency is missing; install requirements.txt."
        ) from error

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as source:
                if source.width * source.height > MAX_IMAGE_PIXELS:
                    raise ValueError(
                        f"Image {filename!r} exceeds the 50-megapixel safety limit."
                    )
                if getattr(source, "n_frames", 1) != 1:
                    raise ValueError(f"Animated image {filename!r} is not supported.")
                image = ImageOps.exif_transpose(source)
                image.thumbnail(
                    (MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION),
                    Image.Resampling.LANCZOS,
                )
                if "A" in image.getbands() or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    background = Image.new("RGBA", rgba.size, "white")
                    background.alpha_composite(rgba)
                    image = background.convert("RGB")
                else:
                    image = image.convert("RGB")

                output = io.BytesIO()
                save_options = {
                    "format": "JPEG",
                    "quality": JPEG_QUALITY,
                    "optimize": True,
                    "progressive": True,
                }
                icc_profile = source.info.get("icc_profile")
                if icc_profile:
                    save_options["icc_profile"] = icc_profile
                image.save(output, **save_options)
                return output.getvalue()
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as error:
        raise ValueError(f"Could not safely decode Drive image {filename!r}: {error}") from error


def build_folder_map(drive_children, post_ids=None):
    folders = {}
    for child in drive_children:
        if child.get("mimeType") != "application/vnd.google-apps.folder":
            continue
        match = re.fullmatch(r"(\d+)\s+-\s+(.+)", child.get("name", "").strip())
        if not match:
            continue
        post_id = match.group(1)
        if post_ids is not None and post_id not in post_ids:
            continue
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


def cleanup_posted_rows(google, cloudinary, headers, rows, diagnostics=None):
    for row in rows:
        if row["status"].upper() != "POSTED":
            continue
        public_ids = parse_public_ids(row["cloudinary_public_ids"])
        if not public_ids:
            continue
        if diagnostics:
            diagnostics.record(
                "posted_asset_cleanup_started",
                post_id=row["post_id"],
                public_ids=public_ids,
            )
        try:
            for public_id in public_ids:
                cloudinary.delete(public_id)
                if diagnostics:
                    diagnostics.record(
                        "posted_asset_deleted",
                        post_id=row["post_id"],
                        public_id=public_id,
                    )
        except Exception as error:
            message = redact_diagnostic_text(
                f"Cloudinary cleanup failed: {error}"
            )[:1000]
            if diagnostics:
                diagnostics.record(
                    "posted_asset_cleanup_failed",
                    post_id=row["post_id"],
                    error=f"{type(error).__name__}: {error}",
                )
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
        if diagnostics:
            diagnostics.record(
                "posted_asset_cleanup_completed",
                post_id=row["post_id"],
                deleted_asset_count=len(public_ids),
                sheet_public_ids_cleared=True,
            )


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
        update_pipeline_stage(google, headers, row, "cloudinary", "RUNNING")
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
        update_pipeline_stage(
            google, headers, row, "cloudinary", "SUCCEEDED", error=""
        )
    except Exception as error:
        message = f"{type(error).__name__}: {error}"[:1000]
        try:
            google.update_row(
                headers, row["_sheet_row"], {"last_error": message}
            )
            row["last_error"] = message
            update_pipeline_stage(
                google, headers, row, "cloudinary", "FAILED", error
            )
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


def process_post(
    google,
    cloudinary,
    instagram,
    headers,
    row,
    drive_files,
    assets_in_target_folder=False,
    diagnostics=None,
):
    post_id = row["post_id"]
    public_ids = parse_public_ids(row.get("cloudinary_public_ids", ""))
    active_stage = "cloudinary"

    try:
        validate_post_id(post_id)
        images = validate_images(drive_files, post_id)
        caption = build_caption(row["caption"], row["hashtags"])
        asset_folder = asset_folder_for(row)
        public_ids, expected_ids = staged_public_ids(row, images)
        if diagnostics:
            diagnostics.record(
                "instagram_publish_started",
                post_id=post_id,
                sheet_row=row["_sheet_row"],
                image_count=len(images),
                public_ids=public_ids,
                caption_characters=len(caption),
                hashtag_count=len(re.findall(r"(?<!\w)#[^\s#]+", caption)),
                assets_in_target_folder=assets_in_target_folder,
            )
        if not assets_in_target_folder:
            update_pipeline_stage(google, headers, row, "cloudinary", "RUNNING")
        set_status(
            google,
            headers,
            row,
            "PROCESSING",
            ig_media_id="",
            last_error="",
        )
        if diagnostics:
            diagnostics.record(
                "sheet_status_updated",
                post_id=post_id,
                status="PROCESSING",
            )

        if not assets_in_target_folder:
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

        if not assets_in_target_folder:
            update_pipeline_stage(
                google, headers, row, "cloudinary", "SUCCEEDED", error=""
            )
        active_stage = "instagram"
        update_pipeline_stage(google, headers, row, "instagram", "RUNNING")
        children = []
        for index, image_url in enumerate(image_urls):
            if diagnostics:
                diagnostics.record(
                    "instagram_child_create_started",
                    post_id=post_id,
                    image_index=index + 1,
                    drive_file_id=images[index]["id"],
                    public_id=public_ids[index],
                )
            child_id = instagram.create_carousel_item(image_url)
            if diagnostics:
                diagnostics.record(
                    "instagram_child_container_created",
                    post_id=post_id,
                    image_index=index + 1,
                    container_id=child_id,
                )
            instagram.wait_until_ready(child_id)
            children.append(child_id)
            if diagnostics:
                diagnostics.record(
                    "instagram_child_container_ready",
                    post_id=post_id,
                    image_index=index + 1,
                    container_id=child_id,
                )

        carousel_id = instagram.create_carousel(children, caption)
        if diagnostics:
            diagnostics.record(
                "instagram_carousel_container_created",
                post_id=post_id,
                child_count=len(children),
                container_id=carousel_id,
            )
        instagram.wait_until_ready(carousel_id)
        if diagnostics:
            diagnostics.record(
                "instagram_carousel_container_ready",
                post_id=post_id,
                container_id=carousel_id,
            )
        instagram_media_id = instagram.publish(carousel_id)
        if diagnostics:
            diagnostics.record(
                "instagram_publish_confirmed",
                post_id=post_id,
                instagram_media_id=instagram_media_id,
            )
    except Exception as error:
        message = redact_diagnostic_text(
            f"{type(error).__name__}: {error}"
        )[:1000]
        try:
            set_status(
                google,
                headers,
                row,
                "NEEDS_REVIEW",
                last_error=message,
                cloudinary_public_ids=json.dumps(public_ids),
                **{
                    PIPELINE_STAGE_COLUMNS[active_stage]: "FAILED",
                    "workflow_run_url": workflow_run_url(),
                },
            )
            if diagnostics:
                diagnostics.record(
                    "instagram_publish_failed",
                    post_id=post_id,
                    sheet_status="NEEDS_REVIEW",
                    error=message,
                )
        except Exception as sheet_error:
            if diagnostics:
                diagnostics.record(
                    "instagram_failure_status_update_failed",
                    post_id=post_id,
                    error=f"{type(sheet_error).__name__}: {sheet_error}",
                )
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
        instagram_status="SUCCEEDED",
        workflow_run_url=workflow_run_url(),
    )
    if diagnostics:
        diagnostics.record(
            "sheet_status_updated",
            post_id=post_id,
            status="POSTED",
            instagram_media_id=instagram_media_id,
        )
    cleanup_posted_rows(google, cloudinary, headers, [row], diagnostics)
    print(f"Published post {post_id} as Instagram media {instagram_media_id}.")


def pipeline_data_dir():
    return Path(os.environ.get("PIPELINE_DATA_DIR", "pipeline-data"))


def save_pipeline_manifest(manifest):
    data_dir = pipeline_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "manifest.json").open("w", encoding="utf-8") as output:
        json.dump(manifest, output, indent=2)


def load_pipeline_manifest():
    manifest_path = pipeline_data_dir() / "manifest.json"
    with manifest_path.open(encoding="utf-8") as source:
        manifest = json.load(source)
    if (
        not isinstance(manifest, dict)
        or manifest.get("version") != PIPELINE_MANIFEST_VERSION
        or not isinstance(manifest.get("posts"), list)
    ):
        raise ValueError(f"Invalid publishing manifest at {manifest_path}.")
    for index, post in enumerate(manifest["posts"]):
        if (
            not isinstance(post, dict)
            or not isinstance(post.get("post_id"), str)
            or not isinstance(post.get("status"), str)
            or not isinstance(post.get("images", []), list)
        ):
            raise ValueError(
                f"Invalid post entry {index + 1} in publishing manifest "
                f"{manifest_path}."
            )
    return manifest


def resolve_pipeline_artifact_path(relative_path):
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise ValueError("Prepared image manifest contains an empty artifact path.")
    root = pipeline_data_dir().resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise ValueError(
            f"Prepared image artifact path escapes the pipeline directory: "
            f"{relative_path!r}."
        )
    if not path.is_file():
        raise FileNotFoundError(
            f"Prepared image artifact is missing: {relative_path!r}."
        )
    return path


def validate_prepared_artifacts(images, post_id):
    paths = {}
    seen_file_ids = set()
    for image in images:
        file_id = image.get("id")
        if not isinstance(file_id, str) or not file_id:
            raise ValueError(
                f"Prepared image for post {post_id} has no valid Drive file ID."
            )
        if file_id in seen_file_ids:
            raise ValueError(
                f"Prepared image manifest for post {post_id} contains duplicate "
                f"Drive file ID {file_id!r}."
            )
        seen_file_ids.add(file_id)

        image_path = resolve_pipeline_artifact_path(image.get("artifact_path"))
        expected_size = image.get("compressed_bytes")
        if (
            not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size <= 0
        ):
            raise ValueError(
                f"Prepared image {file_id!r} for post {post_id} has an invalid "
                "compressed byte count."
            )
        actual_size = image_path.stat().st_size
        if actual_size != expected_size:
            raise ValueError(
                f"Prepared image {file_id!r} for post {post_id} has compressed "
                f"byte count {actual_size}; manifest expected {expected_size}."
            )

        expected_digest = image.get("sha256")
        if not isinstance(expected_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_digest
        ):
            raise ValueError(
                f"Prepared image {file_id!r} for post {post_id} has no valid "
                "SHA-256 checksum."
            )
        digest = hashlib.sha256()
        with image_path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected_digest:
            raise ValueError(
                f"Prepared image {file_id!r} for post {post_id} failed its "
                "SHA-256 integrity check."
            )
        paths[file_id] = image_path
    return paths


def google_from_environment():
    return GoogleApis(
        required_env("GOOGLE_SERVICE_ACCOUNT_JSON"),
        required_env("GOOGLE_SHEET_ID"),
        required_env("GOOGLE_SHEET_TAB"),
    )


def record_row_error(google, headers, row, error):
    message = redact_diagnostic_text(
        f"{type(error).__name__}: {error}"
    )[:1000]
    google.update_row(headers, row["_sheet_row"], {"last_error": message})
    row["last_error"] = message
    return message


def prepare_pipeline(diagnostics=None):
    manifest = {"version": PIPELINE_MANIFEST_VERSION, "posts": []}
    save_pipeline_manifest(manifest)
    target_post_id = target_post_id_from_environment()
    google = google_from_environment()
    headers, rows = google.read_sheet_rows()
    eligible_rows = [
        row for row in rows if sheet_row_is_eligible(row, target_post_id)
    ]
    if diagnostics:
        statuses = {}
        for row in rows:
            status = row["status"].upper() or "(blank)"
            statuses[status] = statuses.get(status, 0) + 1
        diagnostics.record(
            "sheet_queue_read",
            target_post_id=target_post_id,
            sheet_row_count=len(rows),
            status_counts=statuses,
            eligible_posts=[
                {"post_id": row["post_id"], "sheet_row": row["_sheet_row"]}
                for row in eligible_rows
            ],
        )
    eligible_ids = ", ".join(row["post_id"] for row in eligible_rows) or "(none)"
    print(f"Eligible post IDs read from Sheet: {eligible_ids}")
    if target_post_id and not eligible_rows:
        matching_row = next(
            (row for row in rows if row["post_id"] == target_post_id), None
        )
        current_status = matching_row["status"] if matching_row else "not found"
        message = (
            f"Target post {target_post_id} is not eligible for publishing "
            f"(current status: {current_status})."
        )
        print(message)
        if diagnostics:
            diagnostics.record(
                "target_post_not_eligible",
                target_post_id=target_post_id,
                current_status=current_status,
            )
        if matching_row:
            update_pipeline_stage(
                google,
                headers,
                matching_row,
                "prepare",
                "FAILED",
                message,
            )
        raise ValueError(message)

    for row in eligible_rows:
        update_pipeline_stage(google, headers, row, "prepare", "RUNNING")
    try:
        if eligible_rows:
            drive_parent_id = required_env("GOOGLE_DRIVE_PARENT_FOLDER_ID")
            folders = build_folder_map(
                google.list_children(drive_parent_id),
                {row["post_id"] for row in eligible_rows},
            )
        else:
            folders = {}
    except Exception as error:
        for row in eligible_rows:
            update_pipeline_stage(
                google, headers, row, "prepare", "FAILED", error
            )
        raise
    if diagnostics:
        diagnostics.record(
            "drive_folder_index_loaded",
            folder_count=len(folders),
            target_post_id=target_post_id,
            eligible_post_matches=[
                {
                    "post_id": row["post_id"],
                    "folder_id": folders[row["post_id"]]["id"],
                    "folder_name": folders[row["post_id"]]["name"],
                }
                for row in eligible_rows
                if row["post_id"] in folders
            ],
            eligible_post_ids_without_folder=[
                row["post_id"]
                for row in eligible_rows
                if row["post_id"] not in folders
            ],
        )
    failures = []

    for row in eligible_rows:
        post_id = row["post_id"]
        if diagnostics:
            diagnostics.record(
                "eligible_post_processing_started",
                post_id=post_id,
                sheet_row=row["_sheet_row"],
                sheet_status=row["status"],
                caption_characters=len(row["caption"]),
                hashtag_input_characters=len(row["hashtags"]),
            )
        try:
            validate_post_id(post_id)
        except ValueError as error:
            set_status(
                google,
                headers,
                row,
                "NEEDS_REVIEW",
                last_error=str(error)[:1000],
            )
            failures.append(post_id)
            manifest["posts"].append(
                {"post_id": post_id, "status": "invalid", "error": str(error)}
            )
            if diagnostics:
                diagnostics.record(
                    "eligible_post_rejected",
                    post_id=post_id,
                    sheet_status="NEEDS_REVIEW",
                    error=f"{type(error).__name__}: {error}",
                )
            update_pipeline_stage(
                google, headers, row, "prepare", "FAILED", error
            )
            continue

        folder = folders.get(post_id)
        if not folder:
            message = (
                f"Eligible post {post_id} has no matching Drive subfolder under "
                "the configured Drive parent folder."
            )
            record_row_error(google, headers, row, ValueError(message))
            print(f"Skipping {message}", file=sys.stderr)
            manifest["posts"].append(
                {"post_id": post_id, "status": "skipped", "error": message}
            )
            if diagnostics:
                diagnostics.record(
                    "eligible_post_skipped",
                    post_id=post_id,
                    reason="matching_drive_folder_not_found",
                )
            update_pipeline_stage(
                google, headers, row, "prepare", "FAILED", message
            )
            continue

        post = {
            "post_id": post_id,
            "status": "preparing",
            "images": [],
            "error": "",
        }
        try:
            drive_files = google.list_children(folder["id"])
            images = validate_images(drive_files, post_id)
            build_caption(row["caption"], row["hashtags"])
            if diagnostics:
                diagnostics.record(
                    "drive_images_validated",
                    post_id=post_id,
                    image_count=len(images),
                    ordered_images=[
                        {
                            "file_id": image["id"],
                            "name": image["name"],
                            "mime_type": image["mimeType"],
                            "source_bytes": image.get("size"),
                        }
                        for image in images
                    ],
                )
            for index, image in enumerate(images):
                if diagnostics:
                    diagnostics.record(
                        "drive_image_download_started",
                        post_id=post_id,
                        image_index=index + 1,
                        file_id=image["id"],
                        name=image["name"],
                    )
                source_bytes = google.download_drive_file(image["id"])
                compressed = compress_image(source_bytes, image["name"])
                relative_path = (
                    Path("images")
                    / f"post-{post_id}"
                    / f"image-{index + 1:02}.jpg"
                )
                output_path = pipeline_data_dir() / relative_path
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(compressed)
                compressed_sha256 = hashlib.sha256(compressed).hexdigest()
                post["images"].append(
                    {
                        "id": image["id"],
                        "name": image["name"],
                        "mimeType": image["mimeType"],
                        "artifact_path": relative_path.as_posix(),
                        "source_bytes": len(source_bytes),
                        "compressed_bytes": len(compressed),
                        "sha256": compressed_sha256,
                    }
                )
                if diagnostics:
                    diagnostics.record(
                        "image_compressed",
                        post_id=post_id,
                        image_index=index + 1,
                        file_id=image["id"],
                        name=image["name"],
                        source_bytes=len(source_bytes),
                        compressed_bytes=len(compressed),
                        sha256=compressed_sha256,
                        artifact_path=relative_path.as_posix(),
                    )

            post["status"] = "prepared"
            source_size = sum(image["source_bytes"] for image in post["images"])
            compressed_size = sum(
                image["compressed_bytes"] for image in post["images"]
            )
            reduction = (
                100 * (source_size - compressed_size) / source_size
                if source_size
                else 0
            )
            print(
                f"Prepared post {post_id}: {len(images)} images, "
                f"{source_size} -> {compressed_size} bytes "
                f"({reduction:.1f}% reduction), JPEG max 1440 px, quality 85."
            )
            if diagnostics:
                diagnostics.record(
                    "eligible_post_prepared",
                    post_id=post_id,
                    sheet_status=row["status"],
                    image_count=len(images),
                    source_bytes=source_size,
                    compressed_bytes=compressed_size,
                    reduction_percent=round(reduction, 2),
                    image_outputs=[
                        {
                            "file_id": image["id"],
                            "artifact_path": image["artifact_path"],
                            "compressed_bytes": image["compressed_bytes"],
                            "sha256": image["sha256"],
                        }
                        for image in post["images"]
                    ],
                )
                update_pipeline_stage(
                    google, headers, row, "prepare", "SUCCEEDED", error=""
                )
        except Exception as error:
            post["status"] = "prepare_failed"
            post["error"] = record_row_error(google, headers, row, error)
            update_pipeline_stage(
                google, headers, row, "prepare", "FAILED", error
            )
            failures.append(post_id)
            if diagnostics:
                diagnostics.record(
                    "eligible_post_preparation_failed",
                    post_id=post_id,
                    error=f"{type(error).__name__}: {error}",
                )
            print(
                f"Failed to prepare post {post_id}: "
                f"{redact_diagnostic_text(error)}",
                file=sys.stderr,
            )
        manifest["posts"].append(post)

    save_pipeline_manifest(manifest)
    if diagnostics:
        diagnostics.set_outputs(
            eligible_posts=len(eligible_rows),
            ready_posts=sum(
                row["status"].upper() == "READY" for row in eligible_rows
            ),
            dispatched_posts=sum(
                row["status"].upper() == "DISPATCHED" for row in eligible_rows
            ),
            prepared_posts=sum(
                post["status"] == "prepared" for post in manifest["posts"]
            ),
            skipped_posts=sum(
                post["status"] == "skipped" for post in manifest["posts"]
            ),
            failed_posts=sum(
                post["status"] in {"invalid", "prepare_failed"}
                for post in manifest["posts"]
            ),
            image_count=sum(
                len(post.get("images", [])) for post in manifest["posts"]
            ),
            manifest_path="manifest.json",
        )
    if failures:
        raise RuntimeError(
            "Preparation failed for eligible post(s): " + ", ".join(failures)
        )


def upload_pipeline(diagnostics=None):
    manifest = load_pipeline_manifest()
    target_post_id = target_post_id_from_environment()
    posts = [
        post
        for post in manifest["posts"]
        if post["status"] == "prepared"
        and (target_post_id is None or post["post_id"] == target_post_id)
    ]
    if diagnostics:
        diagnostics.record(
            "prepared_manifest_loaded",
            target_post_id=target_post_id,
            post_count=len(manifest["posts"]),
            prepared_posts=[
                {
                    "post_id": post["post_id"],
                    "image_count": len(post.get("images", [])),
                    "compressed_bytes": sum(
                        image.get("compressed_bytes", 0)
                        for image in post.get("images", [])
                    ),
                }
                for post in posts
            ],
            other_post_statuses=[
                {"post_id": post["post_id"], "status": post["status"]}
                for post in manifest["posts"]
                if post["status"] != "prepared"
            ],
        )
    if not posts:
        print("No prepared eligible posts to upload to Cloudinary.")
        if diagnostics:
            diagnostics.set_outputs(
                prepared_posts=0,
                uploaded_posts=0,
                failed_posts=0,
                skipped_posts=0,
                image_count=0,
            )
        return

    google = google_from_environment()
    headers, rows = google.read_sheet_rows()
    rows_by_id = {row["post_id"]: row for row in rows}
    cloudinary = Cloudinary(
        required_env("CLOUDINARY_CLOUD_NAME"),
        required_env("CLOUDINARY_API_KEY"),
        required_env("CLOUDINARY_API_SECRET"),
    )
    failures = []

    for post in posts:
        post_id = post["post_id"]
        row = rows_by_id.get(post_id)
        if row is None or not sheet_row_is_eligible(row, target_post_id):
            post["status"] = "skipped"
            post["error"] = (
                "Sheet row is missing or is no longer eligible; skipping upload."
            )
            if row:
                update_pipeline_stage(
                    google,
                    headers,
                    row,
                    "cloudinary",
                    "SKIPPED",
                    post["error"],
                )
            print(f"Skipping Cloudinary upload for post {post_id}: {post['error']}")
            if diagnostics:
                diagnostics.record(
                    "cloudinary_post_skipped",
                    post_id=post_id,
                    reason=post["error"],
                )
            continue

        update_pipeline_stage(google, headers, row, "cloudinary", "RUNNING")
        try:
            images = validate_images(post["images"], post_id)
            public_ids, expected_ids = staged_public_ids(row, images)
            artifact_paths = validate_prepared_artifacts(images, post_id)
            if diagnostics:
                diagnostics.record(
                    "cloudinary_post_upload_started",
                    post_id=post_id,
                    sheet_row=row["_sheet_row"],
                    sheet_status=row["status"],
                    image_count=len(images),
                    previously_saved_public_ids=public_ids,
                    artifacts_validated=[
                        {
                            "file_id": image["id"],
                            "artifact_path": image["artifact_path"],
                            "compressed_bytes": image["compressed_bytes"],
                            "sha256": image["sha256"],
                        }
                        for image in images
                    ],
                    ordered_images=[
                        {
                            "file_id": image["id"],
                            "name": image["name"],
                            "compressed_bytes": image.get("compressed_bytes"),
                            "public_id": expected_ids[index],
                        }
                        for index, image in enumerate(images)
                    ],
                )
            asset_folder = asset_folder_for(row)
            for index, image in enumerate(images):
                image_path = artifact_paths[image["id"]]
                if diagnostics:
                    diagnostics.record(
                        "cloudinary_upload_started",
                        post_id=post_id,
                        image_index=index + 1,
                        file_id=image["id"],
                        artifact_path=image["artifact_path"],
                        compressed_bytes=image_path.stat().st_size,
                        public_id=expected_ids[index],
                        asset_folder=asset_folder,
                    )
                returned_public_id = cloudinary.upload(
                    image_path.read_bytes(),
                    Path(image["name"]).stem + ".jpg",
                    expected_ids[index],
                    asset_folder,
                )
                if diagnostics:
                    diagnostics.record(
                        "cloudinary_upload_confirmed",
                        post_id=post_id,
                        image_index=index + 1,
                        public_id=returned_public_id,
                        http_status=getattr(
                            cloudinary, "last_upload_http_status", None
                        ),
                    )
                if index < len(public_ids):
                    public_ids[index] = returned_public_id
                else:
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
                post["confirmed_image_uploads"] = index + 1
                if diagnostics:
                    diagnostics.record(
                        "sheet_public_id_saved",
                        post_id=post_id,
                        image_index=index + 1,
                        saved_public_ids=public_ids,
                    )
                if returned_public_id != expected_ids[index]:
                    raise RuntimeError(
                        "Cloudinary returned an unexpected public ID; the ID was "
                        "saved to the Sheet for safe recovery."
                    )
                verification = cloudinary.verify_delivery_url(returned_public_id)
                if diagnostics:
                    diagnostics.record(
                        "cloudinary_delivery_verified",
                        post_id=post_id,
                        image_index=index + 1,
                        public_id=returned_public_id,
                        **(verification or {}),
                    )

            post["status"] = "uploaded"
            post["public_ids"] = public_ids
            update_pipeline_stage(
                google, headers, row, "cloudinary", "SUCCEEDED", error=""
            )
            print(
                f"Uploaded and verified {len(public_ids)} compressed Cloudinary "
                f"images for post {post_id}."
            )
            if diagnostics:
                diagnostics.record(
                    "cloudinary_post_upload_completed",
                    post_id=post_id,
                    image_count=len(public_ids),
                    public_ids=public_ids,
                )
        except Exception as error:
            post["status"] = "upload_failed"
            post["error"] = redact_diagnostic_text(
                f"{type(error).__name__}: {error}"
            )[:1000]
            failures.append(post_id)
            if diagnostics:
                diagnostics.record(
                    "cloudinary_post_upload_failed",
                    post_id=post_id,
                    sheet_status=row["status"],
                    saved_public_ids_raw=row.get("cloudinary_public_ids", ""),
                    error=post["error"],
                )
            try:
                record_row_error(google, headers, row, error)
            except Exception as sheet_error:
                post["error"] = redact_diagnostic_text(
                    post["error"]
                    + "; failed to record error in Google Sheets: "
                    + str(sheet_error)
                )
            update_pipeline_stage(
                google, headers, row, "cloudinary", "FAILED", error
            )
            print(
                f"Failed to upload post {post_id}: "
                f"{redact_diagnostic_text(error)}",
                file=sys.stderr,
            )

    save_pipeline_manifest(manifest)
    if diagnostics:
        diagnostics.set_outputs(
            prepared_posts=len(posts),
            uploaded_posts=sum(
                post["status"] == "uploaded" for post in posts
            ),
            failed_posts=sum(
                post["status"] == "upload_failed" for post in posts
            ),
            skipped_posts=sum(post["status"] == "skipped" for post in posts),
            image_count=sum(
                post.get(
                    "confirmed_image_uploads",
                    len(post.get("public_ids", [])),
                )
                for post in posts
            ),
            manifest_path="manifest.json",
        )
    if failures:
        raise RuntimeError("Cloudinary upload failed for post(s): " + ", ".join(failures))


def publish_pipeline(diagnostics=None):
    manifest = load_pipeline_manifest()
    target_post_id = target_post_id_from_environment()
    posts = [
        post
        for post in manifest["posts"]
        if post["status"] == "uploaded"
        and (target_post_id is None or post["post_id"] == target_post_id)
    ]
    if diagnostics:
        diagnostics.record(
            "cloudinary_manifest_loaded",
            target_post_id=target_post_id,
            post_count=len(manifest["posts"]),
            uploaded_posts=[
                {
                    "post_id": post["post_id"],
                    "image_count": len(post.get("images", [])),
                    "public_ids": post.get("public_ids", []),
                }
                for post in posts
            ],
            other_post_statuses=[
                {"post_id": post["post_id"], "status": post["status"]}
                for post in manifest["posts"]
                if post["status"] != "uploaded"
            ],
        )
    google = google_from_environment()
    headers, rows = google.read_sheet_rows()
    rows_by_id = {row["post_id"]: row for row in rows}
    cloudinary = Cloudinary(
        required_env("CLOUDINARY_CLOUD_NAME"),
        required_env("CLOUDINARY_API_KEY"),
        required_env("CLOUDINARY_API_SECRET"),
    )
    failures = []
    cleanup_rows = (
        rows
        if target_post_id is None
        else [row for row in rows if row["post_id"] == target_post_id]
    )

    try:
        cleanup_posted_rows(
            google, cloudinary, headers, cleanup_rows, diagnostics
        )
    except Exception as error:
        failure = redact_diagnostic_text(error)
        failures.append(f"previous cleanup: {failure}")
        if diagnostics:
            diagnostics.record(
                "previous_cloudinary_cleanup_failed",
                error=f"{type(error).__name__}: {error}",
            )
        print(
            f"Failed to clean up previously posted assets: {failure}",
            file=sys.stderr,
        )

    if not posts:
        print("No fully uploaded eligible posts to publish.")
        save_pipeline_manifest(manifest)
        if diagnostics:
            diagnostics.set_outputs(
                uploaded_posts=0,
                published_posts=0,
                failed_posts=0,
                cleanup_failed_posts=len(failures),
                skipped_posts=0,
                previous_cleanup_failures=sum(
                    failure.startswith("previous cleanup:") for failure in failures
                ),
                manifest_path="manifest.json",
            )
        if failures:
            raise RuntimeError("Publishing pipeline errors: " + "; ".join(failures))
        return

    instagram = Instagram(
        required_env("INSTAGRAM_USER_ID"),
        required_env("INSTAGRAM_ACCESS_TOKEN"),
        meta_graph_api_version(),
    )
    instagram.diagnostics = diagnostics
    print("Waiting 7 seconds between Cloudinary upload and Instagram publishing.")
    time.sleep(7)
    for post in posts:
        post_id = post["post_id"]
        row = rows_by_id.get(post_id)
        if row is None or not sheet_row_is_eligible(row, target_post_id):
            post["status"] = "skipped"
            post["error"] = (
                "Sheet row is missing or is no longer eligible; skipping Instagram."
            )
            if row:
                update_pipeline_stage(
                    google,
                    headers,
                    row,
                    "instagram",
                    "SKIPPED",
                    post["error"],
                )
            print(f"Skipping Instagram publish for post {post_id}: {post['error']}")
            if diagnostics:
                diagnostics.record(
                    "instagram_post_skipped",
                    post_id=post_id,
                    reason=post["error"],
                )
            continue

        if diagnostics:
            diagnostics.record(
                "instagram_sheet_row_loaded",
                post_id=post_id,
                sheet_row=row["_sheet_row"],
                sheet_status=row["status"],
                caption_characters=len(row["caption"]),
                hashtag_input_characters=len(row["hashtags"]),
                saved_public_ids=parse_public_ids(
                    row.get("cloudinary_public_ids", "")
                ),
            )
        try:
            process_post(
                google,
                cloudinary,
                instagram,
                headers,
                row,
                post["images"],
                assets_in_target_folder=True,
                diagnostics=diagnostics,
            )
            post["status"] = "posted"
            post["instagram_media_id"] = row["ig_media_id"]
            if diagnostics:
                diagnostics.record(
                    "instagram_post_published",
                    post_id=post_id,
                    sheet_status=row["status"],
                    instagram_media_id=row["ig_media_id"],
                )
        except Exception as error:
            post_was_posted = row["status"].upper() == "POSTED"
            post["status"] = (
                "posted_cleanup_failed" if post_was_posted else "publish_failed"
            )
            if post_was_posted:
                post["instagram_media_id"] = row.get("ig_media_id", "")
            post["error"] = redact_diagnostic_text(
                f"{type(error).__name__}: {error}"
            )[:1000]
            failures.append(f"{post_id}: {post['error']}")
            if diagnostics:
                diagnostics.record(
                    "instagram_post_failed",
                    post_id=post_id,
                    resulting_sheet_status=row["status"],
                    instagram_media_id=row.get("ig_media_id", ""),
                    error=post["error"],
                )
            print(
                f"Failed to publish post {post_id}: "
                f"{redact_diagnostic_text(error)}",
                file=sys.stderr,
            )

    save_pipeline_manifest(manifest)
    if diagnostics:
        diagnostics.set_outputs(
            uploaded_posts=len(posts),
            published_posts=sum(
                post["status"] in {"posted", "posted_cleanup_failed"}
                for post in posts
            ),
            failed_posts=sum(
                post["status"] == "publish_failed" for post in posts
            ),
            cleanup_failed_posts=sum(
                post["status"] == "posted_cleanup_failed" for post in posts
            )
            + sum(failure.startswith("previous cleanup:") for failure in failures),
            skipped_posts=sum(post["status"] == "skipped" for post in posts),
            instagram_media_ids=[
                {
                    "post_id": post["post_id"],
                    "instagram_media_id": post.get("instagram_media_id", ""),
                    "cleanup_status": post["status"],
                }
                for post in posts
                if post["status"] in {"posted", "posted_cleanup_failed"}
            ],
            manifest_path="manifest.json",
        )
    if failures:
        raise RuntimeError("Publishing pipeline errors: " + "; ".join(failures))


def main(mode=None, stage=None):
    mode = (mode or os.environ.get("PUBLISH_MODE", "")).strip().lower()
    if mode not in {"dev", "prod"}:
        raise ValueError("PUBLISH_MODE must be either 'dev' or 'prod'.")

    stage = (stage or os.environ.get("PUBLISH_STAGE", "all")).strip().lower()
    pipeline_stages = {
        "prepare": prepare_pipeline,
        "upload": upload_pipeline,
        "publish": publish_pipeline,
    }
    if stage in pipeline_stages:
        if stage == "publish" and mode != "prod":
            raise ValueError("The publish stage only runs in prod mode.")
        diagnostics = JobDiagnostics(stage, mode)
        try:
            pipeline_stages[stage](diagnostics)
        except Exception as error:
            diagnostics.finish("failed", error)
            raise
        diagnostics.finish("succeeded")
        return
    if stage != "all":
        raise ValueError("PUBLISH_STAGE must be prepare, upload, publish, or all.")

    target_post_id = target_post_id_from_environment()
    service_account_json = required_env("GOOGLE_SERVICE_ACCOUNT_JSON")
    drive_parent_id = required_env("GOOGLE_DRIVE_PARENT_FOLDER_ID")
    sheet_id = required_env("GOOGLE_SHEET_ID")
    sheet_tab = required_env("GOOGLE_SHEET_TAB")
    google = GoogleApis(service_account_json, sheet_id, sheet_tab)
    headers, rows = google.read_sheet_rows()
    ready_rows = [
        row for row in rows if sheet_row_is_eligible(row, target_post_id)
    ]
    ready_ids = ", ".join(row["post_id"] for row in ready_rows) or "(none)"
    print(f"Eligible post IDs read from Sheet: {ready_ids}")

    if ready_rows:
        drive_children = google.list_children(drive_parent_id)
        folders = build_folder_map(
            drive_children,
            {row["post_id"] for row in ready_rows},
        )
    else:
        folders = {}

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
                f"Skipping eligible post {row['post_id']}: no matching subfolder "
                "under the configured Drive parent folder."
            )
            continue
        candidates.append((row, folder))

    candidate_ids = ", ".join(row["post_id"] for row, _ in candidates) or "(none)"
    print(f"Eligible posts with matching Drive folders: {candidate_ids}")

    if not candidates:
        print(
            "No eligible Sheet row with a matching Drive subfolder; "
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
        cleanup_rows = (
            rows
            if target_post_id is None
            else [row for row in rows if row["post_id"] == target_post_id]
        )
        cleanup_posted_rows(google, cloudinary, headers, cleanup_rows)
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
        post_label = "READY" if target_post_id is None else "targeted"
        raise RuntimeError(
            f"Failed to {action} {len(failures)} {post_label} post(s): "
            f"{failed_ids}."
        )


if __name__ == "__main__":
    try:
        try:
            main()
        except Exception as error:
            print(
                f"{type(error).__name__}: {redact_diagnostic_text(error)}",
                file=sys.stderr,
            )
            raise SystemExit(1)
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise
