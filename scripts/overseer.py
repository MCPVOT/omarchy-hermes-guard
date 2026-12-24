#!/usr/bin/env python3
"""DeepSeek overseer bridge for the omarchy-hermes-guard bar widget.

The widget never talks to a model by itself. It runs this script, which:

  1. asks the guard for its own measured brief   (`hermes-update-guard overseer --json`)
  2. adds the live run state                     (`<home>/backups/guard-run.json`)
  3. adds the tail of the update log             (`guard-update.log`)
  4. sends all of it, with the tuning the operator chose, to DeepSeek on OpenRouter
  5. validates the answer and writes ONE file the widget reads:
         ~/.local/state/omarchy-guard/overseer.json

Everything the model says is treated as untrusted text: lengths are capped, the verdict is
checked against a fixed set, every choice action is checked against an allowlist (the widget
maps an action id to a command it already knows — the model never names a command), and a
failed or malformed answer still writes a document (verdict "unknown") so the widget can say
so instead of hanging.

Commands
  overseer.py review [--trigger start|finished|verify|quarantine|manual]
  overseer.py tune key=value [key=value ...]      # keep, no_secrets, close_desktop
  overseer.py show                                # print the current overseer.json
  overseer.py --print-prompt                      # dry run: print what would be sent

Environment
  OMARCHY_GUARD_STATE_DIR   default ~/.local/state/omarchy-guard
  OMARCHY_GUARD_HERMES_HOME default $HERMES_HOME or ~/.hermes
  OMARCHY_GUARD_MODEL       default deepseek/deepseek-v4.1-flash-1214
  OMARCHY_GUARD_ENDPOINT    default https://openrouter.ai/api/v1/chat/completions
  OPENROUTER_API_KEY        else read from the Hermes profile .env (never printed)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

PLUGIN = "omarchy-hermes-guard"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
VERDICTS = ("clear", "watch", "stop")
ACTIONS = ("retry", "quarantine", "verify", "open_log", "harness", "stop")
KEEP_CHOICES = (0, 1, 2, 3, 5, 10)
MAX_BODY = 24_000          # bytes of state we are willing to send
MAX_LOG_LINES = 24
LOCAL_LOG_LINES = 8        # small local models are easily distracted by stale log lines
TIMEOUT_S = 45
LOCAL_TIMEOUT_S = 70
MAX_TOKENS = 900
LOCAL_MAX_TOKENS = 512

DEFAULT_TUNING = {"keep": 0, "no_secrets": False, "close_desktop": True}

SYSTEM = """You are the OVERSEER of a guarded Hermes Agent update. A small Omarchy bar widget runs the
`hermes-update-guard` CLI and shows the operator what you say. You never run anything: you read the
measured state below and answer with ONE JSON object.

Rules the guard lives by, which your answer must respect:
- the guard is the only process allowed to run `hermes update`; never propose running it directly
- never propose --force, never propose editing a receipt, a marker or a generated file to make a check pass
- an active stage is RUNNING while `run.guard_pid_alive` is true, even if `updated_age_s` is many minutes: the guard writes guard-run.json only at stage transitions, and update or verify can each take several minutes. Do not call a live-pid stage INTERRUPTED. Only call it INTERRUPTED when guard_pid_alive is false and updated_age_s is large (or the pid is absent and the age is large); then offer no retry until a human looks
- judge freshness from the `*_age_s` fields (seconds ago, computed on this host); never subtract a run timestamp from now_utc because run timestamps are LOCAL wall-clock without an offset
- trust `guard_brief.reverify` / `run.reverify` and the run fields for CURRENT status and drift counts; `log_tail` may contain lines from older runs — never repeat a stale count from log_tail when it disagrees with the current run/reverify state
- `run.reverify` is a standalone `verify` re-run against this finished run: when reverify.passed is true and no
  other blocker or failed stage remains, the current verdict is verified — answer "clear" and note that the
  original verify failure was fixed and re-verified (the guard has already updated exit_code and the stages)
