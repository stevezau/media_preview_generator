"""A thread that waits at a ``JobGate`` and can always be cancelled, so a failed assert never leaves it running."""

import threading

from media_preview_generator.job_kinds import PRIORITY_NORMAL


class Waiter:
    def __init__(self, gate, kind, priority=PRIORITY_NORMAL, **kwargs):
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.admitted = False
        self._refusals = 0
        self._refused = threading.Condition()
        gate._POLL_SECONDS = 0.01  # so a waiter looks at the queue again at once

        # The gate calls one of these each time it has looked at the queue and said no.
        def counted(callback):
            def count(*args):
                if callback:
                    callback(*args)
                with self._refused:
                    self._refusals += 1
                    self._refused.notify_all()

            return count

        for name in ("on_wait", "on_resource_wait"):
            kwargs[name] = counted(kwargs.get(name))

        def run():
            self.admitted = gate.acquire(priority, self.cancel.is_set, kind=kind, **kwargs)
            self.done.set()

        self.thread = threading.Thread(target=run)
        self.thread.start()

    def ready(self):
        assert self.done.wait(5)
        assert self.admitted

    def waiting(self):
        """Assert the gate looked at this waiter again, after this call, and refused it."""
        with self._refused:
            wanted = self._refusals + 2  # one refusal may already be on its way out when this is called
            assert self._refused.wait_for(lambda: self._refusals >= wanted, timeout=5)
        assert not self.done.is_set()

    def stop(self):
        self.cancel.set()
        self.thread.join(5)
        assert not self.thread.is_alive()
