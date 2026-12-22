# Unraid templates

This folder holds the [Community Applications](https://forums.unraid.net/topic/38582-plug-in-community-applications/) template for Unraid.

## Install

Search for **media-preview-generator** in the Community Applications plugin.

If you installed the old `plex_generate_vid_previews` image, switch the container's repository to `stevezzau/media_preview_generator`. The old image is no longer updated.

Or add the template by URL:

1. Go to **Docker** → **Add Container** and open the **Template** dropdown.
2. Click **Add Template Repository** and enter `https://github.com/stevezau/media_preview_generator`.
3. Save, then select **media-preview-generator** from the templates.

## Files

- `media-preview-generator.xml`: the Unraid Docker template.
- [`ca_profile.xml`](../ca_profile.xml): the Community Applications author profile. Unraid needs it in the top folder of the repository.

GPU passthrough, networking, path mapping and troubleshooting are in the [Unraid guide](../docs/getting-started.md#unraid).