- a receipt outcome other than "success", or a non-empty user_action, is a failure even when the version looks right
- "success BUT failed: build" means Hermes exited 0 while its web UI, TUI or desktop build failed. If the newest verify passed after that (run.exit_code 0 or reverify.passed), the guard measured the products and they have since been rebuilt: say so in one note, it is not a problem. Otherwise the verdict is "stop" and the first choice is "retry": a guarded update finishes the owed build
- if the run is still going (a stage is active and finished_at is empty, and the guard pid is alive or the run is fresh), your verdict is
  "watch" and choices is empty
- if last_run is null and no run state is present, the guard is idle and ready: verdict "clear", no choices

verdict meaning:
- "clear"  the run finished and verified, or the guard is idle and ready to start: nothing to fix
- "watch"  the run is in progress, or a warning exists that is not blocking
- "stop"   something is wrong or needs the operator's decision now

choices: 0-3 entries, only when verdict is "stop" (or "watch" with an actionable warning). Each choice is
one button the operator can press. "action" must be exactly one of:
  retry       start the guarded update again (only when the blocker list is empty or cleared)
  quarantine  move stale .hermes-update* markers into backups/update-state-quarantine/ (safe)
  verify      run `hermes-update-guard verify` and show its verdict
  harness     start OpenCode to supervise the run and apply safe fixes itself
  open_log    open the update log
  stop        do nothing; leave the state as it is
Choose "harness" when the failure needs diagnosis and a safe repair rather than just a re-check.
Put the most useful action first and at most one "retry". "label" is a short imperative (<= 24 chars),
"why" is one sentence (<= 90 chars).

tuning: optional fine-tune for the NEXT run, only when the state justifies it:
  keep           0|1|2|3|5|10   how many old restore points to keep (0 = all)
  no_secrets     true|false     skip .env and auth.json in the backup (makes the restore point PARTIAL)
  close_desktop  true|false     close the Hermes desktop app before the update (needed while it is RUNNING)
Use null for anything you are not changing. Never suggest no_secrets merely to go faster.

