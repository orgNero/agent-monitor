"""Status/index doc sanitizing: coerce wrong-typed fields rollups dereference."""
import json


def _scalar_ts(value): return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0
def _sanitize_status_doc(doc):
    """Coerce wrong-typed fields rollups dereference; `None` when not a status doc."""
    if not isinstance(doc, dict): return None
    raw = doc.get("lanes") if isinstance(doc.get("lanes"), list) else []
    doc["lanes"] = lanes = [lane for lane in raw if isinstance(lane, dict)]
    str_keys = ("batch", "kind", "title", "updated", "repo", "base")
    lane_str_keys = ("id", "state", "session", "items", "note", "evidence", "owner", "priority", "merge_status")
    for obj, keys, required in ((doc, str_keys, ("batch",)), *((l, lane_str_keys, ("id",)) for l in lanes)):
        obj.update({key: "" for key in (*keys, *required)
                    if (key in required or key in obj) and not isinstance(obj.get(key), str)})
    if "ts" in doc: doc["ts"] = _scalar_ts(doc["ts"])
    for lane in lanes:
        lane.update({key: _scalar_ts(lane[key]) for key in ("at", "heartbeat_at") if key in lane})
        hist = lane["history"] if isinstance(lane.get("history"), list) else []
        if "history" in lane: lane["history"] = [ev for ev in hist if isinstance(ev, dict)]
    return doc
def _read_status_doc(path):
    """Parse + sanitize one status/index doc; `None` when unreadable or unparsable."""
    try: return _sanitize_status_doc(json.loads(path.read_text()))
    except (OSError, ValueError, RecursionError): return None
