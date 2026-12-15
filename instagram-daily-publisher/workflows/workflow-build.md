# GitHub Actions workflow

The automation is defined in
[`.github/workflows/instagram-publisher.yml`](../../.github/workflows/instagram-publisher.yml)
and invokes [`scripts/publish_instagram.py`](../scripts/publish_instagram.py).
It has a best-effort 10-minute UTC schedule, a manual `workflow_dispatch`
trigger, and a `repository_dispatch` listener for `insta_post_ready`. Manual
runs default to `prod` and may include a `post_id`; repository dispatch reads
`client_payload.post_id` and runs in `prod`. Every invocation rereads the Sheet
and Drive rather than using a cached queue.

An optional target post ID limits processing to that row. Targeted requests
accept `READY` or `DISPATCHED` status, because Apps Script marks the row
`DISPATCHED` before sending the event. Without a target ID, scheduled and
manual runs keep the existing behavior of selecting all `READY` rows only.

The workflow separates the work into dependent jobs:

- **Prepare** reads Sheet status, validates eligible READY rows or the targeted
  DISPATCHED row and its matching Drive folder, downloads images, and compresses
  them individually as optimized progressive JPEG (max 1440 px, quality 85,
  white compositing for transparency).
- **Cloudinary** uploads the compressed files one by one, saves each confirmed
  stable public ID in the Sheet, and checks that its generated public HTTPS URL
  returns JPEG data. Before any uploads for a post, every transferred image
  must be inside the pipeline artifact directory and match its manifest byte
  count and SHA-256 checksum. Job artifacts pass the manifest and compressed
  files between jobs and expire after one day.
- **Instagram** runs only in prod, waits 7 seconds after Cloudinary, rereads
  caption and hashtags from the Sheet, creates and polls carousel containers,
  publishes, then marks confirmed posts `POSTED` with the media ID. Container
  status polling has a 180-second deadline that bounds each request and retry
  delay.

Instagram declares both Prepare and Cloudinary as job dependencies, so it does
not start until Cloudinary has finished and its artifact upload step is complete.
Cloudinary is gated on Prepare success; Instagram is gated on both earlier jobs
succeeding. `always()` is reserved for uploading diagnostics and writing job
summaries; it never lets a publishing job bypass a failed dependency.
Its Actions summary reports how many uploaded posts were received, confirmed
published, failed, or skipped; a successful run with zero eligible posts is a
no-op, not a publication.

- Manual **dev** runs Prepare and Cloudinary only: it stages every eligible
  READY row, or the requested READY/DISPATCHED row, records each public ID, and
  leaves the Sheet status unchanged. It never calls Instagram or deletes assets.
  Failures are recorded and other eligible posts are still attempted.
- Manual **prod** also runs Instagram: it publishes every eligible post with
  stable Cloudinary IDs. After Instagram confirms, it marks that row `POSTED`
  with the media ID and deletes assets.
- Scheduled polls select `prod` mode and attempt every READY Sheet row with a
  matching Drive folder. Failed rows are reported and do not prevent other
  eligible rows from being attempted.
- Rows marked `NEEDS_REVIEW` are intentionally excluded from automatic runs.
  Check Instagram and the recorded failure before returning such a row to
  `READY`, so an uncertain publish is not duplicated.

Transient network and 408/425/429/5xx failures are retried up to four times with
exponential backoff and jitter for Google APIs and idempotent Cloudinary
operations. Instagram status reads are retried; Instagram create/publish POSTs
are not replayed after ambiguous outcomes, to avoid duplicate posts.

Each job emits timestamped structured JSON progress lines, reports per-stage
post totals in the Actions summary, and writes a durable report under
`pipeline-data/reports/`. Prepare and Cloudinary reports travel
with their existing one-day artifacts; Instagram uploads its report and final
manifest as `instagram-publish-report`, also retained for one day. A job summary
shows its GitHub result and points to the report artifact. Reports retain
partial per-post/per-image progress when a stage fails; a summary indicates
when setup failed before the publisher could create a report. Secrets are
redacted, resource IDs in configuration are masked, and captions, hashtags,
and image contents are omitted. No additional repository secrets or variables
are required.

The Sheet tracks `prepare_status`, `cloudinary_status`, `instagram_status`, and
`workflow_run_url` for each post. Each stage records `RUNNING`, then
`SUCCEEDED`, `FAILED`, or `SKIPPED`, with the current Actions run link. A retry
re-prepares files because workflow artifacts are scoped to a single run;
Cloudinary's stable public IDs are saved per image and overwritten on retry,
while Instagram failures become `NEEDS_REVIEW` and are never automatically
replayed. A confirmed `POSTED` row is not selected for publishing again.
Add these four columns to the `Prompts` Sheet using the CSV template before
deploying this version.

Each GitHub job has a 60-minute maximum runtime. API calls use finite request
timeouts and retry transient network/HTTP failures up to four times. A runner
shutdown or GitHub artifact-service outage can still prevent an artifact upload;
the job log and summary identify that case, and the previous job's artifact/log
remains the last available checkpoint.

Configure the repository variables and secrets listed in the root
[README](../README.md). A Sheet `post_id` must be numeric and maps to the
leading digits in a Drive folder named `<post_id> - <Topic Title>`. Keep the
Sheet's `cloudinary_public_ids` field unchanged; it stores a JSON array in image
order. In Cloudinary Dynamic Folder mode, each post uses the stable folder
`instagram/<post_id> - <sanitized caption first line>`. Previously staged assets
are overwritten at their stable public IDs with compressed image content and
uploaded directly into that folder. No n8n or Make.com scenario is used.