Answer with this JSON shape and nothing else:
{"verdict":"clear|watch|stop","headline":"<one line, <=80 chars>","notes":["<=120 chars"],"choices":[{"action":"...","label":"...","why":"..."}],"tuning":{"keep":null,"no_secrets":null,"close_desktop":null}}"""


# ----------------------------------------------------------------------------- paths


def state_dir() -> Path:
    explicit = os.environ.get("OMARCHY_GUARD_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
    return base / "omarchy-guard"


def _looks_like_home(path: Path) -> bool:
    """Mirror hermes-update-guard env.rs: a root home has hermes-agent/ or profiles/."""
    return path.is_dir() and ((path / "hermes-agent").is_dir() or (path / "profiles").is_dir())


def hermes_home() -> Path:
    for key in ("OMARCHY_GUARD_HERMES_HOME", "HERMES_HOME"):
        raw = os.environ.get(key)
        if not raw:
            continue
        path = Path(raw).expanduser()
        if _looks_like_home(path):
            return path
    return Path.home() / ".hermes"


def pid_alive(pid) -> bool:
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return False
    if number <= 1:
        return False
    try:
        # A pid read back from a file can belong to anything after a reboot.
        cmdline = Path(f"/proc/{number}/cmdline").read_bytes()
        return b"hermes-update-guard" in cmdline
    except OSError:
        if sys.platform.startswith("linux"):
            return False
    try:
        os.kill(number, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def reviewer_file() -> Path:
    return state_dir() / "overseer.json"


def tuning_file() -> Path:
    return state_dir() / "tuning.json"


def run_file() -> Path:
    return hermes_home() / "backups" / "guard-run.json"


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_json(path: Path, payload: dict) -> None:
    ensure_private_dir(path.parent)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ----------------------------------------------------------------------------- tuning


def load_tuning() -> dict:
    raw = read_json(tuning_file())
    tuning = dict(DEFAULT_TUNING)
    if raw.get("keep") in KEEP_CHOICES:
        tuning["keep"] = raw["keep"]
    for key in ("no_secrets", "close_desktop"):
        if isinstance(raw.get(key), bool):
            tuning[key] = raw[key]
    return tuning


def save_tuning(tuning: dict) -> dict:
    clean = {
        "keep": tuning["keep"] if tuning.get("keep") in KEEP_CHOICES else 0,
        "no_secrets": bool(tuning.get("no_secrets", False)),
        "close_desktop": bool(tuning.get("close_desktop", True)),
    }
    write_json(tuning_file(), clean)
    return clean


# ----------------------------------------------------------------------------- inputs


SECRET_PATTERNS = (
    (re.compile(r"sk-or-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{12,}"), "[REDACTED]"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"((?:[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD))\s*=\s*)[^\s\"']{6,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s\"']{6,}"), r"\1[REDACTED]"),
)


def redact_text(value) -> str:
    text = str(value)
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def clean_text(value, limit: int) -> str:
    if value is None:
        return ""
    text = redact_text(value)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def guard_brief() -> dict:
    """`hermes-update-guard overseer --json` — the guard's own measured brief."""
    binary = os.environ.get("OMARCHY_GUARD_BIN") or "hermes-update-guard"
    env = {**os.environ, "HERMES_HOME": str(hermes_home())}
    try:
        proc = subprocess.run([binary, "overseer", "--json"], capture_output=True, text=True, timeout=60, env=env)
    except subprocess.TimeoutExpired:
        return {"error": "the guard brief timed out after 60s (a probe was slow or waiting on a lock)"}
    except OSError as exc:
        return {"error": f"{type(exc).__name__}: the guard did not answer"}
    if proc.returncode != 0:
        return {"error": f"overseer exit {proc.returncode}", "stderr": clean_text(proc.stderr, 300)}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": "overseer printed no JSON"}


def stamp_age_s(stamp: str | None) -> int | None:
    """Seconds since a run timestamp, or None when absent/unparseable.

    guard-run.json writes LOCAL wall-clock time with no offset (`2026-12-19T18:47:41`), while the
    brief carries `now_utc` — comparing the two naively made a live update read as 5 hours stale.
    A naive stamp is therefore interpreted in this host's local timezone.
    """
    if not stamp:
        return None
    text = str(stamp).strip().replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return int(time.time() - parsed.timestamp())


def run_state() -> dict:
    raw = read_json(run_file())
    if not raw:
        return {"present": False}
    stages = []
    for stage in raw.get("stages") or []:
        if isinstance(stage, dict):
            stages.append({
                "name": clean_text(stage.get("name"), 20),
                "state": clean_text(stage.get("state"), 12),
                "started_at": clean_text(stage.get("started_at"), 30),
                "finished_at": clean_text(stage.get("finished_at"), 30),
                "started_age_s": stamp_age_s(stage.get("started_at")),
                "finished_age_s": stamp_age_s(stage.get("finished_at")),
            })
    rv = raw.get("reverify") if isinstance(raw.get("reverify"), dict) else None
    return {
        "present": True,
        "version": clean_text(raw.get("version"), 25),
        "run_id": clean_text(raw.get("run_id"), 40),
        "started_at": clean_text(raw.get("started_at"), 30),
        "updated_at": clean_text(raw.get("updated_at"), 30),
        "finished_at": clean_text(raw.get("finished_at"), 30) or None,
        "started_age_s": stamp_age_s(raw.get("started_at")),
        "updated_age_s": stamp_age_s(raw.get("updated_at")),
        "finished_age_s": stamp_age_s(raw.get("finished_at")),
        "exit_code": raw.get("exit_code"),
        "guard_pid": raw.get("guard_pid"),
        "guard_pid_alive": pid_alive(raw.get("guard_pid")),
        "stages": stages,
        "blockers": [clean_text(b, 140) for b in (raw.get("blockers") or [])][:8],
        "warnings": [clean_text(w, 140) for w in (raw.get("warnings") or [])][:8],
        "profiles": len(raw.get("profiles") or []),
        "reverify": None if rv is None else {
            "at": clean_text(rv.get("at"), 30),
            "at_age_s": stamp_age_s(rv.get("at")),
            "passed": rv.get("passed") is True,
            "failures": [clean_text(f, 160) for f in (rv.get("failures") or [])][:6],
        },
    }


