import asyncio
import argparse
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import requests
from PIL import Image


SCOPES = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
)
SHEET_COLUMNS = {
    "status": "F",
    "taken_at": "G",
    "created_at": "H",
    "posted_at": "I",
    "drive_folder_url": "J",
    "voice_engine": "K",
    "instagram_post_url": "L",
}
TRACE_HEADERS = {
    "generate": "generation_status",
    "media": "media_status",
    "cloudinary": "cloudinary_status",
    "publish": "instagram_status",
    "finalize": "finalize_status",
    "workflow_run_url": "workflow_run_url",
    "last_error": "last_error",
}
TRACE_COLUMN_LETTERS = {
    "generate": "M",
    "media": "N",
    "cloudinary": "O",
    "publish": "P",
    "finalize": "Q",
    "workflow_run_url": "R",
    "last_error": "S",
}
SLIDE_COUNT = 9
EDGE_TTS_ATTEMPTS = 3
EDGE_VOICE = "en-IN-PrabhatNeural"
ELEVENLABS_VOICE_ID = "pNInz6obpgDQGcFmaJgB"
POLL_INTERVAL_SECONDS = 10
CONTAINER_TIMEOUT_SECONDS = 300
MANIFEST_VERSION = 1
GEMINI_STORY_MODEL = "gemini-3.8-flash"
GEMINI_IMAGE_MODEL = "gemini-3.1-flash-image"

STYLE_ANCHOR = (
    "Respectful Indian devotional realistic comic-book illustration, dignified "
    "Mahabharata graphic-novel art, authentic Dwapara Yuga clothing and settings, "
    "consistent character appearances across all panels, sacred tilak where "
    "appropriate, warm divine golden lighting, expressive fine ink linework and "
    "rich painterly shading, broad epic composition, no modern objects, no "
    "embedded lettering, no captions, no logo, and no watermark."
)


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment value {name} is missing")
    return value


def now_ist():
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    return datetime.datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S IST")


def get_google_clients():
    import gspread
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    service_account = json.loads(required_env("GOOGLE_SERVICE_ACCOUNT_JSON"))
    credentials = Credentials.from_service_account_info(
        service_account,
        scopes=list(SCOPES),
    )
    spreadsheet = gspread.authorize(credentials).open_by_key(
        required_env("MBH_SHEET_ID")
    )
    return spreadsheet.sheet1, build("drive", "v3", credentials=credentials)


def _cell(row, index):
    return row[index].strip() if len(row) > index and row[index] else ""


def claim_next_pending_row(sheet, require_trace_headers=False):
    """Atomically claim the first PENDING row before any story generation begins."""
    rows = sheet.get_all_values()
    headers = rows[0] if rows else []
    for row_index, values in enumerate(rows[1:], start=2):
        if _cell(values, 5).upper() != "PENDING":
            continue

        trace_columns = _trace_columns(headers) if require_trace_headers else None
        taken_at = now_ist()
        sheet.update(
            values=[["TAKEN", taken_at]],
            range_name=f"F{row_index}:G{row_index}",
        )
        return {
            "row_idx": row_index,
            "story_id": _cell(values, 0),
            "title": _cell(values, 1),
            "source_ref": _cell(values, 2),
            "beats": _cell(values, 3),
            "format": _cell(values, 4).upper(),
            "taken_at": taken_at,
            "created_at": _cell(values, 7),
            "trace_columns": trace_columns,
        }
    return None


def update_sheet_cells(sheet, row_index, values_by_column):
    updates = [
        {
            "range": f"{column}{row_index}",
            "values": [[value]],
        }
        for column, value in values_by_column.items()
    ]
    sheet.batch_update(updates, value_input_option="RAW")


def pipeline_data_dir():
    return Path(os.environ.get("PIPELINE_DATA_DIR", "pipeline-data"))


def workflow_run_url():
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    if not repository or not run_id:
        return ""
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    return f"{server}/{repository}/actions/runs/{run_id}"


def _column_letter(column_number):
    letters = ""
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _column_index(column_letters):
    column_number = 0
    for character in column_letters:
        column_number = column_number * 26 + ord(character) - 64
    return column_number - 1


def _trace_columns(headers):
    header_lookup = {
        str(value).strip().casefold(): _column_letter(index)
        for index, value in enumerate(headers, start=1)
        if str(value).strip()
    }
    missing = [
        header
        for header in TRACE_HEADERS.values()
        if header.casefold() not in header_lookup
    ]
    if missing:
        raise RuntimeError(
            "Add these stage-tracing headers to row 1 of the Mahabharata "
            f"worksheet: {', '.join(missing)}"
        )
    return {
        key: header_lookup[header.casefold()]
        for key, header in TRACE_HEADERS.items()
    }


def _safe_error_text(error):
    message = str(error).strip() or type(error).__name__
    for key in (
        "GEMINI_API_KEY",
        "MBH_SHEET_ID",
        "MBH_DRIVE_FOLDER_ID",
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "ELEVENLABS_API_KEY",
        "CLOUDINARY_CLOUD_NAME",
        "CLOUDINARY_API_KEY",
        "CLOUDINARY_API_SECRET",
        "INSTAGRAM_ACCESS_TOKEN",
    ):
        secret = os.environ.get(key, "")
        if secret:
            message = message.replace(secret, "[redacted]")
    return " ".join(message.split())[:1000]


class StageTrace:
    def __init__(self, stage, inputs=None):
        self.stage = stage
        self.started_at = now_ist()
        self.inputs = inputs or {}
        self.events = []

    def record(self, name, **details):
        event = {
            "at": now_ist(),
            "event": name,
            **details,
        }
        self.events.append(event)
        print(json.dumps(event, sort_keys=True, default=str))

    def finish(self, status, outputs=None, error=None):
        report = {
            "stage": self.stage,
            "status": status,
            "started_at": self.started_at,
            "finished_at": now_ist(),
            "workflow_run_url": workflow_run_url(),
            "inputs": self.inputs,
            "outputs": outputs or {},
            "events": self.events,
        }
        if error is not None:
            report["error"] = _safe_error_text(error)
        report_dir = pipeline_data_dir() / "reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"{self.stage}.json"
        report_path.write_text(
            json.dumps(report, indent=2, sort_keys=True, default=str),
            encoding="utf-8",
        )
        print(f"{self.stage} stage report: {report_path}")
        return report


def _manifest_path():
    return pipeline_data_dir() / "manifest.json"


def save_pipeline_manifest(manifest):
    data_dir = pipeline_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    temporary_path = data_dir / "manifest.json.tmp"
    temporary_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary_path.replace(_manifest_path())


def load_pipeline_manifest():
    manifest_path = _manifest_path()
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Pipeline manifest is missing: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Pipeline manifest is unreadable: {error}") from error
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != MANIFEST_VERSION
        or not isinstance(manifest.get("story_found"), bool)
    ):
        raise ValueError("Pipeline manifest has an unsupported shape or version")
    return manifest


