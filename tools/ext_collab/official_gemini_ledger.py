"""Cross-process accounting and spend limits for official Gemini interactions."""

from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


MODEL_PRICING_PER_1M = {
    "gemini-4-neon": {"input": 3.00, "cached_input": 0.15, "output": 15.00, "flex_discount": 0.50},
    "gemini-4-hydrogen": {"input": 1.50, "cached_input": 0.075, "output": 7.50, "flex_discount": 0.50},
}
_CST = timezone(timedelta(hours=8))
_USAGE_FIELDS = {
    "total_input_tokens": "input_tokens",
    "total_cached_tokens": "cached_tokens",
    "total_output_tokens": "output_tokens",
    "total_thought_tokens": "thought_tokens",
}


class OfficialGeminiBudgetExceededError(RuntimeError):
    def __init__(self, scope, spent_usd, limit_usd, episode, day_cst):
        self.scope = scope
        self.spent_usd = spent_usd
        self.limit_usd = limit_usd
        self.episode = episode
        self.day_cst = day_cst
        target = day_cst if scope == "daily" else episode
        super().__init__(
            f"官方 Gemini {scope} 预算已用尽（{target}，"
            f"已用 ${spent_usd:.6f}，限额 ${limit_usd:.6f}）"
        )


def _token_count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def estimate_usage_cost_usd(
    model, *, input_tokens, cached_tokens, output_tokens, thought_tokens=0, service_tier="standard",
) -> dict:
    if service_tier not in ("standard", "flex"):
        raise ValueError(f"Unsupported Gemini service tier: {service_tier!r}")
    name = str(model).lower().removeprefix("models/")
    pricing_key = next((key for key in MODEL_PRICING_PER_1M if name.startswith(key)), "gemini-4-neon")
    pricing = MODEL_PRICING_PER_1M[pricing_key]
    input_tokens = _token_count(input_tokens)
    cached_tokens = min(input_tokens, _token_count(cached_tokens))
    uncached_tokens = input_tokens - cached_tokens
    billed_output = _token_count(output_tokens) + _token_count(thought_tokens)
    standard = (
        uncached_tokens * pricing["input"]
        + cached_tokens * pricing["cached_input"]
        + billed_output * pricing["output"]
    ) / 1_000_000
    flex = standard * pricing["flex_discount"]
    return {
        "uncached_input_tokens": uncached_tokens,
        "billed_output_tokens": billed_output,
        "cache_hit_ratio": round(cached_tokens / input_tokens, 4) if input_tokens else 0.0,
        "cost_usd_standard": round(standard, 12),
        "cost_usd_flex_batch": round(flex, 12),
        "cost_usd": round(flex if service_tier == "flex" else standard, 12),
        "pricing_model_key": pricing_key,
    }


def _ledger_path(ledger_path):
    return Path(
        ledger_path or os.environ.get("OFFICIAL_GEMINI_USAGE_LEDGER")
        or Path.home() / ".gemini" / "official_gemini_usage.jsonl"
    ).expanduser()


@contextmanager
def _ledger_lock(path):
    with path.with_suffix(".lock").open("ab") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _read_ledger(path):
    if not path.exists():
        return []
    with _ledger_lock(path):
        if not path.exists():
            return []
        with path.open(encoding="utf-8") as fd:
            return [json.loads(line) for line in fd if line.strip()]


def _usage_cost(model, usage, service_tier):
    def field(key):
        return usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)

    counts = {
        name: _token_count(field(name) if field(name) is not None else field(alias))
        for name, alias in _USAGE_FIELDS.items()
    }
    input_tokens = counts["total_input_tokens"]
    counts["total_cached_tokens"] = min(input_tokens, counts["total_cached_tokens"])
    output_tokens = counts["total_output_tokens"]
    thought_tokens = counts["total_thought_tokens"]
    total_tokens = _token_count(field("total_tokens"))
    billed_output = field("billed_output_tokens")
    if billed_output is None:
        # Some SDK responses include thoughts in total_output_tokens already.
        thoughts_in_output = total_tokens > 0 and input_tokens + output_tokens == total_tokens
        billed_output = output_tokens if thoughts_in_output else output_tokens + thought_tokens
    return {
        **counts,
        "total_tokens": total_tokens or input_tokens + _token_count(billed_output),
        **estimate_usage_cost_usd(
            model,
            input_tokens=input_tokens,
            cached_tokens=counts["total_cached_tokens"],
            output_tokens=billed_output,
            service_tier=service_tier,
        ),
    }


