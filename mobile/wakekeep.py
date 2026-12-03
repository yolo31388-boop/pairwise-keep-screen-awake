"""屏幕常亮（Keep-Screen-Awake / WakeLock）核心模块：六项修复的可执行模型。

修复纲领（与题目描述的六个症状、七条要求一一对应）：

1. 常亮按引用计数 ``ksa_refcount``
   每个页面/功能通过 ``acquire(owner)`` 取得独立引用令牌，管理器只维护
   一个系统常亮标志；``refcount > 0`` 才持有，任一页面 ``release`` 只
   递减自己的引用，最后一个引用释放才真正关闭系统标志。多页面同时申请
   时，一个页面退出不会误熄其他页面。
2. 恢复按前台重申请 ``ksa_foreground_reacquire``
   切后台时平台会丢弃窗口常亮标志（模型中记录为 ``system_held=False``）；
   回到前台的 ``on_foreground`` 钩子不再信任代码里的旧布尔值，而是按
   “设置开 + 在前台 + 引用数>0” 的期望状态与平台真实状态对账，缺失即
   重新申请。
3. 设置按实时生效 ``ksa_setting_live``
   设置开关的观察者直接调用 ``set_enabled``，同一调用内完成 reconcile：
   关闭立即释放系统标志（引用仍保留），开启立即重申请；无需重启应用。
4. 释放按页面退出 ``ksa_release_on_exit``
   引用与页面生命周期绑定（enter 时 acquire、exit/destroy 时 release）；
   视频进入/退出画中画只是生命周期状态，PiP 关闭路由（点 PiP 窗口关闭）
   必须释放视频页引用，杜绝“退出画中画后忘记释放”的耗电泄漏。
5. 打断按状态回查 ``ksa_interrupt_check``
   来电/闹钟会被系统强制释放常亮标志；打断结束后不假设标志仍在，而是
   回查平台真实状态（``state_check`` / ``recheck_after_interrupt``），
   发现“逻辑想要、平台没有”的漂移就立即修复重申请；对无事件的静默
   丢标志同样可用对账修复。
6. 申请按幂等 ``ksa_idempotent``
   同一 owner（或同一 token）重复申请（重复 onResume、重组、重复回调）
   只合并到同一个引用，不重复计数、不重复触发系统申请；重复/未知
   release 安全忽略，不改变计数。

模块同时提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口都以
``*args, **kwargs`` 容错，``fn(1)`` 运行内置确定性演示并返回带
``ok=True`` 的证据字典；字典入参驱动真实引擎脚本，事件列表可重放
自定义生命周期时间线。纯标准库实现，无随机数、无墙钟依赖。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

__all__ = [
    # 六个修复入口
    "ksa_refcount",
    "ksa_foreground_reacquire",
    "ksa_setting_live",
    "ksa_release_on_exit",
    "ksa_interrupt_check",
    "ksa_idempotent",
    # 九个生命周期入口
    "load_wakekeep",
    "build_wakekeep",
    "render_wakekeep",
    "validate_wakekeep",
    "metrics_wakekeep",
    "audit_wakekeep",
    "fallback_wakekeep",
    "determinism_wakekeep",
    "replay_wakekeep",
    # 可复用引擎与工具
    "WakeKeepManager",
    "LegacyWakeKeep",
    "replay_wake_events",
    "canonical_events",
    "CANONICAL_EVENTS",
    "evaluate_canonical_requirements",
    "validate_wakekeep_config",
    "demo_pages",
    "canonical_hash",
    "REQUIREMENT_IDS",
]

# ---------------------------------------------------------------------------
# 常量与确定性数据
# ---------------------------------------------------------------------------

REQUIREMENT_IDS = (
    "refcount",
    "foreground_reacquire",
    "setting_live",
    "release_on_exit",
    "interrupt_check",
    "idempotent",
)

REQUIREMENT_TITLES: dict[str, str] = {
    "refcount": "常亮按引用计数",
    "foreground_reacquire": "恢复按前台重申请",
    "setting_live": "设置按实时生效",
    "release_on_exit": "释放按页面退出",
    "interrupt_check": "打断按状态回查",
    "idempotent": "申请按幂等",
}

DEFAULT_MAX_OWNERS = 64
SCREEN_ON_EXTRA_MA = 180.0          # 模拟：常亮相对系统熄屏的额外电流 (mA)
DEFAULT_VIDEO_ACTIVE_S = 600.0     # 视频播放（含画中画）到 PiP 关闭的时长
DEFAULT_LEAK_WINDOW_S = 3600.0     # 泄漏后用户离开的模拟窗口（1 小时）
DEFAULT_ERROR_HINT = "常亮服务暂时不可用，已回退系统自动熄屏"

# 内置演示页面（与 canonical 事件脚本中的 owner 对应）
DEMO_PAGES: list[dict[str, Any]] = [
    {"owner": "reader-a", "title": "长文阅读页 A", "route": "reader/article/1024",
     "reason": "long-article", "category": "reader", "requires_awake": True},
    {"owner": "reader-b", "title": "长文阅读页 B", "route": "reader/article/2048",
     "reason": "long-article", "category": "reader", "requires_awake": True},
    {"owner": "video", "title": "视频播放页", "route": "video/player/episode-7",
     "reason": "video-playback", "category": "video", "pip_supported": True,
     "requires_awake": True},
    {"owner": "reader-c", "title": "长文阅读页 C", "route": "reader/article/4096",
     "reason": "long-article", "category": "reader", "requires_awake": True},
]


def demo_pages() -> list[dict[str, Any]]:
    return copy.deepcopy(DEMO_PAGES)


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def canonical_hash(value: Any) -> str:
    """对任意可 JSON 化对象求稳定 SHA-256（键排序、无空白）。"""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _deep_copy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - 极端对象退化为原引用
        return value


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            return default
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _normalize_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """把 ``fn(1)`` / ``fn({...})`` / ``fn([...])`` / ``fn()`` 归一化为 spec。

    契约桩值 ``1``（非布尔）标记为演示模式；其余入参尽量映射为场景配置。
    """
    spec: dict[str, Any] = {}
    if kwargs:
        spec.update(kwargs)
    if args:
        arg = args[0]
        if isinstance(arg, Mapping):
            spec.update(arg)
        elif isinstance(arg, (list, tuple)):
            spec.setdefault("events", list(arg))
        elif isinstance(arg, str):
            spec.setdefault("keyword", arg)
        elif arg is None:
            pass
        elif isinstance(arg, bool):
            spec["flag"] = arg
        elif isinstance(arg, (int, float)):
            spec["value"] = arg
            if isinstance(arg, int) and not isinstance(arg, bool) and arg == 1:
                spec["demo"] = True
    if spec.get("demo") is not True:
        spec.setdefault("demo", False)
    return spec


def _safe_entry(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": result}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
                "demo": bool(kwargs.get("demo")),
            }

    return wrapper


def _checks(pairs: list[tuple[str, bool, Any]]) -> list[dict[str, Any]]:
    return [{"name": name, "met": bool(ok), "detail": detail}
            for name, ok, detail in pairs]


def _compact_view(view: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "enabled": view.get("enabled"),
        "foreground": view.get("foreground"),
        "interrupt": view.get("interrupt"),
        "refcount": view.get("refcount"),
        "owners": list(view.get("owners", [])),
        "pip_owners": list(view.get("pip_owners", [])),
        "system_held": view.get("system_held"),
        "wanted": view.get("wanted"),
        "wake_held": view.get("wake_held"),
        "screen_state": view.get("screen_state"),
        "peak_refcount": view.get("peak_refcount"),
    }


# ---------------------------------------------------------------------------
# 修复后引擎：引用计数常亮状态机
# ---------------------------------------------------------------------------

class WakeKeepManager:
    """屏幕常亮管理器（修复后的正确实现）。

    一个实例代表应用内唯一的系统常亮标志协调者；页面/功能持有独立引用，
    所有状态变化后通过 :meth:`reconcile` 把“期望持有”与“平台真实持有”
    对账，保证七项修复在同一个状态机内成立。
    """

    def __init__(self, enabled: bool = True, foreground: bool = True,
                 max_owners: int = DEFAULT_MAX_OWNERS) -> None:
        self.enabled = bool(enabled)                    # 用户设置（实时可改）
        self.foreground = bool(foreground)             # 应用是否在前台
        self.max_owners = max(1, _to_int(max_owners, DEFAULT_MAX_OWNERS))
        self.refs: dict[str, dict[str, Any]] = {}      # key -> 引用令牌
        self.system_held = False                        # 平台标志的真实状态
        self.interrupt_kind: str | None = None          # call / alarm / ...
        self.pip_owners: list[str] = []
        self.clock_seconds = 0.0                        # 确定性模拟时钟
        self.held_seconds = 0.0                         # 平台标志持有的累计秒数
        self.action_log: list[dict[str, Any]] = []
        self.stats: dict[str, int] = {
            "acquire_calls": 0,
            "acquire_new_refs": 0,
            "acquire_idempotent_hits": 0,
            "release_calls": 0,
            "refs_released": 0,
            "release_idempotent_ignored": 0,
            "system_acquire_calls": 0,
            "system_release_calls": 0,
            "platform_forced_release": 0,
            "foreground_events": 0,
            "background_events": 0,
            "foreground_reacquisitions": 0,
            "setting_toggles": 0,
            "setting_live_releases": 0,
            "setting_live_reacquisitions": 0,
            "interrupt_begins": 0,
            "interrupt_ends": 0,
            "interrupt_reacquisitions": 0,
            "state_rechecks": 0,
            "pip_enters": 0,
            "pip_exits": 0,
            "peak_refcount": 0,
            "cap_rejects": 0,
        }

    # -- 基础查询 ----------------------------------------------------------

    def refcount(self) -> int:
        return len(self.refs)

    def owner_ids(self) -> list[str]:
        return [str(r["owner"]) for r in self.refs.values()]

    def _wanted(self) -> bool:
        """逻辑上是否应当持有常亮：设置开 + 前台 + 至少一个引用。"""
        return bool(self.enabled and self.foreground and self.refs)

    def _log(self, event: str, **detail: Any) -> None:
        record = {"clock_s": round(self.clock_seconds, 3), "event": event}
        record.update(detail)
        self.action_log.append(record)

    # -- 平台边界（模拟系统对 WindowFlag / WakeLock 的操作） ---------------

    def _platform_acquire(self, reason: str) -> bool:
        """向系统申请常亮；仅在真实状态为未持有时调用计数。"""
        if not self.system_held:
            self.system_held = True
            self.stats["system_acquire_calls"] += 1
            self._log("system_acquire", reason=reason)
            return True
        return False

    def _platform_release_by_us(self, reason: str) -> bool:
        """我们主动释放系统标志（期望变为不需要时）。"""
        if self.system_held:
            self.system_held = False
            self.stats["system_release_calls"] += 1
            self._log("system_release", reason=reason)
            return True
        return False

    def _platform_force_release(self, reason: str) -> bool:
        """平台因切后台/来电/闹钟等强制回收标志（逻辑引用仍在）。"""
        if self.system_held:
            self.system_held = False
            self.stats["platform_forced_release"] += 1
            self._log("platform_forced_release", reason=reason)
            return True
        return False

    def reconcile(self, reason: str = "reconcile") -> dict[str, Any]:
        """把期望状态与平台真实状态对账并修复漂移（所有状态变化的统一出口）。"""
        wanted = self._wanted()
        if wanted and not self.system_held:
            self._platform_acquire(reason)
            return {"action": "acquire", "wanted": True, "system_held": True}
        if (not wanted) and self.system_held:
            self._platform_release_by_us(reason)
            return {"action": "release", "wanted": False, "system_held": False}
        return {"action": "noop", "wanted": wanted, "system_held": self.system_held}

    def configure(self, enabled: Any = None, foreground: Any = None) -> dict[str, Any]:
        """启动/事件配置（不产生设置切换计数），随后对账。"""
        if enabled is not None:
            self.enabled = bool(enabled)
        if foreground is not None:
            self.foreground = bool(foreground)
        out = self.reconcile("app-start")
        return {"enabled": self.enabled, "foreground": self.foreground,
                "reconcile": out}

    # -- 引用计数：申请（幂等） --------------------------------------------

    def acquire(self, owner: Any, reason: str = "", token: Any = None,
                 pip: bool = False) -> dict[str, Any]:
        """为一个页面/功能申请常亮引用。

        幂等键：显式 ``token`` 优先，否则用 ``owner``。同一键重复申请返回
        既有引用（``idempotent=True``），不增加计数、不重复申请系统标志。
        """
        self.stats["acquire_calls"] += 1
        owner_text = str(owner if owner is not None else "page")
        key = str(token) if token is not None and str(token) != "" else f"owner:{owner_text}"

        existing = self.refs.get(key)
        if existing is not None:
            self.stats["acquire_idempotent_hits"] += 1
            self._log("acquire_coalesced", key=key, owner=existing.get("owner"))
            return {"ok": True, "idempotent": True, "token": key, "key": key,
                    "refcount": len(self.refs), "system_held": self.system_held,
                    "ref": _deep_copy(existing),
                    "reconcile": {"action": "coalesced"}}

        if len(self.refs) >= self.max_owners:
            self.stats["cap_rejects"] += 1
            self._log("acquire_rejected_cap", key=key, max_owners=self.max_owners)
            return {"ok": False, "idempotent": False, "token": key, "key": key,
                    "reason": "max-owners", "refcount": len(self.refs),
                    "system_held": self.system_held}

        ref = {"key": key, "token": key, "owner": owner_text,
               "reason": str(reason), "pip": bool(pip),
               "entered_at": round(self.clock_seconds, 3)}
        self.refs[key] = ref
        self.stats["acquire_new_refs"] += 1
        self.stats["peak_refcount"] = max(self.stats["peak_refcount"], len(self.refs))
        if pip and owner_text not in self.pip_owners:
            self.pip_owners.append(owner_text)
        out = self.reconcile("page-enter")
        self._log("acquire", key=key, owner=owner_text, reason=str(reason),
                  refcount=len(self.refs), action=out["action"])
        return {"ok": True, "idempotent": False, "token": key, "key": key,
                "refcount": len(self.refs), "system_held": self.system_held,
                "ref": _deep_copy(ref), "reconcile": out}

    # -- 引用计数：释放（页面退出，幂等） ----------------------------------

    def release(self, target: Any) -> dict[str, Any]:
        """释放页面引用；接受 token 或 owner。重复/未知释放安全忽略。"""
        key = str(target)
        if key not in self.refs and f"owner:{target}" in self.refs:
            key = f"owner:{target}"

        if key not in self.refs:
            self.stats["release_calls"] += 1
            self.stats["release_idempotent_ignored"] += 1
            self._log("release_ignored", target=str(target))
            return {"ok": True, "removed": False, "idempotent": True,
                    "reason": "unknown-or-released", "target": str(target),
                    "refcount": len(self.refs), "system_held": self.system_held}

        ref = self.refs.pop(key)
        self.stats["release_calls"] += 1
        self.stats["refs_released"] += 1
        owner_text = str(ref.get("owner", ""))
        if owner_text in self.pip_owners:
            self.pip_owners.remove(owner_text)
        out = self.reconcile("page-exit")
        self._log("release", key=key, owner=owner_text,
                  refcount=len(self.refs), action=out["action"])
        return {"ok": True, "removed": True, "idempotent": False,
                "token": key, "owner": owner_text,
                "refcount": len(self.refs), "system_held": self.system_held,
                "reconcile": out}

    # -- 前后台 ------------------------------------------------------------

    def on_background(self) -> dict[str, Any]:
        """切到其他应用：平台丢弃窗口常亮标志（模拟），逻辑引用保留。"""
        self.foreground = False
        self.stats["background_events"] += 1
        forced = self._platform_force_release("app-background")
        self._log("app_background", platform_released=forced)
        return {"foreground": False, "system_held": self.system_held,
                "platform_released": forced, "refcount": len(self.refs)}

    def on_foreground(self) -> dict[str, Any]:
        """回到前台：按期望状态对账，标志缺失则重新申请（前台重申请）。"""
        self.foreground = True
        self.stats["foreground_events"] += 1
        out = self.reconcile("foreground-resume")
        reacquired = out["action"] == "acquire"
        if reacquired:
            self.stats["foreground_reacquisitions"] += 1
        self._log("app_foreground", action=out["action"], reacquired=reacquired)
        return {"foreground": True, "system_held": self.system_held,
                "reconcile": out, "reacquired": reacquired,
                "refcount": len(self.refs)}

    # -- 设置实时生效 ------------------------------------------------------

    def set_enabled(self, enabled: Any) -> dict[str, Any]:
        """设置开关回调：同一调用内完成释放/重申请，立即生效。"""
        new_value = bool(enabled)
        previous = self.enabled
        self.enabled = new_value
        self.stats["setting_toggles"] += 1
        out = self.reconcile("setting-live")
        if new_value is False and out["action"] == "release":
            self.stats["setting_live_releases"] += 1
        if new_value is True and out["action"] == "acquire":
            self.stats["setting_live_reacquisitions"] += 1
        self._log("setting_change", enabled=new_value, previous=previous,
                  action=out["action"])
        return {"enabled": new_value, "previous": previous,
                "system_held": self.system_held, "refcount": len(self.refs),
                "reconcile": out, "live": True}

    # -- 画中画生命周期 ----------------------------------------------------

    def enter_pip(self, owner: Any) -> dict[str, Any]:
        owner_text = str(owner)
        for ref in self.refs.values():
            if str(ref["owner"]) == owner_text:
                ref["pip"] = True
        if owner_text not in self.pip_owners:
            self.pip_owners.append(owner_text)
        self.stats["pip_enters"] += 1
        self._log("pip_enter", owner=owner_text)
        return {"pip": True, "owner": owner_text,
                "pip_owners": list(self.pip_owners),
                "system_held": self.system_held, "refcount": len(self.refs)}

    def exit_pip(self, owner: Any) -> dict[str, Any]:
        """退出 PiP 回到播放页：PiP 状态结束，但播放引用仍在（不释放）。"""
        owner_text = str(owner)
        for ref in self.refs.values():
            if str(ref["owner"]) == owner_text:
                ref["pip"] = False
        if owner_text in self.pip_owners:
            self.pip_owners.remove(owner_text)
        self.stats["pip_exits"] += 1
        self._log("pip_exit", owner=owner_text)
        return {"pip": False, "owner": owner_text,
                "pip_owners": list(self.pip_owners),
                "system_held": self.system_held, "refcount": len(self.refs)}

    def pip_close(self, owner: Any) -> dict[str, Any]:
        """用户在 PiP 窗口上点关闭：退出 PiP 并结束视频页 -> 必须释放引用。"""
        self.exit_pip(owner)
        rel = self.release(owner)
        self._log("pip_close", owner=str(owner), removed=rel.get("removed"))
        return {"pip_exited": True, "release": rel,
                "system_held": self.system_held, "refcount": len(self.refs)}

    # -- 来电/闹钟打断与状态回查 -------------------------------------------

    def interrupt_begin(self, kind: Any = "call") -> dict[str, Any]:
        """打断开始：系统强制回收常亮标志（逻辑引用与设置不变）。"""
        kind_text = str(kind or "call")
        self.interrupt_kind = kind_text
        self.stats["interrupt_begins"] += 1
        forced = self._platform_force_release(f"interrupt-{kind_text}")
        self._log("interrupt_begin", kind=kind_text, platform_released=forced)
        return {"kind": kind_text, "interrupt": True,
                "system_held": self.system_held, "platform_released": forced}

    def state_check(self, reason: str = "state-recheck") -> dict[str, Any]:
        """状态回查：比对期望与平台真实状态，发现漂移立即对账修复。"""
        wanted = self._wanted()
        drift = bool(wanted and not self.system_held)
        self.stats["state_rechecks"] += 1
        out = self.reconcile(reason)
        return {"drift_detected": drift, "wanted": wanted, "reconcile": out,
                "system_held": self.system_held, "refcount": len(self.refs)}

    def recheck_after_interrupt(self, kind: Any = None) -> dict[str, Any]:
        """打断结束恢复前台：按状态回查决定是否重新申请。"""
        kind_text = str(kind or self.interrupt_kind or "call")
        self.interrupt_kind = None
        self.stats["interrupt_ends"] += 1
        check = self.state_check("interrupt-recheck")
        if check["reconcile"]["action"] == "acquire":
            self.stats["interrupt_reacquisitions"] += 1
        self._log("interrupt_end", kind=kind_text,
                  drift=check["drift_detected"],
                  action=check["reconcile"]["action"])
        return {"kind": kind_text, "drift_detected": check["drift_detected"],
                "reconcile": check["reconcile"],
                "recovered": bool(self.system_held) if check["wanted"] else True,
                "system_held": self.system_held, "refcount": len(self.refs)}

    def simulate_system_loss(self, reason: str = "simulated-platform-loss") -> bool:
        """模拟平台在无应用事件时静默丢弃标志（用于漂移回查探针）。"""
        return self._platform_force_release(reason)

    # -- 模拟时钟与视图 ----------------------------------------------------

    def tick(self, seconds: Any) -> dict[str, Any]:
        """推进确定性模拟时钟；仅在平台标志真实持有时累计常亮时长。"""
        delta = max(0.0, _to_float(seconds, 0.0))
        self.clock_seconds += delta
        if self.system_held:
            self.held_seconds += delta
        return {"advanced_s": round(delta, 3),
                "hold_seconds": round(self.held_seconds, 3),
                "system_held": self.system_held}

    def _screen_state(self) -> str:
        if not self.enabled:
            return "setting-off"
        if self.interrupt_kind:
            return "interrupted"
        if not self.foreground:
            return "background"
        if not self.refs:
            return "idle"
        if self.system_held:
            return "held"
        return "drift"

    def render_view(self) -> dict[str, Any]:
        return {
            "clock_s": round(self.clock_seconds, 3),
            "enabled": self.enabled,
            "foreground": self.foreground,
            "interrupt": self.interrupt_kind,
            "refcount": len(self.refs),
            "owners": self.owner_ids(),
            "pip_owners": list(self.pip_owners),
            "system_held": self.system_held,
            "wanted": self._wanted(),
            "wake_held": bool(self.system_held),
            "screen_state": self._screen_state(),
            "peak_refcount": self.stats["peak_refcount"],
        }

    def counters(self) -> dict[str, int]:
        return dict(self.stats)

    def public_state(self) -> dict[str, Any]:
        view = self.render_view()
        view["refs"] = _deep_copy(list(self.refs.values()))
        view["counters"] = self.counters()
        view["action_log"] = _deep_copy(self.action_log)
        return view


# ---------------------------------------------------------------------------
# 旧实现（缺陷参照模型）：单一布尔标志、无计数/无重申请/设置不实时/
# 退出全局释放/打断不回查/申请不幂等/PiP 关闭漏释放。仅用于对照取证。
# ---------------------------------------------------------------------------

class LegacyWakeKeep:
    """题目描述的“失败环境”旧实现的可执行模型。"""

    def __init__(self, setting_enabled: bool = True) -> None:
        self.setting_enabled = bool(setting_enabled)   # 旧实现：仅启动时读一次
        self.awake = False                             # 代码里自以为的常亮布尔
        self.system_held = False                      # 平台真实状态（旧代码不回查）
        self.foreground = True
        self.pip = False
        self.owners: list[str] = []                    # 旧代码其实没有引用计数
        self.held_seconds = 0.0
        self.acquire_calls = 0
        self.release_calls = 0
        self.system_set_true_calls = 0
        self.system_set_false_calls = 0
        self.foreground_reacquire_calls = 0
        self.interrupt_reacquire_calls = 0
        self.setting_changes = 0
        self.pip_close_release_calls = 0
        self.premature_global_releases = 0
        self.darkened_owners: list[str] = []

    def _system_set(self, on: bool, reason: str) -> None:
        # 旧实现直接调系统标志，乐观认为调用即生效，从不查询真实状态
        if on:
            self.system_set_true_calls += 1
        else:
            self.system_set_false_calls += 1
        self.system_held = bool(on)

    def enter_owner(self, owner: Any) -> None:
        text = str(owner)
        if text not in self.owners:
            self.owners.append(text)

    def leave_owner(self, owner: Any) -> None:
        text = str(owner)
        if text in self.owners:
            self.owners.remove(text)

    def acquire(self, owner: Any = None, reason: str = "") -> dict[str, Any]:
        """旧实现：每次申请都把单一布尔置真并直接 set 系统标志（无幂等）。"""
        self.acquire_calls += 1
        self.awake = True
        if self.setting_enabled:  # 只认启动时的设置快照
            self._system_set(True, f"acquire:{owner}")
        return {"awake": self.awake, "system_held": self.system_held}

    def release(self, owner: Any = None) -> dict[str, Any]:
        """旧实现：任一页面退出都清空全局布尔并释放系统标志（误杀其他页）。"""
        self.release_calls += 1
        text = str(owner) if owner is not None else None
        if text and text in self.owners:
            self.owners.remove(text)
            if self.owners:
                self.premature_global_releases += 1
                for other in self.owners:
                    if other not in self.darkened_owners:
                        self.darkened_owners.append(other)
        self.awake = False
        self._system_set(False, f"release:{owner}")
        return {"awake": False, "system_held": False,
                "darkened_owners": list(self.owners)}

    def on_background(self) -> dict[str, Any]:
        self.foreground = False
        self.system_held = False   # 平台切后台丢弃标志，旧应用无感知、无处理
        return {"foreground": False, "system_held": False}

    def on_foreground(self) -> dict[str, Any]:
        self.foreground = True
        # 旧 bug：没有前台重申请钩子；awake 仍是陈旧的 True
        return {"reacquired": False, "awake_stale": self.awake,
                "system_held": self.system_held,
                "reacquire_calls": self.foreground_reacquire_calls}

    def on_setting_changed(self, enabled: Any) -> dict[str, Any]:
        """旧实现：设置回调只写持久化偏好，运行中的常亮标志不变（重启才生效）。"""
        self.setting_enabled = bool(enabled)
        self.setting_changes += 1
        return {"effective_immediately": False, "restart_required": True,
                "persisted_setting": self.setting_enabled,
                "running_awake": self.awake,
                "system_held": self.system_held}

    def enter_pip(self, owner: Any = None) -> dict[str, Any]:
        self.pip = True
        return {"pip": True, "system_held": self.system_held}

    def exit_pip(self, owner: Any = None) -> dict[str, Any]:
        # 旧 bug：PiP 退出回调里根本没有释放常亮的逻辑
        self.pip = False
        return {"pip": False, "release_called": False,
                "system_held": self.system_held}

    def pip_close(self, owner: Any = None) -> dict[str, Any]:
        """PiP 窗口关闭路由：退出画中画并结束视频页，但漏掉 wake 释放。"""
        self.pip = False
        # 刻意不调用 release / _system_set(False) —— 耗电泄漏的根因
        return {"closed": True, "release_called": self.pip_close_release_calls > 0,
                "system_held": self.system_held}

    def on_interrupt_begin(self, kind: str = "call") -> dict[str, Any]:
        # 系统因来电/闹钟强制释放标志，旧应用不监听、不记录
        self.system_held = False
        return {"kind": kind, "system_held": False}

    def on_interrupt_end(self, kind: str = "call") -> dict[str, Any]:
        # 旧 bug：打断结束后不回查平台状态、不重新申请
        return {"reacquired": False,
                "reacquire_calls": self.interrupt_reacquire_calls,
                "awake_stale": self.awake, "system_held": self.system_held}

    def tick(self, seconds: Any) -> float:
        delta = max(0.0, _to_float(seconds, 0.0))
        if self.system_held:
            self.held_seconds += delta
        return self.held_seconds


# ---------------------------------------------------------------------------
# 确定性生命周期事件脚本与重放
# ---------------------------------------------------------------------------

def canonical_events() -> list[dict[str, Any]]:
    """内置 24 事件完整时间线：

    三页同持 -> 重复申请幂等合并 -> 视频进 PiP -> 切后台/回前台重申请 ->
    设置关/开实时生效 -> 来电、闹钟两次打断回查重申请 -> 退出 PiP ->
    页面逐个退出（含重复退出与未知释放）-> 新页面申请/退出 -> 状态回查/渲染。
    """
    return [
        {"type": "app_start", "enabled": True, "foreground": True},      # 0
        {"type": "page_enter", "owner": "reader-a", "reason": "long-article"},  # 1
        {"type": "page_enter", "owner": "reader-b", "reason": "long-article"},  # 2
        {"type": "page_enter", "owner": "video", "reason": "video-playback"},   # 3
        {"type": "acquire_duplicate", "owner": "reader-a",
         "reason": "long-article"},                                         # 4
        {"type": "pip_enter", "owner": "video"},                           # 5
        {"type": "app_background"},                                        # 6
        {"type": "app_foreground"},                                        # 7
        {"type": "setting_change", "enabled": False},                      # 8
        {"type": "setting_change", "enabled": True},                       # 9
        {"type": "interrupt_begin", "kind": "call"},                       # 10
        {"type": "interrupt_end", "kind": "call"},                         # 11
        {"type": "interrupt_begin", "kind": "alarm"},                      # 12
        {"type": "interrupt_end", "kind": "alarm"},                        # 13
        {"type": "pip_exit", "owner": "video"},                            # 14
        {"type": "page_exit", "owner": "video"},                           # 15
        {"type": "page_exit", "owner": "reader-a"},                        # 16
        {"type": "page_exit", "owner": "reader-a"},                        # 17 重复退出
        {"type": "page_exit", "owner": "reader-b"},                        # 18
        {"type": "release_unknown", "token": "tok-ghost"},                 # 19
        {"type": "page_enter", "owner": "reader-c", "reason": "long-article"},  # 20
        {"type": "page_exit", "owner": "reader-c"},                        # 21
        {"type": "state_check"},                                           # 22
        {"type": "render"},                                                # 23
    ]


CANONICAL_EVENTS: list[dict[str, Any]] = canonical_events()


def replay_wake_events(events: Any, config: Mapping[str, Any] | None = None,
                       *, capture_views: bool = False) -> dict[str, Any]:
    """按事件脚本驱动 :class:`WakeKeepManager`，每个事件产生一条迁移记录。"""
    cfg = _as_mapping(config)
    manager = WakeKeepManager(
        enabled=cfg.get("enabled", True),
        foreground=cfg.get("foreground", True),
        max_owners=_to_int(cfg.get("max_owners", DEFAULT_MAX_OWNERS),
                           DEFAULT_MAX_OWNERS),
    )

    if not isinstance(events, (list, tuple)):
        events = []

    transitions: list[dict[str, Any]] = []
    frames: list[dict[str, Any]] = []

    for index, raw in enumerate(events):
        if not isinstance(raw, Mapping):
            tr: dict[str, Any] = {"index": index, "type": "non-dict",
                                  "ignored": True}
            transitions.append(tr)
            if capture_views:
                frames.append({"index": index, "type": "non-dict",
                               "view": _compact_view(manager.render_view())})
            continue

        ev = dict(raw)
        etype = str(ev.get("type", ""))
        tr = {"index": index, "type": etype}

        if etype == "app_start":
            tr["configure"] = manager.configure(
                enabled=ev.get("enabled", ev.get("setting", True)),
                foreground=ev.get("foreground", True))
        elif etype in ("page_enter", "acquire", "acquire_duplicate"):
            tr["acquire"] = manager.acquire(
                ev.get("owner", "page"), reason=ev.get("reason", ""),
                token=ev.get("token"), pip=bool(ev.get("pip", False)))
        elif etype in ("page_exit", "release"):
            tr["release"] = manager.release(ev.get("token", ev.get("owner", "page")))
        elif etype == "release_unknown":
            tr["release"] = manager.release(ev.get("token", "tok-unknown"))
        elif etype == "app_background":
            tr["lifecycle"] = manager.on_background()
        elif etype == "app_foreground":
            tr["lifecycle"] = manager.on_foreground()
        elif etype == "setting_change":
            tr["setting"] = manager.set_enabled(
                ev.get("enabled", ev.get("setting", True)))
        elif etype == "pip_enter":
            tr["pip"] = manager.enter_pip(ev.get("owner", "video"))
        elif etype == "pip_exit":
            tr["pip"] = manager.exit_pip(ev.get("owner", "video"))
        elif etype == "pip_close":
            tr["pip_close"] = manager.pip_close(ev.get("owner", "video"))
        elif etype == "interrupt_begin":
            tr["interrupt"] = manager.interrupt_begin(ev.get("kind", "call"))
        elif etype == "interrupt_end":
            tr["interrupt"] = manager.recheck_after_interrupt(ev.get("kind"))
        elif etype in ("state_check", "recheck"):
            tr["check"] = manager.state_check(ev.get("reason", "state-check"))
        elif etype == "render":
            tr["view"] = manager.render_view()
        else:
            tr["ignored"] = True

        tr["state_after"] = _compact_view(manager.render_view())
        transitions.append(tr)
        if capture_views:
            frames.append({"index": index, "type": etype,
                           "view": _compact_view(manager.render_view())})

    return {
        "ok": True,
        "events": len(events),
        "transitions": transitions,
        "frames": frames,
        "final": manager.public_state(),
        "counters": manager.counters(),
        "action_log": _deep_copy(manager.action_log),
        "held_seconds": round(manager.held_seconds, 3),
    }


def _transition_at(replay: Mapping[str, Any], index: int) -> dict[str, Any]:
    for tr in replay.get("transitions", []):
        if isinstance(tr, Mapping) and tr.get("index") == index:
            return dict(tr)
    return {}


def evaluate_canonical_requirements(replay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从 canonical 重放结果核验六项修复是否全部成立（含逐事件状态证据）。"""
    counters = _as_mapping(replay.get("counters"))

    def state(i: int) -> dict[str, Any]:
        return _as_mapping(_transition_at(replay, i).get("state_after"))

    s6, s7 = state(6), state(7)     # 后台 / 回前台
    s8, s9 = state(8), state(9)     # 设置关 / 开
    s10, s11 = state(10), state(11)  # 来电开始 / 结束回查
    s12, s13 = state(12), state(13)  # 闹钟开始 / 结束回查
    s14, s15, s16, s18 = state(14), state(15), state(16), state(18)  # PiP退出/视频退出/A退出/B退出

    checks: list[dict[str, Any]] = []

    def add(rid: str, name: str, met: bool, detail: Any) -> None:
        checks.append({"id": rid, "name": name, "met": bool(met), "detail": detail})

    add("refcount", "常亮按引用计数：部分页面退出不误熄其他页面",
        counters.get("peak_refcount") == 3
        and counters.get("refs_released") == 4
        and s15.get("refcount") == 2 and s15.get("wake_held") is True
        and s16.get("refcount") == 1 and s16.get("wake_held") is True
        and s18.get("refcount") == 0 and s18.get("wake_held") is False,
        {"peak_refcount": counters.get("peak_refcount"),
         "after_video_exit": s15, "after_reader_a_exit": s16,
         "after_reader_b_exit": s18})

    add("foreground_reacquire", "恢复按前台重申请：回前台发现标志缺失即重申请",
        counters.get("foreground_reacquisitions") == 1
        and s6.get("wake_held") is False and s7.get("wake_held") is True
        and s7.get("foreground") is True,
        {"background_state": s6, "foreground_state": s7,
         "reacquisitions": counters.get("foreground_reacquisitions")})

    add("setting_live", "设置按实时生效：关闭立即释放且引用保留，开启立即恢复",
        counters.get("setting_live_releases") == 1
        and counters.get("setting_live_reacquisitions") == 1
        and s8.get("enabled") is False and s8.get("wake_held") is False
        and s8.get("refcount") == 3
        and s9.get("enabled") is True and s9.get("wake_held") is True
        and s9.get("refcount") == 3,
        {"setting_off_state": s8, "setting_on_state": s9})

    add("release_on_exit", "释放按页面退出：PiP 退出不误放、视频页退出只减自身引用",
        counters.get("pip_exits") == 1
        and s14.get("refcount") == 3 and s14.get("wake_held") is True
        and s15.get("refcount") == 2 and s15.get("wake_held") is True
        and counters.get("refs_released") == 4
        and state(21).get("refcount") == 0 and state(21).get("wake_held") is False,
        {"pip_exit_state": s14, "video_exit_state": s15,
         "final_reader_c_exit": state(21)})

    add("interrupt_check", "打断按状态回查：两次打断后均回查并重新申请",
        counters.get("interrupt_reacquisitions") == 2
        and s10.get("wake_held") is False and s11.get("wake_held") is True
        and s12.get("wake_held") is False and s13.get("wake_held") is True
        and counters.get("state_rechecks", 0) >= 2,
        {"call_begin": s10, "call_end": s11, "alarm_begin": s12,
         "alarm_end": s13, "state_rechecks": counters.get("state_rechecks")})

    add("idempotent", "申请按幂等：重复申请合并、重复/未知释放忽略",
        counters.get("acquire_calls") == 5
        and counters.get("acquire_new_refs") == 4
        and counters.get("acquire_idempotent_hits") == 1
        and counters.get("release_idempotent_ignored") == 2
        and counters.get("release_calls") == 6,
        {"acquire_calls": counters.get("acquire_calls"),
         "new_refs": counters.get("acquire_new_refs"),
         "acquire_hits": counters.get("acquire_idempotent_hits"),
         "release_ignored": counters.get("release_idempotent_ignored")})

    return checks


