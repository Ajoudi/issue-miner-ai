"""Accumulating storage — one JSON file per repo under data/.

The site grows over time. On each run we skip issues we've already processed
unless the issue changed (new updated_at) or is older than reprocess_after_days.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _path(repo: str) -> Path:
    return DATA_DIR / (repo.replace("/", "__") + ".json")


def load(repo: str) -> dict[str, Any]:
    p = _path(repo)
    if p.exists():
        return json.loads(p.read_text())
    return {"repo": repo, "generated_at": None, "issues": {}}


def needs_processing(store: dict[str, Any], issue: dict[str, Any], reprocess_after_days: int) -> bool:
    existing = store["issues"].get(str(issue["number"]))
    if not existing:
        return True
    # Issue changed since last time?
    if existing.get("updated_at") != issue.get("updated_at"):
        return True
    # Periodic refresh of stale blueprints.
    processed = existing.get("processed_at")
    if not processed:
        return True
    dt = datetime.fromisoformat(processed.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - dt).days >= reprocess_after_days


def upsert(store: dict[str, Any], blueprint: dict[str, Any]) -> None:
    """Write a blueprint, preserving when we FIRST saw the issue.

    `processed_at` moves every time we re-analyze (every `reprocess_after_days`),
    so it answers "how fresh is this analysis?" — not "when did this appear on
    the site?". `first_seen` is set once and never overwritten, so a routine
    refresh can't masquerade as a new find. Legacy records predating this field
    inherit their existing `processed_at`, which is the closest truth we have.
    """
    existing = store["issues"].get(str(blueprint["number"])) or {}
    now = datetime.now(timezone.utc).isoformat()
    blueprint = {
        **blueprint,
        "first_seen": existing.get("first_seen") or existing.get("processed_at") or now,
        "processed_at": now,
    }
    store["issues"][str(blueprint["number"])] = blueprint


def prune_resolved(store: dict[str, Any], repo: str, check_state) -> int:
    """Mark stored issues that are no longer open as resolved (hidden from the
    site, never re-analyzed). `check_state(repo, number) -> 'open'|'closed'|None`.
    Returns the count newly marked resolved."""
    newly = 0
    for num, rec in store["issues"].items():
        if rec.get("resolved"):
            continue
        if check_state(repo, int(num)) == "closed":
            rec["resolved"] = True
            rec["resolved_at"] = datetime.now(timezone.utc).isoformat()
            newly += 1
    return newly


# --------------------------------------------------------------------------- #
# Triage verdict cache
#
# Every triaged issue's verdict is remembered — crucially the REJECTED ones,
# which previously weren't stored anywhere and so were re-sent to Gemini every
# single day (~80% of all calls). A cached verdict is reused while the issue is
# unchanged upstream (same updated_at) and the verdict is younger than
# `max_age_days`; any upstream activity invalidates it automatically.
# Lives under store["triage"], separate from store["issues"], so the site
# generator (which only reads "issues") is unaffected.
# --------------------------------------------------------------------------- #
def _age_days(iso: str | None) -> float:
    if not iso:
        return float("inf")
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0


def cached_triage(store: dict[str, Any], issue: dict[str, Any], max_age_days: int) -> dict[str, Any] | None:
    entry = store.get("triage", {}).get(str(issue["number"]))
    if not entry or entry.get("updated_at") != issue.get("updated_at"):
        return None
    if _age_days(entry.get("triaged_at")) >= max_age_days:
        return None
    return entry["verdict"]


def remember_triage(store: dict[str, Any], issue: dict[str, Any], verdict: dict[str, Any]) -> None:
    store.setdefault("triage", {})[str(issue["number"])] = {
        "updated_at": issue.get("updated_at"),
        "triaged_at": datetime.now(timezone.utc).isoformat(),
        "verdict": verdict,
    }


def expire_triage(store: dict[str, Any], max_age_days: int) -> int:
    """Drop verdicts too old to be reused, so the cache can't grow forever."""
    cache = store.get("triage", {})
    old = [k for k, v in cache.items() if _age_days(v.get("triaged_at")) >= max_age_days]
    for k in old:
        del cache[k]
    return len(old)


def save(store: dict[str, Any]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    store["generated_at"] = datetime.now(timezone.utc).isoformat()
    _path(store["repo"]).write_text(json.dumps(store, indent=2, ensure_ascii=False))


def load_all() -> list[dict[str, Any]]:
    """All stored blueprints across every repo, for the site generator."""
    out: list[dict[str, Any]] = []
    for f in sorted(DATA_DIR.glob("*.json")):
        data = json.loads(f.read_text())
        out.extend(data.get("issues", {}).values())
    return out
