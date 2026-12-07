"""Telemetry primitives: session-locked pulse heartbeats and token usage recording."""
import json
import os
import time

from . import state


def _parse_nonneg_int(flag, val):
    try:
        n = int(val)
    except (TypeError, ValueError):
        state.die(f"{flag} needs a non-negative integer, got {val!r}")
    if n < 0:
        state.die(f"{flag} must be >= 0, got {n}")
    return n


def _record_usage(doc, sid, lane_id, now, tok_in, tok_out, tok_cache=0, tok_reasoning=0,
                  peak_ctx=None, cache_drops=None, cold_in=None, steps=None, model=None):
    usage = doc.setdefault("usage", {})
    prev = usage.get(sid) if isinstance(usage.get(sid), dict) else {}
    rec = {
        "in": tok_in,
        "out": tok_out,
        "cache": tok_cache,
        "reasoning": tok_reasoning,
        "lane": lane_id or prev.get("lane") or "LEAD",
        "at": now,
    }
    supplied = {"peak_ctx": peak_ctx, "cache_drops": cache_drops,
                "cold_in": cold_in, "steps": steps}
    for name in state.EXTRA:
        val = supplied[name] if supplied[name] is not None else prev.get(name)
        if val is not None:
            rec[name] = int(val)
    if model:
        rec["model"] = model
    samples = [s for s in prev.get("samples") or [] if isinstance(s, dict)]
    samples.append({"at": now, "in": tok_in, "out": tok_out})
    rec["samples"] = samples[-state.SAMPLES_CAP:]
    changed = any(rec.get(k) != prev.get(k)
                  for k in ("in", "out", "cache", "reasoning", "lane", "model") + state.EXTRA) \
        or rec["samples"] != prev.get("samples")
    usage[sid] = rec
    return changed


def _check_budget(d, lane_id, now, ts_str):
    """Warn at 80% / hard-alert at 100% of each budget kind on first crossing.

    Token budget counts in+out only (cache/reasoning excluded, consistent with
    burn rate). Crossing state is monotonic warn→hard per kind in
    `d["budget_state"]`; each first crossing appends one history event to the
    owning lane (LEAD when the session maps to no lane).
    """
    budget = d.get("budget")
    budget_cost = d.get("budget_cost")
    if not isinstance(budget, (int, float)) or isinstance(budget, bool) or budget <= 0:
        budget = None
    if not isinstance(budget_cost, (int, float)) or isinstance(budget_cost, bool) or budget_cost <= 0:
        budget_cost = None
    if budget is None and budget_cost is None:
        return
    usage = d.get("usage") or {}
    total_in_out = 0
    cost = 0.0
    has_cost = False
    from . import pricing
    prices = pricing.load_prices(state.ROOT)
    for rec in usage.values():
        if not isinstance(rec, dict):
            continue
        total_in_out += int(rec.get("in") or 0) + int(rec.get("out") or 0)
        if prices:
            rec_cost = pricing.record_cost(rec, prices)
            if rec_cost is not None:
                cost += rec_cost
                has_cost = True
    bstate = d.get("budget_state") or {}
    lane = state.find_lane(d, lane_id) if lane_id != "LEAD" else None
    if lane is None:
        lane = state.find_lane(d, "A")
    for kind, limit, value in (
        ("tokens", budget, total_in_out),
        ("cost", budget_cost, cost if has_cost else None),
    ):
        if limit is None or value is None:
            continue
        level = "hard" if value >= limit else ("warn" if value >= 0.8 * limit else None)
        if level is None:
            continue
        prev = bstate.get(kind)
        if prev == level or (prev == "hard" and level == "warn"):
            continue  # already at or above this level (warn→hard is monotonic)
        bstate[kind] = level
        d["budget_state"] = bstate
        if lane is None:
            continue
        pct = round(100 * value / limit) if limit else 0
        if kind == "tokens":
            text = f"budget {level}: {pct}% of {limit} tokens"
        else:
            text = f"budget {level}: {pct}% of {limit:g} cost"
        lane.setdefault("history", []).append({
            "at": now, "t": ts_str, "kind": "budget",
            "state": lane["state"], "text": text,
        })


def budget_fields(opts, doc):
    """Validate --budget/--budget-cost and store them on the doc only when supplied."""
    if opts.get("budget") is not None:
        try:
            n = int(opts["budget"])
        except (TypeError, ValueError):
            state.die(f"--budget needs a non-negative integer, got {opts['budget']!r}")
        if n < 0:
            state.die(f"--budget must be >= 0, got {n}")
        doc["budget"] = n
    if opts.get("budget_cost") is not None:
        try:
            x = float(opts["budget_cost"])
        except (TypeError, ValueError):
            state.die(f"--budget-cost needs a positive number, got {opts['budget_cost']!r}")
        if not x > 0:
            state.die(f"--budget-cost must be positive, got {x}")
        doc["budget_cost"] = x


