"""The retry_slot a mocked job manager needs, shared by the tests of every retry path."""

from contextlib import contextmanager


def retry_slot_of(jm):
    """A retry_slot for a mocked manager: yields jm.live_retries[(parent, attempt)], or None when absent."""
    jm.live_retries = {}

    @contextmanager
    def slot(parent_id, attempt):
        yield jm.live_retries.get((parent_id, attempt))

    return slot


class NoLiveRetryJobManager:
    """A job manager with no live retries."""

    @staticmethod
    @contextmanager
    def retry_slot(parent_id, attempt):
        yield None

    def get_job(self, job_id):
        return None
