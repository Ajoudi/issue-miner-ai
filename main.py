"""IssueMiner AI — pipeline entry point.

  fetch (L1) -> rank by need (L2) -> triage/feasibility gate (L3a) -> blueprint (L3b)
  -> accumulate to data/*.json -> generate public/index.html

Run locally:
  python main.py                 # full run (needs GEMINI_API_KEY)
  python main.py --no-ai         # fetch + rank only, prints the shortlist (no key needed)
  python main.py --site-only     # just regenerate the site from existing data/
"""
from __future__ import annotations

import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

from src import ai_engine, fetchers, generator, scoring, store
from src.ai_engine import GeminiConfigError, QuotaExceeded

CONFIG_PATH = Path(__file__).resolve().parent / "config.yml"


def load_config() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text())


def _updated_after(repo_cfg: dict, s: dict) -> str | None:
    """YYYY-MM-DD cutoff for last activity (per-repo override, else global)."""
    days = repo_cfg.get("max_inactive_days", s.get("max_inactive_days"))
    if not days:
        return None
    return (datetime.now(timezone.utc) - timedelta(days=int(days))).strftime("%Y-%m-%d")


class Budget:
    """Global per-run call caps — quota can't be blown even if config is wrong —
    plus a wall-clock deadline for AI work, so a slow/overloaded model can't run
    the job into the workflow's timeout-minutes and lose the whole run's data."""

    def __init__(self, max_triage: int, max_blueprint: int, max_ai_minutes: float):
        self.triage_left = max_triage
        self.blueprint_left = max_blueprint
        self.deadline = time.monotonic() + max_ai_minutes * 60

    def out_of_time(self) -> bool:
        return time.monotonic() >= self.deadline


def _process_repo(repo_cfg: dict, s: dict, exclude: list[str], budget: Budget) -> None:
    repo = repo_cfg["name"]
    print(f"\n=== {repo} ===")

    candidates = fetchers.fetch_candidates(
        repo_cfg, s["candidate_pool_size"], _updated_after(repo_cfg, s)
    )
    shortlist = scoring.rank(candidates, exclude, s["triage_pool_size"])
    print(f"  ranked {len(shortlist)}/{len(candidates)} candidates by need")

    st = store.load(repo)

    # Prune issues that have since been closed/fixed (no Gemini cost).
    if s.get("prune_closed_issues"):
        newly = store.prune_resolved(st, repo, fetchers.state_checker(repo_cfg))
        if newly:
            print(f"  pruned {newly} resolved issue(s)")

    try:
        _mine(repo_cfg, repo, st, shortlist, s, budget)
    finally:
        # Always persist — a quota stop mid-repo must not discard blueprints
        # already written for this repo in this run.
        store.save(st)