def budget_lines(d):
    """`board show` budget summary lines (empty when no budget is set)."""
    lines = []
    budget = d.get("budget")
    if isinstance(budget, (int, float)) and not isinstance(budget, bool) and budget > 0:
        used = sum(
            int(rec.get("in") or 0) + int(rec.get("out") or 0)
            for rec in (d.get("usage") or {}).values()
            if isinstance(rec, dict)
        )
        lines.append(f"  budget: {budget} tok ({round(100 * used / budget)}% used)")
    budget_cost = d.get("budget_cost")
    if isinstance(budget_cost, (int, float)) and not isinstance(budget_cost, bool) and budget_cost > 0:
        lines.append(f"  budget: {budget_cost:g} cost")
    return lines


def cmd_pulse(a):
    """Session-locked child heartbeat/progress update (never alters canonical state)."""
    batch_opt = ""
    lane_opt = ""
    session_opt = ""
    model_opt = ""
    tok = {}
    parts = []
    i = 0
    while i < len(a):
        if a[i] == "--batch" and i + 1 < len(a):
            batch_opt = a[i + 1]
            i += 2
        elif a[i] == "--lane" and i + 1 < len(a):
            lane_opt = a[i + 1]
            i += 2
        elif a[i] == "--session" and i + 1 < len(a):
            session_opt = a[i + 1]
            i += 2
        elif a[i] == "--model" and i + 1 < len(a):
            model_opt = a[i + 1]
            i += 2
        elif a[i] in ("--tokens-in", "--tokens-out", "--tokens-cache", "--tokens-reasoning") and i + 1 < len(a):
            tok[a[i][len("--tokens-"):]] = _parse_nonneg_int(a[i], a[i + 1])
            i += 2
        elif a[i].startswith("--"):
            state.die(
                f"unknown pulse flag {a[i]!r}; use [--batch B] [--lane L] [--session S] "
                "[--model M] [--tokens-in N --tokens-out N] \"<activity>\""
            )
        else:
            parts.append(a[i])
            i += 1

    text = " ".join(" ".join(parts).split())[:160]
    if not text:
        state.die("pulse needs a non-empty activity message")

    env_sid = state.session_id()
    if env_sid and session_opt and session_opt != env_sid:
        state.die(f"pulse rejected: --session {session_opt!r} does not match caller session {env_sid!r}")
    sid = env_sid or session_opt
    if not sid:
        state.die("pulse requires a session id (set AGENT_BOARD_SESSION_ID / harness env, or pass --session from an external hook)")

    state.lock()
    if batch_opt:
        p, d = state.load(batch_opt)
        if d.get("done"):
            state.die(f"pulse rejected: batch {batch_opt!r} is already done")
        if lane_opt:
            lane = state.lane_or_die(d, lane_opt)
        else:
            matches = [l for l in d.get("lanes") or [] if l.get("session") == sid]
            if not matches:
                state.die(f"pulse rejected: session {sid!r} does not own any lane in {batch_opt!r}")
            if len(matches) > 1:
                state.die(f"pulse rejected: session {sid!r} matches multiple lanes in {batch_opt!r}; pass --lane")
            lane = matches[0]
        batch = batch_opt
    else:
        hits = []
        for bid, doc in state.iter_batches():
            if doc.get("done"):
                continue
            for l in doc.get("lanes") or []:
                if l.get("session") == sid and (not lane_opt or l.get("id") == lane_opt):
                    hits.append((bid, l["id"]))
        if not hits:
            state.die(f"pulse rejected: no active lane owned by session {sid!r}")
        if len(hits) > 1:
            desc = ", ".join(f"{b}/{l}" for b, l in hits)
            state.die(f"pulse rejected: session {sid!r} matches multiple active lanes ({desc}); pass --batch and --lane")
        batch, lid = hits[0]
        p, d = state.load(batch)
        lane = state.lane_or_die(d, lid)

    owner = lane.get("session") or ""
    if owner != sid:
        state.die(f"pulse rejected: session {sid!r} does not own lane {lane['id']!r} in {batch!r} (owner: {owner or 'none'})")
    if lane.get("state") in state.TERMINAL_STATES:
        state.die(f"pulse rejected: lane {lane['id']!r} in {batch!r} is in terminal state {lane['state']!r}")

    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    lane["activity"] = text
    lane["heartbeat_at"] = now

    hist = lane.setdefault("history", [])
    if hist and hist[-1].get("kind") == "pulse" and hist[-1].get("text") == text:
        hist[-1]["at"] = now
        hist[-1]["t"] = ts_str
    else:
        hist.append({"at": now, "t": ts_str, "kind": "pulse", "state": lane["state"], "text": text})
        # Cap stored pulse entries per lane while preserving all non-pulse events
        pulse_indices = [idx for idx, ev in enumerate(hist) if ev.get("kind") == "pulse"]
        if len(pulse_indices) > state.MAX_PULSE_HISTORY:
            drop = set(pulse_indices[:-state.MAX_PULSE_HISTORY])
            lane["history"] = [ev for idx, ev in enumerate(hist) if idx not in drop]

    if tok or model_opt:
        _record_usage(
            d, sid, lane["id"], now,
            tok.get("in", 0), tok.get("out", 0),
            tok.get("cache", 0), tok.get("reasoning", 0),
            model=model_opt or None,
        )
    _check_budget(d, lane["id"], now, ts_str)
    state.save(p, d)
    print(f"pulse {batch}/{lane['id']}: {text}")


