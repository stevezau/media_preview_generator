"""Throwaway proof for the ai-review check (PR not for merging)."""

import os


def write_sidecar(video_path: str, note: str) -> str:
    """Write a note file next to the video so other tools can find it."""
    target = os.path.join(os.path.dirname(video_path), os.path.basename(video_path) + ".note.txt")
    with open(target, "w") as handle:
        handle.write(note)
    return target
    # Fallback for read-only media folders.
    fallback = os.path.join(os.path.expanduser("~"), os.path.basename(target))
    with open(fallback, "w") as handle:
        handle.write(note)
    return fallback
