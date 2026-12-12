"""Soft compression policy; Provider input capacity remains independent."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from run.config import DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS


CompressionMode = Literal["fixed_ratio", "soft_limit", "auto"]
AUTO_MIN_TOKENS = 128_000
AUTO_INITIAL_TOKENS = 384_000
AUTO_MAX_TOKENS = 864_000


def compression_mode(settings: dict[str, Any]) -> CompressionMode:
    mode = settings.get("context_compression_mode", "soft_limit")
    if mode == "soft_limit":
        return "fixed_ratio" if settings.get("max_active_context_tokens") == 0 else "soft_limit"
    if mode == "fixed_ratio" or mode == "auto":
        return mode
    raise ValueError("agents.context_compression_mode 必须是 fixed_ratio、soft_limit 或 auto")


def compression_threshold(input_limit: int, trigger_ratio: float = .8, soft_limit: int = 0) -> int:
    if not 0 < trigger_ratio < 1:
        raise ValueError("Compression trigger ratio must be between zero and one")
    limit = int(input_limit * trigger_ratio)
    return min(limit, soft_limit) if soft_limit > 0 else limit


def auto_threshold_bounds(input_limit: int, used: int) -> tuple[int, int] | None:
    growth = min(16_000, max(1, input_limit // 16))
    upper = min(AUTO_MAX_TOKENS, input_limit - growth)
    lower = max(min(AUTO_MIN_TOKENS, upper), used + growth)
    return (lower, upper) if lower <= upper else None


@dataclass(slots=True)
class ContextPolicy:
    mode: CompressionMode
    threshold: int | None
    history_cap: int | None = None
    manual_limit: int | None = None
    decision_status: str = "initial"
    decision_reason: str = ""
    recheck: tuple[int, int] | None = None

    @classmethod
    def from_settings(cls, settings: dict[str, Any], input_limit: int) -> ContextPolicy:
        mode = compression_mode(settings)
        if mode == "auto":
            bounds = auto_threshold_bounds(input_limit, used=0)
            initial = min(AUTO_INITIAL_TOKENS, bounds[1]) if bounds else None
            return cls(mode, initial, decision_status="initial" if bounds else "no_room")
        if mode == "fixed_ratio":
            return cls(mode, compression_threshold(input_limit))
        manual_limit = settings.get("max_active_context_tokens", DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS)
        cap = compression_threshold(input_limit, soft_limit=manual_limit)
        return cls(mode, cap, history_cap=cap, manual_limit=manual_limit)

    @classmethod
    def resume(
        cls, snapshot: dict[str, Any], *, input_limit: int, model_changed: bool,
        recheck: list[int] | None = None,
    ) -> ContextPolicy:
        policy = snapshot["context_policy"]
        settings = {"context_compression_mode": policy["mode"]}
        if "manual_limit" in policy:
            settings["max_active_context_tokens"] = policy["manual_limit"]
        result = cls.from_settings(settings, input_limit)
        threshold = snapshot.get("compression_threshold")
        if result.mode == "auto" and not model_changed and snapshot.get("input_limit_tokens") == input_limit:
            result.threshold = threshold
            result.decision_status = policy.get("decision_status", "initial")
            result.decision_reason = policy.get("decision_reason", "")
            if threshold is None and recheck is not None:
                result.recheck = (recheck[0], recheck[1])
        return result

    def fit_limit(self, input_limit: int) -> None:
        """A Provider overflow can lower the usable limit within the same run."""
        if self.mode != "auto":
            self.threshold = compression_threshold(input_limit, soft_limit=self.manual_limit or 0)
            self.history_cap = self.threshold if self.manual_limit else None
        elif self.threshold is not None:
            bounds = auto_threshold_bounds(input_limit, used=0)
            if bounds is None or not bounds[0] <= self.threshold <= bounds[1]:
                self.apply_auto(bounds, proposed=self.threshold, status="applied", reason="有效输入上限变更")
        elif self.recheck is not None and self.recheck[0] > input_limit:
            self.recheck = None

    def apply_auto(
        self, bounds: tuple[int, int] | None, *, proposed: int | None = None,
        status: str, reason: str = "",
    ) -> None:
        self.recheck = None
        self.decision_reason = reason
        if bounds is None:
            self.threshold = None
            self.decision_status = "no_room"
            return
        low, high = bounds
        if proposed is not None:
            self.threshold = min(high, max(low, proposed))
            self.decision_status = status if self.threshold == proposed else "adjusted"
        else:
            self.threshold = low if self.threshold is None else min(high, max(low, self.threshold))
            self.decision_status = status

    def defer_auto(self, input_limit: int, used: int, last_seq: int, *, reason: str) -> None:
        self.apply_auto(None, status="no_room", reason=reason)
        # Revisit halfway through the remaining headroom, before an overflow is required.
        self.recheck = ((used + input_limit) // 2, last_seq)

    def recheck_due(self, used: int, last_active_seq: int) -> bool:
        if self.recheck is None:
            return False
        next_tokens, after_seq = self.recheck
        return used >= next_tokens and last_active_seq > after_seq

    def status(self, scope: Literal["default", "run"]) -> dict[str, Any]:
        data: dict[str, Any] = {"mode": self.mode, "scope": scope}
        if self.mode == "auto":
            data.update(decision_status=self.decision_status, decision_reason=self.decision_reason)
        if self.manual_limit is not None:
            data["manual_limit"] = self.manual_limit
        return data