def append_official_gemini_usage(
    *, caller, model, usage, stage="", tag="", project="", episode="",
    service_tier="standard", resolution="", fps=None, elapsed_sec=0.0,
    interaction_id=None, ledger_path=None,
) -> dict:
    now = datetime.now(timezone.utc)
    recorded_usage = _usage_cost(model, usage, service_tier)
    record = {
        "timestamp": now.isoformat(),
        "day_cst": now.astimezone(_CST).date().isoformat(),
        "caller": caller,
        "model": model,
        "stage": stage,
        "tag": tag,
        "project": project,
        "episode": episode,
        "service_tier": service_tier,
        "resolution": resolution,
        "fps": fps,
        "elapsed_sec": elapsed_sec,
        "interaction_id": interaction_id,
        "cost_usd": recorded_usage["cost_usd"],
        "estimated_usd": recorded_usage["cost_usd"],
        "usage": recorded_usage,
    }
    path = _ledger_path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
    with _ledger_lock(path):
        if interaction_id and path.exists():
            with path.open(encoding="utf-8") as existing:
                for entry in existing:
                    if not entry.strip():
                        continue
                    prior = json.loads(entry)
                    if prior["caller"] == caller and prior["interaction_id"] == interaction_id:
                        return prior
        with path.open("a", encoding="utf-8", newline="\n") as fd:
            fd.write(line)
    return record


def _limit(explicit, env_var, default):
    value = float(os.environ.get(env_var, default) if explicit is None else explicit)
    if not math.isfinite(value):
        raise ValueError(f"{env_var} must be a finite number")
    return value


def _spend(records):
    return round(math.fsum(record["cost_usd"] for record in records), 12)


def _budget_totals(records, day, episode, daily_limit_usd=None, episode_limit_usd=None):
    daily_limit = _limit(daily_limit_usd, "OFFICIAL_GEMINI_DAILY_BUDGET_USD", 10.0)
    episode_limit = _limit(episode_limit_usd, "OFFICIAL_GEMINI_EPISODE_BUDGET_USD", 4.0)
    daily_spent = _spend(row for row in records if row["day_cst"] == day)
    episode_spent = _spend(row for row in records if episode and row["episode"] == episode)
    return {
        "day_cst": day,
        "episode": episode,
        "daily_spent_usd": daily_spent,
        "daily_limit_usd": daily_limit,
        "daily_remaining_usd": round(max(0.0, daily_limit - daily_spent), 12) if daily_limit > 0 else None,
        "episode_spent_usd": episode_spent,
        "episode_limit_usd": episode_limit,
        "episode_remaining_usd": (
            round(max(0.0, episode_limit - episode_spent), 12) if episode and episode_limit > 0 else None
        ),
    }


def check_official_gemini_budget(
    *, episode="", daily_limit_usd=None, episode_limit_usd=None, ledger_path=None, override=False,
) -> dict:
    records = _read_ledger(_ledger_path(ledger_path))
    day = datetime.now(_CST).date().isoformat()
    budget = _budget_totals(records, day, episode, daily_limit_usd, episode_limit_usd)
    budget["override"] = override or os.environ.get("OFFICIAL_GEMINI_BUDGET_OVERRIDE") == "1"
    if not budget["override"]:
        for scope in ("daily", "episode"):
            spent = budget[f"{scope}_spent_usd"]
            limit = budget[f"{scope}_limit_usd"]
            if limit > 0 and spent >= limit:
                raise OfficialGeminiBudgetExceededError(scope, spent, limit, episode, day)
    return budget


def _totals(records):
    token_fields = (*_USAGE_FIELDS, "total_tokens", "uncached_input_tokens", "billed_output_tokens")
    return {
        "calls": len(records),
        "cost_usd": _spend(records),
        **{field: sum(row["usage"][field] for row in records) for field in token_fields},
        "average_cache_hit_ratio": (
            round(math.fsum(row["usage"]["cache_hit_ratio"] for row in records) / len(records), 4)
            if records else 0.0
        ),
    }


def summarize_official_gemini_ledger(*, ledger_path=None, day=None, episode=None) -> dict:
    path = _ledger_path(ledger_path)
    records = _read_ledger(path)
    selected = [
        row for row in records
        if (not day or row["day_cst"] == day) and (not episode or row["episode"] == episode)
    ]
    breakdown = {}
    for field in ("model", "stage", "caller"):
        groups = defaultdict(list)
        for row in selected:
            groups[row[field]].append(row)
        breakdown[f"by_{field}"] = {key: _totals(rows) for key, rows in sorted(groups.items())}
    return {
        "ledger_path": str(path),
        "day": day,
        **_totals(selected),
        **breakdown,
        **_budget_totals(records, datetime.now(_CST).date().isoformat(), episode or ""),
    }