def cmd_usage(a):
    """Record session-keyed token usage for a batch/lane (harness-agnostic primitive)."""
    batch_opt = ""
    lane_opt = ""
    session_opt = ""
    model_opt = ""
    tok = {}
    i = 0
    while i < len(a):
        if a[i] == "--batch" and i + 1 < len(a):
            batch_opt = a[i + 1]
            i += 2
        elif a[i] == "--lane" and i + 1 < len(a):
            lane_opt = a[i + 1]
            i += 2
        elif a[i] == "--session" and i + 1 < len(a):
            session_opt = a[i + 1]
            i += 2
        elif a[i] == "--model" and i + 1 < len(a):
            model_opt = a[i + 1]
            i += 2
        elif a[i] in ("--in", "--out", "--cache", "--reasoning",
                      "--peak-ctx", "--cache-drops", "--cold-in", "--steps") and i + 1 < len(a):
            tok[a[i][2:].replace("-", "_")] = _parse_nonneg_int(a[i], a[i + 1])
            i += 2
        else:
            state.die(
                f"unknown usage argument {a[i]!r}; use [--batch B] [--lane L] [--session S] "
                "[--model M] --in N --out N [--cache N] [--reasoning N] [--peak-ctx N] "
                "[--cache-drops N] [--cold-in N] [--steps N]"
            )

    if "in" not in tok or "out" not in tok:
        state.die("usage needs both --in N and --out N")

    env_sid = state.session_id()
    if env_sid and session_opt and session_opt != env_sid:
        state.die(f"usage rejected: --session {session_opt!r} does not match caller session {env_sid!r}")
    sid = env_sid or session_opt
    if not sid:
        state.die("usage requires a session id (set AGENT_BOARD_SESSION_ID / harness env, or pass --session from an adapter)")

    state.lock()
    if batch_opt:
        p, d = state.load(batch_opt)
        batch = batch_opt
        smap = state._batch_session_lanes(batch, d)
        if sid not in smap:
            state.die(f"usage rejected: session {sid!r} does not belong to batch {batch!r}")
        resolved_lane = lane_opt or smap[sid]
    else:
        hits = []
        for bid, doc in state.iter_batches():
            smap = state._batch_session_lanes(bid, doc)
            if sid in smap:
                hits.append((bid, lane_opt or smap[sid]))
        if not hits:
            state.die(f"usage rejected: session {sid!r} does not belong to any known batch")
        if len(hits) > 1:
            # Prefer live batch if uniquely live; otherwise require --batch
            live_hits = [(b, l) for b, l in hits if state.is_live_batch(state.load(b)[1])]
            if len(live_hits) == 1:
                hits = live_hits
            else:
                state.die(f"usage rejected: session {sid!r} belongs to multiple batches ({', '.join(b for b, _ in hits)}); pass --batch")
        batch, resolved_lane = hits[0]
        p, d = state.load(batch)

    if resolved_lane != "LEAD":
        state.lane_or_die(d, resolved_lane)

    now = int(time.time() * 1000)
    ts_str = time.strftime("%H:%M:%S")
    changed = _record_usage(
        d, sid, resolved_lane, now,
        tok["in"], tok["out"], tok.get("cache", 0), tok.get("reasoning", 0),
        peak_ctx=tok.get("peak_ctx"),
        cache_drops=tok.get("cache_drops"),
        cold_in=tok.get("cold_in"),
        steps=tok.get("steps"),
        model=model_opt or None,
    )
    _check_budget(d, resolved_lane, now, ts_str)
    if changed:
        # Preserve batch ts if already done so final usage sync doesn't resurrect stale/done age
        if d.get("done"):
            tmp = p.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False) + "\n")
            tmp.replace(p)
            state.rebuild_index()
        else:
            state.save(p, d)
    print(f"usage {batch}/{resolved_lane} ({sid}): in={tok['in']} out={tok['out']}")
