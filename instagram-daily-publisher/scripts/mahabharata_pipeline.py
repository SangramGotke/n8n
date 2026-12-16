import asyncio
import datetime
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
SLIDE_COUNT = 9
EDGE_TTS_ATTEMPTS = 3
EDGE_VOICE = "en-IN-PrabhatNeural"
ELEVENLABS_VOICE_ID = "pNInz6obpgDQGcFmaJgB"
POLL_INTERVAL_SECONDS = 10
CONTAINER_TIMEOUT_SECONDS = 300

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


def claim_next_pending_row(sheet):
    """Atomically claim the first PENDING row before any story generation begins."""
    for row_index, values in enumerate(sheet.get_all_values()[1:], start=2):
        if _cell(values, 5).upper() != "PENDING":
            continue

        taken_at = now_ist()
        sheet.update(f"F{row_index}:G{row_index}", [["TAKEN", taken_at]])
        return {
            "row_idx": row_index,
            "story_id": _cell(values, 0),
            "title": _cell(values, 1),
            "source_ref": _cell(values, 2),
            "beats": _cell(values, 3),
            "format": _cell(values, 4).upper(),
            "taken_at": taken_at,
            "created_at": _cell(values, 7),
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
        model="gemini-2.5-pro",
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
            model="gemini-3.1-flash-image",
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
    published = graph_request(
        "POST",
        f"{graph_base()}/media_publish",
        data={
            "creation_id": container_id,
            "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
        },
        timeout=30,
    )
    media_id = published.get("id")
    if not media_id:
        raise RuntimeError("Instagram did not return the published media ID")
    media = graph_request(
        "GET",
        f"https://graph.facebook.com/{_meta_graph_version()}/{media_id}",
        params={
            "fields": "permalink",
            "access_token": required_env("INSTAGRAM_ACCESS_TOKEN"),
        },
        timeout=15,
    )
    permalink = media.get("permalink")
    if not permalink:
        raise RuntimeError("Instagram did not return a permalink for the post")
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


def publish_carousel(slide_paths, caption, story_id, uploader=None):
    """Frame nine panels as 1080x1350 Cloudinary JPEGs before Instagram upload."""
    if len(slide_paths) != SLIDE_COUNT:
        raise ValueError(f"Exactly {SLIDE_COUNT} slides are required for a carousel")
    uploader = uploader or configure_cloudinary()
    child_ids = []
    for index, image_path in enumerate(slide_paths, start=1):
        uploaded = uploader.upload(
            image_path,
            folder=f"mahabharata_carousels/{story_id}",
            public_id=f"slide_{index:02d}",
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


def main():
    sheet, drive_service = get_google_clients()
    story = claim_next_pending_row(sheet)
    if story is None:
        print("No PENDING Mahabharata stories found. Exiting cleanly.")
        return 0
    process_claimed_story(sheet, drive_service, story)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
