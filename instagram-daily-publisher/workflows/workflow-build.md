# GitHub Actions workflow

The automation is defined in
[`.github/workflows/instagram-publisher.yml`](../../.github/workflows/instagram-publisher.yml)
and invokes [`scripts/publish_instagram.py`](../scripts/publish_instagram.py).
It has a 15-minute schedule and a manual `workflow_dispatch` trigger with
`dev` and `prod` choices.

- Manual **dev** uploads Drive images to Cloudinary and records each returned
  public ID while leaving the Sheet row `READY`. It never calls Instagram or
  deletes Cloudinary assets.
- Manual **prod** reuses recorded assets, uploads missing ones, publishes one
  carousel, then deletes assets only after confirmed publication.
- Scheduled runs select `prod` mode. Both modes process at most one READY post
  per run.

Configure the repository variables and secrets listed in the root
[README](../README.md). A Sheet `post_id` must be numeric and maps to the
leading digits in a Drive folder named `<post_id> - <Topic Title>`. Keep the
Sheet's `cloudinary_public_ids` field unchanged; it stores a JSON array in image
order. No n8n or Make.com scenario is used.
