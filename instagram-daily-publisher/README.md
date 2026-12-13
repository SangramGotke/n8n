# GitHub Actions Instagram carousel publisher

GitHub Actions is the only automation orchestrator. Every 15 minutes, and on
manual dispatch, it checks the Google Drive folder configured as the parent
`insta-posts` folder. A direct subfolder named to match a Google Sheet `post_id`
is one Instagram carousel post. The folder must contain 2-10 JPEG, PNG, or WebP
images. The caption and hashtags come from that post's Google Sheet row.

The action publishes at most one READY post per run, in Sheet order. This avoids
publishing several carousels in one run and makes a manual run easy to control.
Set its status to `READY` only when the folder and caption are complete.

## Drive and Sheet setup

1. Enable the Google Drive API and Google Sheets API in a Google Cloud project.
   Create a service account and download its JSON key securely.
2. Share the `insta-posts` Drive folder with the service account email as a
   viewer. Share the publishing queue spreadsheet with that account as an editor.
3. Use a tab named `Posts` and the columns in
   [`sheets/posts-template.csv`](sheets/posts-template.csv). Keep `post_id`
   unique and use only letters, digits, dots, underscores, and hyphens.
4. Create a Drive subfolder for each post, named exactly as its `post_id`, and
   place 2-10 supported image files directly inside. Prefix filenames with
   `01-`, `02-`, etc. to control carousel order.
5. Add or update the matching Sheet row with `caption` and `hashtags`. Set
   `status` to `READY` to queue it. The action changes it to `PROCESSING`,
   then `POSTED` or `NEEDS_REVIEW`. Do not reset `NEEDS_REVIEW` to `READY`
   until you have checked Instagram for a published post; a timed-out publish
   may have succeeded remotely.

The Sheet's `cloudinary_public_ids` field is maintained by the action. Do not
edit it. It makes successful-post cleanup recoverable if Cloudinary temporarily
fails to delete an asset.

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
- `META_GRAPH_API_VERSION` — a currently supported version, such as `vXX.X`.

The Instagram account must be a professional (Business or Creator) account
connected to a Facebook Page, and the Meta app/token must have the required
Instagram publishing permissions. Replace the example Graph API version with
one supported for your app before the first run.

Use **Actions → Publish Instagram carousel → Run workflow** and leave `mode`
as `preflight` for the first test. This read-only check verifies Drive/Sheet
access, folder-name matches, supported image counts, and that each image can be
downloaded; it does not upload to Cloudinary or publish to Instagram. Choose
`publish` only after the preflight succeeds. Scheduled actions publish one
eligible carousel per run on GitHub's UTC cron schedule (`*/15 * * * *`);
GitHub may delay scheduled starts. The repository must be on the default
branch for the schedule to run.

## How publishing and cleanup work

The Python publisher downloads images directly from Drive, uploads them to
Cloudinary, and uses the Official Instagram Graph API to create and publish a
carousel. Cloudinary serves the images publicly as JPEGs because Instagram must
be able to fetch each image over HTTPS. Do not use this for confidential media.

Once Instagram confirms publishing, the Sheet is marked `POSTED` with the
Instagram media ID. Only then does the action delete the temporary Cloudinary
assets. If a deletion fails, the IDs stay recorded and a later scheduled run
retries cleanup without re-publishing. If publishing fails or its outcome is
uncertain, the row becomes `NEEDS_REVIEW` and the assets are retained; check
Instagram before retrying and manually remove assets only after confirming they
are no longer needed.

Errors fail the GitHub Actions run and are written to `last_error` when possible.
The action never stores API credentials in the repository. Dependencies are
listed in [`requirements.txt`](requirements.txt), and focused offline checks
are in [`tests/test_publisher.py`](tests/test_publisher.py).

If a run is cancelled while the row is `PROCESSING`, check Instagram before
changing the row. If a `NEEDS_REVIEW` post is confirmed not published and you
want to retry it, first remove its retained Cloudinary assets using the IDs in
`cloudinary_public_ids`, clear that field, then set the row to `READY`.