def _artifact_record(file_path):
    data_dir = pipeline_data_dir().resolve()
    resolved_path = Path(file_path).resolve()
    try:
        relative_path = resolved_path.relative_to(data_dir)
    except ValueError as error:
        raise ValueError("Pipeline artifacts must stay inside PIPELINE_DATA_DIR") from error
    digest = hashlib.sha256()
    size = 0
    with resolved_path.open("rb") as artifact:
        while True:
            chunk = artifact.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return {
        "path": str(relative_path).replace("\\", "/"),
        "bytes": size,
        "sha256": digest.hexdigest(),
    }


def _resolve_artifact(record):
    if not isinstance(record, dict):
        raise ValueError("Pipeline manifest contains an invalid artifact record")
    relative_path = record.get("path")
    if not isinstance(relative_path, str) or not relative_path:
        raise ValueError("Pipeline manifest artifact path is missing")
    data_dir = pipeline_data_dir().resolve()
    artifact_path = (data_dir / relative_path).resolve()
    try:
        artifact_path.relative_to(data_dir)
    except ValueError as error:
        raise ValueError("Pipeline artifact path escapes PIPELINE_DATA_DIR") from error
    if not artifact_path.is_file():
        raise FileNotFoundError(f"Pipeline artifact is missing: {relative_path}")
    if artifact_path.stat().st_size != record.get("bytes"):
        raise ValueError(f"Pipeline artifact size mismatch: {relative_path}")
    digest = hashlib.sha256()
    with artifact_path.open("rb") as artifact:
        while True:
            chunk = artifact.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    if digest.hexdigest() != record.get("sha256"):
        raise ValueError(f"Pipeline artifact checksum mismatch: {relative_path}")
    return artifact_path


def _verify_manifest_artifacts(manifest):
    artifacts = manifest.get("artifacts", {})
    if not isinstance(artifacts, dict):
        raise ValueError("Pipeline manifest artifacts must be an object")
    resolved = {}
    for name, records in artifacts.items():
        if not isinstance(records, list):
            raise ValueError(f"Manifest artifact list {name!r} is invalid")
        resolved[name] = [_resolve_artifact(record) for record in records]
    return resolved


def _write_sheet_checkpoint(
    sheet,
    row_index,
    columns,
    stage,
    status,
    error=None,
    row_status=None,
):
    values = {
        columns[stage]: status,
        columns["workflow_run_url"]: workflow_run_url(),
        columns["last_error"]: _safe_error_text(error) if error else "",
    }
    if error is not None:
        values[SHEET_COLUMNS["status"]] = row_status or _short_failure_reason(error)
    update_sheet_cells(sheet, row_index, values)


def validate_story_plan(plan):
    if not isinstance(plan, dict):
        raise ValueError("Gemini returned a story plan that is not a JSON object")

    narration = plan.get("narration_script")
    prompts = plan.get("slide_prompts")
    caption = plan.get("instagram_caption")
    if not isinstance(narration, str) or not narration.strip():
        raise ValueError("Generated narration script is missing")
    if (
        not isinstance(prompts, list)
        or len(prompts) != SLIDE_COUNT
        or any(not isinstance(prompt, str) or not prompt.strip() for prompt in prompts)
    ):
        raise ValueError(f"Gemini must return exactly {SLIDE_COUNT} non-empty slide prompts")
    if not isinstance(caption, str) or not caption.strip():
        raise ValueError("Generated Instagram caption is missing")
    return {
        "narration_script": narration.strip(),
        "slide_prompts": [prompt.strip() for prompt in prompts],
        "instagram_caption": caption.strip(),
    }


