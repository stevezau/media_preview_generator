# History and internals removed from docs/faq.md

## Source heading: What does thumbnail quality 1-10 change?

The value is passed straight to FFmpeg's `-q:v`. FFmpeg's MJPEG encoder clamps
qscale to a minimum of 2, so setting 1 produces byte-identical output to 2 —
2 really is as sharp as it goes.

## Source heading: Why is generation slow on my Unraid or mergerfs array?

On setups where one share is backed by multiple physical disks (unraid's `shfs`, mergerfs, JBOD), parallel workers processing files in alphabetical order tend to pile onto one disk at a time. Open **Start new job** (or edit a full-library schedule) and set **Processing Order** to **Random**. Workers will pull items from different disks in parallel, so disk read throughput — not GPU — sets the ceiling. Webhook jobs and Recently Added scans don't expose this setting because they only touch a handful of files where ordering doesn't matter. See [Issue #219](https://github.com/stevezau/media_preview_generator/issues/219) for background.
