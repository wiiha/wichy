"""Helpers for marking and copying compaction summary entries."""

from typing import Any, Dict, List, Optional

from wichy.constants import ROLE_TOOL

COMPACTION_SUMMARY_MARKER: str = "_is_compaction_summary"


def is_marker(entry: Dict[str, Any]) -> bool:
    return bool(entry.get(COMPACTION_SUMMARY_MARKER))


def copy_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    copied = dict(entry)
    if "tool_calls" in copied and isinstance(copied["tool_calls"], list):
        copied["tool_calls"] = list(copied["tool_calls"])
    if isinstance(copied.get("content"), list):
        copied["content"] = list(copied["content"])
    copied.pop("_tick", None)
    return copied


def _value_equals(a: Dict[str, Any], b: Optional[Dict[str, Any]]) -> bool:
    if b is None:
        return False
    return (
        a.get("role") == b.get("role")
        and a.get("content") == b.get("content")
        and a.get("reasoning") == b.get("reasoning")
    )


def select_keep_tail_tail(
    raw: List[Dict[str, Any]],
    count: int,
    in_flight_reply: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    def is_excluded(e: Dict[str, Any]) -> bool:
        return is_marker(e) or _value_equals(e, in_flight_reply)

    candidates = [i for i in range(1, len(raw)) if not is_excluded(raw[i])]
    if not candidates:
        return []
    chosen: List[int] = []
    i = candidates[-1]  # walk newest -> oldest
    while i >= 1 and len(chosen) < count:
        e = raw[i]
        if is_excluded(e):
            i -= 1
            continue
        chosen.append(i)
        i -= 1
    # tool-pair repair: join key is tool_call_id <-> tool_calls[*].id
    # Appending a parent can itself require a further pass (the parent's own
    # tool_calls must pull in its results), so iterate to a fixpoint. Orphan
    # drops are sticky: `dropped` prevents a later pass from re-adding them.
    chosen_set: set[int] = set(chosen)
    dropped: set[int] = set()
    for _ in range(5):
        changed = False
        for j in sorted(chosen_set):
            entry = raw[j]
            if entry.get("role") == ROLE_TOOL:
                parent_idx = None
                for k in range(1, len(raw)):
                    calls = raw[k].get("tool_calls") or []
                    for tc in calls:
                        if tc.get("id") == entry.get("tool_call_id"):
                            parent_idx = k
                            break
                    if parent_idx is not None:
                        break
                if parent_idx is None:
                    chosen_set.discard(j)  # cut-created orphan: drop
                    dropped.add(j)
                    changed = True
                elif parent_idx not in chosen_set:
                    chosen_set.add(parent_idx)  # extend past count, never < 1
                    changed = True
            elif entry.get("tool_calls"):
                for tc in entry["tool_calls"]:
                    for m in range(1, len(raw)):
                        if (
                            raw[m].get("tool_call_id") == tc.get("id")
                            and m not in chosen_set
                            and m not in dropped
                        ):
                            chosen_set.add(m)
                            changed = True
        if not changed:
            break
    return [copy_entry(raw[j]) for j in sorted(chosen_set)]