def generate_story_plan(story, client=None):
    """Generate source-grounded narration, nine panels, and a respectful caption."""
    from google import genai
    from google.genai import types

    if client is None:
        client = genai.Client(api_key=required_env("GEMINI_API_KEY"))
    prompt = f"""
You are a reverent Mahabharata storyteller and graphic-novel director. Create a
devotional, authentic narration and visual plan grounded in the supplied source.
Do not invent scriptural citations or details absent from the source; if a detail
is uncertain, omit it or describe it carefully.

Title: {story['title']}
Authentic Source & Reference: {story['source_ref']}
Story Summary / Key Beats: {story['beats']}

Requirements:
1. Uphold Indian devotional values and Sanatana Dharma with humility and respect.
2. Write narration_script as warm, natural spoken narration of about 120-145
   words, with natural pauses and a thoughtful dharma-centered closing.
3. Return exactly nine slide_prompts in story order. Keep character appearance,
   garments, ornaments, and setting consistent. Compose each as a single clear
   3:4 portrait panel intended for 1080x1440 output, with broad dignified framing.
   Do not request text, lettering, captions, logos, or watermarks in the art.
4. Write instagram_caption with a respectful opening, a concise moral takeaway,
   the source/reference as provided above, and relevant hashtags.

Return only valid JSON with keys narration_script, slide_prompts (nine strings),
and instagram_caption.
"""
    response = client.models.generate_content(
        model=GEMINI_STORY_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    if not getattr(response, "text", None):
        raise ValueError("Gemini returned an empty story plan")
    try:
        plan = json.loads(response.text)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("Gemini returned invalid JSON for the story plan") from error
    return validate_story_plan(plan)


def generate_comic_slides(slide_prompts, out_dir, client=None):
    """Generate nine consistent 1080x1440 devotional comic panels."""
    from google import genai
    from google.genai import types

    if len(slide_prompts) != SLIDE_COUNT:
        raise ValueError(f"Exactly {SLIDE_COUNT} slide prompts are required")
    if client is None:
        client = genai.Client(api_key=required_env("GEMINI_API_KEY"))

    output_dir = Path(out_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for index, scene in enumerate(slide_prompts, start=1):
        result = client.models.generate_images(
            model=GEMINI_IMAGE_MODEL,
            prompt=f"{STYLE_ANCHOR} Panel {index} of {SLIDE_COUNT}: {scene}",
            config=types.GenerateImagesConfig(
                number_of_images=1,
                aspect_ratio="3:4",
                output_mime_type="image/jpeg",
            ),
        )
        generated = getattr(result, "generated_images", None) or []
        if not generated or not getattr(generated[0], "image", None):
            raise RuntimeError(f"Gemini returned no image for panel {index}")
        image_bytes = generated[0].image.image_bytes
        if not image_bytes:
            raise RuntimeError(f"Gemini returned an empty image for panel {index}")

        output_path = output_dir / f"slide_{index:02d}.jpg"
        with Image.open(io.BytesIO(image_bytes)) as source:
            image = source.convert("RGB").resize(
                (1080, 1440),
                Image.Resampling.LANCZOS,
            )
            image.save(output_path, "JPEG", quality=94, optimize=True)
        paths.append(str(output_path))
        if index < SLIDE_COUNT:
            time.sleep(2)
    return paths


def _drive_query_value(value):
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _drive_list(drive_service, query):
    files = []
    page_token = None
    while True:
        response = drive_service.files().list(
            q=query,
            fields="nextPageToken, files(id,name,webViewLink)",
            pageSize=100,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            return files


def _get_or_create_drive_folder(drive_service, folder_name, parent_id):
    escaped_name = _drive_query_value(folder_name)
    query = (
        f"name = '{escaped_name}' and "
        "mimeType = 'application/vnd.google-apps.folder' and "
        f"'{_drive_query_value(parent_id)}' in parents and trashed = false"
    )
    matches = _drive_list(drive_service, query)
    if len(matches) > 1:
        raise RuntimeError(
            f"Multiple Drive story folders match {folder_name!r}; resolve duplicates"
        )
    if matches:
        folder = matches[0]
    else:
        folder = drive_service.files().create(
            body={
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            },
            fields="id,webViewLink",
            supportsAllDrives=True,
        ).execute()
    folder_id = folder.get("id")
    if not folder_id:
        raise RuntimeError("Google Drive did not return the story folder ID")
    folder_url = folder.get("webViewLink") or (
        f"https://drive.google.com/drive/folders/{folder_id}"
    )
    return folder_id, folder_url


def _upload_or_replace_drive_file(drive_service, folder_id, file_path):
    from googleapiclient.http import MediaFileUpload

    file_path = Path(file_path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Generated slide is missing: {file_path.name}")
    query = (
        f"name = '{_drive_query_value(file_path.name)}' and "
        f"'{_drive_query_value(folder_id)}' in parents and trashed = false"
    )
    matches = _drive_list(drive_service, query)
    if len(matches) > 1:
        raise RuntimeError(
            f"Multiple Drive files named {file_path.name!r} exist in the story folder"
        )
    media = MediaFileUpload(
        str(file_path),
        mimetype="image/jpeg",
        resumable=True,
    )
    if matches:
        drive_service.files().update(
            fileId=matches[0]["id"],
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        ).execute()
    else:
        drive_service.files().create(
            body={
                "name": file_path.name,
                "mimeType": "image/jpeg",
                "parents": [folder_id],
            },
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        ).execute()


def upload_assets_to_drive(drive_service, folder_name, file_paths):
    if len(file_paths) != SLIDE_COUNT:
        raise ValueError(f"Exactly {SLIDE_COUNT} slides must be uploaded to Drive")
    folder_id, folder_url = _get_or_create_drive_folder(
        drive_service,
        folder_name,
        required_env("MBH_DRIVE_FOLDER_ID"),
    )
    for file_path in file_paths:
        _upload_or_replace_drive_file(drive_service, folder_id, file_path)
    return folder_url


def _probe_media_duration(media_path):
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    duration = float(result.stdout.strip())
    if duration <= 0:
        raise ValueError("Generated voiceover has no playable duration")
    return duration


async def _save_edge_tts_with_retries(script_text, mp3_path, srt_path):
    import edge_tts

    last_error = None
    for attempt in range(EDGE_TTS_ATTEMPTS):
        try:
            communicator = edge_tts.Communicate(
                text=script_text,
                voice=EDGE_VOICE,
                rate="-2%",
            )
            await communicator.save(str(mp3_path), str(srt_path))
            if not Path(mp3_path).is_file() or Path(mp3_path).stat().st_size == 0:
                raise RuntimeError("edge-tts returned an empty audio file")
            return
        except Exception as error:
            last_error = error
            if attempt + 1 < EDGE_TTS_ATTEMPTS:
                await asyncio.sleep(min(2 ** attempt, 4))
    raise RuntimeError(
        f"edge-tts failed after {EDGE_TTS_ATTEMPTS} attempts: "
        f"{type(last_error).__name__}"
    ) from last_error


def generate_voiceover(script_text, mp3_path, srt_path):
    """Try ElevenLabs and fall back to retried edge-tts for any TTS/API failure."""
    mp3_path = Path(mp3_path)
    srt_path = Path(srt_path)
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    elevenlabs_key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if elevenlabs_key:
        try:
            response = requests.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}",
                headers={
                    "xi-api-key": elevenlabs_key,
                    "Content-Type": "application/json",
                },
                json={
                    "text": script_text,
                    "model_id": "eleven_multilingual_v2",
                    "voice_settings": {
                        "stability": 0.40,
                        "similarity_boost": 0.80,
                        "style": 0.35,
                    },
                },
                timeout=45,
            )
            if response.status_code == 200 and response.content:
                mp3_path.write_bytes(response.content)
                duration = _probe_media_duration(mp3_path)
                return duration, "ElevenLabs"
            print(
                f"ElevenLabs returned HTTP {response.status_code} or empty audio; "
                "falling back to edge-tts."
            )
        except Exception as error:
            print(
                f"ElevenLabs failed ({type(error).__name__}); "
                "falling back to edge-tts."
            )
            if mp3_path.exists():
                mp3_path.unlink()

    asyncio.run(_save_edge_tts_with_retries(script_text, mp3_path, srt_path))
    return _probe_media_duration(mp3_path), "edge-tts"


def render_reel_mp4(slide_paths, mp3_path, duration, out_mp4):
    """Center 3:4 panels over a blurred background in a synced 9:16 Reel."""
    if len(slide_paths) != SLIDE_COUNT:
        raise ValueError(f"Exactly {SLIDE_COUNT} slides are required for a Reel")
    if duration <= 0:
        raise ValueError("Voiceover duration must be positive")

    output_path = Path(out_mp4)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    segment_duration = duration / len(slide_paths)
    with tempfile.TemporaryDirectory(
        prefix="mbh-ffmpeg-",
        dir=tempfile.gettempdir(),
    ) as temp_dir:
        temp_path = Path(temp_dir)
        clip_paths = []
        video_filter = (
            "split[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=28:12[bg_blur];"
            "[fg]scale=1080:1440[fg_sharp];"
            "[bg_blur][fg_sharp]overlay=(W-w)/2:(H-h)/2,format=yuv420p"
        )
        for index, image_path in enumerate(slide_paths):
            clip_path = temp_path / f"clip_{index:02d}.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loop",
                    "1",
                    "-framerate",
                    "30",
                    "-i",
                    str(image_path),
                    "-t",
                    f"{segment_duration:.3f}",
                    "-vf",
                    video_filter,
                    "-r",
                    "30",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(clip_path),
                ],
                check=True,
                timeout=180,
                capture_output=True,
            )
            clip_paths.append(clip_path)

        concat_file = temp_path / "list.txt"
        with concat_file.open("w", encoding="utf-8") as file:
            for clip_path in clip_paths:
                escaped_path = str(clip_path.resolve()).replace("'", "'\\''")
                file.write(f"file '{escaped_path}'\n")
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-i",
                str(mp3_path),
                "-t",
                f"{duration:.3f}",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-shortest",
                "-movflags",
                "+faststart",
                str(output_path),
            ],
            check=True,
            timeout=300,
            capture_output=True,
        )
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError("FFmpeg did not create a Reel video")


