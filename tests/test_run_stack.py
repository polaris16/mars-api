import subprocess
from argparse import Namespace
from threading import Event, Thread
from time import monotonic

import pytest

from app import run_stack


@pytest.mark.parametrize("failed_worker", [False, True])
def test_supervisor_stops_and_reaps_all_children(monkeypatch, failed_worker):
    args = Namespace(
        host="127.0.0.1", port=8000, shutdown_timeout=5,
        log_config=None, workers=run_stack.WORKERS,
    )
    spawn = subprocess.Popen
    children = {}
    all_started = Event()
    stop = Event()

    def start_child(command, **options):
        name = command[-1]
        code = (
            "raise SystemExit(2)"
            if failed_worker and name == "memory_extraction"
            else "import sys; assert sys.stdin.buffer.read() == b''"
        )
        child = spawn([command[0], "-c", code], **options)
        children[name] = child
        if len(children) == len(run_stack.WORKERS) + 1:
            all_started.set()
        return child

    def request_shutdown():
        assert all_started.wait(10)
        stop.set()

    monkeypatch.setattr(run_stack.subprocess, "Popen", start_child)
    stopper = Thread(target=request_shutdown) if not failed_worker else None
    if stopper:
        stopper.start()
    deadline = monotonic() + 10
    try:
        result = run_stack.supervise(args, lambda: stop.is_set() or monotonic() >= deadline)
    finally:
        if stopper:
            stopper.join()

    assert set(children) == {"api", *run_stack.WORKERS}
    assert result == int(failed_worker)
    for name, child in children.items():
        assert child.returncode == (2 if failed_worker and name == "memory_extraction" else 0)
