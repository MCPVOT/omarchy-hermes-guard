#!/usr/bin/env python3
"""Hermes harness overseer bridge for omarchy-hermes-guard.

The DeepSeek overseer (scripts/overseer.py) only READS the guard state and offers the operator
allowlisted buttons. This bridge runs the real Hermes Agent harness headlessly with tools and a
bounded budget, so it can supervise a guarded update and FIX what it safely can:

  1. build a compact brief: guard overseer --json, guard-run.json, recent log tail, tuning
  2. run `hermes chat --query-file ... --oneshot --quiet --yolo --max-turns N --run-budget S`
  3. parse the final JSON verdict from the agent's answer
  4. write ONE file the widget and dashboard read:
         ~/.local/state/omarchy-guard/harness.json

Safety rules live in the prompt (the same rules the guard skill carries): never run `hermes update`
raw, never pass --force, never edit generated receipts/markers/guard-run.json to fake a pass, and
never touch anything while a run is active. Fixes it may run itself are the safe guard subcommands
(quarantine, verify, export -> diff -> bless for clearly intentional provider drift, low-risk
local repairs) and at most one guarded retry after a fix.

Commands
  harness.py run [--trigger start|finished|manual]
  harness.py show
  harness.py --print-prompt [--trigger ...]

Environment
  OMARCHY_GUARD_STATE_DIR      default ~/.local/state/omarchy-guard
  OMARCHY_GUARD_HERMES_HOME    default $HERMES_HOME or ~/.hermes
  OMARCHY_GUARD_BIN            default hermes-update-guard
  OMARCHY_GUARD_HARNESS_BIN    default hermes (from PATH, else ~/.local/bin/hermes)
  OMARCHY_GUARD_HARNESS_BUDGET seconds for the agent run (default 1500)
  OMARCHY_GUARD_HARNESS_TURNS  max turns (default 40)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

PLUGIN = "omarchy-hermes-guard"
MAX_LOG_CHARS = 9000
MAX_BODY = 26000
ALLOWED_STATUS = ("clear", "watching", "fixed", "blocked")


def state_dir() -> Path:
    return Path(os.environ.get("OMARCHY_GUARD_STATE_DIR") or (Path.home() / ".local/state/omarchy-guard"))


def hermes_home() -> Path:
    raw = os.environ.get("OMARCHY_GUARD_HERMES_HOME") or os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")
    return Path(raw).expanduser()


def harness_file() -> Path:
    return state_dir() / "harness.json"


def log_file() -> Path:
    return state_dir() / "harness.log"


def run_file() -> Path:
    return hermes_home() / "backups" / "guard-run.json"


def tuning_file() -> Path:
    return state_dir() / "tuning.json"


def clean_text(value, limit=240) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x1f\x7f]", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def acquire_lock():
    """Serialize harness runs. True if file locking is unavailable; None if already running."""
    try:
        import fcntl
    except ImportError:
        return True
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        handle = open(state_dir() / "harness.lock", "a+")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        handle.write(str(os.getpid()) + "\n")
        handle.flush()
        return handle
    except OSError:
        return None


def guard_bin() -> str:
    return os.environ.get("OMARCHY_GUARD_BIN") or "hermes-update-guard"


def hermes_bin() -> str:
    explicit = os.environ.get("OMARCHY_GUARD_HARNESS_BIN")
    if explicit:
        return explicit
    found = shutil.which("hermes")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "hermes"
    return str(local) if local.exists() else "hermes"


def guard_brief() -> dict:
    try:
        proc = subprocess.run(
            [guard_bin(), "overseer", "--json"],
            capture_output=True, text=True, timeout=50,
            env={**os.environ, "HERMES_HOME": str(hermes_home())},
        )
    except subprocess.TimeoutExpired:
        return {"error": "guard brief timed out after 50s"}
    except OSError as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    if proc.returncode != 0:
        return {"error": f"overseer exit {proc.returncode}", "stderr": clean_text(proc.stderr, 300)}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "guard printed no JSON"}


def run_state() -> dict:
    raw = read_json(run_file())
    if not raw:
        return {"present": False}
    stages = []
    for s in raw.get("stages") or []:
        if isinstance(s, dict):
            stages.append({
                "name": clean_text(s.get("name"), 20),
                "state": clean_text(s.get("state"), 12),
                "finished_at": clean_text(s.get("finished_at"), 30) or None,
            })
    return {
        "present": True,
        "run_id": clean_text(raw.get("run_id"), 40),
        "started_at": clean_text(raw.get("started_at"), 30),
        "finished_at": clean_text(raw.get("finished_at"), 30) or None,
        "exit_code": raw.get("exit_code"),
        "blockers": [clean_text(b, 160) for b in (raw.get("blockers") or [])][:8],
        "warnings": [clean_text(w, 160) for w in (raw.get("warnings") or [])][:8],
        "stages": stages,
        "reverify": raw.get("reverify") if isinstance(raw.get("reverify"), dict) else None,
    }


def log_tail() -> str:
    candidates = [hermes_home() / "backups" / "guard-update.log"]
    raw = read_json(run_file())
    if isinstance(raw, dict) and isinstance(raw.get("log_path"), str):
        candidates.insert(0, Path(raw["log_path"]))
    for path in candidates:
        try:
            if path.is_file():
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                return "\n".join(clean_text(line, 220) for line in lines[-90:])[-MAX_LOG_CHARS:]
        except OSError:
            continue
    return ""


SYSTEM = """You are the HERMES HARNESS OVERSEER for hermes-update-guard on this host.
You are a real Hermes Agent with terminal/file tools. Your job is to supervise a guarded Hermes
Agent update and FIX failures safely, not merely report them.