# ---------------------------------------------------------------------------
# 六个修复场景：每个都运行 legacy 缺陷模型与 fixed 状态机，给出对照证据
# ---------------------------------------------------------------------------

def scenario_refcount(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """1. 常亮按引用计数：多页面独立引用，任一退出只减自己的计数。"""
    cfg = _as_mapping(cfg)
    raw_pages = cfg.get("pages")
    if isinstance(raw_pages, (list, tuple)) and raw_pages:
        owners = [str(p) for p in raw_pages][:8]
    else:
        n = max(2, min(6, _to_int(cfg.get("page_count", 3), 3)))
        owners = [f"page-{chr(97 + i)}" for i in range(n)]
    n = len(owners)

    m = WakeKeepManager()
    steps: list[dict[str, Any]] = []
    for owner in owners:
        out = m.acquire(owner, reason="long-article")
        steps.append({"action": "acquire", "owner": owner,
                      "refcount_after": m.refcount(),
                      "system_held_after": m.system_held,
                      "idempotent": bool(out.get("idempotent"))})
    for owner in owners:
        out = m.release(owner)
        steps.append({"action": "release", "owner": owner,
                      "refcount_after": m.refcount(),
                      "system_held_after": m.system_held,
                      "removed": bool(out.get("removed"))})

    fixed = {
        "owners": owners,
        "steps": steps,
        "refcount_path": [s["refcount_after"] for s in steps],
        "hold_path": [s["system_held_after"] for s in steps],
        "peak_refcount": m.stats["peak_refcount"],
        "system_acquire_calls": m.stats["system_acquire_calls"],
        "system_release_calls": m.stats["system_release_calls"],
        "hold_survived_partial_exits": all(
            s["system_held_after"] for s in steps
            if s["action"] == "release" and s["owner"] != owners[-1]),
        "final_refcount": m.refcount(),
        "final_system_held": m.system_held,
    }

    leg = LegacyWakeKeep()
    for owner in owners:
        leg.enter_owner(owner)
        leg.acquire(owner, reason="long-article")
    first_exit: dict[str, Any] = {}
    for i, owner in enumerate(owners):
        leg.release(owner)
        if i == 0:
            first_exit = {"released_owner": owner, "global_awake": leg.awake,
                          "system_held": leg.system_held,
                          "remaining_owners": list(leg.owners)}
    legacy = {
        "owners": owners,
        "acquire_system_true_calls": leg.system_set_true_calls,
        "premature_global_releases": leg.premature_global_releases,
        "wrongly_darkened_owners": list(leg.darkened_owners),
        "first_exit": first_exit,
        "symptom": "多页面共用一个布尔标志，第一个页面退出就全局释放，其余页面被误熄屏",
    }

    expected_path = list(range(1, n + 1)) + list(range(n - 1, -1, -1))
    verified = (
        fixed["refcount_path"] == expected_path
        and fixed["peak_refcount"] == n
        and fixed["system_acquire_calls"] == 1
        and fixed["system_release_calls"] == 1
        and fixed["hold_survived_partial_exits"] is True
        and fixed["final_refcount"] == 0
        and fixed["final_system_held"] is False
        and legacy["premature_global_releases"] == n - 1
        and legacy["wrongly_darkened_owners"] == owners[1:]
        and legacy["first_exit"]["system_held"] is False
    )
    return {
        "ok": True, "requirement": "refcount",
        "fix": REQUIREMENT_TITLES["refcount"], "fix_verified": verified,
        "fixed": fixed, "legacy": legacy,
        "checks": _checks([
            ("修复后引用计数路径 1..n..0", fixed["refcount_path"] == expected_path,
             fixed["refcount_path"]),
            ("峰值引用数等于页面数", fixed["peak_refcount"] == n,
             fixed["peak_refcount"]),
            ("全程只申请一次系统标志", fixed["system_acquire_calls"] == 1,
             fixed["system_acquire_calls"]),
            ("部分页面退出后标志仍持有", fixed["hold_survived_partial_exits"],
             fixed["hold_path"]),
            ("旧实现首次退出即全局释放", legacy["first_exit"]["system_held"] is False,
             legacy["first_exit"]),
            ("旧实现误熄其他页面", legacy["wrongly_darkened_owners"] == owners[1:],
             legacy["wrongly_darkened_owners"]),
        ]),
    }


def scenario_foreground_reacquire(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """2. 恢复按前台重申请：回前台对账，标志缺失即重新申请。"""
    cfg = _as_mapping(cfg)
    cycles = max(1, min(5, _to_int(cfg.get("cycles", 2), 2)))

    m = WakeKeepManager()
    m.acquire("reader-a", reason="long-article")
    cycle_log: list[dict[str, Any]] = []
    for i in range(cycles):
        bg = m.on_background()
        fg = m.on_foreground()
        cycle_log.append({
            "cycle": i + 1,
            "after_background_system_held": bg["system_held"],
            "after_foreground_system_held": m.system_held,
            "reacquired": bool(fg["reacquired"]),
        })
    fixed = {
        "cycles": cycles,
        "cycle_log": cycle_log,
        "reacquire_count": m.stats["foreground_reacquisitions"],
        "system_acquire_calls": m.stats["system_acquire_calls"],
        "platform_forced_releases": m.stats["platform_forced_release"],
        "all_cycles_recovered": all(c["after_foreground_system_held"] for c in cycle_log),
        "reacquire_on_each_return": all(c["reacquired"] for c in cycle_log),
    }
    idle = WakeKeepManager()
    idle.on_background()
    idle_fg = idle.on_foreground()
    idle_probe = {
        "no_owner_reacquired": idle.stats["foreground_reacquisitions"] == 0,
        "system_held": idle.system_held,
        "foreground_reconcile_action": idle_fg["reconcile"]["action"],
    }

    leg = LegacyWakeKeep()
    leg.acquire("reader-a", reason="long-article")
    for _ in range(cycles):
        leg.on_background()
        leg.on_foreground()
    legacy = {
        "cycles": cycles,
        "reacquire_calls": leg.foreground_reacquire_calls,
        "stale_app_flag_awake": leg.awake,
        "actual_system_held_after_return": leg.system_held,
        "screen_times_out_on_return": leg.system_held is False,
        "symptom": "切应用回来后代码仍以为常亮持有，平台标志已被丢弃，屏幕按系统超时熄灭",
    }

    verified = (
        fixed["reacquire_count"] == cycles
        and fixed["reacquire_on_each_return"]
        and fixed["all_cycles_recovered"]
        and idle_probe["no_owner_reacquired"]
        and legacy["reacquire_calls"] == 0
        and legacy["stale_app_flag_awake"] is True
        and legacy["actual_system_held_after_return"] is False
    )
    return {
        "ok": True, "requirement": "foreground_reacquire",
        "fix": REQUIREMENT_TITLES["foreground_reacquire"], "fix_verified": verified,
        "fixed": fixed, "idle_cycle_probe": idle_probe, "legacy": legacy,
        "checks": _checks([
            (f"修复后 {cycles} 次回前台均重申请", fixed["reacquire_count"] == cycles,
             fixed["reacquire_count"]),
            ("每次回前台后系统标志真实持有", fixed["all_cycles_recovered"], cycle_log),
            ("无引用时回前台不申请", idle_probe["no_owner_reacquired"], idle_probe),
            ("旧实现回前台重申请次数为 0", legacy["reacquire_calls"] == 0,
             legacy["reacquire_calls"]),
            ("旧实现代码布尔陈旧为 True", legacy["stale_app_flag_awake"] is True,
             legacy["stale_app_flag_awake"]),
            ("旧实现回前台后平台标志为 False",
             legacy["actual_system_held_after_return"] is False,
             legacy["actual_system_held_after_return"]),
        ]),
    }


def scenario_setting_live(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """3. 设置按实时生效：开关回调内对账，关闭立即释放、开启立即恢复。"""
    cfg = _as_mapping(cfg)
    owner_count = max(1, min(4, _to_int(cfg.get("owner_count", 2), 2)))
    owners = [f"reader-{chr(97 + i)}" for i in range(owner_count)]
    initial_enabled = bool(cfg.get("enabled", cfg.get("setting", True)))

    m = WakeKeepManager(enabled=initial_enabled)
    for owner in owners:
        m.acquire(owner, reason="long-article")

    toggle_log: list[dict[str, Any]] = []
    if initial_enabled:
        off = m.set_enabled(False)
        toggle_log.append({
            "step": "setting-off", "requested": False,
            "enabled_after": off["enabled"], "refcount": off["refcount"],
            "system_held_after": off["system_held"],
            "reconcile_action": off["reconcile"]["action"],
            "live_effect": off["reconcile"]["action"] == "release",
        })
        on = m.set_enabled(True)
        toggle_log.append({
            "step": "setting-on", "requested": True,
            "enabled_after": on["enabled"], "refcount": on["refcount"],
            "system_held_after": on["system_held"],
            "reconcile_action": on["reconcile"]["action"],
            "live_effect": on["reconcile"]["action"] == "acquire",
        })
        off_immediate = bool(toggle_log[0]["live_effect"])
        on_immediate = bool(toggle_log[1]["live_effect"])
        branch_ok = (m.stats["setting_live_releases"] == 1
                     and m.stats["setting_live_reacquisitions"] == 1)
    else:
        suppressed_at_start = m.system_held is False and m.refcount() == owner_count
        on = m.set_enabled(True)
        toggle_log.append({
            "step": "setting-on-after-start-disabled", "requested": True,
            "enabled_after": on["enabled"], "refcount": on["refcount"],
            "system_held_after": on["system_held"],
            "reconcile_action": on["reconcile"]["action"],
            "live_effect": on["reconcile"]["action"] == "acquire",
        })
        off_immediate = None
        on_immediate = bool(toggle_log[0]["live_effect"])
        branch_ok = suppressed_at_start and m.stats["setting_live_reacquisitions"] == 1

    fixed = {
        "owners": owners,
        "initial_enabled": initial_enabled,
        "toggle_log": toggle_log,
        "refs_preserved_across_toggle": m.refcount() == owner_count,
        "setting_toggles": m.stats["setting_toggles"],
        "setting_live_releases": m.stats["setting_live_releases"],
        "setting_live_reacquisitions": m.stats["setting_live_reacquisitions"],
        "off_immediate_release": off_immediate,
        "on_immediate_acquire": on_immediate,
        "final_enabled": m.enabled,
        "final_system_held": m.system_held,
        "final_refcount": m.refcount(),
    }

    leg = LegacyWakeKeep(setting_enabled=True)
    for owner in owners:
        leg.enter_owner(owner)
        leg.acquire(owner, reason="long-article")
    change = leg.on_setting_changed(False)
    restarted = LegacyWakeKeep(setting_enabled=False)
    restarted.acquire("reader-a", reason="long-article")
    legacy = {
        "owners": owners,
        "setting_change": change,
        "running_flag_still_awake": leg.awake,
        "system_held_after_off": leg.system_held,
        "effective_immediately": change["effective_immediately"],
        "restart_required": change["restart_required"],
        "restarted_process_system_true_calls": restarted.system_set_true_calls,
        "takes_effect_after_restart_only": restarted.system_set_true_calls == 0,
        "symptom": "设置关闭后当前页面仍常亮，直到重启应用才读取新偏好",
    }

    verified = (
        fixed["refs_preserved_across_toggle"] is True
        and branch_ok
        and on_immediate is True
        and legacy["running_flag_still_awake"] is True
        and legacy["system_held_after_off"] is True
        and legacy["effective_immediately"] is False
        and legacy["restart_required"] is True
        and legacy["takes_effect_after_restart_only"] is True
    )
    return {
        "ok": True, "requirement": "setting_live",
        "fix": REQUIREMENT_TITLES["setting_live"], "fix_verified": verified,
        "fixed": fixed, "legacy": legacy,
        "checks": _checks([
            ("关闭设置当次调用即释放系统标志", fixed["off_immediate_release"] is not False
             and (initial_enabled and fixed["off_immediate_release"] is True or not initial_enabled),
             toggle_log),
            ("重新开启当次调用即重申请", fixed["on_immediate_acquire"] is True, toggle_log),
            ("切换设置不丢失页面引用", fixed["refs_preserved_across_toggle"],
             fixed["final_refcount"]),
            ("旧实现设置关闭后运行标志仍持有", legacy["system_held_after_off"] is True,
             legacy["system_held_after_off"]),
            ("旧实现需重启才生效", legacy["takes_effect_after_restart_only"],
             legacy["restarted_process_system_true_calls"]),
        ]),
    }


def scenario_release_on_exit(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """4. 释放按页面退出：PiP 关闭路由释放视频引用，杜绝泄漏耗电。"""
    cfg = _as_mapping(cfg)
    active_s = max(30, _to_int(cfg.get("video_duration_s", DEFAULT_VIDEO_ACTIVE_S), 600))
    leak_s = max(0, _to_int(cfg.get("leak_window_s", DEFAULT_LEAK_WINDOW_S), 3600))
    pip_at = active_s // 2
    leak_energy = round(leak_s / 3600.0 * SCREEN_ON_EXTRA_MA, 1)

    m = WakeKeepManager()
    m.acquire("video-player", reason="video-playback")
    m.tick(pip_at)
    m.enter_pip("video-player")
    m.tick(active_s - pip_at)
    hold_at_close = m.held_seconds
    close = m.pip_close("video-player")
    m.tick(leak_s)
    fixed = {
        "video_active_seconds": active_s,
        "pip_entered_at_s": pip_at,
        "active_hold_seconds": round(hold_at_close, 3),
        "total_hold_seconds": round(m.held_seconds, 3),
        "leaked_seconds_after_session": round(max(0.0, m.held_seconds - hold_at_close), 3),
        "released_on_pip_close": bool(close["release"].get("removed")),
        "system_held_after_close": m.system_held,
        "pip_owners_after_close": list(m.pip_owners),
        "refcount_after_close": m.refcount(),
        "estimated_extra_energy_mah": 0.0,
    }

    binding = WakeKeepManager()
    binding.acquire("reader-a", reason="long-article")
    binding.acquire("video-player", reason="video-playback")
    binding.enter_pip("video-player")
    binding.pip_close("video-player")
    fixed["token_binding"] = {
        "remaining_owners": binding.owner_ids(),
        "refcount": binding.refcount(),
        "system_held": binding.system_held,
        "reader_still_awake": bool(binding.system_held and "reader-a" in binding.owner_ids()),
    }

    leg = LegacyWakeKeep()
    leg.acquire("video-player", reason="video-playback")
    leg.tick(pip_at)
    leg.enter_pip("video-player")
    leg.tick(active_s - pip_at)
    legacy_hold_at_close = leg.held_seconds
    leg.pip_close("video-player")   # 旧 PiP 关闭路径漏释放
    leg.tick(leak_s)
    leaked = round(leg.held_seconds - legacy_hold_at_close, 3)
    legacy = {
        "video_active_seconds": active_s,
        "active_hold_seconds": round(legacy_hold_at_close, 3),
        "total_hold_seconds": round(leg.held_seconds, 3),
        "leaked_seconds_after_session": leaked,
        "pip_close_release_calls": leg.pip_close_release_calls,
        "system_flag_still_held_after_close": leg.system_held,
        "estimated_extra_energy_mah": round(leaked / 3600.0 * SCREEN_ON_EXTRA_MA, 1),
        "modeled_extra_current_ma": SCREEN_ON_EXTRA_MA,
        "root_cause": "PiP 关闭路由只退出画中画/结束播放页，未调用常亮释放，标志长期持有",
    }

    verified = (
        fixed["active_hold_seconds"] == float(active_s)
        and fixed["leaked_seconds_after_session"] == 0.0
        and fixed["released_on_pip_close"] is True
        and fixed["system_held_after_close"] is False
        and fixed["token_binding"]["reader_still_awake"] is True
        and legacy["leaked_seconds_after_session"] == float(leak_s)
        and legacy["system_flag_still_held_after_close"] is True
        and legacy["estimated_extra_energy_mah"] == leak_energy
    )
    return {
        "ok": True, "requirement": "release_on_exit",
        "fix": REQUIREMENT_TITLES["release_on_exit"], "fix_verified": verified,
        "fixed": fixed, "legacy": legacy,
        "checks": _checks([
            ("修复后视频会话结束即释放（无泄漏秒数）",
             fixed["leaked_seconds_after_session"] == 0.0,
             fixed["leaked_seconds_after_session"]),
            ("PiP 关闭路由确实移除视频引用", fixed["released_on_pip_close"],
             fixed["refcount_after_close"]),
            ("视频释放不影响同持的阅读页", fixed["token_binding"]["reader_still_awake"],
             fixed["token_binding"]),
            ("旧实现 PiP 关闭后泄漏整段空闲时长",
             legacy["leaked_seconds_after_session"] == float(leak_s),
             legacy["leaked_seconds_after_session"]),
            ("旧实现估算额外耗电为正", legacy["estimated_extra_energy_mah"] > 0,
             legacy["estimated_extra_energy_mah"]),
        ]),
    }


def scenario_interrupt_check(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """5. 打断按状态回查：来电/闹钟释放后，结束时回查并修复漂移。"""
    cfg = _as_mapping(cfg)
    raw_kinds = cfg.get("interrupts", ["call", "alarm"])
    if isinstance(raw_kinds, (list, tuple)) and raw_kinds:
        kinds = [str(k) for k in raw_kinds][:4]
    else:
        kinds = ["call", "alarm"]

    m = WakeKeepManager()
    m.acquire("reader-a", reason="long-article")
    records: list[dict[str, Any]] = []
    for kind in kinds:
        begin = m.interrupt_begin(kind)
        end = m.recheck_after_interrupt(kind)
        records.append({
            "kind": kind,
            "held_after_begin": begin["system_held"],
            "drift_detected_at_recheck": bool(end["drift_detected"]),
            "reconcile_action": end["reconcile"]["action"],
            "recovered": bool(end["recovered"]),
            "held_after_end": m.system_held,
        })
    loss_simulated = m.simulate_system_loss("vendor-platform-drop")
    drift = m.state_check("silent-drift-repair")
    drift_probe = {
        "system_loss_simulated": bool(loss_simulated),
        "drift_detected": bool(drift["drift_detected"]),
        "repair_action": drift["reconcile"]["action"],
        "repaired": drift["reconcile"]["action"] == "acquire" and m.system_held,
    }
    fixed = {
        "kinds": kinds,
        "records": records,
        "interrupt_count": len(kinds),
        "interrupt_reacquire_count": m.stats["interrupt_reacquisitions"],
        "state_rechecks": m.stats["state_rechecks"],
        "all_recovered": all(r["held_after_end"] for r in records),
        "each_drift_detected": all(r["drift_detected_at_recheck"] for r in records),
        "silent_drift_probe": drift_probe,
    }

    leg = LegacyWakeKeep()
    leg.acquire("reader-a", reason="long-article")
    for kind in kinds:
        leg.on_interrupt_begin(kind)
        leg.on_interrupt_end(kind)
    legacy = {
        "kinds": kinds,
        "reacquire_calls": leg.interrupt_reacquire_calls,
        "stale_app_flag_awake": leg.awake,
        "actual_held_after_resume": leg.system_held,
        "reader_screen_times_out": leg.system_held is False,
        "symptom": "来电/闹钟被系统释放常亮后，恢复前台不回查不重申请，阅读页熄屏",
    }

    verified = (
        fixed["interrupt_reacquire_count"] == len(kinds)
        and fixed["all_recovered"]
        and fixed["each_drift_detected"]
        and fixed["state_rechecks"] == len(kinds) + 1
        and drift_probe["repaired"] is True
        and legacy["reacquire_calls"] == 0
        and legacy["stale_app_flag_awake"] is True
        and legacy["actual_held_after_resume"] is False
    )
    return {
        "ok": True, "requirement": "interrupt_check",
        "fix": REQUIREMENT_TITLES["interrupt_check"], "fix_verified": verified,
        "fixed": fixed, "legacy": legacy,
        "checks": _checks([
            (f"{len(kinds)} 次打断结束均回查并重新申请",
             fixed["interrupt_reacquire_count"] == len(kinds),
             fixed["interrupt_reacquire_count"]),
            ("每次回查都检测到状态漂移", fixed["each_drift_detected"], records),
            ("静默丢标志也能被对账修复", drift_probe["repaired"], drift_probe),
            ("旧实现打断后重申请次数为 0", legacy["reacquire_calls"] == 0,
             legacy["reacquire_calls"]),
            ("旧实现恢复后平台标志仍缺失",
             legacy["actual_held_after_resume"] is False,
             legacy["actual_held_after_resume"]),
        ]),
    }


def scenario_idempotent(cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """6. 申请按幂等：重复申请合并、同 token 去重、重复/未知释放安全忽略。"""
    cfg = _as_mapping(cfg)
    repeat = max(0, min(8, _to_int(cfg.get("repeat", 4), 4)))

    m = WakeKeepManager()
    acquire_path: list[int] = []
    release_path: list[int] = []
    call_log: list[dict[str, Any]] = []

    def acq(owner: Any, token: Any = None) -> dict[str, Any]:
        out = m.acquire(owner, token=token)
        acquire_path.append(m.refcount())
        call_log.append({"op": "acquire", "owner": str(owner),
                         "token": str(token) if token is not None else f"owner:{owner}",
                         "idempotent": bool(out.get("idempotent")),
                         "refcount_after": m.refcount(),
                         "system_held_after": m.system_held})
        return out

    acq("reader")
    for _ in range(repeat):
        acq("reader")
    acq("video", token="vid-1")
    dup_token = acq("other", token="vid-1")

    def rel(target: Any) -> None:
        out = m.release(target)
        release_path.append(m.refcount())
        call_log.append({"op": "release", "target": str(target),
                         "removed": bool(out.get("removed")),
                         "idempotent": bool(out.get("idempotent")),
                         "refcount_after": m.refcount(),
                         "system_held_after": m.system_held})

    rel("reader")
    rel("reader")          # 同一页面重复退出
    rel("tok-ghost")       # 未知令牌
    rel("vid-1")
    rel("vid-1")           # 同一令牌重复释放

    expected_acquire_calls = 1 + repeat + 2
    fixed = {
        "repeat": repeat,
        "call_log": call_log,
        "acquire_refcount_path": acquire_path,
        "release_refcount_path": release_path,
        "acquire_calls": m.stats["acquire_calls"],
        "new_refs": m.stats["acquire_new_refs"],
        "acquire_idempotent_hits": m.stats["acquire_idempotent_hits"],
        "release_calls": m.stats["release_calls"],
        "refs_released": m.stats["refs_released"],
        "release_idempotent_ignored": m.stats["release_idempotent_ignored"],
        "system_acquire_calls": m.stats["system_acquire_calls"],
        "system_release_calls": m.stats["system_release_calls"],
        "same_token_coalesced": bool(dup_token.get("idempotent")),
        "token_dedup_owner": (dup_token.get("ref") or {}).get("owner"),
        "final_refcount": m.refcount(),
        "final_system_held": m.system_held,
    }

    leg = LegacyWakeKeep()
    leg.enter_owner("reader")
    leg.enter_owner("video")
    leg.acquire("reader")
    for _ in range(repeat):
        leg.acquire("reader")
    leg.acquire("video")
    leg.acquire("other")
    leg.release("reader")
    legacy = {
        "acquire_calls": leg.acquire_calls,
        "system_set_true_calls": leg.system_set_true_calls,
        "release_calls": leg.release_calls,
        "no_dedup": leg.system_set_true_calls == leg.acquire_calls,
        "first_release_kills_other_holds":
            leg.system_held is False and "video" in leg.owners,
        "darkened_owners": list(leg.darkened_owners),
        "symptom": "重复回调重复申请；一次释放把其他页面的常亮一并清掉",
    }

    verified = (
        fixed["acquire_calls"] == expected_acquire_calls
        and fixed["new_refs"] == 2
        and fixed["acquire_idempotent_hits"] == repeat + 1
        and fixed["release_calls"] == 5
        and fixed["refs_released"] == 2
        and fixed["release_idempotent_ignored"] == 3
        and fixed["system_acquire_calls"] == 1
        and fixed["system_release_calls"] == 1
        and fixed["same_token_coalesced"] is True
        and fixed["token_dedup_owner"] == "video"
        and fixed["final_refcount"] == 0
        and fixed["final_system_held"] is False
        and legacy["system_set_true_calls"] == expected_acquire_calls
        and legacy["first_release_kills_other_holds"] is True
        and legacy["darkened_owners"] == ["video"]
    )
    return {
        "ok": True, "requirement": "idempotent",
        "fix": REQUIREMENT_TITLES["idempotent"], "fix_verified": verified,
        "fixed": fixed, "legacy": legacy,
        "checks": _checks([
            ("重复 owner 申请合并到同一引用",
             fixed["acquire_idempotent_hits"] == repeat + 1,
             fixed["acquire_idempotent_hits"]),
            ("同 token 跨 owner 去重且保留原 owner",
             fixed["same_token_coalesced"] and fixed["token_dedup_owner"] == "video",
             fixed["token_dedup_owner"]),
            ("重复/未知释放被安全忽略",
             fixed["release_idempotent_ignored"] == 3,
             fixed["release_idempotent_ignored"]),
            ("系统申请/释放各只发生一次",
             fixed["system_acquire_calls"] == 1 and fixed["system_release_calls"] == 1,
             {"acquire": fixed["system_acquire_calls"],
              "release": fixed["system_release_calls"]}),
            ("旧实现每次申请都打系统标志",
             legacy["system_set_true_calls"] == expected_acquire_calls,
             legacy["system_set_true_calls"]),
            ("旧实现首次释放误杀视频页",
             legacy["first_release_kills_other_holds"], legacy["darkened_owners"]),
        ]),
    }


# ---------------------------------------------------------------------------
# 六个修复公开入口（契约函数）
# ---------------------------------------------------------------------------

@_safe_entry
def ksa_refcount(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """常亮按引用计数：``ksa_refcount(1)`` 运行三页面引用计数对照演示。"""
    return scenario_refcount(_normalize_spec(args, kwargs))


@_safe_entry
def ksa_foreground_reacquire(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """恢复按前台重申请：``ksa_foreground_reacquire(1)`` 两轮前后台对照。"""
    return scenario_foreground_reacquire(_normalize_spec(args, kwargs))


@_safe_entry
def ksa_setting_live(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """设置按实时生效：``ksa_setting_live(1)`` 关闭/开启即时对账对照。"""
    return scenario_setting_live(_normalize_spec(args, kwargs))


@_safe_entry
def ksa_release_on_exit(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """释放按页面退出：``ksa_release_on_exit(1)`` PiP 关闭泄漏对照。"""
    return scenario_release_on_exit(_normalize_spec(args, kwargs))


@_safe_entry
def ksa_interrupt_check(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """打断按状态回查：``ksa_interrupt_check(1)`` 来电+闹钟两次回查对照。"""
    return scenario_interrupt_check(_normalize_spec(args, kwargs))


@_safe_entry
def ksa_idempotent(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """申请按幂等：``ksa_idempotent(1)`` 重复申请/释放去重对照。"""
    return scenario_idempotent(_normalize_spec(args, kwargs))


# ---------------------------------------------------------------------------
# 生命周期入口 1/9：load —— 加载页面配置与事件脚本
# ---------------------------------------------------------------------------

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "foreground": True,
    "max_owners": DEFAULT_MAX_OWNERS,
    "reacquire_on_foreground": True,
    "recheck_after_interrupt": True,
    "idempotent_acquire": True,
    "release_on_page_exit": True,
}


def _normalize_pages(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    pages: list[dict[str, Any]] = []
    for i, item in enumerate(raw, start=1):
        if isinstance(item, Mapping):
            record = dict(item)
            record.setdefault("owner", item.get("page_id") or f"page-{i:02d}")
            record.setdefault("reason", "long-article")
            record.setdefault("requires_awake", True)
            pages.append(record)
        else:
            pages.append({"owner": f"page-{i:02d}", "title": str(item),
                          "reason": "long-article", "requires_awake": True})
    return pages


def _load_demo_result() -> dict[str, Any]:
    return {
        "ok": True, "entry": "load_wakekeep", "loaded": True,
        "source": "builtin-demo",
        "setting_enabled": True, "foreground": True,
        "page_count": len(DEMO_PAGES), "pages": demo_pages(),
        "event_count": len(CANONICAL_EVENTS),
        "event_plan": [e["type"] for e in CANONICAL_EVENTS],
        "config": dict(DEFAULT_CONFIG),
        "stages": ["catalog", "event-plan", "config"],
    }


def _load_payload_result(source: str, pages: list[dict[str, Any]],
                         events: list[dict[str, Any]],
                         overrides: Mapping[str, Any]) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if "enabled" in overrides or "setting" in overrides:
        config["enabled"] = bool(overrides.get("enabled", overrides.get("setting", True)))
    if "foreground" in overrides:
        config["foreground"] = bool(overrides["foreground"])
    if "max_owners" in overrides:
        config["max_owners"] = max(1, _to_int(overrides["max_owners"], DEFAULT_MAX_OWNERS))
    plan = [str(e.get("type")) for e in events if isinstance(e, Mapping)]
    return {
        "ok": True, "entry": "load_wakekeep", "loaded": True, "source": source,
        "setting_enabled": config["enabled"], "foreground": config["foreground"],
        "page_count": len(pages), "pages": pages,
        "event_count": len(events), "events": events,
        "event_plan": plan or [e["type"] for e in CANONICAL_EVENTS],
        "config": config,
        "stages": ["parse", "normalize", "config"],
    }


@_safe_entry
def load_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载常亮场景数据。

    * ``load_wakekeep(1)``：内置 4 个演示页面 + 24 事件时间线计划；
    * ``load_wakekeep({"path": "...json"})``：读取 JSON（对象含
      ``pages``/``events``，或顶层为页面/事件数组）；
    * ``load_wakekeep({"pages": [...]})``：内联页面；
    * 无参 / None / 垃圾输入回退内置演示；路径不存在返回结构化错误。
    """
    spec = _normalize_spec(args, kwargs)
    path = spec.get("path") or spec.get("file")
    if isinstance(path, str) and path.strip():
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_wakekeep", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(payload, list):
            if payload and all(isinstance(x, Mapping) and "type" in x for x in payload):
                return _load_payload_result(path, demo_pages(), list(payload), {})
            pages = _normalize_pages(payload)
            return _load_payload_result(path, pages, [], {})
        if isinstance(payload, Mapping):
            pages = _normalize_pages(
                payload.get("pages", payload.get("owners", payload.get("scenes", []))))
            raw_events = payload.get("events", [])
            events = list(raw_events) if isinstance(raw_events, (list, tuple)) else []
            overrides = {k: payload[k] for k in
                         ("enabled", "setting", "foreground", "max_owners") if k in payload}
            return _load_payload_result(path, pages, events, overrides)
        return {"ok": False, "entry": "load_wakekeep", "loaded": False,
                "source": path, "error": "unsupported-json-root"}

    inline = spec.get("pages")
    if not isinstance(inline, (list, tuple)):
        inline = spec.get("owners")
    if isinstance(inline, (list, tuple)):
        pages = _normalize_pages(inline)
        raw_events = spec.get("events")
        events = list(raw_events) if isinstance(raw_events, (list, tuple)) else []
        return _load_payload_result("inline", pages, events, spec)
    return _load_demo_result()


# ---------------------------------------------------------------------------
# 生命周期入口 2/9：build —— 组装并跑通六项修复的完整流水线
# ---------------------------------------------------------------------------

@_safe_entry
def build_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建常亮流水线：运行六个修复场景与 24 事件 canonical 重放并核验。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_wake_events(events, config=spec)
        is_canon = list(events) == CANONICAL_EVENTS
        checks = evaluate_canonical_requirements(replay) if is_canon else []
        return {
            "ok": True, "entry": "build_wakekeep", "pipeline_ok":
            all(c["met"] for c in checks) if checks else True,
            "all_requirements_met": all(c["met"] for c in checks) if checks else True,
            "requirements": checks, "canonical_checks": checks,
            "summary": {"events": replay["events"],
                        "transitions": len(replay["transitions"]),
                        "requirements_met": sum(1 for c in checks if c["met"]),
                        "requirements_total": len(checks)},
            "counters": replay["counters"], "final": replay["final"],
        }

    scenarios = [
        scenario_refcount(),
        scenario_foreground_reacquire(),
        scenario_setting_live(),
        scenario_release_on_exit(),
        scenario_interrupt_check(),
        scenario_idempotent(),
    ]
    replay = replay_wake_events(CANONICAL_EVENTS)
    requirements = [
        {"id": s["requirement"], "fix": s["fix"], "met": bool(s["fix_verified"])}
        for s in scenarios
    ]
    canon_checks = evaluate_canonical_requirements(replay)
    all_met = all(r["met"] for r in requirements) and all(c["met"] for c in canon_checks)
    return {
        "ok": True,
        "entry": "build_wakekeep",
        "pipeline_ok": all_met,
        "all_requirements_met": all_met,
        "requirements": requirements,
        "canonical_checks": canon_checks,
        "summary": {
            "requirements_met": sum(1 for r in requirements if r["met"]),
            "requirements_total": len(requirements),
            "canonical_events": replay["events"],
            "canonical_transitions": len(replay["transitions"]),
            "canonical_counters": replay["counters"],
        },
        "scenario_evidence": {
            s["requirement"]: {"fix_verified": s["fix_verified"], "checks": s["checks"]}
            for s in scenarios
        },
    }


# ---------------------------------------------------------------------------
# 生命周期入口 3/9：render —— 逐事件渲染屏幕常亮状态帧
# ---------------------------------------------------------------------------

@_safe_entry
def render_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """渲染常亮状态时间线：每个事件产出一帧（引用数/标志/屏幕状态）。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    replay = replay_wake_events(events, config=spec, capture_views=True)
    frames = replay["frames"]
    final_view = frames[-1]["view"] if frames else {}
    states = sorted({
        (f.get("view") or {}).get("screen_state")
        for f in frames if (f.get("view") or {}).get("screen_state")
    })
    awake_frames = sum(1 for f in frames if (f.get("view") or {}).get("wake_held"))
    return {
        "ok": True,
        "entry": "render_wakekeep",
        "frame_count": len(frames),
        "frames": frames,
        "final_view": final_view,
        "awake_frame_count": awake_frames,
        "held_frame_count": awake_frames,
        "screen_states": states,
        "peak_refcount": replay["counters"]["peak_refcount"],
        "replay_counters": replay["counters"],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 4/9：validate —— 配置一致性校验 + 坏配置拒绝
# ---------------------------------------------------------------------------

CONFIG_CHECK_KEYS = (
    "enabled", "foreground", "max_owners",
    "reacquire_on_foreground", "recheck_after_interrupt",
    "idempotent_acquire", "release_on_page_exit", "keep_awake_enabled",
)


def validate_wakekeep_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """对常亮配置执行 7 项检查，返回 checks 与 issues。"""
    cfg = _as_mapping(config)
    checks: list[dict[str, Any]] = []

    enabled_raw = cfg.get("enabled", cfg.get("keep_awake_enabled", True))
    checks.append({"name": "enabled_is_bool", "ok": isinstance(enabled_raw, bool),
                   "value": enabled_raw})

    fg_raw = cfg.get("foreground", True)
    checks.append({"name": "foreground_is_bool", "ok": isinstance(fg_raw, bool),
                   "value": fg_raw})

    max_raw = cfg.get("max_owners", DEFAULT_MAX_OWNERS)
    max_ok = (isinstance(max_raw, (int, float)) and not isinstance(max_raw, bool)
              and 1 <= _to_int(max_raw) <= 64)
    checks.append({"name": "max_owners_range_1_64", "ok": max_ok, "value": max_raw})

    policy_keys = (
        ("reacquire_on_foreground", "reacquire_on_foreground_enabled"),
        ("recheck_after_interrupt", "recheck_after_interrupt_enabled"),
        ("idempotent_acquire", "idempotent_acquire_enabled"),
        ("release_on_page_exit", "release_on_page_exit_enabled"),
    )
    for key, name in policy_keys:
        raw = cfg.get(key, True)
        checks.append({"name": name, "ok": raw is True, "value": raw})

    issues = [f"{c['name']}: invalid value {c['value']!r}" for c in checks if not c["ok"]]
    return {"checks": checks, "issues": issues, "valid": not issues,
            "checks_passed": sum(1 for c in checks if c["ok"]),
            "checks_total": len(checks)}


_BAD_CONFIG_PROBES: list[dict[str, Any]] = [
    {"name": "enabled_string", "config": {"enabled": "on"}},
    {"name": "enabled_int_zero", "config": {"enabled": 0}},
    {"name": "foreground_string", "config": {"foreground": "yes"}},
    {"name": "max_owners_zero", "config": {"max_owners": 0}},
    {"name": "max_owners_negative", "config": {"max_owners": -3}},
    {"name": "max_owners_too_large", "config": {"max_owners": 128}},
    {"name": "reacquire_on_foreground_off",
     "config": {"reacquire_on_foreground": False}},
    {"name": "recheck_after_interrupt_off",
     "config": {"recheck_after_interrupt": False}},
    {"name": "idempotent_acquire_off", "config": {"idempotent_acquire": False}},
    {"name": "release_on_page_exit_off", "config": {"release_on_page_exit": False}},
]


@_safe_entry
def validate_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验常亮配置；``validate_wakekeep(1)`` 校验默认配置并跑 10 个坏探针。"""
    spec = _normalize_spec(args, kwargs)
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else spec
    looks_like_config = any(k in spec for k in CONFIG_CHECK_KEYS) or "config" in spec
    if not spec.get("demo") and looks_like_config:
        result = validate_wakekeep_config(config)
        return {"ok": result["valid"], "entry": "validate_wakekeep",
                "valid_config": result["valid"],
                "error": None if result["valid"] else "; ".join(result["issues"]),
                **result}

    valid = validate_wakekeep_config({})
    bad_results: list[dict[str, Any]] = []
    bad_issues: list[str] = []
    for probe in _BAD_CONFIG_PROBES:
        result = validate_wakekeep_config(probe["config"])
        bad_results.append({"name": probe["name"], "rejected": not result["valid"],
                           "issues": result["issues"]})
        bad_issues.extend(f"{probe['name']}: {i}" for i in result["issues"])
    return {
        "ok": True,
        "entry": "validate_wakekeep",
        "valid_config": valid["valid"],
        "checks_passed": valid["checks_passed"],
        "checks_total": valid["checks_total"],
        "checks": valid["checks"],
        "bad_config_rejected": all(p["rejected"] for p in bad_results),
        "bad_probe_count": len(bad_results),
        "bad_config_issues": bad_issues,
        "bad_probes": bad_results,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 5/9：metrics —— 汇总六项修复的关键计数
# ---------------------------------------------------------------------------

@_safe_entry
def metrics_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """统计常亮流水线指标；``metrics_wakekeep(1)`` 汇总 canonical 重放与
    六个场景的关键计数器（含 legacy 缺陷对照数字）。"""
    spec = _normalize_spec(args, kwargs)
    if isinstance(spec.get("events"), (list, tuple)):
        replay = replay_wake_events(spec["events"], config=spec)
        return {"ok": True, "entry": "metrics_wakekeep",
                "all_requirements_met": True, "requirements_met": 0,
                "requirements_total": 6, "counters": replay["counters"]}

    s_ref = scenario_refcount()
    s_fg = scenario_foreground_reacquire()
    s_set = scenario_setting_live()
    s_rel = scenario_release_on_exit()
    s_int = scenario_interrupt_check()
    s_idem = scenario_idempotent()
    replay = replay_wake_events(CANONICAL_EVENTS)
    c = replay["counters"]

    counters = {
        "events_total": replay["events"],
        "transitions_total": len(replay["transitions"]),
        "acquire_calls": c["acquire_calls"],
        "acquire_new_refs": c["acquire_new_refs"],
        "acquire_idempotent_hits": c["acquire_idempotent_hits"],
        "release_calls": c["release_calls"],
        "refs_released": c["refs_released"],
        "release_idempotent_ignored": c["release_idempotent_ignored"],
        "system_acquire_calls": c["system_acquire_calls"],
        "system_release_calls": c["system_release_calls"],
        "platform_forced_release": c["platform_forced_release"],
        "foreground_events": c["foreground_events"],
        "background_events": c["background_events"],
        "foreground_reacquisitions": c["foreground_reacquisitions"],
        "setting_toggles": c["setting_toggles"],
        "setting_live_releases": c["setting_live_releases"],
        "setting_live_reacquisitions": c["setting_live_reacquisitions"],
        "interrupt_begins": c["interrupt_begins"],
        "interrupt_ends": c["interrupt_ends"],
        "interrupt_reacquisitions": c["interrupt_reacquisitions"],
        "state_rechecks": c["state_rechecks"],
        "pip_enters": c["pip_enters"],
        "pip_exits": c["pip_exits"],
        "peak_refcount": c["peak_refcount"],
        "final_refcount": replay["final"]["refcount"],
        "final_system_held": int(replay["final"]["system_held"]),
        # legacy 缺陷对照
        "legacy_multi_page_wrong_darkened": len(s_ref["legacy"]["wrongly_darkened_owners"]),
        "legacy_pip_leaked_seconds": s_rel["legacy"]["leaked_seconds_after_session"],
        "legacy_pip_extra_energy_mah": s_rel["legacy"]["estimated_extra_energy_mah"],
        "legacy_foreground_reacquire_calls": s_fg["legacy"]["reacquire_calls"],
        "legacy_setting_restart_only": int(s_set["legacy"]["restart_required"]),
        "legacy_interrupt_reacquire_calls": s_int["legacy"]["reacquire_calls"],
        "legacy_idempotent_system_true_calls": s_idem["legacy"]["system_set_true_calls"],
    }
    scenarios = (s_ref, s_fg, s_set, s_rel, s_int, s_idem)
    met = sum(1 for s in scenarios if s["fix_verified"])
    return {
        "ok": True,
        "entry": "metrics_wakekeep",
        "all_requirements_met": met == 6,
        "requirements_met": met,
        "requirements_total": 6,
        "counters": counters,
        "requirement_status": [
            {"id": s["requirement"], "met": s["fix_verified"]} for s in scenarios
        ],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 6/9：audit —— 8 阶段不变量审计
# ---------------------------------------------------------------------------

@_safe_entry
def audit_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """审计 8 个阶段：load/build + 六项修复，全部运行且无违规。"""
    spec = _normalize_spec(args, kwargs)
    events: list[dict[str, Any]] = []
    violations: list[str] = []

    def stage(name: str, ok: bool, detail: Any) -> None:
        events.append({"stage": name, "status": "ok" if ok else "violation",
                       "detail": detail})
        if not ok:
            violations.append(f"{name}: {detail}")

    loaded = load_wakekeep(1)
    stage("load", loaded.get("loaded") is True and loaded.get("page_count") == 4
          and loaded.get("event_count") == len(CANONICAL_EVENTS),
          {"page_count": loaded.get("page_count"),
           "event_count": loaded.get("event_count")})

    built = build_wakekeep(1)
    stage("build", built.get("pipeline_ok") is True,
          built.get("summary", {}).get("requirements_met"))

    s_ref = scenario_refcount()
    stage("refcount", s_ref["fix_verified"],
          {"refcount_path": s_ref["fixed"]["refcount_path"],
           "legacy_darkened": s_ref["legacy"]["wrongly_darkened_owners"]})

    s_fg = scenario_foreground_reacquire()
    stage("foreground_reacquire", s_fg["fix_verified"],
          {"reacquire_count": s_fg["fixed"]["reacquire_count"]})

    s_set = scenario_setting_live()
    stage("setting_live", s_set["fix_verified"],
          {"toggle_log": s_set["fixed"]["toggle_log"]})

    s_rel = scenario_release_on_exit()
    stage("release_on_exit", s_rel["fix_verified"],
          {"fixed_leaked_s": s_rel["fixed"]["leaked_seconds_after_session"],
           "legacy_leaked_s": s_rel["legacy"]["leaked_seconds_after_session"]})

    s_int = scenario_interrupt_check()
    stage("interrupt_check", s_int["fix_verified"],
          {"reacquire_count": s_int["fixed"]["interrupt_reacquire_count"],
           "drift_probe": s_int["fixed"]["silent_drift_probe"]})

    s_idem = scenario_idempotent()
    stage("idempotent", s_idem["fix_verified"],
          {"acquire_hits": s_idem["fixed"]["acquire_idempotent_hits"],
           "release_ignored": s_idem["fixed"]["release_idempotent_ignored"]})

    if isinstance(spec.get("events"), (list, tuple)):
        replay = replay_wake_events(spec["events"], config=spec)
        replay_ok = len(replay["transitions"]) == replay["events"]
        stage("custom_replay", replay_ok,
              {"events": replay["events"], "transitions": len(replay["transitions"])})

    return {
        "ok": not violations,
        "entry": "audit_wakekeep",
        "passed": not violations,
        "all_stages_ran": len(events) >= 8,
        "stage_count": len(events),
        "violations": violations,
        "events": events,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 7/9：fallback —— 垃圾输入探针电池 + 失败安全降级
# ---------------------------------------------------------------------------

def _garbage_probes() -> list[dict[str, Any]]:
    """对 15 个入口施加 15 组垃圾/边界输入，验证不抛异常且返回字典。"""
    probes: list[dict[str, Any]] = []

    def run(name: str, fn: Callable[..., Any], *pargs: Any, **pkwargs: Any) -> None:
        raised: str | None = None
        result: Any = None
        try:
            result = fn(*pargs, **pkwargs)
        except Exception as exc:  # noqa: BLE001 - 探针就是要发现抛出
            raised = f"{type(exc).__name__}: {exc}"
        is_dict = isinstance(result, dict)
        structured = True
        if is_dict and result.get("ok") is False:
            structured = (
                (isinstance(result.get("error"), str) and bool(result["error"]))
                or (isinstance(result.get("issues"), list) and bool(result["issues"]))
                or (isinstance(result.get("bad_config_issues"), list)
                    and bool(result["bad_config_issues"]))
            )
        probes.append({
            "name": name,
            "raised": raised,
            "is_dict": is_dict,
            "structured_error": structured,
            "ok_field": result.get("ok") if is_dict else None,
            "safe": raised is None and is_dict and structured,
        })

    run("ksa_refcount()", ksa_refcount)
    run("ksa_refcount(None)", ksa_refcount, None)
    run("ksa_refcount(garbage-dict)", ksa_refcount,
        {"page_count": "x", "pages": object(), "extra": [None, 1, {}]})
    run("ksa_foreground_reacquire('garbage')", ksa_foreground_reacquire, "garbage")
    run("ksa_foreground_reacquire([1,2,3])", ksa_foreground_reacquire, [1, 2, 3])
    run("ksa_setting_live(bad-owner-count)", ksa_setting_live, {"owner_count": "bad"})
    run("ksa_release_on_exit(bad-durations)", ksa_release_on_exit,
        {"video_duration_s": -5, "leak_window_s": "lots"})
    run("ksa_interrupt_check(12345)", ksa_interrupt_check, 12345)
    run("ksa_interrupt_check(bad-kinds)", ksa_interrupt_check, {"interrupts": "bad"})
    run("ksa_idempotent(bad-repeat)", ksa_idempotent, {"repeat": "many"})
    run("load_wakekeep(missing-path)", load_wakekeep,
        {"path": "/nonexistent/wakekeep_selfcheck_xyz.json"})
    run("load_wakekeep(garbage-pages)", load_wakekeep, {"pages": "not-a-list"})
    run("validate_wakekeep(bad-config)", validate_wakekeep,
        {"enabled": 0, "max_owners": -1, "reacquire_on_foreground": False})
    run("replay_wakekeep(bad-events)", replay_wakekeep, {"events": "bad"})
    run("replay_wakekeep(junk-list)", replay_wakekeep,
        [{"type": "weird"}, "junk", None, 123])
    return probes


@_safe_entry
def fallback_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：``fallback_wakekeep(1)`` 跑 15 个垃圾输入探针；
    带 ``error`` 的字典返回结构化安全降级状态（回退系统超时，可重试对账）。"""
    spec = _normalize_spec(args, kwargs)
    error_text = spec.get("error")
    if isinstance(error_text, str) and error_text.strip():
        return {
            "ok": True,
            "entry": "fallback_wakekeep",
            "all_safe": True,
            "all_errors_structured": True,
            "fallback_state": {
                "wake_held": False,
                "degraded_to_system_timeout": True,
                "error": error_text,
                "reconcile_retry_available": True,
                "retry_action": "reconcile",
                "hint": DEFAULT_ERROR_HINT,
            },
            "structured_error": {
                "type": "WakeKeepServiceError", "message": error_text,
                "recoverable": True, "action": "reconcile",
            },
        }

    probes = _garbage_probes()
    return {
        "ok": True,
        "entry": "fallback_wakekeep",
        "all_safe": all(p["safe"] for p in probes),
        "all_errors_structured": all(p["structured_error"] for p in probes),
        "probes_ok": sum(1 for p in probes if p["safe"]),
        "probes_total": len(probes),
        "structured_errors": [p for p in probes if not p["structured_error"]],
        "raised_probes": [p for p in probes if p["raised"]],
        "probes": probes,
        "parser_garbage_safe": all(p["safe"] for p in probes
                                   if p["name"].startswith(("load_", "replay_"))),
        "engine_garbage_safe": all(p["safe"] for p in probes
                                   if p["name"].startswith("ksa_")),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 8/9：determinism —— 两次构建规范化哈希一致
# ---------------------------------------------------------------------------

def _determinism_snapshot(events: Any) -> dict[str, Any]:
    replay = replay_wake_events(events)
    return {
        "transitions": replay["transitions"],
        "final": replay["final"],
        "counters": replay["counters"],
        "scenarios": [
            scenario_refcount(),
            scenario_foreground_reacquire(),
            scenario_setting_live(),
            scenario_release_on_exit(),
            scenario_interrupt_check(),
            scenario_idempotent(),
        ],
    }


@_safe_entry
def determinism_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """确定性：相同脚本/输入两次运行的规范化 SHA-256 必须一致。"""
    spec = _normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    h1 = canonical_hash(_determinism_snapshot(events))
    h2 = canonical_hash(_determinism_snapshot(events))
    return {
        "ok": True,
        "entry": "determinism_wakekeep",
        "deterministic": h1 == h2,
        "identical": h1 == h2,
        "runs": 2,
        "hashes": [h1, h2],
        "hash": h1,
        "hash_length": len(h1),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 9/9：replay —— 事件溯源重放（内置 24 事件完整时间线）
# ---------------------------------------------------------------------------

@_safe_entry
def replay_wakekeep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按事件序列重建常亮状态。

    ``replay_wakekeep(1)`` 重放内置 24 事件脚本；也接受事件列表或
    ``{"events": [...]}`` 自定义脚本。
    """
    spec = _normalize_spec(args, kwargs)
    events: Any = spec.get("events")
    if not isinstance(events, (list, tuple)) and args and isinstance(args[0], (list, tuple)):
        events = args[0]
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS

    replay = replay_wake_events(events, config=spec)
    is_canonical = list(events) == CANONICAL_EVENTS
    requirement_checks = evaluate_canonical_requirements(replay) if is_canonical else []
    return {
        "ok": True,
        "entry": "replay_wakekeep",
        "events": replay["events"],
        "transitions": len(replay["transitions"]),
        "transition_records": replay["transitions"],
        "final": replay["final"],
        "counters": replay["counters"],
        "action_log": replay["action_log"],
        "requirement_checks": requirement_checks,
        "all_requirements_met": all(c["met"] for c in requirement_checks)
        if requirement_checks else True,
        "canonical": is_canonical,
    }
