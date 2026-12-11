from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.domain import affinity  # noqa: E402

PROBE = r"""
import json
import sys
import time

import torch

size = int(sys.argv[1])
iters = int(sys.argv[2])
result = {"torch": torch.__version__, "cuda_build": torch.version.cuda}

def bench(device):
    x = torch.randn(size, size, device=device)
    y = torch.randn(size, size, device=device)
    for _ in range(2):
        x @ y
    if device == "cuda":
        torch.cuda.synchronize()
    started = time.perf_counter()
    for _ in range(iters):
        x @ y
    if device == "cuda":
        torch.cuda.synchronize()
    return (time.perf_counter() - started) / iters

result["cpu_seconds"] = bench("cpu")
if torch.cuda.is_available():
    result["cuda_available"] = True
    result["name"] = torch.cuda.get_device_name(0)
    result["cuda_seconds"] = bench("cuda")
else:
    result["cuda_available"] = False
print(json.dumps(result))
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="对比 DTA 解释器里 CPU 与 CUDA 的矩阵乘法耗时")
    parser.add_argument("--python", default="", help="DTA 解释器；默认按 VSA_DTA_PYTHON 规则查找")
    parser.add_argument("--size", type=int, default=2048, help="方阵边长，默认 2048")
    parser.add_argument("--iters", type=int, default=5, help="每种设备的计时轮数，默认 5")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    parser.add_argument("--require-cuda", action="store_true", help="CUDA 不可用时返回非零")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    python = args.python.strip() or affinity.dta_python()
    completed = subprocess.run(
        [python, "-c", PROBE, str(args.size), str(args.iters)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout).strip()[-1000:]
        print(f"基准失败（退出码 {completed.returncode}）：{tail}", file=sys.stderr)
        return 1
    payload = json.loads((completed.stdout or "").strip().splitlines()[-1])
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"torch {payload.get('torch')}，CUDA {payload.get('cuda_build') or '—'}")
        print(f"CPU {args.size}² 矩阵乘法：{payload['cpu_seconds']:.3f} 秒/次")
        if payload.get("cuda_available"):
            print(
                f"CUDA（{payload.get('name')}）："
                f"{payload['cuda_seconds']:.3f} 秒/次，"
                f"加速 {payload['cpu_seconds'] / payload['cuda_seconds']:.1f} 倍"
            )
        else:
            print("CUDA 不可用")
    if args.require_cuda and not payload.get("cuda_available"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
