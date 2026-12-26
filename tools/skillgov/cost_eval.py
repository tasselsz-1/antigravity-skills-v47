"""对接 official_gemini_ledger.py 的三段式实付成本核算与双账本对比工具（为 ADR 提供数据证据）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# 与 tools/ext_collab/official_gemini_ledger.py:MODEL_PRICING_PER_1M 保持一致
MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gemini-4-neon": {"input": 3.00, "cached_input": 0.15, "output": 15.00, "flex_discount": 0.50},
    "gemini-4-hydrogen": {"input": 1.50, "cached_input": 0.075, "output": 7.50, "flex_discount": 0.50},
}


def compute_real_cost(
    model: str,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    thought_tokens: int = 0,
    service_tier: str = "standard",
) -> dict[str, Any]:
    """按 uncached_in * P_in + cached_in * P_cache + (out + thought) * P_out 精确计费。"""
    name = str(model).lower().removeprefix("models/")
    pkey = next((k for k in MODEL_PRICING_PER_1M if name.startswith(k)), "gemini-4-neon")
    p = MODEL_PRICING_PER_1M[pkey]
    inp = max(0, int(input_tokens or 0))
    cac = min(inp, max(0, int(cached_tokens or 0)))
    unc = inp - cac
    out_billed = max(0, int(output_tokens or 0)) + max(0, int(thought_tokens or 0))
    std = (unc * p["input"] + cac * p["cached_input"] + out_billed * p["output"]) / 1_000_000.0
    cost = std * p["flex_discount"] if service_tier == "flex" else std
    return {
        "model": pkey,
        "input_tokens": inp,
        "uncached_input_tokens": unc,
        "cached_input_tokens": cac,
        "billed_output_tokens": out_billed,
        "cache_hit_ratio": round(cac / inp, 4) if inp else 0.0,
        "cost_usd": round(cost, 6),
    }


def summarize_ledger_jsonl(path: Path) -> dict[str, Any]:
    """汇总 official_gemini_usage.jsonl 格式账本。"""
    calls = 0
    total_in = total_cached = total_uncached = total_out = 0
    total_usd = 0.0
    by_model: dict[str, dict[str, Any]] = {}

    if not path.is_file():
        raise FileNotFoundError(f"账本文件不存在: {path}")

    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        rec = json.loads(line)
        calls += 1
        model = str(rec.get("model") or rec.get("pricing_model_key") or "gemini-4-neon")
        inp = int(rec.get("input_tokens") or rec.get("total_input_tokens") or 0)
        cac = int(rec.get("cached_tokens") or rec.get("total_cached_tokens") or 0)
        out_t = int(rec.get("output_tokens") or rec.get("total_output_tokens") or 0)
        th_t = int(rec.get("thought_tokens") or rec.get("total_thought_tokens") or 0)
        tier = str(rec.get("service_tier") or "standard")
        if "cost_usd" in rec and rec["cost_usd"] is not None:
            usd = float(rec["cost_usd"])
            unc = max(0, inp - min(inp, cac))
            billed_out = out_t + th_t
        else:
            est = compute_real_cost(model, inp, cac, out_t, th_t, tier)
            usd = est["cost_usd"]
            unc = est["uncached_input_tokens"]
            billed_out = est["billed_output_tokens"]

        total_in += inp
        total_cached += min(inp, cac)
        total_uncached += unc
        total_out += billed_out
        total_usd += usd

        bm = by_model.setdefault(model, {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "billed_output_tokens": 0, "cost_usd": 0.0})
        bm["calls"] += 1
        bm["input_tokens"] += inp
        bm["cached_tokens"] += min(inp, cac)
        bm["billed_output_tokens"] += billed_out
        bm["cost_usd"] = round(bm["cost_usd"] + usd, 6)

    return {
        "file": str(path).replace("\\", "/"),
        "calls": calls,
        "input_tokens": total_in,
        "uncached_input_tokens": total_uncached,
        "cached_input_tokens": total_cached,
        "billed_output_tokens": total_out,
        "cache_hit_ratio": round(total_cached / total_in, 4) if total_in else 0.0,
        "total_cost_usd": round(total_usd, 6),
        "by_model": by_model,
    }


def compare_ledgers(baseline_path: Path, candidate_path: Path) -> dict[str, Any]:
    base = summarize_ledger_jsonl(baseline_path)
    cand = summarize_ledger_jsonl(candidate_path)
    delta_usd = round(cand["total_cost_usd"] - base["total_cost_usd"], 6)
    delta_pct = round((delta_usd / base["total_cost_usd"]) * 100.0, 2) if base["total_cost_usd"] > 0 else 0.0
    delta_cache = round((cand["cache_hit_ratio"] - base["cache_hit_ratio"]) * 100.0, 2)
    verdict = "CHEAPER" if delta_usd < 0 else ("MORE_EXPENSIVE" if delta_usd > 0 else "EQUAL")
    return {
        "baseline": base,
        "candidate": cand,
        "delta_usd": delta_usd,
        "delta_pct": delta_pct,
        "delta_cache_hit_pp": delta_cache,
        "verdict": verdict,
    }


def format_comparison_markdown(cmp: dict[str, Any]) -> str:
    b, c = cmp["baseline"], cmp["candidate"]
    return "\n".join([
        "## API 实付成本与缓存命中对比报告（ADR 证据）",
        "",
        "| 指标 | 基线（Baseline） | 候选（Candidate） | 变化 |",
        "|---|---:|---:|---:|",
        f"| 调用次数 | {b['calls']} | {c['calls']} | {c['calls'] - b['calls']:+d} |",
        f"| 总输入 Tokens | {b['input_tokens']:,} | {c['input_tokens']:,} | {c['input_tokens'] - b['input_tokens']:+,} |",
        f"| 未命中缓存输入 | {b['uncached_input_tokens']:,} | {c['uncached_input_tokens']:,} | {c['uncached_input_tokens'] - b['uncached_input_tokens']:+,} |",
        f"| 命中缓存输入 | {b['cached_input_tokens']:,} | {c['cached_input_tokens']:,} | {c['cached_input_tokens'] - b['cached_input_tokens']:+,} |",
        f"| 缓存命中率 | {b['cache_hit_ratio'] * 100:.2f}% | {c['cache_hit_ratio'] * 100:.2f}% | {cmp['delta_cache_hit_pp']:+.2f} pp |",
        f"| 计费输出+思考 | {b['billed_output_tokens']:,} | {c['billed_output_tokens']:,} | {c['billed_output_tokens'] - b['billed_output_tokens']:+,} |",
        f"| **实付总费用 (USD)** | **${b['total_cost_usd']:.4f}** | **${c['total_cost_usd']:.4f}** | **${cmp['delta_usd']:+.4f} ({cmp['delta_pct']:+.2f}%)** |",
        "",
        f"- 结论：**{cmp['verdict']}**",
    ])
