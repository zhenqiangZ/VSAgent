"""批量覆盖与质量：按完整源清单判规模，不拿当前子集当分母。

三个分母都来自 `acceptance_scope.source_total`：已登记源分子、可用 PDBQT、
成功对接各除以它；合格分子完成率另用可对接集合作分母。没有源清单时只报
「没法算」，不据此拦交付。
"""

from __future__ import annotations

from typing import Any, Iterable

from .base import Finding

NAME = "coverage"

METRIC_LABELS: dict[str, str] = {
    "ingest": "数据接入",
    "prepare": "准备",
    "docking": "对接",
    "qualified": "合格集完成",
}


def _kind(entry: Any) -> str:
    direct = getattr(entry, "kind", None)
    if direct:
        return str(direct)
    handle = getattr(entry, "handle", None)
    return str(getattr(handle, "kind", "") or "")


def _handle(entry: Any) -> str:
    return str(getattr(entry, "handle", "") or "")


def _last(
    entries: list[Any],
    kind: str,
    *,
    meta_kind: str = "",
    stage: str = "",
) -> Any:
    picked: Any = None
    picked_at = -1
    for index, entry in enumerate(entries):
        if _kind(entry) != kind:
            continue
        meta = getattr(entry, "meta", None) or {}
        if meta_kind and str(meta.get("kind") or "") != meta_kind:
            continue
        if stage and str(meta.get("stage") or "") != stage:
            continue
        seq = getattr(getattr(entry, "handle", None), "seq", index)
        if picked is None or int(seq or 0) >= picked_at:
            picked = entry
            picked_at = int(seq or 0)
    return picked