def _meta_graph_version():
    version = required_env("META_GRAPH_API_VERSION")
    if not re.fullmatch(r"v\d+\.\d+", version):
        raise ValueError("META_GRAPH_API_VERSION must look like vN.N")
    return version


def graph_base():
    return (
        "https://graph.facebook.com/"
        f"{_meta_graph_version()}/{required_env('INSTAGRAM_USER_ID')}"
    )


class PublishOutcomeUnknown(RuntimeError):
    pass


class PublishRetryBlocked(RuntimeError):
    pass


def graph_request(method, url, **kwargs):
    try:
        response = requests.request(method, url, **kwargs)
    except requests.RequestException as error:
        raise RuntimeError(
            f"Instagram Graph API network request failed ({type(error).__name__})"
        ) from None
    try:
        response.raise_for_status()
    except requests.HTTPError:
        raise RuntimeError(
            f"Instagram Graph API returned HTTP {response.status_code}"
        ) from None
    try:
        data = response.json()
    except ValueError:
        raise RuntimeError("Instagram Graph API returned invalid JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("Instagram Graph API returned an unexpected response")
    if data.get("error"):
        api_error = data["error"]
        if isinstance(api_error, dict):
            message = str(api_error.get("message", "request failed"))[:240]
            code = api_error.get("code")
            code_text = f" (code {code})" if code is not None else ""
            raise RuntimeError(f"Instagram Graph API error{code_text}: {message}")
        raise RuntimeError("Instagram Graph API reported an error")
    return data


def wait_for_container(container_id, timeout=CONTAINER_TIMEOUT_SECONDS):
    url = f"https://graph.facebook.com/{_meta_graph_version()}/{container_id}"
    deadline = time.monotonic() + timeout
    while True:
        state = graph_request(
            "GET",
            url,
            params={
                "fields": "status_code,status",
                "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
            },
            timeout=15,
        )
        status = (state.get("status_code") or state.get("status") or "").upper()
        if status == "FINISHED":
            return
        if status in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"Instagram media container reached {status}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Instagram media container did not reach FINISHED within {timeout}s"
            )
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))


def _publish_container(container_id):
    try:
        published = graph_request(
            "POST",
            f"{graph_base()}/media_publish",
            data={
                "creation_id": container_id,
                "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
            },
            timeout=30,
        )
    except Exception:
        raise PublishOutcomeUnknown(
            "Instagram publish may have been accepted; verify the account before "
            "retrying this story."
        ) from None
    media_id = published.get("id")
    if not media_id:
        raise PublishOutcomeUnknown(
            "Instagram may have published the media but returned no media ID; "
            "verify the account before retrying."
        )
    try:
        media = graph_request(
            "GET",
            f"https://graph.facebook.com/{_meta_graph_version()}/{media_id}",
            params={
                "fields": "permalink",
                "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
            },
            timeout=15,
        )
    except Exception:
        raise PublishOutcomeUnknown(
            "Instagram confirmed the publish request but the permalink lookup "
            "failed; verify the account before retrying."
        ) from None
    permalink = media.get("permalink")
    if not permalink:
        raise PublishOutcomeUnknown(
            "Instagram published the media but returned no permalink; verify "
            "the account before retrying."
        )
    return permalink


def publish_reel(video_url, caption):
    container = graph_request(
        "POST",
        f"{graph_base()}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true",
            "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
        },
        timeout=30,
    )
    container_id = container.get("id")
    if not container_id:
        raise RuntimeError("Instagram did not return a Reel container ID")
    wait_for_container(container_id)
    return _publish_container(container_id)


def configure_cloudinary():
    import cloudinary
    import cloudinary.uploader

    cloudinary.config(
        cloud_name=required_env("CLOUDINARY_CLOUD_NAME"),
        api_key=required_env("CLOUDINARY_API_KEY"),
        api_secret=required_env("CLOUDINARY_API_SECRET"),
        secure=True,
    )
    return cloudinary.uploader


def verify_cloudinary_asset(url, expected_type):
    try:
        response = requests.get(url, stream=True, timeout=30)
        response.raise_for_status()
    except requests.RequestException as error:
        raise RuntimeError(
            f"Cloudinary {expected_type} URL could not be fetched "
            f"({type(error).__name__})"
        ) from None
    try:
        content_type = response.headers.get("Content-Type", "").lower()
        if not content_type.startswith(f"{expected_type}/"):
            raise RuntimeError(
                f"Cloudinary asset has unexpected content type {content_type!r}"
            )
    finally:
        response.close()


def upload_carousel_images(slide_paths, story_id, uploader=None, on_uploaded=None):
    """Upload framed 1080x1350 slides and verify each URL is publicly readable."""
    if len(slide_paths) != SLIDE_COUNT:
        raise ValueError(f"Exactly {SLIDE_COUNT} slides are required for a carousel")
    uploader = uploader or configure_cloudinary()
    image_urls = []
    for index, image_path in enumerate(slide_paths, start=1):
        uploaded = uploader.upload(
            image_path,
            folder=f"mahabharata_carousels/{story_id}",
            public_id=f"slide_{index:02d}",
            overwrite=True,
            transformation=[
                {
                    "width": 1080,
                    "height": 1350,
                    "crop": "pad",
                    "background": "auto:predominant",
                },
                {"quality": "auto:best", "fetch_format": "jpg"},
            ],
        )
        image_url = uploaded.get("secure_url")
        if not image_url:
            raise RuntimeError(f"Cloudinary returned no URL for slide {index}")
        verify_cloudinary_asset(image_url, "image")
        image_urls.append(image_url)
        if on_uploaded is not None:
            on_uploaded(index, image_url)
    return image_urls


def publish_carousel_urls(image_urls, caption):
    if not 2 <= len(image_urls) <= 10:
        raise ValueError("Instagram carousels require between 2 and 10 image URLs")
    child_ids = []
    for index, image_url in enumerate(image_urls, start=1):
        child = graph_request(
            "POST",
            f"{graph_base()}/media",
            data={
                "image_url": image_url,
                "is_carousel_item": "true",
                "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
            },
            timeout=30,
        )
        child_id = child.get("id")
        if not child_id:
            raise RuntimeError(
                f"Instagram returned no carousel child container for slide {index}"
            )
        wait_for_container(child_id)
        child_ids.append(child_id)
        if index < len(image_urls):
            time.sleep(1)

    parent = graph_request(
        "POST",
        f"{graph_base()}/media",
        data={
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
            "caption": caption,
            "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
        },
        timeout=30,
    )
    parent_id = parent.get("id")
    if not parent_id:
        raise RuntimeError("Instagram did not return a carousel container ID")
    wait_for_container(parent_id)
    return _publish_container(parent_id)


