from __future__ import annotations

import copy
import os
import secrets
import threading
import time
from typing import Any

RESERVATION_RESERVED = "reserved"
RESERVATION_COMMITTED = "committed"
RESERVATION_RELEASED = "released"
# 当前进程的标识写进每条预占：重启后旧进程留下的预占要认出来并释放，
# 同一进程里父子会话正在用的预占不会被误清。
PROCESS_RUN_ID = f"{os.getpid()}:{secrets.token_hex(8)}"

RESOURCE_LABELS = {
    "billed_calls": "付费调用次数",
    "molecules": "分子处理额度",
    "task_runs": "子任务派发次数",
    "compute_cpu": "计算 CPU 并发核数",
    "dock_cpu": "对接 CPU 并发核数",
}


class BudgetExceeded(RuntimeError):
    """共享额度不足：带上账本快照与原因，调用方据此回给模型或用户。"""

    def __init__(
        self,
        resource: str,
        amount: int,
        limit: int,
        used: int,
        reserved: int,
        reason: str = "",
        *,
        owner: str = "",
    ) -> None:
        self.resource = resource
        self.amount = int(amount)
        self.limit = int(limit)
        self.used = int(used)
        self.reserved = int(reserved)
        self.remaining = max(self.limit - self.used - self.reserved, 0)
        self.reason = reason
        self.owner = owner
        label = RESOURCE_LABELS.get(resource, resource)
        detail = f"{label}预算不足：上限 {self.limit}，已用 {self.used}，预留中 {self.reserved}，剩余 {self.remaining}，本次需要 {self.amount}"
        if reason:
            detail += f"；原因：{reason}"
        super().__init__(detail)


_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, threading.RLock] = {}


