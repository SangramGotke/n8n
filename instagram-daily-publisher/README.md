# GitHub Actions Instagram carousel publisher

The workflow supports three triggers: manual **Run workflow**
(`workflow_dispatch`, defaulting to `prod`), the `insta_post_ready`
`repository_dispatch` event, and a scheduled `prod` run every 10 minutes
(`*/10 * * * *`, UTC). GitHub schedules are best-effort and may be delayed or
dropped. Each invocation reads the current Sheet queue; it does not rely on a
cached queue from a prior run. Manual runs offer two modes and an optional
`post_id` to limit processing to one row. A repository dispatch also limits
processing to `client_payload.post_id`; without a target ID, existing behavior
processes all eligible `READY` rows.

- **dev** downloads and stages selected eligible posts with matching Drive
  folders. It saves each returned Cloudinary `public_id` in the Sheet, leaves
  the row status unchanged, and does not call Instagram or delete assets.
- **prod** checks all `READY` rows, or only the requested `READY`/`DISPATCHED`
  row, uploads compressed images using stable Cloudinary public IDs (overwriting
  earlier staged originals), and publishes each carousel. After Instagram
  confirms a post, its row is marked `POSTED` with the media ID; assets are then
  deleted.

## Queue checks and publishing jobs

Every run reads `Prompts!A:Z` and checks each row's `status` without
case-sensitivity. Untargeted runs consider `READY` rows. When a target
`post_id` is supplied, only that row is selected, and its status may be `READY`
or `DISPATCHED` (the Apps Script dispatch handoff); unrelated rows are never
used as a fallback. Each candidate must have a unique numeric `post_id`, a
matching direct child Drive folder named `<post_id> - <Topic>`, 2-10 supported
image files, and a valid caption and hashtag list. Images are ordered by
filename, case-insensitively. A missing matching folder is logged and written
to `last_error`; invalid IDs are marked `NEEDS_REVIEW`. Other statuses are
ignored.

Production is split into dependent GitHub Actions jobs:

1. **Prepare:** read the queue and Drive folders, download each eligible image,
   apply EXIF orientation, preserve aspect ratio, resize to at most 1440 pixels
   on the longest edge, and encode as optimized progressive JPEG at quality 85.
   Transparent pixels are composited onto white. A manifest and the compressed
   files are passed to the next job as a one-day Actions artifact.
2. **Cloudinary:** upload each compressed image serially into the post's
   Cloudinary Dynamic Folder, saving each stable public ID to the Sheet as soon
   as Cloudinary confirms it. Verify the generated public HTTPS JPEG URL returns
   JPEG data before allowing publication. Before any Cloudinary upload for a
   post, validate every transferred file is inside the artifact directory and
   matches its recorded byte size and SHA-256 checksum; missing or changed
   files fail that post before upload. The Sheet stores public IDs, not image
   URLs; delivery URLs are generated from those IDs.
3. **Instagram (prod only):** wait 7 seconds after the upload job, reread the
   current Sheet row, use its caption and hashtags, create and poll the carousel
   containers, then publish. Only a confirmed Instagram media ID causes the row
   to become `POSTED`. Container readiness polling has a bounded 180-second
   deadline, including its retry/backoff delays. Dev ends after Cloudinary and
   keeps rows `READY`.

Each GitHub Actions job has a 60-minute maximum runtime. Application API calls
have per-request timeouts and transient operations are retried up to four times;
Instagram status polling stops at its 180-second deadline. GitHub may still
cancel a job or fail to upload an artifact after a runner-level failure, so
review the Actions log if the job summary says its diagnostic artifact was not
created.

Google and idempotent Cloudinary operations retry transient network, HTTP 408,
425, 429, and 5xx failures up to four attempts with exponential backoff and
jitter. Instagram container-status reads are retried. Instagram create and
publish POSTs are not automatically replayed when their outcome may be
uncertain, to avoid duplicate publishing. A failed or uncertain publish is
recorded as `NEEDS_REVIEW`; check Instagram before manually returning that row
to `READY`. A public-URL preflight catches common Cloudinary delivery problems,
but cannot guarantee that Instagram's own fetch will succeed.

