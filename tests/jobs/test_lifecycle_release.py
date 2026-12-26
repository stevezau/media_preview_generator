"""What every kind's runner gives back when a pass ends."""

from unittest.mock import MagicMock, call

from media_preview_generator.jobs import lifecycle


def test_a_pass_gives_back_its_slot_before_clearing_the_jobs_flags(monkeypatch):
    calls = MagicMock()
    monkeypatch.setattr(lifecycle, "release_slot", calls.release_slot)
    monkeypatch.setattr(lifecycle, "get_job_gate", lambda: "gate")
    monkeypatch.setattr(lifecycle, "set_file_result_callback", calls.set_file_result_callback)
    slot = {"held": True}

    lifecycle.give_back_slot_and_flags(calls.jm, "j1", slot)

    assert calls.mock_calls == [
        call.release_slot(slot, "gate"),
        call.set_file_result_callback(None, job_id="j1"),
        call.jm.clear_pause_flag("j1"),
        call.jm.clear_cancellation_flag("j1"),
        call.jm.clear_active_worker_pool("j1"),
    ]