def _mine(repo_cfg: dict, repo: str, st: dict, shortlist: list[dict], s: dict, budget: Budget) -> None:
    cache_days = s.get("triage_cache_days", 30)
    store.expire_triage(st, cache_days)

    feasible: list[tuple[dict, dict]] = []  # (issue, triage) awaiting blueprint
    to_triage: list[dict] = []
    skipped = cached = 0

    # Tier 1a: sort the shortlist into "already handled", "verdict cached", and
    # "needs a fresh triage" — no Gemini calls yet.
    for issue in shortlist:
        if not store.needs_processing(st, issue, s["reprocess_after_days"]):
            skipped += 1                       # has a fresh blueprint already
            continue
        tri = store.cached_triage(st, issue, cache_days)
        if tri is not None:
            cached += 1                        # unchanged since last verdict: free
            if ai_engine.is_feasible(tri):
                feasible.append((issue, tri))  # e.g. its blueprint failed last time
            continue
        to_triage.append(issue)

    # Tier 1b: one batched Gemini call for everything that needs a fresh verdict.
    if to_triage and budget.out_of_time():
        print("  [budget] time limit reached — skipping triage")
        to_triage = []
    take = to_triage[: max(budget.triage_left, 0)]
    if len(take) < len(to_triage):
        print(f"  [budget] triage cap reached — {len(to_triage) - len(take)} issue(s) left for next run")
    if take:
        budget.triage_left -= len(take)
        verdicts = ai_engine.triage_many(take, repo, s["triage_model"], s["triage_body_char_limit"])
        for issue in take:
            tri = verdicts.get(issue["number"])
            if not tri:
                continue
            store.remember_triage(st, issue, tri)
            verdict = "✓feasible" if ai_engine.is_feasible(tri) else "✗gated"
            print(f"    triage #{issue['number']}: {tri['feasibility']} {verdict} — {tri['feasibility_reason'][:60]}")
            if ai_engine.is_feasible(tri):
                feasible.append((issue, tri))

    # Highest need first, capped — same contract as before.
    feasible.sort(key=lambda p: p[0].get("_score", 0), reverse=True)
    feasible = feasible[: s["blueprint_top_n"]]
    print(f"  triage: {len(take)} fresh, {cached} cached, {skipped} already blueprinted")

    # Tier 2: full blueprint for feasible survivors (already highest-need first).
    processed = 0
    for issue, tri in feasible:
        if budget.blueprint_left <= 0 or budget.out_of_time():
            print("  [budget] blueprint cap or time limit reached")
            break
        budget.blueprint_left -= 1
        comments = fetchers.fetch_comments(repo_cfg, issue["number"], s["max_comments_per_issue"])
        bp = ai_engine.blueprint(
            issue, repo, comments, s["blueprint_model"], s["issue_body_char_limit"],
            fallback_model=s.get("blueprint_fallback_model", s["triage_model"]),
        )
        if not bp:
            continue
        store.upsert(st, ai_engine.build_record(issue, repo, tri, bp))
        processed += 1
        print(f"    ✓ blueprint #{issue['number']} ({tri['estimated_effort']}, {bp['blueprint_model']})")

    print(f"  feasible {len(feasible)}, blueprinted {processed}")


def run(no_ai: bool = False) -> int:
    """Returns a process exit code: non-zero when Gemini is misconfigured or
    every AI call failed, so CI goes red instead of committing a no-op."""
    cfg = load_config()
    s = cfg["settings"]
    exclude = cfg.get("exclude_labels", [])

    if no_ai:
        for repo_cfg in cfg["repos"]:
            repo = repo_cfg["name"]
            print(f"\n=== {repo} ===")
            candidates = fetchers.fetch_candidates(
                repo_cfg, s["candidate_pool_size"], _updated_after(repo_cfg, s)
            )
            for i in scoring.rank(candidates, exclude, s["triage_pool_size"]):
                print(f"    [{i['_score']:>5}] #{i['number']} {i['title'][:70]}")
        return 0

    budget = Budget(
        s["max_triage_calls_per_run"], s["max_blueprint_calls_per_run"], s.get("max_ai_minutes", 40)
    )
    exit_code = 0
    # Rotate the starting repo daily: when the quota stop hits, it should cut off
    # a different repo each day, not always the last ones in config.yml.
    repos = cfg["repos"]
    k = date.today().toordinal() % len(repos) if repos else 0
    repos = repos[k:] + repos[:k]
    print(f"repo order today: {', '.join(r['name'] for r in repos)}")
    for repo_cfg in repos:
        try:
            _process_repo(repo_cfg, s, exclude, budget)
        except QuotaExceeded as e:
            print(f"\n[quota] Gemini quota reached — stopping cleanly, resuming next run.\n  {str(e)[:160]}")
            break
        except GeminiConfigError as e:
            print(f"\n[fatal] Gemini is misconfigured — aborting run.\n  {e}")
            exit_code = 1
            break
        except requests.RequestException as e:
            # One forge being slow/down must not cost every repo after it.
            # Data already gathered for this repo was saved by _process_repo.
            print(f"\n[warn] {repo_cfg['name']}: network error after retries — skipping repo this run.\n  {str(e)[:200]}")

    print()
    for stage, st in ai_engine.STATS.items():
        print(f"[ai] {stage}: ok={st['ok']} failed={st['failed']}")
        if st["failed"] and not st["ok"]:
            print(f"[fatal] every {stage} call failed this run — check the [ai] lines above.")
            exit_code = 1

    out = generator.generate(store.load_all())
    print(f"\nSite written to {out}")
    return exit_code


if __name__ == "__main__":
    if "--site-only" in sys.argv:
        print(f"Site written to {generator.generate(store.load_all())}")
    else:
        sys.exit(run(no_ai="--no-ai" in sys.argv))