## Job diagnostics and run reports

Each Prepare, Cloudinary, and Instagram job prints timestamped
`[job-diagnostics]` JSON events to its Actions log as it runs. Events include the
queue and matching Drive folders, ordered image inputs and byte sizes,
compressed artifact paths, Cloudinary IDs and URL checks, Instagram container
states and media IDs, Sheet status changes, cleanup results, and per-post
failures. The workflow summary shows each job's result and where to find its
full report.

The jobs pass `prepare.json` and `upload.json` with the existing pipeline
artifacts; the Instagram job publishes its own report and final manifest as
`instagram-publish-report`. These diagnostic artifacts are retained for one
day. Reports include required-setting presence, stage outputs, and partial
progress even when a post or job fails. If a job fails before the publisher
starts, its summary says no application report was created; use the failed
setup/action step in that job's log.

No new GitHub configuration is needed. Credentials are never printed;
resource IDs in job configuration are masked, and captions/hashtags and image
contents are excluded. Post IDs, Drive file names/IDs, Cloudinary public IDs,
Instagram container/media IDs, and image sizes are included to identify the
last successful operation.

## Drive and Sheet setup

1. Enable the Google Drive API and Google Sheets API in a Google Cloud project.
   Create a service account and store its JSON key as a GitHub Actions secret.
2. Share the `insta-posts` Drive parent folder with the service account email as
   a viewer. Share the publishing queue spreadsheet with that account as an
   editor.
3. Use a tab named `Prompts` and the columns in
   [`sheets/posts-template.csv`](sheets/posts-template.csv). Keep `post_id`
   unique and numeric, preferably stored as text if leading zeroes matter.
4. Create each Drive subfolder as `<post_id> - <Topic Title>`, for example
   `1 - Daily News`. The publisher matches the leading digits to the Sheet
   `post_id`, so the topic title may vary. Each folder should contain 2-10
   supported images directly inside. Prefix filenames with `01-`, `02-`, etc.
   to control carousel order.
5. Add or update the matching Sheet row with `caption` and `hashtags`. Set
   `status` to `READY` only when the folder and caption are complete. Production
   changes the row to `PROCESSING`, then `POSTED` or `NEEDS_REVIEW`.

The Sheet's `cloudinary_public_ids` field is maintained by the action. It stores
a JSON array of Cloudinary public IDs in Drive image order. Do not edit it. IDs
are saved after each confirmed upload, so retries safely overwrite the same
stable IDs rather than creating duplicate assets. Add the `prepare_status`,
`cloudinary_status`, `instagram_status`, and `workflow_run_url` columns from the
template; each stage writes `RUNNING`, `SUCCEEDED`, `FAILED`, or `SKIPPED` and
the current GitHub Actions run link.

## Cloudinary folder layout

Uploads are placed in the Cloudinary Dynamic Folder path
`instagram/<post_id> - <caption first line>`. The caption's first line is
sanitized for Cloudinary's folder-name restrictions; the numeric ID keeps names
unique. One stable folder is reused for that post across dev, prod, and retries.

The upload sets Cloudinary's `asset_folder` separately from the asset's
`public_id`. The `public_id` stays stable for Instagram delivery and for the
Sheet reference. Uploading an already-staged public ID overwrites its optimized
image content and sets the intended Dynamic Folder directly.

## GitHub configuration

In the repository's **Settings → Secrets and variables → Actions**, add:

**Secrets**

- `GOOGLE_SERVICE_ACCOUNT_JSON` — the complete service account JSON key.
- `CLOUDINARY_API_KEY`
- `CLOUDINARY_API_SECRET`
- `INSTAGRAM_ACCESS_TOKEN` — a valid Meta access token with Instagram
  publishing permission.

**Variables**