def endpoint_is_local(endpoint: str) -> bool:
    """True when the endpoint points at this machine (loopback only)."""
    try:
        host = (urllib.parse.urlsplit(endpoint).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def model_timeout() -> int:
    raw = (os.environ.get("OMARCHY_GUARD_TIMEOUT_S") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    endpoint = os.environ.get("OMARCHY_GUARD_ENDPOINT") or DEFAULT_ENDPOINT
    return LOCAL_TIMEOUT_S if endpoint_is_local(endpoint) else TIMEOUT_S


def model_max_tokens() -> int:
    raw = (os.environ.get("OMARCHY_GUARD_MAX_TOKENS") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    endpoint = os.environ.get("OMARCHY_GUARD_ENDPOINT") or DEFAULT_ENDPOINT
    return LOCAL_MAX_TOKENS if endpoint_is_local(endpoint) else MAX_TOKENS


def log_tail(log_path: str | None) -> str:
    candidates = []
    if log_path:
        candidates.append(Path(str(log_path)))
    candidates.append(hermes_home() / "backups" / "guard-update.log")
    # Guard <=0.9.1 could move a detached run's live log into guard-history under
    # the previous run id (fixed in 0.9.2); fall back to the newest rotated log.
    hist = hermes_home() / "backups" / "guard-history"
    try:
        candidates.extend(sorted(
            (p for p in hist.glob("*.log") if p.is_file()),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )[:3])
    except OSError:
        pass
    endpoint = os.environ.get("OMARCHY_GUARD_ENDPOINT") or DEFAULT_ENDPOINT
    limit = LOCAL_LOG_LINES if endpoint_is_local(endpoint) else MAX_LOG_LINES
    for path in candidates:
        try:
            if path.is_file():
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                return "\n".join(clean_text(line, 200) for line in lines[-limit:])
        except OSError:
            continue
    return ""


def build_context(trigger: str) -> dict:
    run = run_state()
    log_path = None
    try:
        raw = read_json(run_file())
        log_path = raw.get("log_path") if isinstance(raw.get("log_path"), str) else None
    except OSError:
        pass
    return {
        "trigger": trigger,
        "now_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "now_local": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "time_note": "run/stage timestamps are LOCAL wall-clock without offset; use *_age_s (seconds ago, computed on this host) to judge freshness or staleness, never now_utc minus a run timestamp",
        "guard_brief": guard_brief(),
        "run": run,
        "log_tail": log_tail(log_path),
        "tuning": load_tuning(),
    }


# ----------------------------------------------------------------------------- model


def api_key(endpoint: str = DEFAULT_ENDPOINT) -> str:
    explicit = (os.environ.get("OMARCHY_GUARD_API_KEY") or "").strip()
    if explicit:
        return explicit
    if endpoint_is_local(endpoint):
        # Local OpenAI-compatible lanes (llama-server) need any non-empty bearer or none.
        # Never send the cloud OpenRouter key to a loopback endpoint.
        return (os.environ.get("OMARCHY_GUARD_LOCAL_KEY") or "local").strip() or "local"
    env = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if env:
        return env
    home = hermes_home()
    # One profile's key, named explicitly — never the whole fleet's .env files.
    profile = (os.environ.get("HERMES_PROFILE") or "mcpvot").strip()
    candidates = [home / "profiles" / profile / ".env", home / ".env"]
    for path in candidates:
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("OPENROUTER_API_KEY="):
                    value = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if value:
                        return value
        except OSError:
            continue
    return ""


def call_model(messages: list[dict], model: str, endpoint: str, key: str) -> str:
    body = {"model": model, "messages": messages, "temperature": 0.2, "max_tokens": model_max_tokens()}
    headers = {"Content-Type": "application/json", "HTTP-Referer": "https://github.com/MCPVOT/omarchy-hermes-guard",
               "X-Title": PLUGIN}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=model_timeout()) as response:
        raw = response.read(200_000).decode("utf-8", "replace")
    data = json.loads(raw)
    choices = data.get("choices") or []
    if not choices:
        raise ValueError("no choices in the response")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):  # some providers stream parts
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        # A reasoning model can spend the whole budget thinking and send content: null or "".
        # Its `reasoning` text still carries the JSON when it got as far as answering.
        reasoning = message.get("reasoning") or message.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            content = reasoning
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty message")
    return content


# ----------------------------------------------------------------------------- answer


def extract_json(text: str) -> dict:
    """The model was told 'JSON only'; still tolerate a fence, prose or a trailing second object.

    Decode the FIRST complete object instead of slicing from the first `{` to the last `}`:
    a reply that appends `{...}\n{...}` used to fail with `Extra data: line 2 column 1`.
    """
    stripped = text.strip()
    stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
    stripped = re.sub(r"\s*```$", "", stripped)
    start = stripped.find("{")
    if start < 0:
        raise ValueError("no JSON object in the answer")
    try:
        data, _ = json.JSONDecoder().raw_decode(stripped, start)
    except ValueError as exc:
        raise ValueError(f"malformed JSON object: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def validate(data: dict) -> dict:
    verdict = data.get("verdict") if data.get("verdict") in VERDICTS else "watch"
    notes = [clean_text(n, 140) for n in (data.get("notes") or []) if clean_text(n, 140)][:4]

    choices = []
    for choice in (data.get("choices") or [])[:3]:
        if not isinstance(choice, dict):
            continue
        action = choice.get("action")
        if action not in ACTIONS:
            continue
        if action == "retry" and any(c["action"] == "retry" for c in choices):
            continue
        choices.append({
            "action": action,
            "label": clean_text(choice.get("label"), 30) or action,
            "why": clean_text(choice.get("why"), 100),
        })
    if verdict != "stop":
        # Only stop (or watch with an actionable note) may offer buttons; clear is empty.
        if verdict == "clear" or (verdict == "watch" and not notes):
            choices = []
    tuning = {}
    raw_tuning = data.get("tuning") if isinstance(data.get("tuning"), dict) else {}
    if isinstance(raw_tuning.get("keep"), int) and raw_tuning["keep"] in KEEP_CHOICES:
        tuning["keep"] = raw_tuning["keep"]
    for key in ("no_secrets", "close_desktop"):
        if isinstance(raw_tuning.get(key), bool):
            tuning[key] = raw_tuning[key]
    return {
        "verdict": verdict,
        "headline": clean_text(data.get("headline"), 90) or "no headline",
        "notes": notes,
        "choices": choices,
        "tuning": tuning,
    }


# ----------------------------------------------------------------------------- commands


def acquire_review_lock():
    """Serialize reviews so the widget and a terminal ASK cannot overwrite each other's reading.

    Returns an open lock handle, True when file locking is unavailable on this platform,
    or None when another review is already in flight (caller leaves the newer reading alone).
    """
    try:
        import fcntl
    except ImportError:
        return True
    try:
        ensure_private_dir(state_dir())
        handle = open(state_dir() / "overseer.lock", "a+")
    except OSError:
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    # The flock is the serialization; the PID is a diagnostic, not an append-only
    # log. Truncate before writing so the file does not grow one PID per run forever.
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()) + "\n")
    handle.flush()
    return handle