HARD RULES (never break these):
- `hermes update` is run ONLY through `hermes-update-guard update ...`. NEVER run raw `hermes update`,
  never pass `--force`, and never edit guard-run.json, update receipts, markers, or logs to make a
  check pass. Every claim must come from a command you ran and its output.
- If the guarded run is ACTIVE (guard-run.json has no finished_at or a stage is active), DO NOT touch
  anything: only poll its state and logs. Never stop/restart hermes-gateway while an update is active.
- A finished run is verified only when exit_code == 0, blockers is empty, no stage is failed, and a
  fresh `hermes-update-guard verify` exits 0 (a successful standalone verify records reverify in
  guard-run.json).
- When trigger is `start`, the guard just launched a NEW run. Poll guard-run.json until a run whose
  started_at is >= min_run_start_local appears (ignore any older finished run), then supervise it
  until finished_at is set. If no new run appears within 90 seconds, report blocked.
  (min_run_start_local is local wall-clock time a few seconds before the harness started.)
- Poll with short sleeps (15-20s) in terminal commands; do not exceed your run budget (~20 min max).

SAFE FIXES you may perform yourself with the terminal tool:
1. Stale `.hermes-update*` markers: `hermes-update-guard quarantine --apply`.
2. Re-run verification: `hermes-update-guard verify`.
3. Provider drift vs golden.json: inspect `hermes-update-guard diff --baseline golden` and the
   profile configs. If the live surface is the clearly intended current model/provider setup (for
   example the operator just switched models), run `hermes-update-guard export`, then
   `hermes-update-guard diff --baseline last-known` (must exit 0), then `hermes-update-guard bless`,
   then `hermes-update-guard verify`. Never bless if another blocker or unrelated failure exists.
4. Low-risk local issues clearly caused by the update (a failed local unit with a missing path, an
   owed local build, a stale duplicate launcher, a stale description on a service): repair them,
   recording every command you ran and its result. Do not uninstall packages or edit SSH/auth/network
   or delete user data.
5. If a failure is fixed and a new guarded attempt is genuinely needed, you may run ONCE:
   `hermes-update-guard update --detached --close-desktop` — only when no guarded run is active and
   no hermes-update-guard update process is alive. Never loop retries.

Answer format: your FINAL message must contain a single JSON object (nothing else after it):
{"status":"clear|watching|fixed|blocked","headline":"<=100 chars",
 "actions":["command -> result (<=140 chars)"],"notes":["<=160 chars"]}
