# GitHub Actions workflow

The automation is defined in
[`.github/workflows/instagram-publisher.yml`](../.github/workflows/instagram-publisher.yml)
and invokes [`scripts/publish_instagram.py`](../scripts/publish_instagram.py).
It has a 15-minute schedule and a manual `workflow_dispatch` trigger. Manual
runs default to a read-only Drive/Sheet preflight; choose `publish` only after
the preflight confirms the folders and downloadable images.

Configure the repository variables and secrets listed in the root
[README](../README.md). Each READY Sheet row maps to a Drive subfolder with the
same `post_id`; the images in that folder publish together as one carousel.
The workflow processes one post per run and records status and errors in the
Sheet. No n8n or Make.com scenario is used.
