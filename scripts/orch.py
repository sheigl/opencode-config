#!/usr/bin/env python3
"""Deterministic state & recovery-budget manager for OpenCode Orchestrator.

Manages:
  .opencode/state.json     - tiny overwritten source of truth for the active run
  .opencode/history.jsonl  - append-only 1-line audit log (never needed in normal prompts)

Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ATTEMPTS_PER_ROUND = 2
MAX_REPLAN_PASSES = 2
MAX_INFRA_RETRIES = 1

BLOCKER_CATEGORIES = {
    "NEEDS_SPLIT",
    "NEEDS_INPUT",
    "NEEDS_ACCESS",
    "INFRASTRUCTURE",
    "NEEDS_VERIFICATION",
    "NEEDS_REPLAN",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def state_paths(project_dir: Path) -> tuple[Path, Path]:
    base = project_dir / ".opencode"
    return base / "state.json", base / "history.jsonl"


def load_state(project_dir: Path) -> dict[str, Any]:
    sp, _ = state_paths(project_dir)
    if not sp.exists():
        print(f"ERROR: {sp} does not exist. Run `orch.py init` first.", file=sys.stderr)
        sys.exit(2)
    return json.loads(sp.read_text(encoding="utf-8"))


def save_state(project_dir: Path, state: dict[str, Any], event: dict[str, Any] | None = None) -> None:
    sp, hp = state_paths(project_dir)
    sp.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = now_iso()
    tmp = sp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, sp)
    if event is not None:
        rec = {"ts": state["updated_at"], **event}
        with hp.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def parse_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [x.strip() for x in val.split(",") if x.strip()]


def git_summary(project_dir: Path) -> tuple[list[str], list[str]]:
    if not (project_dir / ".git").exists():
        return [], []

    def run_git(args: list[str]) -> list[str]:
        try:
            r = subprocess.run(
                ["git", "-C", str(project_dir), *args],
                capture_output=True, text=True, timeout=3,
            )
            if r.returncode == 0:
                return [ln for ln in r.stdout.splitlines() if ln.strip()]
        except Exception:
            pass
        return []

    return run_git(["status", "-s"]), run_git(["log", "--oneline", "-3"])


def ready_stories(state: dict[str, Any]) -> list[str]:
    stories = state.get("stories", {})
    passed = {sid for sid, s in stories.items() if s.get("status") == "passed"}
    ready = []
    for sid, s in stories.items():
        if s.get("status") in ("passed", "skipped"):
            continue
        deps = s.get("depends", [])
        if all(d in passed for d in deps):
            ready.append(sid)
    return ready


def ensure_story(state: dict[str, Any], sid: str) -> dict[str, Any]:
    stories = state.setdefault("stories", {})
    if sid not in stories:
        stories[sid] = {
            "title": "",
            "file": f".opencode/stories/{sid}.md",
            "depends": [],
            "status": "pending",
            "round": 1,
            "round_attempts": 0,
            "total_attempts": 0,
            "attempt_counted": False,
        }
    return stories[sid]


def cmd_init(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    sp, _ = state_paths(pdir)
    if sp.exists() and not args.force:
        print(f"State already exists at {sp}. Use `orch.py status` or pass --force.", file=sys.stderr)
        sys.exit(1)

    stories: dict[str, Any] = {}
    for sid in parse_csv(args.stories):
        stories[sid] = {
            "title": "",
            "file": f".opencode/stories/{sid}.md",
            "depends": [],
            "status": "pending",
            "round": 1,
            "round_attempts": 0,
            "total_attempts": 0,
            "attempt_counted": False,
        }

    state: dict[str, Any] = {
        "schema": 1,
        "project_dir": str(pdir),
        "plan": args.plan or ".opencode/plan.md",
        "approval": {
            "status": "pending",
            "revision": None,
            "evidence": None,
        },
        "agents": {
            "implementer": args.implementer or "implement_session",
            "reviewer": args.reviewer or "quality_session",
        },
        "stage": "planning",
        "active_story": None,
        "replan_passes_used": 0,
        "infra_retries": {},
        "open_findings": [],
        "blocker": None,
        "stories": stories,
        "next_action": "Finalize plan and request user approval",
        "created_at": now_iso(),
    }
    save_state(pdir, state, {"event": "init", "plan": state["plan"]})
    print(f"Initialized {sp}")
    cmd_status(args)


def cmd_add_story(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    state = load_state(pdir)
    s = ensure_story(state, args.story_id)
    if args.title is not None:
        s["title"] = args.title
    if args.file is not None:
        s["file"] = args.file
    if args.depends is not None:
        s["depends"] = parse_csv(args.depends)
    if args.status is not None:
        s["status"] = args.status
    save_state(pdir, state, {"event": "add-story", "story": args.story_id, "depends": s["depends"]})
    print(f"Story {args.story_id}: status={s['status']} depends={s['depends']} file={s['file']}")


def cmd_approve(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    state = load_state(pdir)
    state["approval"] = {
        "status": "approved",
        "revision": args.rev,
        "evidence": args.evidence,
        "approved_at": now_iso(),
    }
    ready = ready_stories(state)
    state["stage"] = "implementing" if ready else "planning"
    state["next_action"] = (
        f"Dispatch {ready[0]} to {state['agents']['implementer']}"
        if ready
        else "Add stories with `orch.py add-story` then dispatch first ready story"
    )
    save_state(pdir, state, {"event": "approve", "rev": args.rev, "evidence": args.evidence})
    print(f"APPROVED rev={args.rev} | NEXT: {state['next_action']}")


def cmd_agents(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    state = load_state(pdir)
    if args.implementer:
        state["agents"]["implementer"] = args.implementer
    if args.reviewer:
        state["agents"]["reviewer"] = args.reviewer
    save_state(pdir, state, {"event": "agents", **state["agents"]})
    print(f"Agents: implementer={state['agents']['implementer']} reviewer={state['agents']['reviewer']}")


def cmd_record(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    state = load_state(pdir)
    sid = args.story_id
    s = ensure_story(state, sid)
    impl = state["agents"]["implementer"]
    rev = state["agents"]["reviewer"]

    if args.child:
        s["last_child"] = args.child
    if args.note:
        s["last_note"] = args.note

    open_f: list[dict[str, str]] = state.setdefault("open_findings", [])
    resolved_ids = set(parse_csv(args.resolved))
    if resolved_ids:
        open_f[:] = [f for f in open_f if f.get("id") not in resolved_ids]
    for fid in parse_csv(args.findings):
        if not any(f.get("id") == fid for f in open_f):
            open_f.append({"id": fid, "story": sid})

    res = args.result
    action = ""

    if res == "complete":
        s["status"] = "awaiting-quality"
        s["attempt_counted"] = False
        state["active_story"] = sid
        state["stage"] = "awaiting-quality"
        state["blocker"] = None
        action = f"Dispatch fresh {rev} (initial or re-review) for {sid}"

    elif res == "pass":
        s["status"] = "passed"
        s["attempt_counted"] = False
        open_f[:] = [f for f in open_f if f.get("story") != sid]
        state["blocker"] = None
        nxt = ready_stories(state)
        if nxt:
            state["active_story"] = nxt[0]
            state["stage"] = "implementing"
            action = f"Commit {sid} (if git repo), then dispatch {nxt[0]} to {impl}"
        else:
            state["active_story"] = None
            state["stage"] = "feature-verification"
            action = f"Commit {sid} (if git repo). All stories passed — run final verification or `orch.py finish`"

    elif res in ("needs-changes", "failed"):
        state["active_story"] = sid
        state["blocker"] = None
        should_count = (res == "failed" and not args.same_attempt) or (
            res == "needs-changes" and not s.get("attempt_counted", False)
        )
        if should_count:
            s["round_attempts"] = s.get("round_attempts", 0) + 1
            s["total_attempts"] = s.get("total_attempts", 0) + 1
            s["attempt_counted"] = (res == "needs-changes")
        ra = s["round_attempts"]
        rp = state.get("replan_passes_used", 0)

        if ra < MAX_ATTEMPTS_PER_ROUND:
            s["status"] = "needs-changes"
            state["stage"] = "implementing"
            fids = ",".join(f["id"] for f in open_f if f.get("story") == sid) or "see report"
            action = (
                f"Dispatch focused correction for {sid} to {impl} "
                f"(attempt {ra}/{MAX_ATTEMPTS_PER_ROUND} in round {s['round']}; findings: {fids})"
            )
        elif rp < MAX_REPLAN_PASSES:
            s["status"] = "needs-replan"
            state["stage"] = "planning"
            action = (
                f"REPLAN REQUIRED for {sid} (round {s['round']} exhausted {ra}/{MAX_ATTEMPTS_PER_ROUND}; "
                f"replan passes used: {rp}/{MAX_REPLAN_PASSES}). Update story/plan, then run `orch.py replan {sid} --note ...`"
            )
        else:
            s["status"] = "blocked"
            state["stage"] = "blocked"
            state["blocker"] = {
                "category": "BUDGET_EXHAUSTED",
                "story": sid,
                "note": args.note or f"Exhausted {ra} attempts and {rp}/{MAX_REPLAN_PASSES} replans",
            }
            action = f"STOP — recovery budget exhausted for {sid} ({rp}/{MAX_REPLAN_PASSES} replans used). Report blocker to user."

    elif res == "blocked":
        cat = (args.category or "").upper()
        if cat not in BLOCKER_CATEGORIES:
            print(f"ERROR: --result blocked requires --category in {sorted(BLOCKER_CATEGORIES)}", file=sys.stderr)
            sys.exit(2)
        state["active_story"] = sid
        if cat == "INFRASTRUCTURE":
            op = args.op or f"{sid}:dispatch"
            infra = state.setdefault("infra_retries", {})
            cnt = infra.get(op, 0) + 1
            infra[op] = cnt
            if cnt <= MAX_INFRA_RETRIES:
                s["status"] = "infra-retry"
                state["stage"] = "implementing"
                action = f"INFRASTRUCTURE retry {cnt}/{MAX_INFRA_RETRIES} allowed for `{op}` after checking partial state"
            else:
                s["status"] = "blocked"
                state["stage"] = "blocked"
                state["blocker"] = {"category": cat, "story": sid, "op": op, "note": args.note or ""}
                action = f"STOP — infrastructure retry limit ({MAX_INFRA_RETRIES}) reached for `{op}`. Report environmental blocker to user."
        elif cat == "NEEDS_SPLIT":
            s["status"] = "needs-split"
            state["stage"] = "planning"
            action = f"Split {sid} into smaller stories (`orch.py add-story`), preserving failure history. Does not burn code/replan budget."
        elif cat == "NEEDS_REPLAN":
            rp = state.get("replan_passes_used", 0)
            if rp < MAX_REPLAN_PASSES:
                s["status"] = "needs-replan"
                state["stage"] = "planning"
                action = f"REPLAN {sid} ({rp}/{MAX_REPLAN_PASSES} used), then run `orch.py replan {sid} --note ...`"
            else:
                s["status"] = "blocked"
                state["stage"] = "blocked"
                state["blocker"] = {"category": cat, "story": sid, "note": args.note or "No replan budget left"}
                action = f"STOP — NEEDS_REPLAN for {sid} but 0/{MAX_REPLAN_PASSES} replan passes remain. Report to user."
        elif cat == "NEEDS_VERIFICATION":
            s["status"] = "needs-verification"
            state["stage"] = "awaiting-quality"
            action = f"Obtain missing verification evidence for {sid} (small verification pass; does not burn code budget), or stop if inaccessible."
        else:
            s["status"] = "blocked"
            state["stage"] = "blocked"
            state["blocker"] = {"category": cat, "story": sid, "note": args.note or ""}
            action = f"STOP — {cat} for {sid}. Ask user for the missing input/access before dispatching again."

    state["next_action"] = action
    save_state(
        pdir,
        state,
        {
            "event": "record",
            "story": sid,
            "result": res,
            "category": args.category,
            "findings": parse_csv(args.findings),
            "resolved": parse_csv(args.resolved),
            "child": args.child,
            "note": args.note,
        },
    )
    print(f"[{sid}] {res.upper()} -> status={s['status']} (round {s['round']} attempts {s['round_attempts']}/{MAX_ATTEMPTS_PER_ROUND}, replans {state['replan_passes_used']}/{MAX_REPLAN_PASSES})")
    print(f"NEXT: {action}")


def cmd_replan(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    state = load_state(pdir)
    rp = state.get("replan_passes_used", 0)
    if rp >= MAX_REPLAN_PASSES:
        print(f"ERROR: Replan budget exhausted ({rp}/{MAX_REPLAN_PASSES}). Stop and report to user.", file=sys.stderr)
        sys.exit(2)
    s = ensure_story(state, args.story_id)
    state["replan_passes_used"] = rp + 1
    s["round"] = s.get("round", 1) + 1
    s["round_attempts"] = 0
    s["attempt_counted"] = False
    s["status"] = "pending"
    state["active_story"] = args.story_id
    state["stage"] = "implementing"
    state["blocker"] = None
    state["next_action"] = f"Dispatch replanned {args.story_id} (round {s['round']}) to {state['agents']['implementer']}"
    save_state(pdir, state, {"event": "replan", "story": args.story_id, "round": s["round"], "note": args.note})
    print(f"Replanned {args.story_id} -> round {s['round']} (replan passes used: {state['replan_passes_used']}/{MAX_REPLAN_PASSES})")
    print(f"NEXT: {state['next_action']}")


def cmd_finish(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    state = load_state(pdir)
    unpassed = [sid for sid, s in state.get("stories", {}).items() if s.get("status") not in ("passed", "skipped")]
    open_f = state.get("open_findings", [])
    if (unpassed or open_f) and not args.force:
        print(f"ERROR: Cannot finish — unpassed stories={unpassed}, open_findings={open_f}. Pass --force to override.", file=sys.stderr)
        sys.exit(2)
    state["stage"] = "complete"
    state["active_story"] = None
    state["blocker"] = None
    state["next_action"] = "Run complete"
    save_state(pdir, state, {"event": "finish", "note": args.note})
    print("Run marked COMPLETE.")


def cmd_status(args: argparse.Namespace) -> None:
    pdir = Path(args.dir).resolve()
    state = load_state(pdir)
    ap = state.get("approval", {})
    ag = state.get("agents", {})
    stories = state.get("stories", {})
    passed = [k for k, v in stories.items() if v.get("status") == "passed"]
    pending = [k for k, v in stories.items() if v.get("status") not in ("passed", "skipped")]
    ready = ready_stories(state)

    print(f"Plan: {state.get('plan')} | Approval: {ap.get('status')} (rev={ap.get('revision')})")
    print(f"Agents: impl={ag.get('implementer')} | rev={ag.get('reviewer')}")
    print(f"Stage: {state.get('stage')} | Active: {state.get('active_story')} | Replans: {state.get('replan_passes_used', 0)}/{MAX_REPLAN_PASSES}")
    print(f"Stories: {len(passed)}/{len(stories)} passed | Ready: {ready or 'none'}")
    for sid in pending:
        s = stories[sid]
        dep = f" deps={s['depends']}" if s.get("depends") else ""
        t = f" ({s['title']})" if s.get("title") else ""
        print(f"  - {sid}{t}: {s['status']} [r{s.get('round', 1)} att {s.get('round_attempts', 0)}/{MAX_ATTEMPTS_PER_ROUND}]{dep} -> {s.get('file')}")
    if state.get("open_findings"):
        fstr = ", ".join(f"{f['id']}({f['story']})" for f in state["open_findings"])
        print(f"Open findings: {fstr}")
    if state.get("blocker"):
        print(f"Blocker: {state['blocker']}")
    print(f"NEXT: {state.get('next_action')}")

    gstat, glog = git_summary(pdir)
    if gstat or glog:
        print(f"Git: dirty={len(gstat)} file(s)" + (f" | head: {glog[0]}" if glog else ""))
        for ln in gstat[:8]:
            print(f"  {ln}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="orch.py", description="OpenCode Orchestrator state CLI")
    p.add_argument("--dir", default=".", help="Project directory (default: .)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="Initialize .opencode/state.json")
    sp.add_argument("--plan", default=".opencode/plan.md")
    sp.add_argument("--implementer", default="implement_session")
    sp.add_argument("--reviewer", default="quality_session")
    sp.add_argument("--stories", help="Comma-separated initial story IDs")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("add-story", help="Add or update a story entry")
    sp.add_argument("story_id")
    sp.add_argument("--title")
    sp.add_argument("--file")
    sp.add_argument("--depends", help="Comma-separated dependency story IDs")
    sp.add_argument("--status")
    sp.set_defaults(func=cmd_add_story)

    sp = sub.add_parser("approve", help="Record explicit user plan approval")
    sp.add_argument("--rev", default="1.0")
    sp.add_argument("--evidence", required=True)
    sp.set_defaults(func=cmd_approve)

    sp = sub.add_parser("agents", help="Update persisted implementer/reviewer")
    sp.add_argument("--implementer")
    sp.add_argument("--reviewer")
    sp.set_defaults(func=cmd_agents)

    sp = sub.add_parser("record", help="Record child outcome and compute next action")
    sp.add_argument("story_id")
    sp.add_argument("--result", required=True, choices=["complete", "pass", "needs-changes", "failed", "blocked"])
    sp.add_argument("--category", help="Required for blocked: NEEDS_SPLIT|NEEDS_INPUT|NEEDS_ACCESS|INFRASTRUCTURE|NEEDS_VERIFICATION|NEEDS_REPLAN")
    sp.add_argument("--op", help="Operation key for INFRASTRUCTURE retries")
    sp.add_argument("--findings", help="Comma-separated new/open finding IDs")
    sp.add_argument("--resolved", help="Comma-separated resolved finding IDs")
    sp.add_argument("--child", help="Returned child session ID")
    sp.add_argument("--same-attempt", action="store_true", help="Do not increment attempt counter (same underlying failure)")
    sp.add_argument("--note", help="Short 1-line summary")
    sp.set_defaults(func=cmd_record)

    sp = sub.add_parser("replan", help="Consume 1 replan pass and start a new round for a story")
    sp.add_argument("story_id")
    sp.add_argument("--note", required=True)
    sp.set_defaults(func=cmd_replan)

    sp = sub.add_parser("finish", help="Mark run complete")
    sp.add_argument("--note", default="")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_finish)

    sp = sub.add_parser("status", help="Show compact resume summary")
    sp.set_defaults(func=cmd_status)

    return p


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
