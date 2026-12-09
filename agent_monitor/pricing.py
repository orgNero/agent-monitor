"""Per-million-token price lookup for cost rollups (EX-IDEA-008).

Pure module: no imports from the package (state/alerts import it; no cycle).
Prices come from a durable per-workspace `<dir>/prices.json` plus inline JSON
in `BOARD_TOKEN_PRICES`, merged per model key with the env winning. Every
entry maps a model key to per-million-token `{in, out, cache, reasoning}`
prices. Malformed files/JSON/entries are skipped silently — never raises.
Cost is computed at rollup time and never stored on usage records.
"""
import json
import os

PRICES_ENV = "BOARD_TOKEN_PRICES"
COUNTERS = ("in", "out", "cache", "reasoning")
EXTRA = ("peak_ctx", "cache_drops", "cold_in", "steps")
SAMPLES_CAP = 8  # bounded per-session {at, in, out} ring for burn-rate estimation


def _num(value):
    """Counter value when numeric, else None (best-effort; never raises).

    Numeric strings are not coerced (`"10"` -> None), matching `_clean_table()`
    and the budget sanitizers; `bool` is not numeric.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _clean_table(raw):
    """Keep only well-formed {model: {counter: number}} entries; never raises."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, prices in raw.items():
        if not isinstance(key, str) or not key or not isinstance(prices, dict):
            continue
        clean = {}
        for name in COUNTERS:
            val = prices.get(name)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                clean[name] = float(val)
        if clean:
            out[key] = clean
    return out


def load_prices(dir_path):
    """Return the merged price table: `<dir_path>/prices.json` overridden by env."""
    table = {}
    try:
        table.update(_clean_table(json.loads((dir_path / "prices.json").read_text())))
    except (OSError, ValueError, TypeError):
        pass
    env = os.environ.get(PRICES_ENV, "").strip()
    if env:
        try:
            table.update(_clean_table(json.loads(env)))
        except ValueError:
            pass
    return table


def record_cost(rec, prices):
    """Cost of one usage record, or None when its model has no price entry."""
    model = rec.get("model")
    if not model or not isinstance(model, str) or not prices:
        return None
    entry = prices.get(model)
    if entry is None and "/" in model:
        entry = prices.get(model.rsplit("/", 1)[1])
    if not isinstance(entry, dict):
        return None
    total = 0.0
    for name in COUNTERS:
        val = entry.get(name)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            total += float(_num(rec.get(name)) or 0) * float(val)
    return total / 1e6


def budget_totals(doc, prices):
    """Sanitized budget limits plus in+out/cost totals for one batch doc.

    Returns (budget, budget_cost, total_in_out, cost, has_cost): limits are
    None when unset or non-positive; cost sums only priceable usage records.
    Shared by telemetry._check_budget and alerts._budget_records.
    """
    budget = doc.get("budget")
    if not isinstance(budget, (int, float)) or isinstance(budget, bool) or budget <= 0:
        budget = None
    budget_cost = doc.get("budget_cost")
    if not isinstance(budget_cost, (int, float)) or isinstance(budget_cost, bool) or budget_cost <= 0:
        budget_cost = None
    total_in_out = 0
    cost = 0.0
    has_cost = False
    for rec in (doc.get("usage") or {}).values():
        if not isinstance(rec, dict):
            continue
        total_in_out += int(_num(rec.get("in")) or 0) + int(_num(rec.get("out")) or 0)
        rec_cost = record_cost(rec, prices)
        if rec_cost is not None:
            cost += rec_cost
            has_cost = True
    return budget, budget_cost, total_in_out, cost, has_cost


def sum_usage(doc, prices=None):
    """Roll up a batch doc's usage records; None when nothing was recorded.

    Legacy four-key shape unless a record carries cache-health extras or a
    priceable model (conditional `cost` key) — old consumers see no drift.
    """
    usage = doc.get("usage")
    if not isinstance(usage, dict) or not usage:
        return None
    totals = {"in": 0, "out": 0, "cache": 0, "reasoning": 0}
    extras = dict.fromkeys(EXTRA, 0)
    has = dict.fromkeys(EXTRA, False)
    cost = 0.0
    has_cost = False
    for rec in usage.values():
        if not isinstance(rec, dict):
            continue
        for k in totals:
            totals[k] += int(_num(rec.get(k)) or 0)
        val = _num(rec.get("peak_ctx"))
        if val is not None:
            extras["peak_ctx"] = max(extras["peak_ctx"], int(val))
            has["peak_ctx"] = True
        for k in ("cache_drops", "cold_in", "steps"):
            val = _num(rec.get(k))
            if val is not None:
                extras[k] += int(val)
                has[k] = True
        rec_cost = record_cost(rec, prices)
        if rec_cost is not None:
            cost += rec_cost
            has_cost = True
    if not any(totals.values()):
        return None
    for k in EXTRA:
        if has[k]:
            totals[k] = extras[k]
    if has_cost:
        totals["cost"] = round(cost, 6)
    return totals


def burn_rate(doc):
    """Batch token burn rate (in+out per second) over each session's sample ring.

    Per-session rate = Δ(in+out)/Δt across the buffered samples when ≥2 samples
    span Δt>0; the batch rate sums the per-session rates. None when no session
    qualifies (legacy records or a single sample).
    """
    usage = doc.get("usage")
    if not isinstance(usage, dict):
        return None
    total = 0.0
    any_rate = False
    for rec in usage.values():
        if not isinstance(rec, dict):
            continue
        samples = [s for s in rec.get("samples") or []
                   if isinstance(s, dict) and isinstance(s.get("at"), (int, float))]
        if len(samples) < 2:
            continue
        first, last = samples[0], samples[-1]
        dt = (last["at"] - first["at"]) / 1000.0
        if dt <= 0:
            continue
        d_tok = (int(_num(last.get("in")) or 0) + int(_num(last.get("out")) or 0)
                 - int(_num(first.get("in")) or 0) - int(_num(first.get("out")) or 0))
        total += d_tok / dt
        any_rate = True
    if not any_rate:
        return None
    return round(total, 1)
