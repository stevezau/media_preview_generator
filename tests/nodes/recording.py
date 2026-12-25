"""For tests that drive a real publisher. It lives beside the node tests so the macOS and Windows node workflows, which
run some of those tests, start on a change to it."""

from __future__ import annotations


def recording(publisher):
    """``publisher`` whose ``write`` returns the markers it left and keeps the whole ``PublishResult`` on
    ``.result``."""
    write = publisher.write

    def record(*args, **kwargs):
        publisher.result = None
        publisher.result = write(*args, **kwargs)
        return publisher.result.ours

    publisher.write = record
    publisher.result = None
    return publisher
