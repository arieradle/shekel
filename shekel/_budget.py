from __future__ import annotations

import math
import re
import time
import warnings
from collections import deque
from contextvars import Token
from dataclasses import dataclass, field
from typing import Any, Callable, TypedDict

from shekel import _context, _patch
from shekel.exceptions import (
    AgentLoopError,
    BudgetExceededError,
    SpendVelocityExceededError,
    ToolBudgetExceededError,
)

# ---------------------------------------------------------------------------
# Velocity spec parser (v1.1.0)
# ---------------------------------------------------------------------------

_VELOCITY_RE = re.compile(
    r"^\s*"
    r"\$(?P<amount>[\d.]+)"
    r"\s*/\s*"
    r"(?P<count>[\d.]*)"
    r"\s*(?P<unit>sec|min|hr|h|m|s)\b"
    r"\s*$",
    re.IGNORECASE,
)

_VELOCITY_UNIT_SECONDS: dict[str, float] = {
    "sec": 1.0,
    "s": 1.0,
    "min": 60.0,
    "m": 60.0,
    "hr": 3600.0,
    "h": 3600.0,
}


def _parse_velocity_spec(spec: str) -> tuple[float, float]:
    """Parse a velocity spec string into (limit_usd, window_seconds).

    Supported formats:
        "$0.50/min"   -> (0.50, 60.0)
        "$2/hr"       -> (2.0, 3600.0)
        "$0.10/30s"   -> (0.10, 30.0)
        "$1/1.5min"   -> (1.0, 90.0)
        "$5/h"        -> (5.0, 3600.0)
        "$0.25/sec"   -> (0.25, 1.0)

    Raises:
        ValueError: if spec cannot be parsed or values are non-positive.
    """
    m = _VELOCITY_RE.match(spec)
    if not m:
        raise ValueError(
            f"Cannot parse velocity spec: {spec!r}. "
            "Expected format: '$<amount>/<count><unit>' e.g. '$0.50/min', '$2/hr', '$0.10/30s'."
        )
    amount = float(m.group("amount"))
    count_str = m.group("count")
    count = float(count_str) if count_str else 1.0
    unit = m.group("unit").lower()
    window_seconds = count * _VELOCITY_UNIT_SECONDS[unit]
    if amount <= 0:
        raise ValueError(f"Velocity limit must be positive, got {amount}")
    if window_seconds <= 0:  # pragma: no cover — count * unit_seconds is always > 0 for valid units
        raise ValueError(f"Velocity window must be positive, got {window_seconds}")
    return amount, window_seconds


@dataclass
class ComponentBudget:
    """Lightweight cap tracker for a named node, agent, or task (v1.0.0).

    Stores the declared USD limit and accumulated spend for a single
    framework component. Used by framework adapters (LangGraph, CrewAI,
    OpenClaw) to enforce per-component circuit breaking.
    """

    name: str
    max_usd: float
    _spent: float = field(default=0.0, init=False)


class CallRecord(TypedDict):
    model: str
    cost: float
    input_tokens: int
    output_tokens: int
    fallback: bool


class ToolCallRecord(TypedDict):
    tool_name: str
    cost: float
    framework: str


