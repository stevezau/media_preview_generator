"""Stand-in for the text detection helper process: the same protocol, one box per 100 bright pixels (at most 9),
the nth box at ``[n, 2n, n + 10, 2n + 12]`` so a test can tell the positions apart; a read request gets one line per
frame, ``"<n> boxes read on <backend>"``.

    python fake_textdet_helper.py --backend cpu|webgpu|openvino --mode MODE [--idle-exit-s S] [--no-selftest]

Modes: ok, slow (each answer takes 0.5 s), held (each answer waits until the file $FAKE_RELEASE_FILE exists),
selftest-cpu (the self-test found other boxes than the CPU, 3 of 31 pictures wrong), selftest-blank (the same,
but the GPU found no text in the 2 pictures it got wrong),
software-adapter (WebGPU would run on llvmpipe), scripts-on-cpu (on the GPU, but the other scripts' models read on
the CPU), session-failed (the GPU session failed: not a verdict on the GPU),
crash-on-request, crash-after-reply, idle-exit-on-request, idle-exit-slow-shutdown
(closes its pipes on a request, then takes 0.5 s to exit 75, so the answer stream ends before poll() has a code),
hang-on-request, hang-start, bad-ready, hang-on-exit, error-reply, hold-stdin (never reads; a process in its own
session keeps stdin open after a kill, its pid written to $FAKE_HOLDER_PID_FILE), hang-with-child (hangs on a request
after starting a child in its own process group, as a driver's worker process would be; the child's pid written to
$FAKE_CHILD_PID_FILE).
"""

import argparse
import json
import os
import select
import subprocess
import sys
import time

SELFTEST_COUNTS = {
    "ok": {"same_boxes": True, "pictures": 31, "wrong": 0, "blank": 0},
    "selftest-cpu": {"same_boxes": False, "pictures": 31, "wrong": 3, "blank": 0},
    "selftest-blank": {
        "same_boxes": False,
        "pictures": 31,
        "wrong": 2,
        "blank": 2,
        "examples": [{"size": "320x180", "frame": 0, "gpu": "()", "cpu": "((40, 30, 120, 44),)"}],
    },
}


# numpy would cost every helper start more than the rest of its startup together, so a plane is plain bytes.
_BRIGHT = bytes(range(201, 256))


def bright_pixels(plane: bytes) -> int:
    return len(plane) - len(plane.translate(None, _BRIGHT))


def boxes_for_plane(plane):
    return [[n, 2 * n, n + 10, 2 * n + 12] for n in range(min(9, bright_pixels(plane) // 100))]


def text_for(plane, backend):
    """A read request's answer: one line naming how many boxes the plane holds and the backend that read it."""
    return [f"{len(boxes_for_plane(plane))} boxes read on {backend}"]


def send(out, message):
    out.write((json.dumps(message) + "\n").encode())
    out.flush()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="cpu")
    parser.add_argument("--mode", default="ok")
    parser.add_argument("--idle-exit-s", type=float, default=600.0)
    parser.add_argument("--no-selftest", action="store_true")
    args, _ = parser.parse_known_args()
    out = sys.stdout.buffer
    if args.mode == "hang-start":
        time.sleep(3600)
    if args.mode == "bad-ready":
        out.write(b"hello\n")
        out.flush()
        time.sleep(3600)
    gpu = args.backend in ("webgpu", "openvino")
    on_cpu = gpu and args.mode in ("selftest-cpu", "selftest-blank", "software-adapter", "session-failed")
    backend = "cpu" if on_cpu else args.backend
    selftest = (
        None
        if (not gpu or args.no_selftest or args.mode in ("software-adapter", "session-failed"))
        else {"gpu_ms": 9.0, "cpu_ms": 18.0, "ratio": 0.5, **SELFTEST_COUNTS.get(args.mode, SELFTEST_COUNTS["ok"])}
    )
    ready = {"ready": True, "backend": backend, "selftest": selftest, "reason": ""}
    if on_cpu:
        ready["reason"] = {
            "selftest-cpu": "the GPU got 3 of 31 test pictures wrong",
            "selftest-blank": "the GPU got 2 of 31 test pictures wrong (it found no text in both)",
            "software-adapter": "WebGPU would run on llvmpipe (LLVM 19.1.1, 256 bits), a software renderer, "
            "not on this GPU",
            "session-failed": "the WebGPU session failed: RuntimeError: the device was lost",
        }[args.mode]
    if args.mode == "session-failed":
        ready["failed"] = True
    if args.mode == "scripts-on-cpu":
        ready["scripts"] = ["the other scripts' models read on the CPU: RuntimeError: EP_FAIL"]
    send(out, ready)
    stdin = sys.stdin.buffer
    if args.mode == "hold-stdin":
        holder = subprocess.Popen(["sleep", "60"], start_new_session=True)
        with open(os.environ["FAKE_HOLDER_PID_FILE"], "w") as fh:
            fh.write(str(holder.pid))
        time.sleep(3600)
    if args.mode == "hang-with-child":
        child = subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        with open(os.environ["FAKE_CHILD_PID_FILE"], "w") as fh:
            fh.write(str(child.pid))
    while True:
        readable, _, _ = select.select([stdin], [], [], args.idle_exit_s)
        if not readable:
            return 75
        header = stdin.readline()
        if header and args.mode == "idle-exit-on-request":
            os._exit(75)  # its idle timer fired just as the request arrived
        if not header:
            if args.mode == "hang-on-exit":
                time.sleep(3600)
            return 0
        request = json.loads(header)
        size = request["frames"] * request["height"] * request["width"]
        data = stdin.read(size)
        plane_size = request["height"] * request["width"]
        planes = [data[i * plane_size : (i + 1) * plane_size] for i in range(request["frames"])]
        if args.mode == "crash-on-request":
            os._exit(9)
        if args.mode == "idle-exit-slow-shutdown":
            # Its idle timer fired and it is on its way out: its pipes are gone (the parent sees the answer stream end
            # at once) while the process itself takes a while to leave, as a real one does with a session to tear down.
            os.close(1)
            os.close(0)
            time.sleep(0.5)
            os._exit(75)
        if args.mode in ("hang-on-request", "hang-with-child"):
            time.sleep(3600)
        if args.mode == "slow":
            time.sleep(0.5)
        if args.mode == "held":
            deadline = time.monotonic() + 60
            while not os.path.exists(os.environ["FAKE_RELEASE_FILE"]) and time.monotonic() < deadline:
                time.sleep(0.02)
        if args.mode == "error-reply":
            send(out, {"id": request["id"], "error": "boom"})
            continue
        if request.get("read"):
            send(out, {"id": request["id"], "text": [text_for(p, args.backend) for p in planes]})
        else:
            send(out, {"id": request["id"], "boxes": [boxes_for_plane(p) for p in planes]})
        if args.mode == "crash-after-reply":
            os._exit(9)


if __name__ == "__main__":
    sys.exit(main())