def _counts(entry: Any) -> dict[str, Any]:
    meta = getattr(entry, "meta", None) or {}
    return dict(meta.get("counts") or {})


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _rate(value: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(value / total, 4)


def measure(ledger: Any, scope: dict[str, Any] | None = None) -> dict[str, Any]:
    """从登记表读最近一份准备清单与对接清单，算出覆盖与可用率。"""
    scope = dict(scope or {})
    empty = {
        "available": False,
        "mode": str(scope.get("coverage_mode") or ""),
        "source_total": _int(scope.get("source_total")),
        "expected_docked": _int(scope.get("expected_docked")),
        "excluded": len(scope.get("exclusions") or ()),
        "registered": 0,
        "prepared": 0,
        "dockable": 0,
        "docked": 0,
        "rates": {name: None for name in METRIC_LABELS},
        "quality": {"pdbqt_usable_rate": None},
        "ligandset": "",
        "docking": "",
    }
    if ledger is None:
        return empty
    try:
        entries = list(ledger.entries())
    except Exception:
        return empty

    ligand = _last(entries, "ligandset", stage="prepared") or _last(entries, "ligandset")
    docking = _last(entries, "artifact", meta_kind="docking")
    if ligand is None and docking is None:
        return empty

    ligand_counts = _counts(ligand) if ligand is not None else {}
    docking_counts = _counts(docking) if docking is not None else {}
    registered = _int(ligand_counts.get("input")) or _int(ligand_counts.get("unique"))
    prepared = _int(ligand_counts.get("ok")) + _int(ligand_counts.get("degraded"))
    if not prepared:
        prepared = _int(ligand_counts.get("prepared"))
    dockable = _int(docking_counts.get("input")) or _int(ligand_counts.get("selected")) or prepared
    docked = _int(docking_counts.get("docked"))

    source_total = _int(scope.get("source_total"))
    excluded = len(scope.get("exclusions") or ())
    mode = str(scope.get("coverage_mode") or "")
    expected = _int(scope.get("expected_docked"))
    if mode == "full_library" and source_total and not expected:
        expected = max(source_total - excluded, 0)

    rates = {
        "ingest": _rate(registered, source_total),
        "prepare": _rate(prepared, source_total),
        "docking": _rate(docked, source_total),
        "qualified": _rate(docked, dockable),
    }
    usable_rate = ligand_counts.get("pdbqt_usable_rate")
    return {
        "available": True,
        "mode": mode,
        "source_total": source_total,
        "expected_docked": expected,
        "excluded": excluded,
        "registered": registered,
        "prepared": prepared,
        "dockable": dockable,
        "docked": docked,
        "rates": rates,
        "quality": {
            "pdbqt_usable_rate": (
                float(usable_rate) if usable_rate is not None else None
            )
        },
        "ligandset": _handle(ligand) if ligand is not None else "",
        "docking": _handle(docking) if docking is not None else "",
    }


def _count_of(metrics: dict[str, Any], metric: str) -> int:
    return {
        "ingest": _int(metrics.get("registered")),
        "prepare": _int(metrics.get("prepared")),
        "docking": _int(metrics.get("docked")),
    }.get(metric, 0)


def _finding(row: dict[str, Any], code: str, message: str) -> Finding:
    severity = "deny" if str(row.get("source") or "") == "contract" else "warn"
    return Finding(validator=NAME, code=code, message=message, severity=severity)


def _scope_findings(metrics: dict[str, Any], scope: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    expected = _int(metrics.get("expected_docked"))
    docked = _int(metrics.get("docked"))
    mode = str(metrics.get("mode") or scope.get("coverage_mode") or "")
    if expected and docked < expected:
        label = "全库" if mode == "full_library" else "试跑"
        findings.append(
            Finding(
                validator=NAME,
                code="coverage_short",
                message=(
                    f"对接覆盖不足（{label}）：完成 {docked} 条，"
                    f"要求 {expected} 条，还差 {expected - docked} 条"
                ),
                severity="deny",
            )
        )
    return findings


def evaluate(
    criteria: Iterable[dict[str, Any]],
    metrics: dict[str, Any],
    *,
    scope: dict[str, Any] | None = None,
) -> list[Finding]:
    """判定 `acceptance_scope` 与两条批量验收条件。

    规模与阈值只在 `source=contract` 时拦交付；其余来源写成提示，供对照。
    """
    scope = dict(scope or {})
    findings = _scope_findings(metrics, scope)
    for row in criteria:
        kind = str(row.get("kind") or "")
        if kind not in ("batch_coverage", "batch_quality"):
            continue
        metric = str(row.get("metric") or "").strip()
        label = METRIC_LABELS.get(metric, metric or "未写指标")
        if kind == "batch_coverage":
            if metric == "qualified":
                required_rate = row.get("min_rate")
                actual = metrics.get("rates", {}).get("qualified")
                if required_rate is None or actual is None:
                    findings.append(
                        _finding(row, "coverage_unverified", f"{label}完成率算不出来：缺清单或阈值")
                    )
                    continue
                if float(actual) < float(required_rate):
                    findings.append(
                        _finding(
                            row,
                            "coverage_short",
                            f"{label}完成率 {actual} 低于要求 {required_rate}",
                        )
                    )
                continue
            required = _int(row.get("expected"))
            actual = _count_of(metrics, metric)
            if required <= 0:
                findings.append(
                    _finding(row, "coverage_unverified", f"{label}没有给出要求数量")
                )
                continue
            if actual < required:
                findings.append(
                    _finding(
                        row,
                        "coverage_short",
                        f"{label}只到 {actual} 条，要求 {required} 条，还差 {required - actual} 条",
                    )
                )
            continue
        required_rate = row.get("min_rate")
        actual = metrics.get("quality", {}).get("pdbqt_usable_rate")
        if required_rate is None or actual is None:
            findings.append(
                _finding(row, "quality_unverified", "可用率算不出来：缺准备清单或阈值")
            )
            continue
        if float(actual) < float(required_rate):
            findings.append(
                _finding(
                    row,
                    "quality_low",
                    f"可用 PDBQT 比率 {actual} 低于要求 {required_rate}",
                )
            )
    return findings


__all__ = ["NAME", "METRIC_LABELS", "evaluate", "measure"]