def publish_carousel(slide_paths, caption, story_id, uploader=None):
    """Upload Cloudinary slides and publish a carousel; kept for direct callers."""
    image_urls = upload_carousel_images(slide_paths, story_id, uploader)
    return publish_carousel_urls(image_urls, caption)


def _short_failure_reason(error):
    message = str(error).strip() or type(error).__name__
    for key in (
        "GEMINI_API_KEY",
        "MBH_SHEET_ID",
        "MBH_DRIVE_FOLDER_ID",
        "GOOGLE_SERVICE_ACCOUNT_JSON",
        "ELEVENLABS_API_KEY",
        "CLOUDINARY_CLOUD_NAME",
        "CLOUDINARY_API_KEY",
        "CLOUDINARY_API_SECRET",
        "INSTAGRAM_ACCESS_TOKEN",
    ):
        secret = os.environ.get(key, "")
        if secret:
            message = message.replace(secret, "[redacted]")
    message = " ".join(message.split())
    return f"FAILED: {message[:120]}"


def process_claimed_story(sheet, drive_service, story):
    row_index = story["row_idx"]
    story_id = story["story_id"] or "(missing story ID)"
    try:
        if not story["story_id"]:
            raise ValueError("The claimed row has no Story ID in column A")
        if not story["title"]:
            raise ValueError("The claimed row has no title in column B")
        if not story["source_ref"]:
            raise ValueError("The claimed row has no source reference in column C")
        if not story["beats"]:
            raise ValueError("The claimed row has no story beats in column D")
        if story["format"] not in {"REEL", "CAROUSEL", "BOTH"}:
            raise ValueError("Format in column E must be REEL, CAROUSEL, or BOTH")

        voice_engine = "N/A (Carousel Only)"
        permalinks = []
        created_at = story.get("created_at") or now_ist()
        with tempfile.TemporaryDirectory(
            prefix="mahabharata-",
            dir=tempfile.gettempdir(),
        ) as temp_dir:
            work_dir = Path(temp_dir)
            plan = generate_story_plan(
                {
                    "story_id": story["story_id"],
                    "title": story["title"],
                    "source_ref": story["source_ref"],
                    "beats": story["beats"],
                }
            )
            slides = generate_comic_slides(
                plan["slide_prompts"],
                work_dir / "slides",
            )
            folder_name = f"{story['story_id']} - {story['title']}".strip()[:180]
            drive_url = upload_assets_to_drive(drive_service, folder_name, slides)
            update_sheet_cells(
                sheet,
                row_index,
                {
                    SHEET_COLUMNS["status"]: "CREATED",
                    SHEET_COLUMNS["created_at"]: created_at,
                    SHEET_COLUMNS["drive_folder_url"]: drive_url,
                },
            )

            if story["format"] in {"REEL", "BOTH"}:
                audio_path = work_dir / "narration.mp3"
                subtitles_path = work_dir / "narration.srt"
                duration, voice_engine = generate_voiceover(
                    plan["narration_script"],
                    audio_path,
                    subtitles_path,
                )
                update_sheet_cells(
                    sheet,
                    row_index,
                    {SHEET_COLUMNS["voice_engine"]: voice_engine},
                )
                video_path = work_dir / "mahabharata_reel.mp4"
                render_reel_mp4(slides, audio_path, duration, video_path)
                uploader = configure_cloudinary()
                video_upload = uploader.upload(
                    str(video_path),
                    resource_type="video",
                    folder="mahabharata_reels",
                    public_id=f"story_{story['story_id']}",
                    overwrite=True,
                )
                video_url = video_upload.get("secure_url")
                if not video_url:
                    raise RuntimeError("Cloudinary returned no public Reel video URL")
                permalink = publish_reel(video_url, plan["instagram_caption"])
                permalinks.append(permalink)
                update_sheet_cells(
                    sheet,
                    row_index,
                    {SHEET_COLUMNS["instagram_post_url"]: " | ".join(permalinks)},
                )
            else:
                update_sheet_cells(
                    sheet,
                    row_index,
                    {SHEET_COLUMNS["voice_engine"]: voice_engine},
                )

            if story["format"] in {"CAROUSEL", "BOTH"}:
                permalink = publish_carousel(
                    slides,
                    plan["instagram_caption"],
                    story["story_id"],
                )
                permalinks.append(permalink)
                update_sheet_cells(
                    sheet,
                    row_index,
                    {SHEET_COLUMNS["instagram_post_url"]: " | ".join(permalinks)},
                )

        update_sheet_cells(
            sheet,
            row_index,
            {
                SHEET_COLUMNS["status"]: "POSTED",
                SHEET_COLUMNS["posted_at"]: now_ist(),
                SHEET_COLUMNS["voice_engine"]: voice_engine,
                SHEET_COLUMNS["instagram_post_url"]: " | ".join(permalinks),
            },
        )
        print(f"Completed Mahabharata story {story_id}: {' | '.join(permalinks)}")
    except Exception as error:
        failure_status = _short_failure_reason(error)
        try:
            sheet.update_cell(row_index, 6, failure_status)
        except Exception as sheet_error:
            raise RuntimeError(
                f"Story {story_id} failed ({failure_status}); also could not "
                f"record FAILED status ({type(sheet_error).__name__})"
            ) from None
        raise RuntimeError(f"Story {story_id} failed: {failure_status}") from None


def _validate_claimed_story(story):
    required_fields = {
        "story_id": "Story ID in column A",
        "title": "title in column B",
        "source_ref": "source reference in column C",
        "beats": "story beats in column D",
    }
    for field, label in required_fields.items():
        if not story.get(field):
            raise ValueError(f"The claimed row has no {label}")
    if story.get("format") not in {"REEL", "CAROUSEL", "BOTH"}:
        raise ValueError("Format in column E must be REEL, CAROUSEL, or BOTH")


def _story_manifest_data(story):
    return {
        "row_idx": story["row_idx"],
        "story_id": story["story_id"],
        "title": story["title"],
        "source_ref": story["source_ref"],
        "beats": story["beats"],
        "format": story["format"],
        "taken_at": story["taken_at"],
        "created_at": story.get("created_at", ""),
    }


def _record_artifacts(manifest, artifact_name, paths):
    manifest.setdefault("artifacts", {})[artifact_name] = [
        _artifact_record(path) for path in paths
    ]


