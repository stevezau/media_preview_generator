"""A fixture for tests that build their own JobDispatcher.

Load it with ``pytest_plugins = ("tests.helpers.dispatcher",)`` in the test module.
"""

from collections.abc import Callable, Iterator

import pytest

from media_preview_generator.jobs.dispatcher import JobDispatcher


@pytest.fixture
def make_dispatcher() -> Iterator[Callable[..., JobDispatcher]]:
    """Build dispatchers that are shut down after the test, whether or not it passed.

    The root conftest only resets the shared singleton, so a dispatcher a test builds itself would keep its
    dispatch loop running in the xdist worker after a failed assert.

    A ``patch`` applied inside the test is undone before this teardown runs. A test that leaves files running must
    therefore call ``shutdown()`` itself while its ``process_canonical_path`` patch is still in place.
    """
    built: list[JobDispatcher] = []

    def _make(worker_pool) -> JobDispatcher:
        dispatcher = JobDispatcher(worker_pool)
        built.append(dispatcher)
        return dispatcher

    yield _make
    for dispatcher in built:
        dispatcher.shutdown()