def _lock_for_session(session_id: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[session_id] = lock
        return lock


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _clean_value(value: Any) -> Any:
    if isinstance(value, bool) or isinstance(value, (int, float, str)):
        return value
    if isinstance(value, dict):
        return {
            str(key): _clean_value(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, (list, tuple)):
        return [_clean_value(item) for item in value if item is not None]
    return str(value)


class FamilyBudget:
    """父子任务家族共用的持久额度账本，挂在根会话上。"""

    def __init__(self, session: Any) -> None:
        self.session = session
        raw = getattr(session, "resource_budget", None)
        if not isinstance(raw, dict):
            raw = {}
            setattr(session, "resource_budget", raw)
        self._ensure(raw)
        self._lock = _lock_for_session(str(getattr(session, "family_id", "") or getattr(session, "id", "")))

    @staticmethod
    def _ensure(raw: dict[str, Any]) -> None:
        for key in ("limits", "used", "reserved", "reservations"):
            if not isinstance(raw.get(key), dict):
                raw[key] = {}

    def _ledger(self) -> dict[str, Any]:
        raw = getattr(self.session, "resource_budget", None)
        if not isinstance(raw, dict):
            raw = {}
            self.session.resource_budget = raw
        self._ensure(raw)
        return raw

    def configure(self, resource: str, limit: Any) -> int | None:
        value = _positive_int(limit)
        if value is None:
            return self.limit(resource)
        with self._lock:
            ledger = self._ledger()
            limits = ledger["limits"]
            current = _positive_int(limits.get(resource))
            chosen = value if current is None else min(current, value)
            if limits.get(resource) != chosen:
                limits[resource] = chosen
                touch = getattr(self.session, "touch", None)
                if callable(touch):
                    touch()
            return chosen

    def limit(self, resource: str) -> int | None:
        with self._lock:
            return _positive_int(self._ledger()["limits"].get(resource))

    def used(self, resource: str) -> int:
        with self._lock:
            return int(self._ledger()["used"].get(resource) or 0)

    def reserved(self, resource: str) -> int:
        with self._lock:
            return int(self._ledger()["reserved"].get(resource) or 0)

    def remaining(self, resource: str) -> int | None:
        with self._lock:
            ledger = self._ledger()
            limit = _positive_int(ledger["limits"].get(resource))
            if limit is None:
                return None
            used = int(ledger["used"].get(resource) or 0)
            reserved = int(ledger["reserved"].get(resource) or 0)
            return max(limit - used - reserved, 0)

    def reserve(
        self,
        resource: str,
        amount: int,
        reservation_id: str,
        *,
        reason: str = "",
        metadata: dict[str, Any] | None = None,
        allow_over: bool = False,
    ) -> dict[str, Any]:
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError(f"预占数量应当是非负整数，收到 {amount!r}")
        if not reservation_id:
            raise ValueError("预占必须带稳定编号")
        with self._lock:
            ledger = self._ledger()
            existing = ledger["reservations"].get(reservation_id)
            if isinstance(existing, dict):
                return copy.deepcopy(existing)
            limit = _positive_int(ledger["limits"].get(resource))
            used = int(ledger["used"].get(resource) or 0)
            reserved = int(ledger["reserved"].get(resource) or 0)
            if limit is not None and not allow_over and used + reserved + amount > limit:
                raise BudgetExceeded(
                    resource, amount, limit, used, reserved, reason,
                    owner=str(getattr(self.session, "family_id", "") or getattr(self.session, "id", "")),
                )
            now = time.time()
            record = {
                "resource": resource,
                "amount": int(amount),
                "status": RESERVATION_RESERVED,
                "actual": int(amount),
                "reason": reason,
                "metadata": _clean_value(dict(metadata or {})),
                "run_id": PROCESS_RUN_ID,
                "created_at": now,
                "settled_at": 0.0,
            }
            ledger["reservations"][reservation_id] = record
            ledger["reserved"][resource] = reserved + int(amount)
            touch = getattr(self.session, "touch", None)
            if callable(touch):
                touch()
            return copy.deepcopy(record)

    def settle(
        self,
        reservation_id: str,
        outcome: str = "commit",
        *,
        actual: int | None = None,
        reason: str = "",
    ) -> bool:
        if outcome not in ("commit", "release"):
            raise ValueError(f"不识别的结算方式：{outcome}")
        if actual is not None and (
            isinstance(actual, bool) or not isinstance(actual, int) or actual < 0
        ):
            raise ValueError(f"实际耗用应当是非负整数，收到 {actual!r}")
        with self._lock:
            ledger = self._ledger()
            record = ledger["reservations"].get(reservation_id)
            if not isinstance(record, dict) or record.get("status") != RESERVATION_RESERVED:
                return False
            resource = str(record.get("resource") or "")
            amount = int(record.get("amount") or 0)
            reserved = max(int(ledger["reserved"].get(resource) or 0) - amount, 0)
            ledger["reserved"][resource] = reserved
            if outcome == "commit":
                spent = amount if actual is None else int(actual)
                ledger["used"][resource] = int(ledger["used"].get(resource) or 0) + spent
                record["actual"] = spent
                record["status"] = RESERVATION_COMMITTED
            else:
                record["status"] = RESERVATION_RELEASED
                record["actual"] = 0
            if reason:
                record["settle_reason"] = reason
            record["settled_at"] = time.time()
            touch = getattr(self.session, "touch", None)
            if callable(touch):
                touch()
            return True

    def release_pending(self, prefix: str = "", reason: str = "") -> int:
        with self._lock:
            ledger = self._ledger()
            ids = [
                reservation_id
                for reservation_id, record in ledger["reservations"].items()
                if isinstance(record, dict)
                and record.get("status") == RESERVATION_RESERVED
                and (not prefix or reservation_id.startswith(prefix))
            ]
        released = 0
        for reservation_id in ids:
            if self.settle(reservation_id, "release", reason=reason):
                released += 1
        return released

    def recover_stale(self, reason: str = "进程重启，释放未结算预留") -> int:
        """释放上一个进程遗留在账本里的预占，当前进程的预占保持不变。"""
        with self._lock:
            ledger = self._ledger()
            ids = [
                reservation_id
                for reservation_id, record in ledger["reservations"].items()
                if isinstance(record, dict)
                and record.get("status") == RESERVATION_RESERVED
                and str(record.get("run_id") or "") != PROCESS_RUN_ID
            ]
        released = 0
        for reservation_id in ids:
            if self.settle(reservation_id, "release", reason=reason):
                released += 1
        return released

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            ledger = self._ledger()
            used = {str(key): int(value or 0) for key, value in ledger["used"].items()}
            reserved = {str(key): int(value or 0) for key, value in ledger["reserved"].items()}
            limits = {
                str(key): int(value)
                for key, value in ledger["limits"].items()
                if _positive_int(value) is not None
            }
            remaining: dict[str, int] = {}
            for resource, limit in limits.items():
                remaining[resource] = max(
                    limit - used.get(resource, 0) - reserved.get(resource, 0), 0
                )
            return {
                "limits": limits,
                "used": used,
                "reserved": reserved,
                "remaining": remaining,
                "reservations": copy.deepcopy(ledger["reservations"]),
            }


def configure_from_task(session: Any, budget: FamilyBudget | None = None) -> FamilyBudget:
    """把根会话已经声明的额度挂到家族账本上，不扩大既有上限。

    额度只从 `Session.resource_budget` 读取；没有声明额度时不新建限额，
    也不把缺失当成无限额度写进账本。
    """
    family = budget if budget is not None else FamilyBudget(session)
    root = family.session
    resources = getattr(root, "resource_budget", None)
    if not isinstance(resources, dict):
        return family
    limits = resources.get("limits")
    source = limits if isinstance(limits, dict) else resources
    for name, value in source.items():
        if name in ("used", "reserved", "reservations"):
            continue
        if _positive_int(value) is not None:
            family.configure(str(name), value)
    return family

def task_run_reservation_id(session: Any, task_id: str, token: str) -> str:
    """子任务派发预占的稳定编号：同一场调度里同一任务只用这一条。"""
    family = str(getattr(session, "family_id", "") or getattr(session, "id", ""))
    return f"task_runs:{family}:{token}:{task_id}"


class ProcessBudget:
    """进程内共享的 CPU 并发额度，计算与对接各自持有一类资源。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._limits: dict[str, int] = {}
        self._used: dict[str, int] = {}
        self._reserved: dict[str, int] = {}
        self._completed: dict[str, int] = {}
        self._released: dict[str, int] = {}
        self._reservations: dict[str, dict[str, Any]] = {}

    def reserve(
        self,
        resource: str,
        amount: int,
        reservation_id: str,
        *,
        limit: int | None,
        reason: str = "",
    ) -> dict[str, Any]:
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValueError(f"预留核数应当是正整数，收到 {amount!r}")
        if not reservation_id:
            raise ValueError("预留必须带稳定编号")
        with self._lock:
            existing = self._reservations.get(reservation_id)
            if isinstance(existing, dict):
                return copy.deepcopy(existing)
            if limit is not None:
                limit = _positive_int(limit)
                if limit is not None:
                    self._limits[resource] = limit
            effective_limit = self._limits.get(resource)
            used = self._used.get(resource, 0)
            reserved = self._reserved.get(resource, 0)
            if (
                effective_limit is not None
                and used + reserved + amount > effective_limit
            ):
                raise BudgetExceeded(
                    resource, amount, effective_limit, used, reserved, reason,
                    owner="process",
                )
            record = {
                "resource": resource,
                "amount": int(amount),
                "status": RESERVATION_RESERVED,
                "reason": reason,
                "created_at": time.time(),
                "settled_at": 0.0,
            }
            self._reservations[reservation_id] = record
            self._reserved[resource] = reserved + int(amount)
            return copy.deepcopy(record)

    def activate(self, reservation_id: str) -> bool:
        with self._lock:
            record = self._reservations.get(reservation_id)
            if not isinstance(record, dict) or record.get("status") != RESERVATION_RESERVED:
                return False
            resource = str(record["resource"])
            amount = int(record["amount"])
            self._reserved[resource] = max(self._reserved.get(resource, 0) - amount, 0)
            self._used[resource] = self._used.get(resource, 0) + amount
            record["status"] = "active"
            return True

    def settle(self, reservation_id: str, outcome: str = "release") -> bool:
        if outcome not in ("commit", "release"):
            raise ValueError(f"不识别的结算方式：{outcome}")
        with self._lock:
            record = self._reservations.get(reservation_id)
            if not isinstance(record, dict):
                return False
            status = str(record.get("status") or "")
            if status not in (RESERVATION_RESERVED, "active"):
                return False
            resource = str(record["resource"])
            amount = int(record["amount"])
            if status == "active":
                self._used[resource] = max(self._used.get(resource, 0) - amount, 0)
            else:
                self._reserved[resource] = max(self._reserved.get(resource, 0) - amount, 0)
            if outcome == "commit":
                self._completed[resource] = self._completed.get(resource, 0) + amount
                record["status"] = "committed"
            else:
                self._released[resource] = self._released.get(resource, 0) + amount
                record["status"] = "released"
            record["settled_at"] = time.time()
            return True

    def snapshot(self, resource: str | None = None) -> dict[str, Any]:
        with self._lock:
            def one(name: str) -> dict[str, Any]:
                limit = self._limits.get(name)
                used = self._used.get(name, 0)
                reserved = self._reserved.get(name, 0)
                return {
                    "limit": limit,
                    "used": used,
                    "reserved": reserved,
                    "completed": self._completed.get(name, 0),
                    "released": self._released.get(name, 0),
                    "remaining": (
                        None if limit is None else max(limit - used - reserved, 0)
                    ),
                    "reservations": {
                        key: copy.deepcopy(value)
                        for key, value in self._reservations.items()
                        if value.get("resource") == name
                    },
                }

            if resource is not None:
                return one(resource)
            names = sorted(
                set(self._limits)
                | set(self._used)
                | set(self._reserved)
                | set(self._completed)
                | set(self._released)
                | {str(item.get("resource")) for item in self._reservations.values()}
            )
            return {
                "used": {name: self._used.get(name, 0) for name in names},
                "reserved": {name: self._reserved.get(name, 0) for name in names},
                "completed": {name: self._completed.get(name, 0) for name in names},
                "released": {name: self._released.get(name, 0) for name in names},
                "resources": {name: one(name) for name in names},
            }


PROCESS_BUDGET = ProcessBudget()