def _find_sheet_row_for_current_run(sheet, columns):
    run_url = workflow_run_url()
    if not run_url:
        return None
    rows = sheet.get_all_values()
    workflow_column = columns["workflow_run_url"]
    workflow_index = _column_index(workflow_column)
    return next(
        (
            (row_index, row)
            for row_index, row in enumerate(rows[1:], start=2)
            if _cell(row, workflow_index) == run_url
        ),
        None,
    )


def _mark_current_run_failed(stage, error, trace):
    try:
        sheet, _ = get_google_clients()
        columns = _trace_columns(sheet.row_values(1))
        match = _find_sheet_row_for_current_run(sheet, columns)
        if match is None:
            trace.record(
                "failure_not_written_to_sheet",
                reason="No row contains this workflow run URL",
            )
            return
        row_index, row = match
        status_column = columns[stage]
        current_stage_status = _cell(row, _column_index(status_column))
        if current_stage_status in {"FAILED", "NEEDS_REVIEW"}:
            return
        _write_sheet_checkpoint(
            sheet,
            row_index,
            columns,
            stage,
            "FAILED",
            error,
        )
        trace.record("failure_written_to_sheet", stage=stage, row=row_index)
    except Exception as sheet_error:
        trace.record(
            "failure_sheet_update_failed",
            stage=stage,
            error=type(sheet_error).__name__,
        )


def _finish_failed_stage(stage, error, trace, sheet=None, row_index=None, columns=None):
    stage_status = (
        "NEEDS_REVIEW" if isinstance(error, PublishOutcomeUnknown) else "FAILED"
    )
    row_status = _short_failure_reason(error)
    if sheet is not None and row_index is not None and columns is not None:
        try:
            _write_sheet_checkpoint(
                sheet,
                row_index,
                columns,
                stage,
                stage_status,
                error,
                row_status=row_status,
            )
        except Exception as sheet_error:
            trace.record(
                "failure_sheet_update_failed",
                stage=stage,
                error=type(sheet_error).__name__,
            )
    trace.record("stage_failed", stage=stage, error=_safe_error_text(error))
    trace.finish("FAILED", error=error)
    raise RuntimeError(
        f"{stage} stage failed: {row_status}"
    ) from None


def run_generate_stage():
    trace = StageTrace("generate")
    sheet = None
    story = None
    columns = None
    manifest = None
    try:
        sheet, drive_service = get_google_clients()
        story = None
        rows = sheet.get_all_values()
        header_names = {
            str(value).strip().casefold()
            for value in (rows[0] if rows else [])
        }
        if all(header.casefold() in header_names for header in TRACE_HEADERS.values()):
            columns = _trace_columns(rows[0])
            match = _find_sheet_row_for_current_run(sheet, columns)
            if match is not None:
                row_index, row = match
                generation_status = _cell(
                    row,
                    _column_index(columns["generate"]),
                )
                if (
                    generation_status in {"RUNNING", "FAILED", "SUCCEEDED"}
                    and _cell(row, _column_index(SHEET_COLUMNS["status"])).upper()
                    != "POSTED"
                ):
                    story = {
                        "row_idx": row_index,
                        "story_id": _cell(row, 0),
                        "title": _cell(row, 1),
                        "source_ref": _cell(row, 2),
                        "beats": _cell(row, 3),
                        "format": _cell(row, 4).upper(),
                        "taken_at": _cell(row, _column_index(SHEET_COLUMNS["taken_at"])),
                        "created_at": _cell(row, _column_index(SHEET_COLUMNS["created_at"])),
                        "trace_columns": columns,
                    }
                    trace.record(
                        "resuming_claimed_story",
                        row=row_index,
                        story_id=story["story_id"],
                        previous_generation_status=generation_status,
                    )
        if story is None:
            story = claim_next_pending_row(sheet, require_trace_headers=True)
        if story is None:
            manifest = {
                "schema_version": MANIFEST_VERSION,
                "story_found": False,
                "stages": {"generate": "SKIPPED"},
                "artifacts": {},
            }
            save_pipeline_manifest(manifest)
            trace.record("no_pending_story")
            trace.finish("SKIPPED", outputs={"story_found": False})
            return 0

        columns = story["trace_columns"]
        row_index = story["row_idx"]
        manifest = {
            "schema_version": MANIFEST_VERSION,
            "story_found": True,
            "story": _story_manifest_data(story),
            "workflow_run_url": workflow_run_url(),
            "stages": {"generate": "RUNNING"},
            "artifacts": {},
            "published_urls": [],
        }
        trace.inputs = {
            "row": row_index,
            "story_id": story["story_id"],
            "format": story["format"],
        }
        save_pipeline_manifest(manifest)
        _write_sheet_checkpoint(
            sheet,
            row_index,
            columns,
            "generate",
            "RUNNING",
        )
        trace.record("row_claimed", row=row_index, story_id=story["story_id"])
        _validate_claimed_story(story)

        plan = generate_story_plan(story)
        manifest["story_plan"] = plan
        trace.record(
            "story_plan_generated",
            narration_characters=len(plan["narration_script"]),
            slide_prompt_count=len(plan["slide_prompts"]),
            caption_characters=len(plan["instagram_caption"]),
        )
        save_pipeline_manifest(manifest)

        slide_dir = pipeline_data_dir() / "slides"
        slides = generate_comic_slides(plan["slide_prompts"], slide_dir)
        _record_artifacts(manifest, "slides", slides)
        trace.record("slides_generated", count=len(slides))
        save_pipeline_manifest(manifest)

        folder_name = f"{story['story_id']} - {story['title']}".strip()[:180]
        drive_url = upload_assets_to_drive(drive_service, folder_name, slides)
        manifest["drive_folder_url"] = drive_url
        manifest["stages"]["generate"] = "SUCCEEDED"
        update_sheet_cells(
            sheet,
            row_index,
            {
                SHEET_COLUMNS["status"]: "CREATED",
                SHEET_COLUMNS["created_at"]: story.get("created_at") or now_ist(),
                SHEET_COLUMNS["drive_folder_url"]: drive_url,
                columns["generate"]: "SUCCEEDED",
                columns["workflow_run_url"]: workflow_run_url(),
                columns["last_error"]: "",
            },
        )
        save_pipeline_manifest(manifest)
        trace.record(
            "drive_assets_uploaded",
            count=len(slides),
            drive_folder_url=drive_url,
        )
        trace.finish(
            "SUCCEEDED",
            outputs={
                "story_found": True,
                "story_id": story["story_id"],
                "slide_count": len(slides),
                "drive_folder_url": drive_url,
            },
        )
        return 0
    except Exception as error:
        if story is not None and sheet is not None and columns is not None:
            try:
                _write_sheet_checkpoint(
                    sheet,
                    story["row_idx"],
                    columns,
                    "generate",
                    "FAILED",
                    error,
                )
            except Exception as sheet_error:
                trace.record(
                    "failure_sheet_update_failed",
                    stage="generate",
                    error=type(sheet_error).__name__,
                )
        if manifest is not None:
            manifest.setdefault("stages", {})["generate"] = "FAILED"
            manifest["error"] = _safe_error_text(error)
            try:
                partial_slides = sorted(
                    (pipeline_data_dir() / "slides").glob("slide_*.jpg")
                )
                if partial_slides:
                    _record_artifacts(manifest, "slides", partial_slides)
                save_pipeline_manifest(manifest)
            except OSError as manifest_error:
                trace.record(
                    "manifest_write_failed",
                    error=type(manifest_error).__name__,
                )
        trace.record("stage_failed", stage="generate", error=_safe_error_text(error))
        trace.finish("FAILED", error=error)
        raise RuntimeError(
            f"generate stage failed: {_short_failure_reason(error)}"
        ) from None


