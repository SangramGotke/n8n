# GitHub Actions workflow

The automation is defined in
[`.github/workflows/instagram-publisher.yml`](../../.github/workflows/instagram-publisher.yml)
and invokes [`scripts/publish_instagram.py`](../scripts/publish_instagram.py).
It has a 10-minute schedule and a manual `workflow_dispatch` trigger with
`dev` and `prod` choices.

- Manual **dev** uploads Drive images to Cloudinary and records each returned
  public ID while leaving the Sheet row `READY`. It never calls Instagram or
  deletes Cloudinary assets.
- Manual **prod** checks every eligible READY row, reuses recorded assets,
  uploads missing ones, and publishes each carousel. Once Instagram confirms
  publication, it marks that row `POSTED` with the media ID and deletes assets.
- Manual **dev** stages every READY row with a matching Drive folder. A staging
  failure is recorded for that row, and remaining eligible rows are still
  attempted; the workflow reports failure if any post could not be staged.
- Scheduled polls select `prod` mode and attempt every READY Sheet row with a
  matching Drive folder. Failed rows are reported and do not prevent other
  eligible rows from being attempted.

Configure the repository variables and secrets listed in the root
[README](../README.md). A Sheet `post_id` must be numeric and maps to the
leading digits in a Drive folder named `<post_id> - <Topic Title>`. Keep the
Sheet's `cloudinary_public_ids` field unchanged; it stores a JSON array in image
order. In Cloudinary Dynamic Folder mode, each post uses the stable folder
`instagram/<post_id> - <sanitized caption first line>`. Previously staged assets
whose IDs are saved in the Sheet are moved into that folder before reuse; their
public IDs and delivery URLs remain unchanged. No n8n or Make.com scenario is
used.