def bounded_context_json(context: dict) -> str:
    """Keep the prompt context valid JSON; drop bulky fields before ever slicing JSON."""
    text = json.dumps(context, ensure_ascii=False)
    if len(text.encode("utf-8")) <= MAX_BODY:
        return text
    context.pop("log_tail", None)
    context["context_truncated"] = True
    text = json.dumps(context, ensure_ascii=False)
    if len(text.encode("utf-8")) <= MAX_BODY:
        return text
    context["guard_brief"] = {"truncated": True}
    context["run"] = {"truncated": True}
    return json.dumps(context, ensure_ascii=False)


def cmd_review(trigger: str, print_prompt: bool = False) -> int:
    model = os.environ.get("OMARCHY_GUARD_MODEL") or DEFAULT_MODEL
    endpoint = os.environ.get("OMARCHY_GUARD_ENDPOINT") or DEFAULT_ENDPOINT
    if print_prompt:
        context = build_context(trigger)
        context_json = bounded_context_json(context)
        print(json.dumps({"model": model, "endpoint": endpoint, "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": context_json},
        ]}, indent=2))
        return 0

    lock = acquire_review_lock()
    if lock is None:
        # Another review owns the reading; do not burn tokens or clobber a newer verdict.
        return 0

    context = build_context(trigger)
    context_json = bounded_context_json(context)

    base = {"at": int(time.time()), "trigger": trigger, "model": model, "state": "ok"}
    key = api_key(endpoint)
    if not key and endpoint == DEFAULT_ENDPOINT:
        write_json(reviewer_file(), {**base, "verdict": "unknown", "headline": "no model key",
                                     "error": "OPENROUTER_API_KEY not found", "notes": [], "choices": [], "tuning": {}})
        return 1

    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": context_json},
    ]
    try:
        answer = call_model(messages, model, endpoint, key)
        try:
            result = validate(extract_json(answer))
        except ValueError:
            # One more try, told plainly: a reasoning model sometimes narrates the state and
            # forgets the object. A second malformed answer is reported, not looped on.
            answer = call_model(messages + [
                {"role": "assistant", "content": answer[:2000]},
                {"role": "user", "content": "Return ONLY the JSON object described in the system message, nothing else."},
            ], model, endpoint, key)
            result = validate(extract_json(answer))
        write_json(reviewer_file(), {**base, **result})
        return 0
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
        message = clean_text(exc, 160)
        unreachable = not isinstance(exc, ValueError)
        write_json(reviewer_file(), {**base, "state": "error", "verdict": "unknown",
                                     "headline": "overseer unreachable" if unreachable else "overseer answer unreadable",
                                     "error": message,
                                     "notes": [], "choices": [], "tuning": {}})
        return 1


def cmd_tune(pairs: list[str]) -> int:
    tuning = load_tuning()
    for pair in pairs:
        if "=" not in pair:
            continue
        key, raw = pair.split("=", 1)
        key = key.strip()
        raw = raw.strip().lower()
        if key == "keep":
            try:
                value = int(raw)
            except ValueError:
                continue
            if value in KEEP_CHOICES:
                tuning["keep"] = value
        elif key in ("no_secrets", "close_desktop"):
            tuning[key] = raw in ("1", "true", "yes", "on")
    print(json.dumps(save_tuning(tuning)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="overseer.py")
    parser.add_argument("command", nargs="?", default="review")
    parser.add_argument("values", nargs="*")
    parser.add_argument("--trigger", default="manual")
    parser.add_argument("--print-prompt", action="store_true")
    args = parser.parse_args()

    if args.command == "review":
        return cmd_review(args.trigger, print_prompt=args.print_prompt)
    if args.command == "tune":
        return cmd_tune(args.values)
    if args.command == "show":
        print(json.dumps(read_json(reviewer_file()), indent=2))
        return 0
    if args.command == "tuning":
        print(json.dumps(load_tuning()))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