def _stage_context(stage):
    manifest = load_pipeline_manifest()
    if not manifest["story_found"]:
        return manifest, None, None, None, {}
    story = manifest.get("story")
    if not isinstance(story, dict) or not isinstance(story.get("row_idx"), int):
        raise ValueError("Pipeline manifest is missing a valid claimed row")
    sheet, _ = get_google_clients()
    columns = _trace_columns(sheet.row_values(1))
    return manifest, sheet, columns, story["row_idx"], _verify_manifest_artifacts(manifest)


def _run_media_stage(manifest, artifacts, sheet, columns, trace):
    story = manifest["story"]
    story_format = story["format"]
    if story_format == "CAROUSEL":
        engine = "N/A (Carousel Only)"
        manifest["voice_engine"] = engine
        update_sheet_cells(
            sheet,
            story["row_idx"],
            {SHEET_COLUMNS["voice_engine"]: engine},
        )
        trace.record("audio_video_skipped", reason="CAROUSEL format")
        return {
            "stage_status": "SKIPPED",
            "voice_engine": engine,
            "video_created": False,
        }

    narration = manifest["story_plan"]["narration_script"]
    audio_path = pipeline_data_dir() / "media" / "narration.mp3"
    subtitles_path = pipeline_data_dir() / "media" / "narration.srt"
    duration, engine = generate_voiceover(narration, audio_path, subtitles_path)
    manifest["voice_engine"] = engine
    manifest["audio_duration_seconds"] = duration
    manifest["artifacts"]["audio"] = [_artifact_record(audio_path)]
    if subtitles_path.is_file():
        manifest["artifacts"]["subtitles"] = [_artifact_record(subtitles_path)]
    update_sheet_cells(
        sheet,
        story["row_idx"],
        {SHEET_COLUMNS["voice_engine"]: engine},
    )
    trace.record(
        "voiceover_created",
        engine=engine,
        duration_seconds=duration,
        bytes=audio_path.stat().st_size,
    )
    save_pipeline_manifest(manifest)

    slide_paths = artifacts["slides"]
    video_path = pipeline_data_dir() / "media" / "mahabharata_reel.mp4"
    render_reel_mp4(slide_paths, audio_path, duration, video_path)
    manifest["artifacts"]["video"] = [_artifact_record(video_path)]
    trace.record(
        "reel_video_created",
        bytes=video_path.stat().st_size,
        dimensions="1080x1920",
    )
    save_pipeline_manifest(manifest)
    return {
        "voice_engine": engine,
        "voice_duration_seconds": duration,
        "video_created": True,
        "video_bytes": video_path.stat().st_size,
    }


def _run_cloudinary_stage(manifest, artifacts, sheet, columns, trace):
    story = manifest["story"]
    uploader = configure_cloudinary()
    cloudinary_outputs = {}
    story_format = story["format"]
    if story_format in {"REEL", "BOTH"}:
        video_path = artifacts["video"][0]
        uploaded = uploader.upload(
            str(video_path),
            resource_type="video",
            folder="mahabharata_reels",
            public_id=f"story_{story['story_id']}",
            overwrite=True,
        )
        video_url = uploaded.get("secure_url")
        if not video_url:
            raise RuntimeError("Cloudinary returned no public Reel video URL")
        verify_cloudinary_asset(video_url, "video")
        cloudinary_outputs["video_url"] = video_url
        manifest["cloudinary"] = cloudinary_outputs
        save_pipeline_manifest(manifest)
        trace.record("reel_uploaded_and_verified", video_url=video_url)

    if story_format in {"CAROUSEL", "BOTH"}:
        def record_image(index, image_url):
            cloudinary_outputs.setdefault("carousel_image_urls", []).append(image_url)
            manifest["cloudinary"] = cloudinary_outputs
            save_pipeline_manifest(manifest)
            trace.record(
                "carousel_image_uploaded_and_verified",
                index=index,
                image_url=image_url,
            )

        image_urls = upload_carousel_images(
            artifacts["slides"],
            story["story_id"],
            uploader=uploader,
            on_uploaded=record_image,
        )
        cloudinary_outputs["carousel_image_urls"] = image_urls
    manifest["cloudinary"] = cloudinary_outputs
    save_pipeline_manifest(manifest)
    return {
        "video_uploaded": bool(cloudinary_outputs.get("video_url")),
        "carousel_images_uploaded": len(
            cloudinary_outputs.get("carousel_image_urls", [])
        ),
        "cloudinary_urls": cloudinary_outputs,
    }


def _run_publish_stage(manifest, artifacts, sheet, columns, trace):
    story = manifest["story"]
    plan = manifest["story_plan"]
    uploaded = manifest.get("cloudinary", {})
    published_urls = manifest.setdefault("published_urls", [])

    def save_permalink(url, media_format):
        published_urls.append(url)
        manifest["published_urls"] = published_urls
        save_pipeline_manifest(manifest)
        update_sheet_cells(
            sheet,
            story["row_idx"],
            {SHEET_COLUMNS["instagram_post_url"]: " | ".join(published_urls)},
        )
        trace.record(
            "instagram_post_confirmed",
            format=media_format,
            permalink=url,
        )

    if story["format"] in {"REEL", "BOTH"}:
        video_url = uploaded.get("video_url")
        if not video_url:
            raise ValueError("Cloudinary artifact has no verified Reel video URL")
        save_permalink(
            publish_reel(video_url, plan["instagram_caption"]),
            "REEL",
        )
    if story["format"] in {"CAROUSEL", "BOTH"}:
        image_urls = uploaded.get("carousel_image_urls", [])
        if len(image_urls) != SLIDE_COUNT:
            raise ValueError(
                f"Expected {SLIDE_COUNT} verified carousel images, got {len(image_urls)}"
            )
        save_permalink(
            publish_carousel_urls(image_urls, plan["instagram_caption"]),
            "CAROUSEL",
        )
    expected_count = 2 if story["format"] == "BOTH" else 1
    if len(published_urls) != expected_count:
        raise ValueError("The number of published Instagram URLs does not match Format")
    return {
        "published_count": len(published_urls),
        "instagram_urls": published_urls,
    }


