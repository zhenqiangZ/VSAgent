from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vsagent.core.agent.compute import device  # noqa: E402
from vsagent.core.agent.domain import affinity  # noqa: E402

PROBE = r"""
import json
try:
    import torch
    payload = {
        "torch": torch.__version__,
        "cuda_build": torch.version.cuda,
        "cuda_available": bool(torch.cuda.is_available()),
        "device_count": torch.cuda.device_count() if torch.cuda.is_available() else 0,
    }
    if torch.cuda.is_available():
        payload["capability"] = list(torch.cuda.get_device_capability(0))
        payload["name"] = torch.cuda.get_device_name(0)
        x = torch.randn(512, 512, device="cuda")
        value = (x @ x).sum().item()
        torch.cuda.synchronize()
        payload["matmul"] = "ok" if value == value else "nan"
    try:
        import dgl
        payload["dgl"] = dgl.__version__
    except Exception as error:
        payload["dgl"] = f"{type(error).__name__}: {error}"
    print(json.dumps(payload))
except Exception as error:
    print(json.dumps({"error": f"{type(error).__name__}: {error}"}))
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="检查 GPU 与 DTA 运行环境")
    parser.add_argument("--python", default="", help="DTA 解释器；默认按 VSA_DTA_PYTHON 规则查找")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    parser.add_argument("--require-cuda", action="store_true", help="CUDA 不可用时返回非零")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    gpus = [
        {
            "index": item.index,
            "name": item.name,
            "memory_total_mb": item.memory_total_mb,
            "memory_free_mb": item.memory_free_mb,
        }
        for item in device.list_gpus()
    ]
    try:
        python = args.python.strip() or affinity.dta_python()
        completed = subprocess.run(
            [python, "-c", PROBE],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        dta = json.loads((completed.stdout or "{}").strip().splitlines()[-1]) if completed.stdout.strip() else {}
        if completed.returncode != 0:
            dta = {"error": (completed.stderr or "").strip()[-500:]}
    except Exception as error:
        python = args.python.strip()
        dta = {"error": f"{type(error).__name__}: {error}"}

    payload = {"gpus": gpus, "python": python, "dta": dta}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"GPU：{len(gpus)} 张")
        for item in gpus:
            print(
                f"  [{item['index']}] {item['name']}，"
                f"{item['memory_free_mb']}/{item['memory_total_mb']} MiB 空闲"
            )
        print(f"DTA Python：{python}")
        if dta.get("error"):
            print(f"  探测失败：{dta['error']}")
        else:
            print(
                f"  torch {dta.get('torch')}，CUDA {dta.get('cuda_build') or '—'}，"
                f"可用 {dta.get('cuda_available')}，设备数 {dta.get('device_count')}"
            )
            if dta.get("name"):
                print(f"  {dta.get('name')}，capability {dta.get('capability')}，"
                      f"matmul {dta.get('matmul')}")
            print(f"  DGL {dta.get('dgl')}")
    if args.require_cuda and not (dta.get("cuda_available") if isinstance(dta, dict) else False):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
