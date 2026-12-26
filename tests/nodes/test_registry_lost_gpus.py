"""NodeRegistry: a node with several GPUs that loses some of them, and which of its workers keep running."""

from __future__ import annotations

import pytest

from media_preview_generator.jobs.node_members import NodeHardware
from media_preview_generator.nodes import registry as reg

from .registry_fakes import Nodes, gpu, node_info

FAILED = {"status": "failed", "error": "driver gone"}


def _member(nodes: Nodes, device: str | None) -> tuple[bool, bool]:
    """Whether a worker group member of the node has workers now, and whether it may get them back by itself."""
    hardware = NodeHardware(1, {"n1": nodes.registry.view("n1")}, {"n1": nodes.registry.capacity("n1")})
    policy = {"node": "n1", "resource": "gpu" if device else "cpu", "device": device}
    return hardware.member(policy).available, hardware.member_can_come_back(policy)


def _set_gpus(nodes: Nodes, *gpus: dict) -> None:
    nodes.node().answer = node_info(gpus=gpus)


@pytest.fixture
def nodes():
    """A node with cuda:0 and cuda:1, both working."""
    two = Nodes()
    two.check(node_info(gpus=(gpu("cuda:0"), gpu("cuda:1"))))
    assert two.registry.capacity("n1") == reg.NodeCapacity(True, True, "")
    return two


def _lose_both(nodes: Nodes) -> None:
    _set_gpus(nodes, gpu("cuda:0", **FAILED), gpu("cuda:1"))
    nodes.registry.report_gpu_error("n1", "cuda:0")
    _set_gpus(nodes, gpu("cuda:0", **FAILED))
    nodes.registry.report_gpu_error("n1", "cuda:1")


@pytest.mark.parametrize("left", [(gpu("cuda:0"), gpu("cuda:1", **FAILED)), (gpu("cuda:0"),)], ids=["failed", "gone"])
def test_the_other_gpu_keeps_its_workers(nodes, left):
    """One lost GPU paused every GPU worker of the node, for good when the card had been taken out."""
    _set_gpus(nodes, *left)
    nodes.registry.report_gpu_error("n1", "cuda:1")

    view = nodes.registry.view("n1")
    assert view.state == reg.STATE_GPU_LOST
    assert view.reason.startswith("nuc lost its GPU cuda:1 (")
    assert "Its CPU workers and its other GPUs keep running." in view.reason
    assert _member(nodes, "cuda:0") == (True, True)
    assert _member(nodes, None) == (True, True)
    # It may come back by itself, so its files wait for it.
    assert _member(nodes, "cuda:1") == (False, True)
    assert nodes.registry.details("n1").lost_gpus == ("cuda:1",)


def test_with_no_gpu_left_the_gpu_workers_are_paused_with_the_whole_reason(nodes):
    _lose_both(nodes)

    capacity = nodes.registry.capacity("n1")
    assert (capacity.cpu, capacity.gpu) == (True, False)
    assert capacity.reason == (
        "nuc lost its GPUs cuda:0 (driver gone), cuda:1 (the node no longer finds it). Its CPU workers keep running. "
        "Check the GPU driver on the node."
    )


@pytest.mark.parametrize("heard_by", ["health_check", "rescan", "timed_rescan"])
@pytest.mark.parametrize(("back", "still"), [("cuda:0", "cuda:1"), ("cuda:1", "cuda:0")])
def test_one_gpu_back_leaves_the_other_lost(nodes, heard_by, back, still):
    """Only the last lost GPU was remembered: its return cleared the state, and the first was never rescanned."""
    _lose_both(nodes)

    def hear() -> None:
        if heard_by == "health_check":
            nodes.check()
        elif heard_by == "rescan":
            nodes.registry.rescan_gpus("n1")
        else:
            nodes.registry._nodes["n1"].next_check = nodes.now + 10_000  # only the rescan is due
            nodes.now += reg.GPU_LOST_RECHECK_S
            nodes.registry._tick()

    _set_gpus(nodes, gpu(back), gpu(still, **FAILED))
    hear()

    assert nodes.registry.view("n1").state == reg.STATE_GPU_LOST
    assert nodes.registry.view("n1").reason.startswith(f"nuc lost its GPU {still} (driver gone).")
    assert (_member(nodes, back)[0], _member(nodes, still)[0]) == (True, False)

    _set_gpus(nodes, gpu(back), gpu(still))
    hear()

    assert (nodes.registry.view("n1").state, nodes.registry.view("n1").reason) == (reg.STATE_READY, "")
    assert nodes.registry.details("n1").lost_gpus == ()
    assert (_member(nodes, back)[0], _member(nodes, still)[0]) == (True, True)


def test_a_health_check_doesnt_put_off_the_rescan_of_a_lost_gpu(nodes):
    _set_gpus(nodes, gpu("cuda:0"), gpu("cuda:1", **FAILED))
    nodes.registry.report_gpu_error("n1", "cuda:1")
    due = nodes.registry._nodes["n1"].next_gpu_check
    assert due == nodes.now + reg.GPU_LOST_RECHECK_S

    nodes.now += reg.HEALTH_INTERVAL_S
    nodes.check()

    assert nodes.registry._nodes["n1"].next_gpu_check == due


def test_a_failed_detection_says_nothing_about_a_lost_gpu(nodes):
    """A restarted node whose detection fails sends no list: that isn't a node that no longer finds its GPUs."""
    _set_gpus(nodes, gpu("cuda:0"), gpu("cuda:1", **FAILED))
    nodes.registry.report_gpu_error("n1", "cuda:1")
    undetected = node_info()
    undetected["worker"]["gpu_error"] = "FFmpeg didn't answer"

    nodes.check(undetected)

    assert nodes.registry.view("n1").reason.startswith("nuc lost its GPU cuda:1 (driver gone).")
    assert nodes.registry.capacity("n1").gpu is False
    assert nodes.check(node_info(gpus=(gpu("cuda:0"), gpu("cuda:1")))).state == reg.STATE_READY


def test_another_address_forgets_the_lost_gpus_and_a_rename_is_in_the_reason(nodes):
    _set_gpus(nodes, gpu("cuda:0"), gpu("cuda:1", **FAILED))
    nodes.registry.report_gpu_error("n1", "cuda:1")

    nodes.change(name="tower")
    assert nodes.registry.view("n1").reason.startswith("tower lost its GPU cuda:1")
    nodes.change(url="http://moved:9494")

    # The machine there has one GPU of its own; cuda:1 was the other machine's.
    assert nodes.check(node_info(gpus=(gpu("cuda:0"),))).state == reg.STATE_READY