def _run_finalize_stage(manifest, artifacts, sheet, columns, trace):
    story = manifest["story"]
    published_urls = manifest.get("published_urls", [])
    expected_count = 2 if story["format"] == "BOTH" else 1
    if len(published_urls) != expected_count or any(
        not isinstance(url, str) or not url.startswith("https://")
        for url in published_urls
    ):
        raise ValueError("Cannot finalize: required Instagram permalink(s) are missing")
    return {
        "story_id": story["story_id"],
        "published_count": len(published_urls),
        "instagram_urls": published_urls,
        "voice_engine": manifest.get("voice_engine", "N/A (Carousel Only)"),
    }


def run_existing_stage(stage):
    trace = StageTrace(stage)
    sheet = None
    columns = None
    manifest = None
    row_index = None
    try:
        manifest, sheet, columns, row_index, artifacts = _stage_context(stage)
        if not manifest["story_found"]:
            trace.record("upstream_no_pending_story")
            trace.finish("SKIPPED", outputs={"story_found": False})
            return 0
        story = manifest["story"]
        trace.inputs = {
            "row": row_index,
            "story_id": story["story_id"],
            "format": story["format"],
            "available_artifacts": sorted(artifacts),
        }
        current_stage_status = _cell(
            sheet.row_values(row_index),
            _column_index(columns[stage]),
        )
        if stage == "publish" and current_stage_status == "SUCCEEDED":
            permalink_cell = _cell(
                sheet.row_values(row_index),
                _column_index(SHEET_COLUMNS["instagram_post_url"]),
            )
            manifest["published_urls"] = [
                url.strip()
                for url in permalink_cell.split("|")
                if url.strip()
            ]
            save_pipeline_manifest(manifest)
        if current_stage_status in {"SUCCEEDED", "SKIPPED"}:
            trace.record(
                "stage_already_complete",
                stage=stage,
                status=current_stage_status,
            )
            trace.finish(
                "SKIPPED",
                outputs={
                    "stage_status": current_stage_status,
                    "reason": "The Sheet checkpoint prevents repeating completed work",
                },
            )
            return 0
        if stage == "publish" and current_stage_status in {
            "RUNNING",
            "NEEDS_REVIEW",
        }:
            raise PublishRetryBlocked(
                "Instagram publishing was already started but not safely confirmed; "
                "check Instagram before retrying to avoid duplicate posts."
            )
        _write_sheet_checkpoint(
            sheet,
            row_index,
            columns,
            stage,
            "RUNNING",
        )
        trace.record("stage_started", stage=stage, row=row_index)
        handlers = {
            "media": _run_media_stage,
            "cloudinary": _run_cloudinary_stage,
            "publish": _run_publish_stage,
            "finalize": _run_finalize_stage,
        }
        outputs = handlers[stage](manifest, artifacts, sheet, columns, trace)
        stage_status = outputs.pop("stage_status", "SUCCEEDED")
        manifest.setdefault("stages", {})[stage] = stage_status
        if stage == "finalize":
            update_sheet_cells(
                sheet,
                row_index,
                {
                    SHEET_COLUMNS["status"]: "POSTED",
                    SHEET_COLUMNS["posted_at"]: now_ist(),
                    SHEET_COLUMNS["voice_engine"]: manifest.get(
                        "voice_engine",
                        "N/A (Carousel Only)",
                    ),
                    SHEET_COLUMNS["instagram_post_url"]: " | ".join(
                        manifest["published_urls"]
                    ),
                    columns["finalize"]: "SUCCEEDED",
                    columns["workflow_run_url"]: workflow_run_url(),
                    columns["last_error"]: "",
                },
            )
        else:
            _write_sheet_checkpoint(
                sheet,
                row_index,
                columns,
                stage,
                stage_status,
            )
        save_pipeline_manifest(manifest)
        trace.finish(
            "SUCCEEDED",
            outputs={
                "stage_status": stage_status,
                **outputs,
            },
        )
        return 0
    except PublishRetryBlocked as error:
        if sheet is not None and row_index is not None and columns is not None:
            _write_sheet_checkpoint(
                sheet,
                row_index,
                columns,
                stage,
                "NEEDS_REVIEW",
                error,
                row_status=_short_failure_reason(error),
            )
        trace.record("publish_retry_blocked", error=_safe_error_text(error))
        trace.finish("NEEDS_REVIEW", error=error)
        raise RuntimeError(
            f"publish stage blocked for safety: {_short_failure_reason(error)}"
        ) from None
    except Exception as error:
        if manifest is None or sheet is None or columns is None or row_index is None:
            _mark_current_run_failed(stage, error, trace)
        _finish_failed_stage(
            stage,
            error,
            trace,
            sheet,
            row_index,
            columns,
        )


def run_reconcile_stage(job_results, story_found):
    trace = StageTrace("reconcile", inputs={"job_results": job_results})
    if not story_found:
        trace.record("no_claimed_story_to_reconcile")
        trace.finish("SKIPPED", outputs={"story_found": False})
        return 0
    failed_stage = next(
        (
            stage
            for stage in ("generate", "media", "cloudinary", "publish")
            if job_results.get(stage) not in {"success", "skipped"}
        ),
        None,
    )
    if failed_stage is None:
        trace.record("no_failed_upstream_stage")
        trace.finish("SUCCEEDED", outputs={"reconciled": False})
        return 0
    message = (
        f"{failed_stage} job ended with result "
        f"{job_results.get(failed_stage)} before its normal checkpoint completed"
    )
    _mark_current_run_failed(failed_stage, RuntimeError(message), trace)
    trace.finish(
        "SUCCEEDED",
        outputs={"reconciled": True, "failed_stage": failed_stage},
    )
    return 0


def main(stage=None):
    parser = argparse.ArgumentParser(description="Run one Mahabharata pipeline stage")
    parser.add_argument(
        "--stage",
        choices=("generate", "media", "cloudinary", "publish", "finalize", "reconcile"),
    )
    if stage is None:
        stage = parser.parse_args().stage
    if stage == "generate":
        return run_generate_stage()
    if stage in {"media", "cloudinary", "publish", "finalize"}:
        return run_existing_stage(stage)
    if stage == "reconcile":
        job_results = {
            name: os.environ.get(f"{name.upper()}_JOB_RESULT", "unknown")
            for name in ("generate", "media", "cloudinary", "publish")
        }
        story_found = os.environ.get("STORY_FOUND", "").lower() == "true"
        return run_reconcile_stage(job_results, story_found)
    parser.error("Pass --stage with a supported stage name")


if __name__ == "__main__":
    raise SystemExit(main())
