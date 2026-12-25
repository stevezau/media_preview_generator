"""A thread that waits at a ``JobGate`` and can always be cancelled, so a failed assert never leaves it running."""

import threading

from media_preview_generator.web.jobs import PRIORITY_NORMAL


class Waiter:
    def __init__(self, gate, kind, priority=PRIORITY_NORMAL, **kwargs):
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.queued = threading.Event()
        self.admitted = False
        kwargs.setdefault("on_wait", lambda *_: self.queued.set())

        def run():
            self.admitted = gate.acquire(priority, self.cancel.is_set, kind=kind, **kwargs)
            self.done.set()

        self.thread = threading.Thread(target=run)
        self.thread.start()

    def ready(self):
        assert self.done.wait(2)
        assert self.admitted

    def waiting(self):
        """Assert it has joined the queue and is still not admitted."""
        assert self.queued.wait(2)
        assert not self.done.wait(0.03)

    def stop(self):
        self.cancel.set()
        self.thread.join(2)
        assert not self.thread.is_alive()