class Budget:
    """LLM spend tracker and budget enforcer.

    Usage::

        # Track-only mode (no enforcement):
        with budget() as b:
            response = openai_client.chat.completions.create(...)
        print(f"This run cost: ${b.spent:.4f}")

        # Cap by USD:
        with budget(max_usd=1.00) as b:
            response = openai_client.chat.completions.create(...)

        # Cap by call count:
        with budget(max_llm_calls=50) as b:
            run_agent()

        # Graceful degradation — switch to cheaper model at 80% of budget:
        with budget(max_usd=1.00, fallback={"at_pct": 0.8, "model": "gpt-4o-mini"}) as b:
            run_agent()
        print(b.model_switched)   # True if switch occurred
        print(b.summary())

        # Session budget (accumulates across multiple with-blocks):
        session = budget(max_usd=5.00)
        with session:
            respond(turn_1)
        with session:
            respond(turn_2)   # spend accumulates

    Note: Budget objects are not thread-safe when shared across threads or
    concurrent asyncio tasks. Each thread/task should use its own budget instance.
    """

    def __init__(
        self,
        max_usd: float | None = None,
        warn_at: float | None = None,
        on_warn: Callable[[float, float], None] | None = None,
        price_per_1k_tokens: dict[str, float] | None = None,
        fallback: dict[str, Any] | None = None,
        on_fallback: Callable[[float, float, str], None] | None = None,
        name: str | None = None,
        max_llm_calls: int | None = None,
        max_tool_calls: int | None = None,
        tool_prices: dict[str, float] | None = None,
        warn_only: bool = False,
        loop_guard: bool = False,
        loop_guard_max_calls: int = 5,
        loop_guard_window_seconds: float = 60.0,
        max_velocity: str | None = None,
        warn_velocity: str | None = None,
    ) -> None:

        if max_usd is not None and max_usd <= 0:
            raise ValueError(
                "max_usd must be positive or None for track-only mode. " f"Got: {max_usd}"
            )

        if warn_at is not None and not (0.0 <= warn_at <= 1.0):
            raise ValueError(f"warn_at must be a fraction between 0.0 and 1.0, got {warn_at}")

        if price_per_1k_tokens is not None:
            if "input" not in price_per_1k_tokens or "output" not in price_per_1k_tokens:
                raise ValueError(
                    "price_per_1k_tokens must have both 'input' and 'output' keys. "
                    f"Got: {list(price_per_1k_tokens.keys())}"
                )

        if fallback is not None:
            if not isinstance(fallback, dict):
                raise ValueError(
                    "fallback must be a dict with keys: 'at_pct' (float), 'model' (str). "
                    f"Got: {type(fallback).__name__}"
                )
            required_keys = {"at_pct", "model"}
            provided_keys = set(fallback.keys())
            if not required_keys.issubset(provided_keys):
                missing = required_keys - provided_keys
                raise ValueError(
                    f"fallback dict missing required keys: {missing}. "
                    f"Required: 'at_pct', 'model'"
                )

            # Validate 'at_pct' (activation percentage — 0 exclusive, 1 inclusive)
            at_value = fallback["at_pct"]
            if not isinstance(at_value, (int, float)) or not (0.0 < at_value <= 1.0):
                raise ValueError(
                    f"fallback['at_pct'] must be a fraction between 0 and 1 "
                    f"(exclusive 0, inclusive 1), got {at_value}"
                )

            # Validate 'model' (non-empty string)
            model_value = fallback["model"]
            if not isinstance(model_value, str) or model_value == "":
                raise ValueError(
                    f"fallback['model'] must be a non-empty string, got {repr(model_value)}"
                )

            # Require at least one limit so fallback has something to threshold against
            if max_usd is None and max_llm_calls is None:
                raise ValueError("fallback requires either max_usd or max_llm_calls to be set")

        if on_fallback is not None and fallback is None:
            raise ValueError("on_fallback requires fallback to be set")

        if max_llm_calls is not None and max_llm_calls <= 0:
            raise ValueError(
                "max_llm_calls must be positive or None for track-only mode. "
                f"Got: {max_llm_calls}"
            )

        if max_tool_calls is not None and max_tool_calls <= 0:
            raise ValueError(
                "max_tool_calls must be positive or None for track-only mode. "
                f"Got: {max_tool_calls}"
            )

        self.max_usd = max_usd
        self.warn_at = warn_at
        self.on_warn = on_warn
        self.price_per_1k_tokens = price_per_1k_tokens
        self.fallback: dict[str, Any] | None = fallback
        self.on_fallback = on_fallback
        self.warn_only: bool = warn_only

        # --- Loop guard support (v1.1.0) ---
        self.loop_guard: bool = loop_guard
        self.loop_guard_max_calls: int = loop_guard_max_calls
        self.loop_guard_window_seconds: float = loop_guard_window_seconds
        self._loop_guard_windows: dict[str, deque[float]] = {}

        # --- Velocity state (v1.1.0) ---
        self._velocity_limit_usd: float | None = None
        self._velocity_window_seconds: float = 60.0
        self._warn_velocity_limit_usd: float | None = None
        if max_velocity is not None:
            self._velocity_limit_usd, self._velocity_window_seconds = _parse_velocity_spec(
                max_velocity
            )
        if warn_velocity is not None:
            warn_limit, warn_window = _parse_velocity_spec(warn_velocity)
            if max_velocity is None:
                raise ValueError("warn_velocity requires max_velocity to be set")
            if warn_limit >= self._velocity_limit_usd:  # type: ignore[operator]
                raise ValueError(
                    f"warn_velocity limit (${warn_limit:.4f}) must be less than "
                    f"max_velocity limit (${self._velocity_limit_usd:.4f})"
                )
            self._warn_velocity_limit_usd = warn_limit
        self._velocity_window: deque[tuple[float, float]] = deque()  # (timestamp, cost)
        self._velocity_warn_fired: bool = False

        # --- Nested budget support (v0.2.3) ---
        self.name: str | None = name
        self.parent: Budget | None = None
        self.children: list[Budget] = []
        self.active_child: Budget | None = None
        self._depth: int = 0
        self._effective_limit: float | None = max_usd  # Auto-capped in __enter__ for children

        # --- Call limit support (v0.2.6) ---
        self.max_llm_calls: int | None = max_llm_calls
        self._effective_call_limit: int | None = max_llm_calls  # Auto-capped in __enter__

        # --- Tool budget support (v0.2.8) ---
        self.max_tool_calls: int | None = max_tool_calls
        self.tool_prices: dict[str, float] | None = tool_prices
        self._effective_tool_call_limit: int | None = max_tool_calls  # Auto-capped in __enter__

        self._ctx_token: Token[Budget | None] | None = None
        self._enter_time: float | None = None

        # Spend-tracking state
        self._spent: float = 0.0
        self._spent_direct: float = 0.0
        self._warn_fired: bool = False
        self._last_model: str = "unknown"
        self._last_tokens: dict[str, int] = {"input": 0, "output": 0}
        self._using_fallback: bool = False
        self._fallback_spent: float = 0.0
        self._switched_at_usd: float | None = None
        self._calls: list[CallRecord] = []
        self._calls_made: int = 0

        # Tool tracking state (v0.2.8)
        self._tool_calls_made: int = 0
        self._tool_spent: float = 0.0
        self._tool_calls: list[ToolCallRecord] = []
        self._tool_warn_fired: bool = False

        # Component budget support (v1.0.0)
        self._node_budgets: dict[str, ComponentBudget] = {}
        self._agent_budgets: dict[str, ComponentBudget] = {}
        self._task_budgets: dict[str, ComponentBudget] = {}
        self._chain_budgets: dict[str, ComponentBudget] = {}
        self._runtime: Any = None

        # --- Kubernetes auto-discovery (SHEK-16) / spend reporting (SHEK-17) ---
        self._paused_externally: bool = False
        self._k8s_poller: Any = None
        self._k8s_reporter: Any = None
        self._per_pod_cap_usd: float | None = None
        self._k8s_redis_backend: Any = None
        self._k8s_redis_name: str | None = None
        self._k8s_redis_window_seconds: float = 86400.0
        self._k8s_flush_every_usd: float | None = None
        self._k8s_flush_every_seconds: float | None = None
        self._k8s_scope_mode: str | None = None
        self._k8s_scope_group_by: str | None = None
        self._k8s_group_value: str = ""
        self._k8s_budget_name: str | None = None
        self._k8s_namespace: str | None = None
        self._k8s_poll_interval: float = 10.0
        self._k8s_applied_fields: list[str] = []
        try:
            from shekel.integrations.kubernetes import apply_k8s_config  # noqa: PLC0415

            apply_k8s_config(self)
        except ImportError:
            pass  # kubernetes optional dependency not installed
        except Exception:
            import logging  # noqa: PLC0415

            logging.getLogger(__name__).warning(
                "shekel[k8s]: Failed to apply Kubernetes config; K8s features disabled.",
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # Internal state reset
    # ------------------------------------------------------------------

    def _reset_state(self) -> None:
        """Reset all spend tracking state. Called via reset() between with-blocks."""
        self._spent = 0.0
        self._spent_direct = 0.0
        self._warn_fired = False
        self._last_model = "unknown"
        self._last_tokens = {"input": 0, "output": 0}
        self._using_fallback = False
        self._fallback_spent = 0.0
        self._switched_at_usd = None
        self._calls = []
        self._calls_made = 0
        self._enter_time = None
        # Tool tracking reset (v0.2.8)
        self._tool_calls_made = 0
        self._tool_spent = 0.0
        self._tool_calls = []
        self._tool_warn_fired = False
        # Loop guard reset (v1.1.0)
        self._loop_guard_windows = {}
        # Velocity reset (v1.1.0)
        self._velocity_window = deque()
        self._velocity_warn_fired = False

    # ------------------------------------------------------------------
    # Sync context manager
    # ------------------------------------------------------------------

    def __enter__(self) -> Budget:
        # Nested budget validation
        current_budget = _context.get_active_budget()
        if current_budget is not None:
            if current_budget.name is None:
                raise ValueError(
                    "Parent budget must have a name when nesting. "
                    "Add name='...' to the parent budget."
                )
            if self.name is None:
                raise ValueError(
                    "Child budget must have a name when nesting. "
                    "Add name='...' to the child budget."
                )

            if current_budget._depth >= 4:
                raise ValueError(
                    f"Maximum budget nesting depth of 5 exceeded. "
                    f"Current depth: {current_budget._depth}, "
                    f"attempted depth: {current_budget._depth + 1}"
                )

            for existing_child in current_budget.children:
                if existing_child.name == self.name:
                    raise ValueError(
                        f"Child name '{self.name}' already exists under "
                        f"parent '{current_budget.name}'. "
                        f"Sibling budgets must have unique names."
                    )

        # All validation passed — apply patches and wire up hierarchy
        self._enter_time = time.monotonic()
        _patch.apply_patches()

        if current_budget is not None:
            self._detach_k8s()
            self.parent = current_budget
            self._depth = current_budget._depth + 1
            current_budget.children.append(self)
            current_budget.active_child = self

            # Auto-cap child USD limit to parent's remaining budget
            if self.max_usd is not None and current_budget.remaining is not None:
                self._effective_limit = min(self.max_usd, current_budget.remaining)
                if self._effective_limit < self.max_usd:
                    try:
                        from shekel.integrations import AdapterRegistry

                        AdapterRegistry.emit_event(
                            "on_autocap",
                            {
                                "child_name": self.name or "unnamed",
                                "parent_name": current_budget.name or "unnamed",
                                "original_limit": self.max_usd,
                                "effective_limit": self._effective_limit,
                            },
                        )
                    except Exception:
                        pass
            else:
                self._effective_limit = self.max_usd

            # Auto-cap child call limit to parent's remaining calls
            if self.max_llm_calls is not None and current_budget.calls_remaining is not None:
                self._effective_call_limit = min(self.max_llm_calls, current_budget.calls_remaining)
            else:
                self._effective_call_limit = self.max_llm_calls

            # Auto-cap child tool call limit to parent's remaining tool calls
            if self.max_tool_calls is not None and current_budget.tool_calls_remaining is not None:
                self._effective_tool_call_limit = min(
                    self.max_tool_calls, current_budget.tool_calls_remaining
                )
            else:
                self._effective_tool_call_limit = self.max_tool_calls
        else:
            self._effective_limit = self.max_usd
            self._effective_call_limit = self.max_llm_calls
            self._effective_tool_call_limit = self.max_tool_calls

        self._ctx_token = _context.set_active_budget(self)
        from shekel._runtime import ShekelRuntime

        self._runtime = ShekelRuntime(self)
        self._runtime.probe()
        self._restart_k8s_threads()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        # Determine exit status
        _status = "completed"
        if self._effective_limit is not None and self._spent > self._effective_limit:
            _status = "exceeded"
        elif self._warn_fired:
            _status = "warned"

        _duration = (time.monotonic() - self._enter_time) if self._enter_time is not None else 0.0
        _utilization = (self._spent / self._effective_limit) if self._effective_limit else None

        try:
            from shekel.integrations import AdapterRegistry

            AdapterRegistry.emit_event(
                "on_budget_exit",
                {
                    "budget_name": self.name or "unnamed",
                    "budget_full_name": self.full_name,
                    "status": _status,
                    "spent_usd": self._spent,
                    "limit_usd": self._effective_limit,
                    "utilization": _utilization,
                    "duration_seconds": _duration,
                    "calls_made": self._calls_made,
                    "model_switched": self._using_fallback,
                    "from_model": self._last_model if self._using_fallback else None,
                    "to_model": (
                        self.fallback.get("model")
                        if self._using_fallback and self.fallback
                        else None
                    ),
                },
            )
        except Exception:
            pass

        # Propagate spend and call count to parent on exit
        if self.parent is not None:
            self.parent._spent += self._spent
            self.parent._calls_made += self._calls_made
            self.parent._tool_calls_made += self._tool_calls_made
            self.parent._tool_spent += self._tool_spent
            self.parent.active_child = None

        if self._ctx_token is not None:
            from shekel._context import _active_budget

            _active_budget.reset(self._ctx_token)
        if self._runtime is not None:
            self._runtime.release()
            self._runtime = None
        if self._k8s_reporter is not None:
            self._k8s_reporter.flush_and_stop()
        if self._k8s_poller is not None:
            self._k8s_poller.stop()
        _patch.remove_patches()
        # returning None (not False) — never suppress exceptions

    # ------------------------------------------------------------------
    # Async context manager
    # ------------------------------------------------------------------

    async def __aenter__(self) -> Budget:
        current_budget = _context.get_active_budget()
        if current_budget is not None:
            if current_budget.name is None:
                raise ValueError(
                    "Parent budget must have a name when nesting. "
                    "Add name='...' to the parent budget."
                )
            if self.name is None:
                raise ValueError(
                    "Child budget must have a name when nesting. "
                    "Add name='...' to the child budget."
                )

            if current_budget._depth >= 4:
                raise ValueError(
                    f"Maximum budget nesting depth of 5 exceeded. "
                    f"Current depth: {current_budget._depth}, "
                    f"attempted depth: {current_budget._depth + 1}"
                )

            for existing_child in current_budget.children:
                if existing_child.name == self.name:
                    raise ValueError(
                        f"Child name '{self.name}' already exists under "
                        f"parent '{current_budget.name}'. "
                        f"Sibling budgets must have unique names."
                    )

        self._enter_time = time.monotonic()
        _patch.apply_patches()

        if current_budget is not None:
            self._detach_k8s()
            self.parent = current_budget
            self._depth = current_budget._depth + 1
            current_budget.children.append(self)
            current_budget.active_child = self

            if self.max_usd is not None and current_budget.remaining is not None:
                self._effective_limit = min(self.max_usd, current_budget.remaining)
                if self._effective_limit < self.max_usd:
                    try:
                        from shekel.integrations import AdapterRegistry

                        AdapterRegistry.emit_event(
                            "on_autocap",
                            {
                                "child_name": self.name or "unnamed",
                                "parent_name": current_budget.name or "unnamed",
                                "original_limit": self.max_usd,
                                "effective_limit": self._effective_limit,
                            },
                        )
                    except Exception:
                        pass
            else:
                self._effective_limit = self.max_usd

            if self.max_llm_calls is not None and current_budget.calls_remaining is not None:
                self._effective_call_limit = min(self.max_llm_calls, current_budget.calls_remaining)
            else:
                self._effective_call_limit = self.max_llm_calls

            # Auto-cap child tool call limit to parent's remaining tool calls
            if self.max_tool_calls is not None and current_budget.tool_calls_remaining is not None:
                self._effective_tool_call_limit = min(
                    self.max_tool_calls, current_budget.tool_calls_remaining
                )
            else:
                self._effective_tool_call_limit = self.max_tool_calls
        else:
            self._effective_limit = self.max_usd
            self._effective_call_limit = self.max_llm_calls
            self._effective_tool_call_limit = self.max_tool_calls

        self._ctx_token = _context.set_active_budget(self)
        from shekel._runtime import ShekelRuntime

        self._runtime = ShekelRuntime(self)
        self._runtime.probe()
        self._restart_k8s_threads()
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        # Determine exit status
        _status = "completed"
        if self._effective_limit is not None and self._spent > self._effective_limit:
            _status = "exceeded"
        elif self._warn_fired:
            _status = "warned"

        _duration = (time.monotonic() - self._enter_time) if self._enter_time is not None else 0.0
        _utilization = (self._spent / self._effective_limit) if self._effective_limit else None

        try:
            from shekel.integrations import AdapterRegistry

            AdapterRegistry.emit_event(
                "on_budget_exit",
                {
                    "budget_name": self.name or "unnamed",
                    "budget_full_name": self.full_name,
                    "status": _status,
                    "spent_usd": self._spent,
                    "limit_usd": self._effective_limit,
                    "utilization": _utilization,
                    "duration_seconds": _duration,
                    "calls_made": self._calls_made,
                    "model_switched": self._using_fallback,
                    "from_model": self._last_model if self._using_fallback else None,
                    "to_model": (
                        self.fallback.get("model")
                        if self._using_fallback and self.fallback
                        else None
                    ),
                },
            )
        except Exception:
            pass

        if self.parent is not None:
            self.parent._spent += self._spent
            self.parent._calls_made += self._calls_made
            self.parent._tool_calls_made += self._tool_calls_made
            self.parent._tool_spent += self._tool_spent
            self.parent.active_child = None

        if self._ctx_token is not None:
            from shekel._context import _active_budget

            _active_budget.reset(self._ctx_token)
        if self._runtime is not None:
            self._runtime.release()
            self._runtime = None
        if self._k8s_reporter is not None:
            self._k8s_reporter.flush_and_stop()
        if self._k8s_poller is not None:
            self._k8s_poller.stop()
        _patch.remove_patches()

    # ------------------------------------------------------------------
    # Public reset
    # ------------------------------------------------------------------

    def reset(self) -> None:
        """Reset all spend tracking. Safe to call between with-blocks.

        Raises RuntimeError if called while the budget context is active
        (i.e. inside a with-block).
        """
        if _context.get_active_budget() is self:
            raise RuntimeError(
                "shekel: budget.reset() cannot be called inside an active with-block. "
                "Call reset() between with-blocks."
            )
        self._reset_state()

    # ------------------------------------------------------------------
    # Internal spend recording (called by _patch.py)
    # ------------------------------------------------------------------

    def _record_spend(self, cost: float, model: str, tokens: dict[str, int]) -> None:
        owner = self._k8s_owner()
        if owner._paused_externally:
            from shekel.exceptions import BudgetPausedError  # noqa: PLC0415

            raise BudgetPausedError(
                spent=self._spent,
                limit=owner.max_usd or 0.0,
                model=model,
                tokens=tokens,
            )

        # Parent locking: cannot record spend while a child budget is active
        if self.active_child is not None:
            raise RuntimeError(
                f"shekel: Cannot spend on parent budget '{self.name or 'unnamed'}' "
                f"while child budget '{self.active_child.name or 'unnamed'}' is active. "
                f"Wait for child context to exit."
            )

        self._spent += cost
        self._spent_direct += cost
        if self._using_fallback:
            self._fallback_spent += cost
        self._last_model = model
        self._last_tokens = tokens
        self._calls.append(
            CallRecord(
                model=model,
                cost=cost,
                input_tokens=tokens.get("input", 0),
                output_tokens=tokens.get("output", 0),
                fallback=self._using_fallback,
            )
        )
        self._calls_made += 1
        self._append_velocity_entry(cost)
        if owner._k8s_reporter is not None:
            owner._k8s_reporter.on_spend(cost)
        # Distributed accounting runs first: the call has already been paid for, so
        # the shared Redis counter must see it even when a local check raises below.
        self._check_redis_limit(cost)
        self._check_velocity_warn()
        self._check_velocity_limit()
        self._check_warn()
        self._check_limit()
        self._check_call_limit()
        self._check_per_pod_limit()

    def _limit_basis_spend(self) -> float:
        """USD that ``max_usd`` / ``warn_at`` / fallback thresholds compare against.

        ``max_usd`` is one cap on LLM + tool spend. TemporalBudget overrides this
        to report spend in the current rolling window.
        """
        return self._spent + self._tool_spent

    def _check_warn(self) -> None:
        effective_limit = self._effective_limit
        if self.warn_at is None or effective_limit is None or self._warn_fired:
            return
        spent = self._limit_basis_spend()
        if spent >= effective_limit * self.warn_at:
            self._warn_fired = True
            if self.on_warn is not None:
                self.on_warn(spent, effective_limit)
            else:
                warnings.warn(
                    f"shekel: ${spent:.4f} spent — "
                    f"{self.warn_at * 100:.0f}% of ${effective_limit:.2f} budget reached.",
                    stacklevel=4,
                )

    def _activate_fallback(self, budget_exceeded: bool) -> None:
        """Activate fallback model with warning and adapter event.

        Called from both USD threshold (_check_limit) and call-count threshold
        (_check_call_limit_for_fallback). Centralises activation logic.
        """
        self._using_fallback = True
        self._switched_at_usd = self._spent
        self._emit_fallback_activated_event()
        fallback_model = self.fallback["model"]  # type: ignore[index]
        effective_limit = self._effective_limit
        limit_val = effective_limit if effective_limit is not None else 0
        if self.on_fallback is not None:
            self.on_fallback(self._spent, limit_val, fallback_model)
        else:
            if budget_exceeded:
                warnings.warn(
                    f"shekel: budget of ${limit_val:.2f} exceeded "
                    f"(${self._spent:.4f} spent). "
                    f"Switching to fallback model '{fallback_model}'.",
                    stacklevel=5,
                )
            else:
                warnings.warn(
                    f"shekel: approaching budget limit "
                    f"(${self._spent:.4f} spent of ${limit_val:.2f}). "
                    f"Switching to fallback model '{fallback_model}'.",
                    stacklevel=5,
                )

    def _check_limit(self) -> None:
        """Check USD limit. Activates fallback at threshold; raises if exceeded without fallback."""
        effective_limit = self._effective_limit
        if effective_limit is None:
            return

        spent = self._limit_basis_spend()
        budget_exceeded = spent > effective_limit
        fallback_threshold_met = (
            self.fallback is not None and spent >= effective_limit * self.fallback["at_pct"]
        )

        if (
            (budget_exceeded or fallback_threshold_met)
            and self.fallback is not None
            and not self._using_fallback
        ):
            self._activate_fallback(budget_exceeded=budget_exceeded)
            return  # Fallback just activated — keep running on cheaper model

        if budget_exceeded and (self.fallback is None or self._using_fallback):
            # No fallback available, or already on fallback and still exceeded
            self._emit_budget_exceeded_event()
            if self.warn_only:
                self._check_warn()  # fire warning callback if threshold set
                return
            raise BudgetExceededError(spent, effective_limit, self._last_model, self._last_tokens)

    def _check_call_limit_for_fallback(self) -> None:
        """Called BEFORE the API call. Activates fallback if call-count threshold is reached.

        Uses math.ceil so that e.g. 10 calls × 0.85 = ceil(8.5) = 9 (not floor 8).
        """
        effective_call_limit = self._effective_call_limit
        if effective_call_limit is None or self.fallback is None or self._using_fallback:
            return

        call_threshold = math.ceil(effective_call_limit * self.fallback["at_pct"])
        if self._calls_made >= call_threshold:
            self._activate_fallback(budget_exceeded=False)

    def _check_call_limit(self) -> None:
        """Called AFTER recording spend. Enforces the hard call limit."""
        effective_call_limit = self._effective_call_limit
        if effective_call_limit is None:
            return

        if self._calls_made > effective_call_limit:
            self._emit_budget_exceeded_event()
            if self.warn_only:
                return
            raise BudgetExceededError(
                self._calls_made,
                effective_call_limit,
                self._last_model,
                self._last_tokens,
            )

    def _has_k8s_state(self) -> bool:
        return (
            self._k8s_budget_name is not None
            or self._k8s_redis_backend is not None
            or self._per_pod_cap_usd is not None
            or self._k8s_reporter is not None
        )

    def _k8s_owner(self) -> Budget:
        """Nearest budget (self or ancestor) holding the pod's K8s state.

        Only the outermost budget loads the ConfigMap; nested children route
        kill-switch, spend reporting, per-pod cap and Redis accounting to it.
        """
        node: Budget | None = self
        while node is not None:
            if node._has_k8s_state():
                return node
            node = node.parent
        return self

    def _pod_spend(self, owner: Budget) -> float:
        """Spend in this pod under *owner*, including still-open descendants.

        A child's spend is added to its parent only on exit, so sum ``_spent``
        along the active chain from self up to owner.
        """
        total = 0.0
        node: Budget | None = self
        while node is not None:
            total += node._spent
            if node is owner:
                break
            node = node.parent
        return total

    def _detach_k8s(self) -> None:
        """Drop K8s state from a budget entered as a nested child.

        Covers a child constructed before its parent was active: undo values it
        took from the ConfigMap and stop its threads so the owner stays the only
        source of truth for the pod.
        """
        if not self._has_k8s_state():
            return
        for field_name in self._k8s_applied_fields:
            setattr(self, field_name, None)
        self._k8s_applied_fields = []
        if self._k8s_poller is not None:
            self._k8s_poller.stop()
        if self._k8s_reporter is not None:
            self._k8s_reporter.stop()
        self._paused_externally = False
        self._k8s_poller = None
        self._k8s_reporter = None
        self._per_pod_cap_usd = None
        self._k8s_redis_backend = None
        self._k8s_redis_name = None
        self._k8s_budget_name = None
        self._k8s_namespace = None

    def _check_per_pod_limit(self) -> None:
        """Enforce the per-pod USD cap set via ConfigMap per_pod_cap (SHEK-26)."""
        owner = self._k8s_owner()
        if owner._per_pod_cap_usd is None:
            return
        pod_spent = self._pod_spend(owner)
        if pod_spent > owner._per_pod_cap_usd:
            self._emit_budget_exceeded_event()
            if self.warn_only:
                self._check_warn()
                return
            from shekel.exceptions import BudgetExceededError  # noqa: PLC0415

            raise BudgetExceededError(
                pod_spent, owner._per_pod_cap_usd, self._last_model, self._last_tokens
            )

    def _check_redis_limit(self, cost: float) -> None:
        """Distributed enforcement via Redis backend (SHEK-30)."""
        owner = self._k8s_owner()
        if owner._k8s_redis_backend is None or owner._k8s_redis_name is None:
            return
        allowed, exceeded = owner._k8s_redis_backend.check_and_add(
            owner._k8s_redis_name,
            {"usd": cost},
            {"usd": owner.max_usd},
            {"usd": owner._k8s_redis_window_seconds},
        )
        if not allowed:
            self._emit_budget_exceeded_event()
            if self.warn_only:
                self._check_warn()
                return
            from shekel.exceptions import BudgetExceededError  # noqa: PLC0415

            raise BudgetExceededError(
                self._spent,
                owner.max_usd or 0.0,
                self._last_model,
                self._last_tokens,
                exceeded_counter=exceeded,
            )

    # ------------------------------------------------------------------
    def _restart_k8s_threads(self) -> None:
        """Restart stopped K8s poller/reporter on Budget re-entry (SHEK-27).

        Called by __enter__ / __aenter__. No-op when not in K8s mode or when
        threads are still alive (idempotent on nested/repeated enters).
        """
        if self._k8s_budget_name is None:
            return

        if self._k8s_poller is not None and not self._k8s_poller.is_alive():
            from shekel.integrations.kubernetes import KubernetesPoller  # noqa: PLC0415

            poller = KubernetesPoller(
                self,
                self._k8s_budget_name,
                self._k8s_namespace or "",
                self._k8s_poll_interval,
            )
            poller.start()
            self._k8s_poller = poller

        if self._k8s_reporter is not None and not self._k8s_reporter.is_alive():
            from shekel.integrations.kubernetes import KubernetesSpendReporter  # noqa: PLC0415

            previous = self._k8s_reporter
            reporter = KubernetesSpendReporter(
                budget_name=self._k8s_budget_name,
                namespace=self._k8s_namespace or "",
                flush_every_seconds=self._k8s_flush_every_seconds or 60.0,
                flush_every_usd=self._k8s_flush_every_usd,
                group_value=self._k8s_group_value,
            )
            # The spend report is cumulative per pod: carry totals over so the
            # first flush after re-entry doesn't overwrite them with a lower value.
            with previous._lock:
                reporter._total_spent = previous._total_spent
                reporter._total_calls = previous._total_calls
                reporter._last_flush_spent = previous._last_flush_spent
            reporter.start()
            self._k8s_reporter = reporter

    # Loop guard enforcement (v1.1.0)
    # ------------------------------------------------------------------

    def _check_loop_guard(self, tool_name: str, framework: str) -> None:  # noqa: ARG002
        """Pre-dispatch loop guard: raise or warn when tool called too many times in window."""
        if not self.loop_guard:
            return

        now = time.monotonic()
        window = self._loop_guard_windows.setdefault(
            tool_name, deque(maxlen=self.loop_guard_max_calls + 1)
        )

        # Evict timestamps outside the rolling window
        if self.loop_guard_window_seconds > 0:
            cutoff = now - self.loop_guard_window_seconds
            while window and window[0] < cutoff:
                window.popleft()

        if len(window) >= self.loop_guard_max_calls:
            if self.warn_only:
                warnings.warn(
                    f"[shekel] Loop guard triggered for tool '{tool_name}': "
                    f"{len(window)} calls in {self.loop_guard_window_seconds}s "
                    f"(limit={self.loop_guard_max_calls}). "
                    f"Total spent: ${self._spent:.4f}",
                    stacklevel=4,
                )
                return  # warn_only: detect but don't block
            else:
                raise AgentLoopError(
                    tool_name=tool_name,
                    repeat_count=len(window),
                    window_seconds=self.loop_guard_window_seconds,
                    spent=self._spent,
                )

    @property
    def loop_guard_counts(self) -> dict[str, int]:
        """Current call counts per tool within their active window (snapshot)."""
        now = time.monotonic()
        result: dict[str, int] = {}
        for tool_name, window in self._loop_guard_windows.items():
            if self.loop_guard_window_seconds > 0:
                cutoff = now - self.loop_guard_window_seconds
                result[tool_name] = sum(1 for ts in window if ts >= cutoff)
            else:
                result[tool_name] = len(window)
        return result

    # ------------------------------------------------------------------
    # Spend velocity enforcement (v1.1.0)
    # ------------------------------------------------------------------

    def _prune_velocity_window(self, now: float) -> None:
        cutoff = now - self._velocity_window_seconds
        while self._velocity_window and self._velocity_window[0][0] < cutoff:
            self._velocity_window.popleft()
        # Reset warn_fired when window rolls over completely
        if not self._velocity_window:
            self._velocity_warn_fired = False

    def _append_velocity_entry(self, cost: float) -> None:
        now = time.monotonic()
        self._prune_velocity_window(now)
        self._velocity_window.append((now, cost))

    @property
    def _velocity_window_sum(self) -> float:
        return sum(delta for _, delta in self._velocity_window)

    def _check_velocity_warn(self) -> None:
        if self._warn_velocity_limit_usd is None:
            return
        window_sum = self._velocity_window_sum
        if not self._velocity_warn_fired and window_sum >= self._warn_velocity_limit_usd:
            self._velocity_warn_fired = True
            if self.on_warn is not None:
                self.on_warn(window_sum, self._warn_velocity_limit_usd)
            else:
                warnings.warn(
                    f"shekel: velocity warning — ${window_sum:.4f} spent in the last "
                    f"{self._velocity_window_seconds:.0f}s "
                    f"(warn_velocity limit: ${self._warn_velocity_limit_usd:.2f})",
                    stacklevel=5,
                )

    def _check_velocity_limit(self) -> None:
        if self._velocity_limit_usd is None:
            return
        window_sum = self._velocity_window_sum
        if window_sum > self._velocity_limit_usd:
            if self.warn_only:
                if self.on_warn is not None:
                    self.on_warn(window_sum, self._velocity_limit_usd)
                else:
                    warnings.warn(
                        f"shekel: velocity limit would be exceeded — "
                        f"${window_sum:.4f} in {self._velocity_window_seconds:.0f}s "
                        f"(limit: ${self._velocity_limit_usd:.2f}/window). "
                        f"warn_only=True, continuing.",
                        stacklevel=5,
                    )
                return
            raise SpendVelocityExceededError(
                spent_in_window=window_sum,
                limit_usd=self._velocity_limit_usd,
                window_seconds=self._velocity_window_seconds,
                model=self._last_model,
                tokens=self._last_tokens,
            )

    # ------------------------------------------------------------------
    # Tool budget enforcement (v0.2.8)
    # ------------------------------------------------------------------

    def _check_tool_limit(
        self, tool_name: str, framework: str, default_price: float | None = None
    ) -> None:
        """Pre-dispatch check: raise ToolBudgetExceededError if limit reached.

        Called BEFORE the tool executes — the tool never runs when budget is exceeded.
        Also checks the USD limit (LLM + tool spend) when the tool has a price, from
        ``tool_prices`` or else ``default_price`` (e.g. the ``@tool(price=...)`` value).
        """
        limit = self._effective_tool_call_limit
        if limit is not None and self._tool_calls_made >= limit:
            self._emit_tool_budget_exceeded_event(tool_name, framework)
            if not self.warn_only:
                raise ToolBudgetExceededError(
                    tool_name=tool_name,
                    calls_used=self._tool_calls_made,
                    calls_limit=limit,
                    usd_spent=self._tool_spent,
                    usd_limit=self.max_usd,
                    framework=framework,
                )

        # USD limit is shared by LLM and tool spend
        usd_limit = self._effective_limit
        if usd_limit is None:
            return
        price = default_price
        if self.tool_prices is not None and tool_name in self.tool_prices:
            price = self.tool_prices[tool_name]
        if price is not None and self._limit_basis_spend() + price > usd_limit:
            self._emit_tool_budget_exceeded_event(tool_name, framework)
            if not self.warn_only:
                raise ToolBudgetExceededError(
                    tool_name=tool_name,
                    calls_used=self._tool_calls_made,
                    calls_limit=limit,
                    usd_spent=self._tool_spent,
                    usd_limit=usd_limit,
                    framework=framework,
                )

    def _record_tool_call(self, tool_name: str, cost: float, framework: str) -> None:
        """Post-dispatch: record the tool call and emit events."""
        if self.loop_guard:
            self._loop_guard_windows.setdefault(
                tool_name, deque(maxlen=self.loop_guard_max_calls + 1)
            ).append(time.monotonic())
        self._tool_calls_made += 1
        self._tool_spent += cost
        self._tool_calls.append(ToolCallRecord(tool_name=tool_name, cost=cost, framework=framework))
        self._emit_tool_call_event(tool_name, cost, framework)
        self._check_tool_warn(tool_name)

    def _check_tool_warn(self, tool_name: str) -> None:
        """Fire on_tool_warn once when tool calls reach warn_at × max_tool_calls."""
        limit = self._effective_tool_call_limit
        if (
            self.warn_at is not None
            and limit is not None
            and not self._tool_warn_fired
            and self._tool_calls_made >= self.warn_at * limit
        ):
            self._tool_warn_fired = True
            self._emit_tool_warn_event(tool_name)

    def _emit_tool_call_event(self, tool_name: str, cost: float, framework: str) -> None:
        try:
            from shekel.integrations import AdapterRegistry

            AdapterRegistry.emit_event(
                "on_tool_call",
                {
                    "tool_name": tool_name,
                    "cost": cost,
                    "framework": framework,
                    "budget_name": self.name or "unnamed",
                    "calls_used": self._tool_calls_made,
                    "calls_remaining": self.tool_calls_remaining,
                    "usd_spent": self._tool_spent,
                },
            )
        except Exception:  # Adapter exceptions must not crash tool dispatch
            pass

    def _emit_tool_budget_exceeded_event(self, tool_name: str, framework: str) -> None:
        try:
            from shekel.integrations import AdapterRegistry

            AdapterRegistry.emit_event(
                "on_tool_budget_exceeded",
                {
                    "tool_name": tool_name,
                    "calls_used": self._tool_calls_made,
                    "calls_limit": self._effective_tool_call_limit,
                    "usd_spent": self._tool_spent,
                    "usd_limit": self.max_usd,
                    "framework": framework,
                    "budget_name": self.name or "unnamed",
                },
            )
        except Exception:  # Adapter exceptions must not crash tool dispatch
            pass

    def _emit_tool_warn_event(self, tool_name: str) -> None:
        try:
            from shekel.integrations import AdapterRegistry

            AdapterRegistry.emit_event(
                "on_tool_warn",
                {
                    "tool_name": tool_name,
                    "calls_used": self._tool_calls_made,
                    "calls_limit": self._effective_tool_call_limit,
                    "budget_name": self.name or "unnamed",
                    "warn_at": self.warn_at,
                },
            )
        except Exception:  # Adapter exceptions must not crash tool dispatch
            pass

    def _emit_fallback_activated_event(self) -> None:
        """Emit fallback activated event to adapters."""
        try:
            from shekel.integrations import AdapterRegistry

            fallback_model = self.fallback["model"] if self.fallback else "unknown"
            AdapterRegistry.emit_event(
                "on_fallback_activated",
                {
                    "from_model": self._last_model,
                    "to_model": fallback_model,
                    "switched_at": self._switched_at_usd,
                    "cost_primary": self._switched_at_usd,
                    "cost_fallback": 0.0,
                    "savings": 0.0,
                },
            )
        except Exception:
            pass

    def _emit_budget_exceeded_event(self) -> None:
        """Emit budget exceeded event to adapters."""
        try:
            from shekel.integrations import AdapterRegistry

            effective_limit = self._effective_limit or 0.0
            parent_remaining = None
            if self.parent is not None:
                parent_remaining = self.parent.remaining

            AdapterRegistry.emit_event(
                "on_budget_exceeded",
                {
                    "budget_name": self.full_name,
                    "spent": self._spent,
                    "limit": effective_limit,
                    "overage": self._spent - effective_limit,
                    "model": self._last_model,
                    "tokens": self._last_tokens,
                    "parent_remaining": parent_remaining,
                },
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public properties
    # ------------------------------------------------------------------

    @property
    def spent(self) -> float:
        """Total USD spent so far in this context."""
        return self._spent

    @property
    def remaining(self) -> float | None:
        """Remaining USD budget (based on effective limit), or None if track-only mode."""
        if self._effective_limit is None:
            return None
        return max(0.0, self._effective_limit - self._spent - self._tool_spent)

    @property
    def limit(self) -> float | None:
        """The effective limit (auto-capped if nested), or None if track-only mode."""
        return self._effective_limit

    @property
    def price_override(self) -> dict[str, float] | None:
        """Price override dict for _patch.py to use."""
        return self.price_per_1k_tokens

    @property
    def model_switched(self) -> bool:
        """True if a fallback switch has occurred in this budget context."""
        return self._using_fallback

    @property
    def switched_at_usd(self) -> float | None:
        """USD spent at the moment the switch occurred, or None if no switch."""
        return self._switched_at_usd

    @property
    def fallback_spent(self) -> float:
        """USD spent on the fallback model (0.0 if no switch occurred)."""
        return self._fallback_spent

    @property
    def calls_used(self) -> int:
        """Number of LLM calls made in this budget context."""
        return self._calls_made

    @property
    def calls_remaining(self) -> int | None:
        """Remaining call count (based on effective limit), or None if track-only mode."""
        if self._effective_call_limit is None:
            return None
        return max(0, self._effective_call_limit - self._calls_made)

    @property
    def tool_calls_used(self) -> int:
        """Number of tool calls made in this budget context."""
        return self._tool_calls_made

    @property
    def tool_calls_remaining(self) -> int | None:
        """Remaining tool call budget (based on effective limit), or None if no limit."""
        if self._effective_tool_call_limit is None:
            return None
        return max(0, self._effective_tool_call_limit - self._tool_calls_made)

    @property
    def tool_spent(self) -> float:
        """Total USD spent on tool calls in this budget context."""
        return self._tool_spent

    @property
    def full_name(self) -> str:
        """Hierarchical path name (e.g., 'workflow.research.api_calls')."""
        if self.parent is None:
            return self.name or "unnamed"
        return f"{self.parent.full_name}.{self.name or 'unnamed'}"

    @property
    def spent_direct(self) -> float:
        """Direct spend by this budget (excluding children)."""
        return self._spent_direct

    @property
    def spent_by_children(self) -> float:
        """Sum of all child spend."""
        return self._spent - self._spent_direct

    def tree(self, _indent: int = 0) -> str:
        """Visual hierarchy of budget tree with spend breakdown.

        Active children are shown with [ACTIVE] marker but no spend details.
        """
        lines = []
        prefix = "  " * _indent

        if self.active_child is not None:
            lines.append(f"{prefix}{self.name or 'unnamed'}")
        else:
            limit_str = (
                f"${self._effective_limit:.2f}"
                if self._effective_limit is not None
                else "track-only"
            )
            lines.append(
                f"{prefix}{self.name or 'unnamed'}: "
                f"${self._spent:.2f} / {limit_str} "
                f"(direct: ${self._spent_direct:.2f})"
            )

        for child in self.children:
            if child == self.active_child:
                lines.append(f"{prefix}  {child.name or 'unnamed'} [ACTIVE]")
            else:
                lines.append(child.tree(_indent=_indent + 1))

        for kind, budgets in [
            ("node", self._node_budgets),
            ("agent", self._agent_budgets),
            ("task", self._task_budgets),
        ]:
            for comp_name, cb in budgets.items():
                limit_str = f"${cb.max_usd:.2f}"
                pct = f"{cb._spent / cb.max_usd * 100:.1f}%" if cb.max_usd else "n/a"
                lines.append(
                    f"{prefix}  [{kind}] {comp_name}: ${cb._spent:.4f} / {limit_str} ({pct})"
                )

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Component budget API (v1.0.0)
    # ------------------------------------------------------------------

    def node(self, name: str, max_usd: float) -> Budget:
        """Register an explicit USD cap for a LangGraph node.

        Returns ``self`` for fluent chaining::

            with budget(max_usd=5.00) as b:
                b.node("fetch", max_usd=0.50).node("summarize", max_usd=1.00)
                graph.invoke(...)
        """
        if max_usd <= 0:
            raise ValueError(f"node max_usd must be positive, got {max_usd}")
        self._node_budgets[name] = ComponentBudget(name=name, max_usd=max_usd)
        return self

    def agent(self, name: str, max_usd: float) -> Budget:
        """Register an explicit USD cap for an agent (CrewAI / OpenClaw).

        Returns ``self`` for fluent chaining::

            with budget(max_usd=10.00) as b:
                b.agent("researcher", max_usd=3.00).agent("writer", max_usd=2.00)
                crew.kickoff()
        """
        if max_usd <= 0:
            raise ValueError(f"agent max_usd must be positive, got {max_usd}")
        self._agent_budgets[name] = ComponentBudget(name=name, max_usd=max_usd)
        return self

    def task(self, name: str, max_usd: float) -> Budget:
        """Register an explicit USD cap for a task (CrewAI).

        Returns ``self`` for fluent chaining::

            with budget(max_usd=5.00) as b:
                b.task("research", max_usd=1.00).task("write", max_usd=0.50)
                crew.kickoff()
        """
        if max_usd <= 0:
            raise ValueError(f"task max_usd must be positive, got {max_usd}")
        self._task_budgets[name] = ComponentBudget(name=name, max_usd=max_usd)
        return self

    def chain(self, name: str, max_usd: float) -> Budget:
        """Register an explicit USD cap for a named LangChain chain or runnable.

        Returns ``self`` for fluent chaining::

            with budget(max_usd=5.00) as b:
                b.chain("summarize", max_usd=0.50).chain("research", max_usd=1.00)
                result = summarize_chain.invoke(inputs)
        """
        if max_usd <= 0:
            raise ValueError(f"chain max_usd must be positive, got {max_usd}")
        self._chain_budgets[name] = ComponentBudget(name=name, max_usd=max_usd)
        return self

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def summary_data(self) -> dict[str, object]:
        """Return structured spend data as a dict."""
        fallback_model: str | None = self.fallback["model"] if self.fallback is not None else None

        by_model: dict[str, dict[str, Any]] = {}
        for call in self._calls:
            m = call["model"]
            if m not in by_model:
                by_model[m] = {
                    "calls": 0,
                    "cost": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "fallback": m == fallback_model,
                }
            by_model[m]["calls"] += 1
            by_model[m]["cost"] += call["cost"]
            by_model[m]["input_tokens"] += call["input_tokens"]
            by_model[m]["output_tokens"] += call["output_tokens"]

        by_tool: dict[str, dict[str, Any]] = {}
        for tc in self._tool_calls:
            tn = tc["tool_name"]
            if tn not in by_tool:
                by_tool[tn] = {"calls": 0, "cost": 0.0, "framework": tc["framework"]}
            by_tool[tn]["calls"] += 1
            by_tool[tn]["cost"] += tc["cost"]

        return {
            "total_spent": self._spent,
            "limit": self.max_usd,
            "calls_used": self._calls_made,
            "calls_limit": self.max_llm_calls,
            "model_switched": self._using_fallback,
            "switched_at_usd": self._switched_at_usd,
            "fallback_model": fallback_model,
            "fallback_spent": self._fallback_spent,
            "total_calls": len(self._calls),
            "calls": list(self._calls),
            "by_model": by_model,
            # Tool tracking (v0.2.8)
            "tool_calls_used": self._tool_calls_made,
            "tool_calls_limit": self.max_tool_calls,
            "tool_spent": self._tool_spent,
            "by_tool": by_tool,
            # Tenant tracking (v1.2.0)
            "tenant_id": None,
        }

    def summary(self) -> str:
        """Return a plain-text formatted spend summary."""
        lines = []
        width = 60

        total_spent: float = self._spent
        limit_val: float | None = self.max_usd
        model_switched: bool = self._using_fallback
        switched_at: float | None = self._switched_at_usd
        calls: list[CallRecord] = list(self._calls)
        total_calls: int = len(calls)

        by_model: dict[str, dict[str, Any]] = {}
        for call in calls:
            m = call["model"]
            if m not in by_model:
                by_model[m] = {"calls": 0, "cost": 0.0}
            by_model[m]["calls"] += 1
            by_model[m]["cost"] += call["cost"]

        status = (
            "SWITCHED"
            if model_switched
            else ("EXCEEDED" if (limit_val is not None and total_spent > limit_val) else "OK")
        )
        limit_str = f"${limit_val:.2f}" if limit_val is not None else "none"
        call_str = (
            f"{self._calls_made} / {self.max_llm_calls} calls"
            if self.max_llm_calls is not None
            else f"{total_calls} calls"
        )

        lines.append("┌─ Shekel Budget Summary " + "─" * (width - 24) + "┐")
        lines.append(
            f"│ Total: ${total_spent:.4f}  Limit: {limit_str}  " f"{call_str}  Status: {status}"
        )

        if calls:
            lines.append("├" + "─" * width + "┤")
            lines.append(f"│  {'#':<4} {'Model':<28} {'Input':>7} {'Output':>7} {'Cost':>10}")
            lines.append("│  " + "─" * (width - 2))
            for i, call in enumerate(calls, 1):
                fallback_marker = " ← fallback" if call["fallback"] else ""
                lines.append(
                    f"│  {i:<4} {call['model']:<28} "
                    f"{call['input_tokens']:>7,} {call['output_tokens']:>7,} "
                    f"${call['cost']:>9.4f}{fallback_marker}"
                )

        fallback_model_name: str | None = (
            self.fallback["model"] if self.fallback is not None else None
        )
        lines.append("├" + "─" * width + "┤")
        for model, stats in by_model.items():
            role = " (fallback)" if model == fallback_model_name and model_switched else ""
            lines.append(f"│  {model}: {stats['calls']} calls{role}  ${stats['cost']:.4f}")

        if model_switched and switched_at is not None:
            lines.append(f"│  Switched at: ${switched_at:.4f}")

        # Tool section (v0.2.8) — shown when tools were called or limit is set
        if self._tool_calls_made > 0 or self.max_tool_calls is not None:
            lines.append("├" + "─" * width + "┤")
            tool_limit_str = (
                f" / {self.max_tool_calls} max" if self.max_tool_calls is not None else ""
            )
            lines.append(
                f"│  Tool spend: ${self._tool_spent:.4f}  "
                f"({self._tool_calls_made}{tool_limit_str} tool calls)"
            )
            by_tool: dict[str, dict[str, Any]] = {}
            for tc in self._tool_calls:
                tn = tc["tool_name"]
                if tn not in by_tool:
                    by_tool[tn] = {"calls": 0, "cost": 0.0, "framework": tc["framework"]}
                by_tool[tn]["calls"] += 1
                by_tool[tn]["cost"] += tc["cost"]
            for tn, stats in by_tool.items():
                lines.append(
                    f"│    {tn}: {stats['calls']} calls  "
                    f"${stats['cost']:.4f}  [{stats['framework']}]"
                )

        lines.append("└" + "─" * width + "┘")
        return "\n".join(lines)
