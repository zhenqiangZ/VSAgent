from __future__ import annotations

import argparse
import json
import math
import os
import platform
import pty
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / ".probe"
MARKERS = ("快速开始", "说一件事", "虚拟筛选 Agent")
TARGETS = ("source", "onedir", "onefile", "worker")


def metrics(values: list[float]) -> dict:
    if not values:
        return {"samples": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    ordered = sorted(values)
    return {
        "samples": len(ordered),
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
        "max_ms": round(ordered[-1], 3),
    }


def binary_path(mode: str, override: Path | None = None) -> Path:
    if override is not None and mode != "source":
        return override
    if mode == "onedir":
        return ROOT / "dist" / "VSAgent" / "VSAgent"
    if mode == "onefile":
        return ROOT / "dist" / "VSAgent"
    if mode == "worker":
        onedir = ROOT / "dist" / "VSAgent" / "VSAgent"
        onefile = ROOT / "dist" / "VSAgent"
        return onedir if onedir.is_file() else onefile
    return Path(sys.executable)


def command_for(mode: str, override: Path | None = None) -> list[str]:
    if mode == "source":
        return [sys.executable, "-m", "vsagent"]
    binary = binary_path(mode, override)
    if mode == "worker":
        return [str(binary), "--compute-worker"]
    return [str(binary)]


def clean_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["TERM"] = "xterm-256color"
    env["COLUMNS"] = "120"
    env["LINES"] = "40"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        process.wait(timeout=3)


def measure_tui(mode: str, timeout: float, override: Path | None = None) -> tuple[float | None, str]:
    PROBE.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="startup-home-", dir=PROBE))
    master_fd, slave_fd = pty.openpty()
    process: subprocess.Popen | None = None
    started = time.perf_counter()
    try:
        process = subprocess.Popen(
            command_for(mode, override),
            cwd=str(ROOT),
            env=clean_env(home),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = -1
        buffer = b""
        deadline = started + timeout
        while time.perf_counter() < deadline:
            remaining = max(0.0, deadline - time.perf_counter())
            ready, _, _ = select.select([master_fd], [], [], min(0.2, remaining))
            if ready:
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    chunk = b""
                if chunk:
                    buffer += chunk
                    text = buffer.decode("utf-8", errors="ignore")
                    if any(marker in text for marker in MARKERS):
                        elapsed = (time.perf_counter() - started) * 1000
                        return elapsed, ""
            if process.poll() is not None:
                return None, f"进程提前退出：{process.returncode}"
        return None, f"等待首屏超时（{timeout:g}s）"
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        if process is not None:
            stop_process(process)
        try:
            os.close(master_fd)
        except OSError:
            pass
        shutil.rmtree(home, ignore_errors=True)


def measure_worker(timeout: float, override: Path | None = None) -> tuple[float | None, str]:
    PROBE.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="startup-home-", dir=PROBE))
    started = time.perf_counter()
    try:
        process = subprocess.run(
            command_for("worker", override),
            cwd=str(ROOT),
            env=clean_env(home),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        elapsed = (time.perf_counter() - started) * 1000
        return elapsed, "" if process.returncode is not None else "worker 未返回"
    except subprocess.TimeoutExpired:
        return None, f"worker 启动超时（{timeout:g}s）"
    finally:
        shutil.rmtree(home, ignore_errors=True)


def available_targets() -> list[str]:
    result: list[str] = []
    for mode in TARGETS:
        if mode == "source":
            result.append(mode)
        elif binary_path(mode).is_file():
            result.append(mode)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="测量源码与打包产物的启动耗时")
    parser.add_argument("--mode", choices=("all", *TARGETS), default="all")
    parser.add_argument("--repeats", type=int, default=30)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--label", default="current")
    parser.add_argument("--binary", type=Path, help="指定打包产物路径，覆盖默认 dist 路径")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("重复次数至少为 1")
    modes = list(TARGETS) if args.mode == "all" else [args.mode]
    payload: dict[str, object] = {
        "label": args.label,
        "repeats": args.repeats,
        "timeout": args.timeout,
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "targets": {},
    }
    for mode in modes:
        path = binary_path(mode, args.binary)
        if mode != "source" and not path.is_file():
            payload["targets"][mode] = {
                "available": False,
                "path": str(path),
            }
            continue
        samples: list[float] = []
        failures: list[str] = []
        for _ in range(args.repeats):
            elapsed, error = (
                measure_worker(args.timeout, args.binary)
                if mode == "worker"
                else measure_tui(mode, args.timeout, args.binary)
            )
            if error:
                failures.append(error)
            elif elapsed is not None:
                samples.append(elapsed)
        entry: dict[str, object] = {
            "available": True,
            "path": str(path),
            **metrics(samples),
        }
        if failures:
            entry["failures"] = len(failures)
            entry["last_failure"] = failures[-1]
        payload["targets"][mode] = entry
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if all(
        not isinstance(item, dict) or not item.get("failures")
        for item in payload["targets"].values()
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
