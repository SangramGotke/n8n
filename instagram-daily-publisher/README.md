# GitHub Actions Instagram carousel publisher

GitHub Actions polls every 5 minutes in `prod` mode. It proceeds only when a
`READY` Sheet row has a matching Drive post folder; otherwise it exits without
initializing Cloudinary or Instagram. Manual runs offer two modes:

- **dev** downloads and stages every READY post with a matching Drive folder.
  It saves each returned Cloudinary `public_id` in the Sheet, leaves the posts
  `READY`, and does not call Instagram or delete assets.
- **prod** checks every READY row with a matching Drive folder, reuses saved
  Cloudinary assets, uploads missing images, and publishes each carousel.
  After Instagram confirms a post, its row is marked `POSTED` with the media ID;
  assets are then deleted.

An eligible post has Sheet status `READY`, a numeric `post_id`, and a matching
Drive subfolder. If publishing fails or is uncertain, that row becomes
`NEEDS_REVIEW`, and the workflow continues with other eligible rows before
reporting the failures.

## Drive and Sheet setup

1. Enable the Google Drive API and Google Sheets API in a Google Cloud project.
   Create a service account and store its JSON key as a GitHub Actions secret.
2. Share the `insta-posts` Drive parent folder with the service account email as
   a viewer. Share the publishing queue spreadsheet with that account as an
   editor.
3. Use a tab named `Posts` and the columns in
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
a JSON array of Cloudinary public IDs in Drive image order. Do not edit it. Dev
mode writes each returned ID immediately, so interrupted staging resumes from
the saved assets. Prod also writes IDs for any assets it must upload itself.

## Cloudinary folder layout

Uploads are placed in the Cloudinary Dynamic Folder path
`instagram/<post_id> - <caption first line>`. The caption's first line is
sanitized for Cloudinary's folder-name restrictions; the numeric ID keeps names
unique. One stable folder is reused for that post across dev, prod, and retries.

The upload sets Cloudinary's `asset_folder` separately from the asset's
`public_id`. The `public_id` stays stable for Instagram delivery and for the
Sheet reference; moving a Dynamic Folder asset does not change its delivery URL.
Existing Cloudinary IDs tracked in the Sheet are moved into the computed folder
before reuse. Untracked assets already at Cloudinary Home are left untouched.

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
to publish every eligible `READY` row; this is also the manual default. Choose
`dev` only to stage assets without publishing. The scheduled action runs in
`prod` automatically on the 5-minute UTC cron schedule (`*/5 * * * *`) and
checks all eligible `READY` rows on each run. Five minutes is GitHub Actions'
shortest supported schedule interval. GitHub may still delay or drop scheduled
starts, so exact start times are not guaranteed. The repository must be on the
default branch for the schedule to run.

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
Dependencies are listed in [`requirements.txt`](requirements.txt), and focused
offline tests are in [`tests/test_publisher.py`](tests/test_publisher.py).

If a run is cancelled while the row is `PROCESSING`, check Instagram before
changing the row. For any `NEEDS_REVIEW` post, only set it back to `READY` after
confirming it was not published. Keep saved IDs when retrying the same images;
clear them and remove the assets only when you need to replace those images.