status meaning: clear = run verified/no action needed; watching = run still active; fixed = you
repaired something (report verify result); blocked = needs a human decision or you could not fix it.
"""


def build_context(trigger: str) -> dict:
    ctx = {
        "trigger": trigger,
        "now_local": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "now_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hermes_home": str(hermes_home()),
        "guard_bin": guard_bin(),
        "tuning": read_json(tuning_file()) or {},
        "guard_brief": guard_brief(),
        "run": run_state(),
        "log_tail": log_tail(),
    }
    if trigger == "start":
        # 5 s of clock/order slack: the guard writes guard-run.json right after launch.
        ctx["min_run_start_local"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 5))
    return ctx


def build_prompt(trigger: str) -> str:
    ctx = build_context(trigger)
    body = json.dumps(ctx, ensure_ascii=False, indent=1)
    if len(body) > MAX_BODY:
        ctx.pop("log_tail", None)
        body = json.dumps(ctx, ensure_ascii=False, indent=1)[:MAX_BODY]
    return f"{SYSTEM}\nCURRENT STATE (measured just now, trigger={trigger}):\n{body}\n"


def extract_last_json(text: str) -> dict:
    decoder = json.JSONDecoder()
    best = None
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and "status" in obj:
            best = obj
    if best is None:
        raise ValueError("no JSON verdict object in the harness answer")
    return best


def validate(data: dict) -> dict:
    status = str(data.get("status", "")).strip().lower()
    if status not in ALLOWED_STATUS:
        status = "blocked"
    actions = [clean_text(a, 160) for a in (data.get("actions") or []) if clean_text(a, 160)][:12]
    notes = [clean_text(n, 180) for n in (data.get("notes") or []) if clean_text(n, 180)][:8]
    return {
        "status": status,
        "headline": clean_text(data.get("headline"), 110) or "no headline",
        "actions": actions,
        "notes": notes,
    }


def cmd_run(trigger: str, print_prompt: bool = False) -> int:
    prompt = build_prompt(trigger)
    if print_prompt:
        print(prompt)
        return 0

    lock = acquire_lock()
    if lock is None:
        # A harness run is already supervising; never run two.
        return 0

    base = {"at": int(time.time()), "trigger": trigger, "agent": "hermes"}
    budget = int(os.environ.get("OMARCHY_GUARD_HARNESS_BUDGET") or 1500)
    turns = int(os.environ.get("OMARCHY_GUARD_HARNESS_TURNS") or 40)
    prompt_path = state_dir() / "harness-prompt.txt"
    write_atomic(prompt_path, prompt)

    env = {**os.environ, "HERMES_HOME": str(hermes_home())}
    bin_path = hermes_bin()
    cmd = [
        bin_path, "chat", "--query-file", str(prompt_path), "--oneshot", "--quiet",
        "--yolo", "--format", "text", "--max-turns", str(turns), "--run-budget", str(budget),
    ]
    started = time.time()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=budget + 120, env=env, cwd=str(Path.home()),
        )
        raw = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        rc = proc.returncode
    except subprocess.TimeoutExpired as exc:
        raw = (exc.stdout or "") + "\n" + (exc.stderr or "") if isinstance(exc.stdout, str) else ""
        rc = -1
        raw += f"\nharness timed out after {budget + 120}s"
    except OSError as exc:
        raw = f"could not launch Hermes harness: {exc}"
        rc = -1

    try:
        log_file().parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_file(), "a", encoding="utf-8") as fh:
            fh.write(f"\n=== harness {stamp} trigger={trigger} rc={rc} dur={int(time.time()-started)}s ===\n")
            fh.write(raw[-120000:])
    except OSError:
        pass

    session = ""
    m = re.search(r"session_id:\s*(\S+)", raw)
    if m:
        session = m.group(1).strip()
    try:
        result = validate(extract_last_json(raw))
    except ValueError as exc:
        result = {
            "status": "blocked",
            "headline": "harness answer unreadable",
            "actions": [],
            "notes": [clean_text(str(exc), 160), clean_text(raw.strip().splitlines()[-1] if raw.strip() else "no output", 160)],
        }
    doc = {**base, **result, "state": "ok" if result["status"] != "blocked" else "blocked",
           "session_id": session, "duration_s": int(time.time() - started)}
    write_atomic(harness_file(), json.dumps(doc, ensure_ascii=False, indent=1))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="harness.py")
    parser.add_argument("command", nargs="?", default="run")
    parser.add_argument("values", nargs="*")
    parser.add_argument("--trigger", default="manual")
    parser.add_argument("--print-prompt", action="store_true")
    args = parser.parse_args()
    if args.command == "show":
        print(harness_file().read_text(encoding="utf-8") if harness_file().exists() else "{}")
        return 0
    if args.command == "run":
        return cmd_run(args.trigger, print_prompt=args.print_prompt)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