- `GOOGLE_DRIVE_PARENT_FOLDER_ID` — ID of the `insta-posts` parent folder.
- `GOOGLE_SHEET_ID` — ID from the Google Sheets URL.
- `GOOGLE_SHEET_TAB` — for example, `Posts`.
- `CLOUDINARY_CLOUD_NAME`
- `INSTAGRAM_USER_ID` — Instagram professional account ID.
- `META_GRAPH_API_VERSION` — optional override; defaults to `v27.0` (Meta's
  latest version as of 2026-12-14; see the
  [version schedule](https://developers.facebook.com/documentation/development/graph-api/changelog)).

Cloudinary uploads use HTTP Basic Authentication with the API key and API
secret, which Cloudinary recommends for backend uploads. Ensure the Cloudinary
cloud name, API key, and API secret all come from the same product environment.
If uploads still return HTTP 401 after this change, update those GitHub values
from the Cloudinary Console; the repository cannot validate or repair rotated
credentials.

The Instagram account must be a professional (Business or Creator) account
connected to a Facebook Page, and the Meta app/token must have the required
Instagram publishing permissions. If overriding the default API version, use a
currently supported version.

Use **Actions → Publish Instagram carousel → Run workflow** and choose `prod`
to publish eligible rows; this is also the manual default. Leave `post_id` blank
to process all eligible `READY` rows, or enter one ID to process only that
`READY`/`DISPATCHED` row. Choose `dev` only to stage compressed assets without
publishing. Apps Script can trigger the `insta_post_ready` repository dispatch
with `client_payload.post_id` and `client_payload.sheet_row`; the workflow
selects the post by ID and accepts its `DISPATCHED` status. Repository dispatch
and scheduled runs publish in `prod`. GitHub may delay or drop scheduled
starts, so exact start times are not guaranteed. The workflow file must be on
the default branch for these triggers to run.

## Publishing, failures, and recovery

Cloudinary serves carousel media over HTTPS because Instagram must be able to
fetch each image. Do not use this for confidential media.

Once Instagram confirms publishing, the Sheet is marked `POSTED` with the
Instagram media ID. Only then does the action delete the temporary Cloudinary
assets. If a deletion fails, the IDs stay recorded and a later scheduled prod
run retries cleanup without republishing. If publishing fails or its outcome
is uncertain, the row becomes `NEEDS_REVIEW` and staged assets are retained;
check Instagram before retrying.

For an Instagram HTTP 401 with OAuth error code `190` (invalid or expired
token), replace the repository Actions secret `INSTAGRAM_ACCESS_TOKEN` with a
fresh token from Meta. This failure is recorded as `NEEDS_REVIEW`; after
confirming the post was not published, change the row back to `READY`. Keep
`cloudinary_public_ids` unchanged if the source images are unchanged; prod will
reuse those assets. If the source images changed, remove the old Cloudinary
assets and clear their IDs before retrying.

Errors fail the GitHub Actions run and are written to `last_error` when
possible. The action never stores API credentials in the repository.
Instagram dependencies are listed in [`requirements.txt`](requirements.txt);
Mahabharata dependencies are isolated in
[`mahabharata-requirements.txt`](mahabharata-requirements.txt). Offline tests
are in [`tests/test_publisher.py`](tests/test_publisher.py) and
[`tests/test_mahabharata_pipeline.py`](tests/test_mahabharata_pipeline.py).

If a run is cancelled while the row is `PROCESSING`, check Instagram before
changing the row. For any `NEEDS_REVIEW` post, only set it back to `READY` after
confirming it was not published. Keep saved IDs when retrying the same images;
clear them and remove the assets only when you need to replace those images.

## Mahabharata story publisher

The separate `.github/workflows/mahabharata-publisher.yml` workflow runs
`scripts/mahabharata_pipeline.py`; it does not modify or invoke the Instagram
carousel workflow. It runs on manual dispatch, at 02:00 and 14:00 UTC, or on
the dedicated `mahabharata_story_ready` repository-dispatch event. A run claims
only the first `PENDING` row in the first worksheet and exits successfully when
there are no pending stories.

The workflow has five dependent jobs: **Generate** claims a row, creates the
narration/slide prompts and nine Drive slides; **Media** creates voiceover and
the Reel video (or records that media is unnecessary for a carousel);
**Cloudinary** uploads and verifies publishing media; **Publish** waits seven
seconds, publishes the requested format(s), and records each confirmed
permalink; **Finalize** marks the row `POSTED` only after all required
permalinks are present. Publish is gated on successful Generate, Media, and
Cloudinary jobs. The always-run final job either finalizes a successful publish
or reconciles the first failed/interrupted stage to the Sheet. Each job has its
own report and one-day artifact, and later jobs consume only the artifact from
their immediate predecessor.

For a failed stage, use **Re-run failed jobs** on that same Actions run. Its
completed upstream jobs and their artifacts remain available, while a
completed generation checkpoint is reused for that run; generation retries
replace the same named Drive slides. Do not start a new workflow run to resume
an already claimed story: a new run begins by looking for a `PENDING` row.
Instagram publishing that was interrupted with an uncertain result is marked
`NEEDS_REVIEW` and is intentionally blocked from automatic replay. Verify
Instagram before manually resetting such a row.

The Mahabharata sheet uses columns A-L as follows: Story ID, Title, Authentic
Source & Reference, Story Summary / Key Beats, Format, Status, Taken At,
Created At, Posted At, Drive Folder URL, Voice Engine Used, and Instagram Post
URL. Set Format to `REEL`, `CAROUSEL`, or `BOTH`. Status progresses through
`PENDING`, `TAKEN`, `CREATED`, and `POSTED`; failures are recorded as
`FAILED: <reason>` without clearing earlier timestamps. The story folder and
slide names are reused on retries; successful Instagram permalinks are saved
as they are returned so a partial `BOTH` publish is visible for review.

Add these seven headers to columns M-S in the first worksheet before running
the staged workflow:

| Column | Header |
| --- | --- |
| M | `generation_status` |
| N | `media_status` |
| O | `cloudinary_status` |
| P | `instagram_status` |
| Q | `finalize_status` |
| R | `workflow_run_url` |
| S | `last_error` |

The stage status cells show `RUNNING`, `SUCCEEDED`, `FAILED`, `SKIPPED`, or
`NEEDS_REVIEW`. `workflow_run_url` links to the Actions run, and `last_error`
contains a sanitized stage failure. The publisher validates these headers
before claiming a pending story; adding them is required and does not change
the existing A-L layout.

Configure these exact GitHub Actions values:

**Secrets:** `GEMINI_API_KEY`, `MBH_SHEET_ID`, `MBH_DRIVE_FOLDER_ID`,
`ELEVENLABS_API_KEY` (optional), `CLOUDINARY_API_KEY`,
`CLOUDINARY_API_SECRET`, `CLOUDINARY_CLOUD_NAME`,
`GOOGLE_SERVICE_ACCOUNT_JSON`, and `INSTAGRAM_ACCESS_TOKEN`.

**Variables:** `INSTAGRAM_USER_ID` and `META_GRAPH_API_VERSION`.

The Google service account needs Sheets and Drive access to the configured
spreadsheet and parent folder. The runner installs FFmpeg and the isolated
dependencies in `mahabharata-requirements.txt`; ElevenLabs failures or an
absent key fall back to retried `edge-tts`. Reel and carousel Instagram
containers are polled until `FINISHED` before publishing. The workflow fails
the run and marks the claimed row failed for generation, upload, media, or
publishing errors. Inspect the row's saved URL before manually resetting a
failed `BOTH` story to `PENDING`, because one format may already have posted.

Story-plan generation uses the stable `gemini-3.8-flash` text model, and slide
generation uses `gemini-3.1-flash-image`. See Google's
[Gemini 3.8 Flash](https://aistudio.google.com/docs/models/gemini-3.8-flash)
and [Gemini 3.1 Flash Image](https://aistudio.google.com/docs/models/gemini-3.1-flash-image)
model documentation for availability and pricing.
