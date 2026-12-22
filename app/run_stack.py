"""在同一个终端管理 Mars API 和常驻 Worker。"""

import argparse
import importlib
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from threading import Event, Thread
from time import monotonic, sleep


WORKERS = ("memory_extraction", "memory_validation", "product_experience", "benefits")


def run_child(args: argparse.Namespace) -> None:
    stop = Event()

    def wait_for_parent() -> None:
        # 父进程主动关闭管道或意外退出时，子进程都能读到 EOF。
        os.read(sys.stdin.fileno(), 1)
        stop.set()

    Thread(target=wait_for_parent, daemon=True).start()
    if args.child == "api":
        import uvicorn

        options = {"log_config": args.log_config} if args.log_config else {}
        server = uvicorn.Server(uvicorn.Config(
            "app.main:app", host=args.host, port=args.port,
            timeout_graceful_shutdown=args.shutdown_timeout, **options,
        ))

        def stop_api() -> None:
            stop.wait()
            server.should_exit = True

        Thread(target=stop_api, daemon=True).start()
        server.run()
        if not server.started and not stop.is_set():
            raise SystemExit(1)
        return

    worker = importlib.import_module(f"app.workers.{args.child}")
    worker.main([], stop)


def supervise(args: argparse.Namespace, stop_requested: Callable[[], bool]) -> int:
    children: dict[str, subprocess.Popen] = {}
    command = [
        sys.executable, "-u", "-m", "app.run_stack", "--host", args.host,
        "--port", str(args.port), "--shutdown-timeout", str(args.shutdown_timeout),
    ]
    if args.log_config:
        command.extend(("--log-config", args.log_config))
    # 保留子进程的终端输出，统一通过管道通知退出。
    isolation = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    exit_code = 0
    try:
        for name in ("api", *dict.fromkeys(args.workers)):
            if stop_requested():
                break
            children[name] = subprocess.Popen(
                [*command, "--child", name], stdin=subprocess.PIPE, **isolation,
            )
            print(f"已启动 {name}（PID {children[name].pid}）", flush=True)

        while not stop_requested():
            for name, child in children.items():
                if (status := child.poll()) is not None:
                    print(f"{name} 意外退出（状态 {status}），正在关闭其余进程。", file=sys.stderr)
                    return 1
            sleep(0.2)
    finally:
        deadline = monotonic() + args.shutdown_timeout
        for child in children.values():
            child.stdin.close()
        for name, child in children.items():
            try:
                child.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                print(f"{name} 未在限时内退出，正在强制停止。", file=sys.stderr)
                if os.name == "nt" and child.poll() is None:
                    # Windows 的 venv 启动器可能派生实际的 Python 进程。
                    subprocess.run(
                        ["taskkill.exe", "/PID", str(child.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, check=False,
                    )
                if child.poll() is None:
                    child.kill()
                exit_code = 1
        for child in children.values():
            child.wait()
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-config")
    parser.add_argument("--workers", nargs="*", choices=WORKERS, default=WORKERS)
    parser.add_argument("--shutdown-timeout", type=int, default=60, metavar="SECONDS")
    parser.add_argument("--child", choices=("api", *WORKERS), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.shutdown_timeout <= 0:
        parser.error("--shutdown-timeout 必须为正数")
    if args.child:
        run_child(args)
        return 0

    stopping = False

    def request_shutdown(signum, frame) -> None:
        # 信号处理只发出通知，由主循环关闭并回收全部子进程。
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_shutdown)
    signal.signal(signal.SIGTERM, request_shutdown)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, request_shutdown)
    try:
        return supervise(args, lambda: stopping)
    except OSError as exc:
        print(f"无法启动或关闭服务进程：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
