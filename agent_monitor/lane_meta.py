"""Optional lane planning/ownership metadata (EX-IDEA-012).

Dependency-free on purpose: `state` imports this module for the `batches.json`
rollup and cannot import `commands`, so the field knowledge lives here.
Validation failures raise ValueError; the CLI layer converts them to `board:`
errors (exit 2).
"""

META_FIELDS = ("priority", "estimate", "tags", "owner", "merge_status")
PRIORITIES = ("p0", "p1", "p2", "p3")
MERGE_STATUSES = ("pending", "verified", "merged")


def coerce(key, raw):
    """Normalise one metadata value (case-insensitive, stored lowercase).

    An empty/whitespace value clears the field: `[]` for `tags`, `""` otherwise.
    Unknown enum values raise ValueError.
    """
    val = str(raw).strip().lower()
    if key == "tags":
        if not val:
            return []
        tags = []
        for chunk in val.split(","):
            tag = chunk.strip()
            if tag and tag not in tags:
                tags.append(tag)
        return tags
    if key in ("priority", "merge_status"):
        valid = PRIORITIES if key == "priority" else MERGE_STATUSES
        if not val:
            return ""
        if val not in valid:
            raise ValueError(f"unknown {key} {raw!r}; use {' '.join(valid)}")
        return val
    return val


def apply(target, opts):
    """Apply the metadata flags present in `opts` to one lane or a list of lanes."""
    for key in META_FIELDS:
        if key not in opts:
            continue
        value = coerce(key, opts[key])
        if isinstance(target, list):
            for lane in target:
                lane[key] = list(value) if isinstance(value, list) else value
        else:
            target[key] = value
    return target


def row_meta(lanes):
    """`batches.json` rollup for `row.update()`; {} when no lane carries metadata."""
    priorities, tags, owners, merge_status = set(), set(), set(), {}
    for lane in lanes or []:
        if not isinstance(lane, dict):
            continue
        if lane.get("priority"):
            priorities.add(lane["priority"])
        if lane.get("owner"):
            owners.add(lane["owner"])
        lane_tags = lane.get("tags")
        if isinstance(lane_tags, list):
            tags.update(tag for tag in lane_tags if tag)
        status = lane.get("merge_status")
        if status:
            merge_status[status] = merge_status.get(status, 0) + 1
    meta = {}
    if priorities:
        meta["priorities"] = sorted(priorities)
    if tags:
        meta["tags"] = sorted(tags)
    if owners:
        meta["owners"] = sorted(owners)
    if merge_status:
        meta["merge_status"] = merge_status
    return {"meta": meta} if meta else {}
