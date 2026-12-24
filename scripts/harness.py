#!/usr/bin/env python3
"""OpenCode (default) / Hermes Agent harness bridge for omarchy-hermes-guard — generic jobs framework.

The DeepSeek overseer (scripts/overseer.py) only READS state and offers allowlisted buttons.
This bridge runs a real coding-agent turn headlessly with terminal/file tools and a bounded
budget, for a NAMED JOB, and writes a validated JSON verdict the widget / dashboard / CLI read.
Default backend is OpenCode CLI (`opencode run`); Hermes Agent remains available with
OMARCHY_GUARD_HARNESS_BACKEND=hermes.

  guard     supervise a guarded Hermes update and apply safe fixes (default; widget events)
  health    system doctor: failed units, fans/thermal, disk, plugins/QML, guard drift
  logs      nightly log digest: cluster recurring warnings/errors, new vs noise, suggest fixes
  kernel    kernel-update postflight: ec_su_axb35 module/vermagic, fan curve, thermal guard
  backup    backup verifier: omarchy-custom archive + latest guard restore point manifest
  fleet     Hermes fleet doctor: context health, dup rows, unknown/queued admissions, scratch
  omarchy   Omarchy bar/plugin doctor: validate plugins, shell/QML errors, layout sanity
  ci        release/CI guardian: repo vs origin, open PR checks, installed binary vs repo
  security  security audit: SSH config, listening ports, file perms, secret exposure (report-only)
  ask       bar assistant: answer a question with read-only exploration (--query "...")
  tune      self-tuning analyst: read fine-tune.jsonl trends and propose code/config fixes

Each job carries its own prompt, policy (read-only / safe-fix), allowed statuses, turn/budget
limits and context collector. Reviews are serialized by harness.lock; every run appends the raw
agent output to harness.log. `guard` writes harness.json (widget/dashboard contract); other jobs
write harness-<job>.json.

Commands
  harness.py run --job <name> [--trigger start|finished|manual] [--query TEXT] [--print-prompt]
  harness.py show [--job <name>]
  harness.py jobs
  harness.py --print-prompt [--job guard] [--trigger start]

Environment
  OMARCHY_GUARD_STATE_DIR      default ~/.local/state/omarchy-guard
  OMARCHY_GUARD_HERMES_HOME    default $HERMES_HOME or ~/.hermes
  OMARCHY_GUARD_BIN            default hermes-update-guard
  OMARCHY_GUARD_HARNESS_BACKEND opencode (default) or hermes
  OMARCHY_GUARD_HARNESS_BIN    Hermes binary override (backend=hermes)
  OMARCHY_GUARD_OPENCODE_BIN   OpenCode binary override (default opencode on PATH, else /usr/sbin/opencode)
  OMARCHY_GUARD_OPENCODE_MODEL model for OpenCode (default openrouter/deepseek/deepseek-v4.1-flash-1214#high)
  OMARCHY_GUARD_HARNESS_BUDGET seconds override
  OMARCHY_GUARD_HARNESS_TURNS  max turns override (Hermes backend only)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

PLUGIN = "omarchy-hermes-guard"
MAX_LOG_CHARS = 9000
MAX_BODY = 26000
DEFAULT_STATUSES = ("ok", "warn", "fixed", "blocked")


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


def harness_file(job: str = "guard") -> Path:
    return state_dir() / ("harness.json" if job == "guard" else f"harness-{job}.json")


def log_file() -> Path:
    return state_dir() / "harness.log"


def run_file() -> Path:
    return hermes_home() / "backups" / "guard-run.json"


def tuning_file() -> Path:
    return state_dir() / "tuning.json"


SECRET_PATTERNS = (
    (re.compile(r"sk-or-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{12,}"), "[REDACTED]"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s\"']{6,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD))\s*=\s*)[^\s\"']{6,}"), r"\1[REDACTED]"),
)


def redact_text(value) -> str:
    text = str(value)
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def read_tctl_c() -> float | None:
    """Read Linux hwmon Tctl (°C), preferring a label named Tctl; None if unavailable."""
    base = Path("/sys/class/hwmon")
    if not base.is_dir():
        return None
    fallback = None
    for entry in sorted(base.glob("hwmon*")):
        try:
            name = (entry / "name").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if name not in ("k10temp", "zenpower", "k8temp"):
            continue
        for idx in range(1, 13):
            try:
                raw = (entry / f"temp{idx}_input").read_text(encoding="utf-8").strip()
                celsius = int(raw) / 1000.0
            except (OSError, ValueError):
                continue
            try:
                label = (entry / f"temp{idx}_label").read_text(encoding="utf-8").strip()
            except OSError:
                label = ""
            if label.lower() == "tctl":
                return celsius
            if idx == 1 and name == "k10temp" and fallback is None:
                fallback = celsius
    return fallback


def thermal_limit_c() -> float:
    try:
        return float(os.environ.get("OMARCHY_GUARD_THERMAL_BLOCK_C") or 70.0)
    except ValueError:
        return 70.0


def thermal_block() -> float | None:
    """Return the current Tctl if it is at/above the block limit, else None."""
    if os.environ.get("OMARCHY_GUARD_IGNORE_THERMAL") == "1":
        return None
    tctl = read_tctl_c()
    if tctl is not None and tctl >= thermal_limit_c():
        return tctl
    return None


def wait_until_cool(budget_s: int = 180) -> float | None:
    """Give a busy host time to cool. Returns the blocking temperature, or None when clear.

    A single sample is noise on this package: it idles between 50 and 78 C, so one hot
    read refused runs the host could take. Three clear reads in a row mean cool.
    """
    clear, deadline = 0, time.monotonic() + budget_s
    while True:
        hot = thermal_block()
        clear = clear + 1 if hot is None else 0
        if clear >= 3 or (clear and read_tctl_c() is None):
            return None
        if hot is not None and time.monotonic() >= deadline:
            return hot
        time.sleep(2)


def scoped_command(cmd: list[str], unit: str = "") -> list[str]:
    """Run the agent inside a CPU-quota scope on Linux so a tool loop cannot cook the host.

    75% with a 10 ms period was measured at 80 C peak on the EVO-X2; the earlier 200% at
    systemd's default 100 ms period reached 88 C, over the host's 85 C limit.
    """
    if os.environ.get("OMARCHY_GUARD_NO_CPU_SCOPE") == "1" or not sys.platform.startswith("linux"):
        return cmd
    systemd_run = shutil.which("systemd-run")
    if not systemd_run:
        return cmd
    quota = (os.environ.get("OMARCHY_GUARD_CPU_QUOTA") or "75%").strip()
    name = [f"--unit={unit}"] if unit else []
    return [systemd_run, "--user", "--scope", "-q", "--collect", *name,
            "-p", f"CPUQuota={quota}", "-p", "CPUQuotaPeriodSec=10ms", "--", *cmd]


def run_captured(cmd: list[str], timeout: int, env: dict | None = None, cwd: str | None = None,
                 unit: str = "") -> tuple[int, str]:
    """Run with a timeout; on expiry kill everything the command started.

    subprocess.run(timeout=...) kills only the direct child. killpg reaches its process
    group, and killing the named scope reaches descendants that made their own session.
    """
    try:
        proc: subprocess.Popen[str] = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=env, cwd=cwd, start_new_session=True,
        )
    except OSError as exc:
        return -1, f"could not launch: {exc}"
    note = ""
    try:
        out, err = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        rc, note = -1, f"\nharness timed out after {timeout}s"
        if unit:
            run_cmd(["systemctl", "--user", "kill", "-s", "KILL", f"{unit}.scope"], timeout=10)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = "", ""
    return rc, out + (f"\n{err}" if err else "") + note


def append_log(text: str) -> None:
    """Append a redacted log entry, rotating past 2 MB and keeping the file 0600."""
    try:
        ensure_private_dir(log_file().parent)
        lf = log_file()
        if lf.exists() and lf.stat().st_size > 2_000_000:
            try:
                os.replace(lf, lf.with_name(lf.name + ".1"))
            except OSError:
                pass
        with open(lf, "a", encoding="utf-8") as fh:
            fh.write(redact_text(text))
        try:
            os.chmod(lf, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def clean_text(value, limit=240) -> str:
    text = redact_text(value)
    text = re.sub(r"[\x00-\x08\x0b\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_atomic(path: Path, text: str) -> None:
    ensure_private_dir(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_text(path: Path, limit=20000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def run_cmd(cmd: list[str], timeout=20, env=None, cwd=None) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, clean_text(exc, 200)


def acquire_lock():
    """Serialize harness runs. True if file locking is unavailable; None if already running."""
    try:
        import fcntl
    except ImportError:
        return True
    try:
        ensure_private_dir(state_dir())
        handle = open(state_dir() / "harness.lock", "a+")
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


def guard_bin() -> str:
    return os.environ.get("OMARCHY_GUARD_BIN") or "hermes-update-guard"


DEFAULT_BACKEND = "opencode"
DEFAULT_OPENCODE_MODEL = "openrouter/deepseek/deepseek-v4.1-flash-1214#high"


def harness_backend() -> str:
    raw = (os.environ.get("OMARCHY_GUARD_HARNESS_BACKEND") or DEFAULT_BACKEND).strip().lower()
    return "hermes" if raw in ("hermes", "hermes-agent", "hermes_agent") else "opencode"


def opencode_bin() -> str:
    explicit = os.environ.get("OMARCHY_GUARD_OPENCODE_BIN")
    if explicit:
        return explicit
    found = shutil.which("opencode")
    if found:
        return found
    for candidate in (Path("/usr/sbin/opencode"), Path("/usr/bin/opencode"), Path.home() / ".local" / "bin" / "opencode"):
        if candidate.exists():
            return str(candidate)
    return "opencode"


def opencode_model() -> str:
    return (os.environ.get("OMARCHY_GUARD_OPENCODE_MODEL") or DEFAULT_OPENCODE_MODEL).strip()


def hermes_bin() -> str:
    explicit = os.environ.get("OMARCHY_GUARD_HARNESS_BIN")
    if explicit:
        return explicit
    found = shutil.which("hermes")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "hermes"
    return str(local) if local.exists() else "hermes"


def guard_env() -> dict:
    return {**os.environ, "HERMES_HOME": str(hermes_home())}


# --------------------------------------------------------------------------- guard collectors


def guard_brief() -> dict:
    try:
        proc = subprocess.run(
            [guard_bin(), "overseer", "--json"],
            capture_output=True, text=True, timeout=50, env=guard_env(),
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
        "first_verdict": raw.get("first_verdict") if isinstance(raw.get("first_verdict"), dict) else None,
        "thermal_peak_c": raw.get("thermal_peak_c"),
    }


def guard_status() -> dict:
    """The guard's phase and what the updater's own receipt admits it did not finish."""
    try:
        proc = subprocess.run([guard_bin(), "status", "--json"], capture_output=True, text=True,
                              timeout=20, env=guard_env())
        doc = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {"error": clean_text(exc, 160)}
    return {"phase": doc.get("phase"), "updater": doc.get("updater"), "thermal": doc.get("thermal")}


def log_tail() -> str:
    candidates = []
    raw = read_json(run_file())
    if isinstance(raw, dict) and isinstance(raw.get("log_path"), str):
        candidates.insert(0, Path(raw["log_path"]))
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
    for path in candidates:
        try:
            if path.is_file():
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                return "\n".join(clean_text(line, 220) for line in lines[-90:])[-MAX_LOG_CHARS:]
        except OSError:
            continue
    return ""


def now_block() -> dict:
    return {
        "now_local": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "now_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


# --------------------------------------------------------------------------- common rules


COMMON_RULES = """HARD SAFETY RULES (never break):
- Respect POLICY below. A read-only job must not modify files, settings, services, packages or DBs —
  only inspect and report. A safe-fix job may run only the whitelisted safe actions its prompt names.
- Never print secrets (API keys, tokens, passwords, private keys, .env/auth.json contents). Never run
  raw `hermes update` (only `hermes-update-guard update ...`) and never pass `--force`. Never run
  `hermes-update-guard bless`, never run `export` to rewrite a baseline, and never start another guarded
  update yourself. Never edit guard-run.json, update receipts, markers or logs to make a check pass.
  Never remove packages, change SSH/auth/firewall/network settings, delete user data, or restart
  hermes-gateway unless explicitly allowed below.
- Every claim must come from a command you actually ran and its output. Use short timeouts and bounded
  output (e.g. `timeout 20 ... | tail -40`); never run interactive commands; never write files outside
  ~/.local/state.
- Finish with ONE JSON object and nothing after it:
  {"status":"<STATUSES>","headline":"<=110 chars","actions":["command -> result (<=160 chars)"],"notes":["<=180 chars"],"answer":"optional <=800 chars"}
  Use "answer" only for an `ask` job (or a concise explanation for others when useful)."""


# --------------------------------------------------------------------------- job context collectors


def collect_guard(trigger: str, query: str) -> dict:
    ctx = {
        "trigger": trigger,
        "hermes_home": str(hermes_home()),
        "guard_bin": guard_bin(),
        "tuning": read_json(tuning_file()) or {},
        "guard_brief": guard_brief(),
        "run": run_state(),
        "status": guard_status(),
        "log_tail": log_tail(),
    }
    if trigger == "start":
        # 5 s of clock/order slack: the guard writes guard-run.json right after launch.
        ctx["min_run_start_local"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 5))
    return ctx


def collect_health(trigger: str, query: str) -> dict:
    rc_u, out_u = run_cmd(["systemctl", "--user", "--failed", "--no-legend", "--plain"])
    rc_s, out_s = run_cmd(["systemctl", "--failed", "--no-legend", "--plain"])
    ec = Path("/sys/class/ec_su_axb35")
    fans = {}
    for f in ("fan1", "fan2", "fan3"):
        if (ec / f / "mode").exists():
            fans[f] = {
                "mode": read_text(ec / f / "mode"),
                "level": read_text(ec / f / "level"),
                "rpm": read_text(ec / f / "rpm"),
                "rampup": read_text(ec / f / "rampup_curve"),
                "rampdown": read_text(ec / f / "rampdown_curve"),
            }
    ft_path = Path.home() / ".local/state/evox2/fine-tune.jsonl"
    recent = []
    for ln in read_text(ft_path, 200000).splitlines()[-5:]:
        try:
            recent.append(json.loads(ln))
        except ValueError:
            continue
    tctl = read_tctl_c()  # by sensor name: hwmon numbering changes between boots
    return {
        "failed_user_units": [ln.split()[0] for ln in out_u.splitlines() if ln.strip()],
        "failed_system_units": [ln.split()[0] for ln in out_s.splitlines() if ln.strip()],
        "fine_tune_latest": read_text(Path.home() / ".local/state/evox2/fine-tune-latest.txt", 4000),
        "fine_tune_recent": recent,
        "ec_driver_present": (ec / "fan1" / "mode").exists(),
        "fans": fans,
        "ec_temp": read_text(ec / "temp1" / "temp"),
        "tctl_c": tctl,
        "thermal_timer": run_cmd(["systemctl", "--user", "is-active", "evox2-thermal-guard.timer"])[1],
    }


def collect_logs(trigger: str, query: str) -> dict:
    logs = hermes_home() / "logs"
    profiles = hermes_home() / "profiles"
    return {
        "log_dirs": [str(logs)] + [str(p / "logs") for p in sorted(profiles.iterdir()) if (p / "logs").is_dir()] if profiles.is_dir() else [str(logs)],
        "guard_logdiff": read_text(hermes_home() / "backups" / "guard-logsignals-since.json", 4000),
        "fine_tune_latest": read_text(Path.home() / ".local/state/evox2/fine-tune-latest.txt", 2000),
        "window_hours": 24,
    }


def collect_kernel(trigger: str, query: str) -> dict:
    ec = Path("/sys/class/ec_su_axb35")
    fans = {}
    for f in ("fan1", "fan2", "fan3"):
        if (ec / f / "mode").exists():
            fans[f] = {k: read_text(ec / f / k) for k in ("mode", "level", "rpm", "rampup_curve", "rampdown_curve")}
    return {
        "uname_r": run_cmd(["uname", "-r"])[1],
        "modinfo_path": run_cmd(["modinfo", "-n", "ec_su_axb35"])[1],
        "lsmod": run_cmd(["sh", "-c", "lsmod | grep '^ec_su_axb35' || true"])[1],
        "dkms_status": run_cmd(["dkms", "status"])[1],
        "fans": fans,
        "thermal_timer": run_cmd(["systemctl", "--user", "is-active", "evox2-thermal-guard.timer"])[1],
        "postboot_check": read_text(Path.home() / ".hermes/profiles/ofcrm/cache/evox2-postboot-verify.txt", 3000),
        "listening_guard_present": (Path.home() / ".local/bin/hermes-update-guard").is_file(),
    }


def collect_backup(trigger: str, query: str) -> dict:
    backups = Path.home() / "backups"
    archives = sorted(backups.glob("omarchy-custom-*.tar.gz")) if backups.is_dir() else []
    latest = backups / "omarchy-custom-latest.tar.gz"
    restore = sorted((hermes_home() / "backups").glob("pre-update-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    info = {
        "omarchy_backups": [{"name": a.name, "size_mb": round(a.stat().st_size / 1e6, 1), "mtime": int(a.stat().st_mtime)} for a in archives[-3:]],
        "latest_symlink": str(latest.resolve()) if latest.exists() else None,
        "latest_age_h": round((time.time() - latest.stat().st_mtime) / 3600, 1) if latest.exists() else None,
        "guard_restore_points": [],
        "guard_update_receipt": read_text(hermes_home() / "logs/update_receipts/latest-update.json", 2000),
    }
    for rp in restore[:2]:
        manifest = rp / "manifest.json"
        info["guard_restore_points"].append({
            "path": str(rp),
            "has_manifest": manifest.exists(),
            "entries": len(list(rp.iterdir())),
            "manifest_head": read_text(manifest, 1200),
        })
    return info


def collect_fleet(trigger: str, query: str) -> dict:
    home = hermes_home()
    dbs = [home / "state.db"] + sorted((home / "profiles").glob("*/state.db"))
    names = ["default"] + [p.parent.parent.name for p in dbs[1:]]
    return {
        "profiles": names,
        "profile_dbs": [str(p) for p in dbs if p.exists()],
        "guard_health_hint": "run: hermes-update-guard health (read-only) and inspect sqlite session_admissions per profile",
    }


def collect_omarchy(trigger: str, query: str) -> dict:
    shell = read_json(Path.home() / ".config/omarchy/shell.json") or {}
    layout = (shell.get("bar") or {}).get("layout") or {}
    plugins = []
    pdir = Path.home() / ".config/omarchy/plugins"
    if pdir.is_dir():
        for d in sorted(pdir.iterdir()):
            if (d / "manifest.json").is_file():
                rc, out = run_cmd(["omarchy", "plugin", "validate", str(d) + "/"], timeout=15)
                plugins.append({"id": d.name, "validate_rc": rc, "out": clean_text(out, 120)})
    return {
        "shell_json_valid": bool(shell),
        "bar_layout": {k: [i.get("id") for i in v] for k, v in layout.items() if isinstance(v, list)},
        "plugins": plugins,
        "disabled_plugin_source": "omarchy plugin list --json",
        "recent_shell_warn_hint": "journalctl --user -b --no-pager | grep 'omarchy-shell\\[' | filter known-benign scanner/socket/lock lines",
    }


def collect_ci(trigger: str, query: str) -> dict:
    repos = []
    for name, path in [("hermes-update-guard", Path.home() / "repos/hermes-update-guard"), ("omarchy-hermes-guard", Path.home() / "repos/omarchy-hermes-guard")]:
        if not path.is_dir():
            continue
        repos.append({
            "name": name,
            "path": str(path),
            "branch": run_cmd(["git", "-C", str(path), "status", "--short", "--branch"], timeout=10)[1],
            "head": run_cmd(["git", "-C", str(path), "log", "--oneline", "-1"], timeout=10)[1],
        })
    guard = Path.home() / ".local/bin/hermes-update-guard"
    dash = Path.home() / ".local/bin/hermes-guard-dashboard"
    return {
        "repos": repos,
        "installed_guard_version": run_cmd([str(guard), "--version"], timeout=10)[1] if guard.exists() else "missing",
        "installed_dashboard_version": run_cmd([str(dash), "--version"], timeout=10)[1] if dash.exists() else "missing",
        "open_prs_hint": "gh pr list --state open in ~/repos/hermes-update-guard and ~/repos/omarchy-hermes-guard; gh pr checks <n>",
    }


def collect_security(trigger: str, query: str) -> dict:
    sshd = run_cmd(["sh", "-c", "grep -RhE '^[[:space:]]*(PasswordAuthentication|PermitRootLogin|PubkeyAuthentication|PermitEmptyPasswords)' /etc/ssh/sshd_config /etc/ssh/sshd_config.d 2>/dev/null | sort -u"])[1]
    ports = run_cmd(["ss", "-tulpn"], timeout=10)[1]
    perms = []
    for p in [hermes_home() / ".env", hermes_home() / "config.yaml"] + sorted((hermes_home() / "profiles").glob("*/.env")) if (hermes_home() / "profiles").is_dir() else []:
        if p.exists():
            st = p.stat()
            perms.append({"path": str(p), "mode": oct(st.st_mode & 0o777)})
    return {
        "sshd_effective_lines": sshd[:2000],
        "listening_sockets": "\n".join(ports.splitlines()[:60]),
        "sensitive_file_perms": perms,
        "note": "Never print secret values; only report config/perms/ports.",
    }


def collect_ask(trigger: str, query: str) -> dict:
    return {"query": clean_text(query, 2000) or "(empty query)", "hint": "Use read-only terminal exploration; answer in the JSON `answer` field."}


def collect_tune(trigger: str, query: str) -> dict:
    path = Path.home() / ".local/state/evox2/fine-tune.jsonl"
    lines = read_text(path, 400000).splitlines()[-200:]
    parsed = []
    for ln in lines:
        try:
            parsed.append(json.loads(ln))
        except ValueError:
            continue
    status_counts: dict[str, int] = {}
    issue_counts: dict[str, int] = {}
    action_counts: dict[str, int] = {}
    for d in parsed:
        status_counts[str(d.get("status"))] = status_counts.get(str(d.get("status")), 0) + 1
        for i in d.get("issues") or []:
            issue_counts[str(i)] = issue_counts.get(str(i), 0) + 1
        for a in d.get("actions") or []:
            action_counts[str(a)] = action_counts.get(str(a), 0) + 1
    top = lambda m: sorted(m.items(), key=lambda kv: -kv[1])[:8]
    return {
        "runs_in_window": len(parsed),
        "status_counts": status_counts,
        "top_issues": top(issue_counts),
        "top_actions": top(action_counts),
        "recent_runs": parsed[-4:],
        "guard_plugin_repos": [str(Path.home() / "repos/hermes-update-guard"), str(Path.home() / "repos/omarchy-hermes-guard")],
    }


# --------------------------------------------------------------------------- job prompts

GUARD_PROMPT = """You are the OPENCODE OVERSEER for hermes-update-guard on this host.
You are a real coding agent with terminal/file tools. Your job is to supervise a guarded Hermes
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
- `outcome=success` does NOT mean the builds succeeded: Hermes exits 0 with a failed build. When
  status.updater.build_failed is true or the outcome says "BUT failed", the run is verified only if a
  fresh verify prints `builds ok`. Otherwise report blocked and name the stale product.
- When trigger is `start`, the guard just launched a NEW run. Poll guard-run.json until a run whose
  started_at is >= min_run_start_local appears (ignore any older finished run), then supervise it
  until finished_at is set. If no new run appears within 90 seconds, report blocked.
  (min_run_start_local is local wall-clock time a few seconds before this run started.)
- Poll with short sleeps (15-20s) in terminal commands; do not exceed your run budget (~20 min max).

SAFE FIXES you may perform yourself with the terminal tool:
1. Stale `.hermes-update*` markers or dead-pid receipts: `hermes-update-guard quarantine --receipts --apply`.
2. Re-run verification: `hermes-update-guard verify`.
3. Provider drift: inspect `hermes-update-guard diff --baseline golden` and `diff --baseline last-known`
   and the profile configs read-only. NEVER run `bless`, NEVER run `export` to rewrite the baseline, and
   NEVER start another guarded update; report the drift and the exact commands the operator should run.
4. An OWED BUILD is finished by the operator with `hermes-update-guard update`, never by you: report
   blocked with that command. Never run a build yourself.
   Low-risk local issues clearly caused by the update (a failed local unit with a missing path, a
   stale duplicate launcher): repair only if it cannot affect user data,
   credentials, auth/network or product state; record every command and result. Do not uninstall
   packages, edit SSH/auth/network, delete user data, or restart the gateway.
5. There is no automatic retry. If a new attempt is needed, report blocked with the exact operator
   command; only the operator presses retry.
"""

HEALTH_PROMPT = """JOB health — SYSTEM DOCTOR (policy: SAFE-FIX, bounded whitelist)

Goal: triage this EVO-X2 Omarchy host's health and explain causes:
- failed system/user units; thermal guard + fine-tune latest report (`~/.local/state/evox2/fine-tune-latest.txt`, `~/.local/state/evox2/fine-tune.jsonl`)
- EC fan driver/curve + temperatures (`/sys/class/ec_su_axb35`, `sensors`)
- disk space (`df -h /home`), memory
- Omarchy plugins validation (`omarchy plugin validate <dir>/`, note superwhisper-panel is a vendor symlink the validator rejects; skip it or check target) + recent `omarchy-shell` QML warnings (ignore known-benign scanner/socket/lock/pam lines)
- Hermes guard drift (`hermes-update-guard diff --baseline golden` / `last-known`, read-only) and last guarded run state
- Hermes gateway active + recent errors (`journalctl --user -u hermes-gateway.service`, errors.log tail)
Whitelisted safe fixes you MAY run when clearly needed:
- `python3 ~/.local/bin/evox2-fine-tune.py` (runs the documented safe self-heal)
- `systemctl --user start evox2-thermal-guard.timer` if inactive
- `systemctl --user enable --now evox2-postboot-verify.service` if disabled
- re-apply fan curve writes only if `/sys/class/ec_su_axb35/fan1/mode` is writable by the current user
- `omarchy-shell shell reloadPlugins` or `omarchy restart shell` ONLY if quickshell is dead or a QML error breaks the bar
Otherwise report only. Never bless drift, never run hermes update, never remove packages, never touch SSH/auth/network.
Status: "ok" (healthy), "warn" (issues found but not fixed), "fixed" (you applied a safe fix), "blocked" (needs owner)."""

LOGS_PROMPT = f"""JOB logs — NIGHTLY LOG DIGEST (policy: READ-ONLY)

Goal: digest Hermes logs from the last 24 hours across the main home and all profiles. Use the
context paths; inspect recent lines quickly (e.g. `find ... -name '*.log*' -mmin -1440`, `tail`,
`grep -c`). Focus on:
- repeated/new WARNING/ERROR/EXCEPTION signatures and which profile(s) they come from
- what is NEW vs known noise (old build-failure traces, deprecation notices, restart transients)
- likely root cause and a concrete suggested code/config fix (ticket text) per top issue
- do NOT run `hermes-update-guard snapshot-logs` or edit anything; do NOT print secrets/tokens.
Status: "ok" (nothing notable), "warn" (notable recurring/new issues), "blocked" (cannot read logs)."""

KERNEL_PROMPT = """JOB kernel — KERNEL-UPDATE POSTFLIGHT (policy: READ-ONLY, report; thermal timer start allowed)

Goal: after a rolling kernel update, prove the out-of-tree EC fan driver + curve survived:
- `uname -r` must equal the `vermagic` of `modinfo ec_su_axb35` (`modinfo -n ec_su_axb35` must exist for the running kernel)
- module loaded (`lsmod | grep '^ec_su_axb35'`), DKMS entry installed (`dkms status`), `/etc/modules-load.d/ec_su_axb35.conf`
- `/sys/class/ec_su_axb35/fan1..3`: mode=curve, rampup=36,44,52,60,68, rampdown=32,40,48,56,64, sane rpm
- `evox2-thermal-guard.timer` active; `evox2-postboot-verify.txt` result; `evox2-fan-curve*` units active
If any check fails, report exactly what is missing and the recovery command; you may start an
inactive `evox2-thermal-guard.timer` (`systemctl --user start ...`) only. Do not modprobe/rebuild
(needs root), do not run pacman, do not change anything else.
Status: "ok", "warn", "fixed" (only if you started the timer), "blocked"."""

BACKUP_PROMPT = """JOB backup — BACKUP VERIFIER (policy: SAFE-FIX limited to backup refresh)

Goal: verify restore points:
- `~/backups/omarchy-custom-latest.tar.gz` resolves to the newest `omarchy-custom-*.tar.gz`, age < 7 days,
  size plausible, and `tar -tzf <archive> | wc -l` succeeds with a meaningful file count
- newest `~/.hermes/backups/pre-update-*` restore point: manifest present/COMPLETE, DB files and
  .env/auth.json secrets present (non-empty), `manifest.json` consistent with directory; do NOT print secrets
- newest guard update receipt not in a running state (`~/.hermes/logs/update_receipts/`)
Safe fix you may run: if the omarchy-custom archive is missing, >7 days old or corrupt, run
`python3 ~/.local/bin/evox2-fine-tune.py` (refresh path) and re-check; never delete old backups.
Do not run heavy SQLite integrity scans over multi-GB restore-point DBs unless they finish in <60s.
Status: "ok", "warn", "fixed" (refreshed), "blocked"."""

FLEET_PROMPT = """JOB fleet — HERMES FLEET DOCTOR (policy: READ-ONLY)

Goal: health of the Hermes fleet's sessions/transcripts (read-only):
- run `hermes-update-guard health` (or inspect profile state.db with sqlite3 read-only) for dup live rows
  (same message_uid in same session with active=1), achive bloat, stuck compression sessions
- per profile `session_admissions`: unknown (blocked/lost turns), queued behind unknown, stale started
- recent gateway/errors log anomalies (unknown_execution, queue stuck, crash loops)
- sizes of scratch/cache dirs and any obvious bloat (report only)
Suggest exact safe commands/fixes (e.g. `hermes sessions discard <session> --yes` for a human to run);
do NOT mutate DBs, do not discard/prune/delete sessions, do not restart gateway.
Status: "ok", "warn", "blocked"."""

OMARCHY_PROMPT = """JOB omarchy — OMARCHY BAR/PLUGIN DOCTOR (policy: READ-ONLY)

Goal: validate the Omarchy shell/bar configuration:
- run `omarchy plugin validate <plugin>/` on every plugin folder (superwhisper-panel is a vendor symlink the validator rejects; skip it); list enabled/disabled via `omarchy plugin list --json`
- check `~/.config/omarchy/shell.json` is valid JSON, bar layout widgets reference real/enabled plugins,
  look for unused/conflicting/duplicate stat widgets
- scan today's `omarchy-shell` journal for unexpected QML/reference/binding errors (ignore known-benign
  qmlscanner "outside of config folder", socket PeerClosedError, portal, lock-screen contentItem warnings)
- check quickshell process is alive and bar window exists? report what you can measure.
Report concrete suggestions; do NOT edit shell.json, do NOT restart shell, do NOT disable/enable plugins.
Status: "ok", "warn", "blocked"."""

CI_PROMPT = """JOB ci — RELEASE/CI GUARDIAN (policy: READ-ONLY)

Goal: report repo and release health:
- in `~/repos/hermes-update-guard` and `~/repos/omarchy-hermes-guard`: `git status --short --branch`,
  HEAD vs origin (behind/ahead), unpushed commits; `gh pr list --state open` and `gh pr checks <n>` for open PRs
- compare installed `hermes-update-guard --version`, dashboard version, repo Cargo.toml versions, and binary mtimes
  (`~/.local/bin/...` vs repo target/release if present)
- flag any red/pending CI, drifted installs, or dirty trees. Do NOT push, merge, tag, release or edit repos.
Status: "ok", "warn", "blocked"."""

SECURITY_PROMPT = """JOB security — SECURITY AUDIT (policy: READ-ONLY REPORT)

Goal: a concise, non-destructive security audit of this workstation:
- SSH server config: `PasswordAuthentication`, `PermitRootLogin`, `PubkeyAuthentication`, `PermitEmptyPasswords`
  (read `/etc/ssh/sshd_config` + `sshd_config.d/`; never change them)
- listening TCP/UDP sockets (`ss -tulpn`; summarize exposed services/addresses, note tailnet 100.x/localhost vs public)
- file permissions of Hermes secrets/configs (`~/.hermes/.env`, `auth.json`, `profiles/*/.env`,
  `~/.hermes/profiles/*/config.yaml`) — report mode/owner problems; NEVER print secret values
- obvious world-writable or secret-leaking files in `~/.config/omarchy`, `~/.hermes` (bounded find)
- sudoers/NOPASSWD summary if readable (`sudo -n -l` may work)
Report prioritized findings with exact remediation suggestions for the owner. Make no changes whatsoever.
Status: "ok", "warn", "blocked"."""

ASK_PROMPT = """JOB ask — BAR ASSISTANT (policy: READ-ONLY)

Goal: answer the operator's QUESTION in the context `query` about this Omarchy/EVO-X2/Hermes host.
Explore with read-only commands (`sensors`, `systemctl status`, `journalctl`, `df`, `hermes-update-guard`
read-only subcommands, config files — never print secrets). Be concise and concrete: put the direct
answer in the JSON `answer` field (<=800 chars), with supporting evidence in notes/actions.
If the answer requires a change, explain the exact safe command or guard job to run, but DO NOT
perform any modification, install, update, restart or delete.
Status: "ok" (answered), "warn" (answered with a warning/issue found), "blocked" (cannot determine)."""

TUNE_PROMPT = """JOB tune — SELF-TUNING ANALYST (policy: READ-ONLY)

Goal: turn the fine-tune history into real improvements:
- analyze the `fine_tune_recent` / top issues/actions in context and `~/.local/state/evox2/fine-tune.jsonl`
  (last 200 runs) — recurring warnings, false positives, checks that repeatedly self-heal, new failure classes
- cross-check the guard/plugin/dashboard repos (`~/repos/hermes-update-guard`, `~/repos/omarchy-hermes-guard`)
  and installed logs where useful (read-only)
- propose 1-5 concrete, prioritized code/config changes with evidence (file/function + problem + fix + test idea)
- note false-positive filters in fine-tune.py or guard logsignals that need tuning
Do NOT edit any file, commit, push, or run updates. Put the top proposal summary in `answer`.
Status: "ok" (no changes needed), "warn" (improvements proposed), "blocked"."""


# --------------------------------------------------------------------------- job registry

JOBS = {
    "guard": {
        "title": "Guarded Hermes update overseer",
        "policy": "safe-fix",
        "prompt": GUARD_PROMPT,
        "collect": collect_guard,
        "statuses": ("clear", "watching", "fixed", "blocked"),
        "budget": 1500,
        "turns": 40,
    },
    "health": {
        "title": "System doctor / health triage",
        "policy": "safe-fix",
        "prompt": HEALTH_PROMPT,
        "collect": collect_health,
        "statuses": ("ok", "warn", "fixed", "blocked"),
        "budget": 420,
        "turns": 18,
    },
    "logs": {
        "title": "Nightly log digest",
        "policy": "read-only",
        "prompt": LOGS_PROMPT,
        "collect": collect_logs,
        "statuses": ("ok", "warn", "blocked"),
        "budget": 420,
        "turns": 18,
    },
    "kernel": {
        "title": "Kernel-update postflight",
        "policy": "read-only (+ start thermal timer)",
        "prompt": KERNEL_PROMPT,
        "collect": collect_kernel,
        "statuses": ("ok", "warn", "fixed", "blocked"),
        "budget": 300,
        "turns": 14,
    },
    "backup": {
        "title": "Backup verifier",
        "policy": "safe-fix (refresh only)",
        "prompt": BACKUP_PROMPT,
        "collect": collect_backup,
        "statuses": ("ok", "warn", "fixed", "blocked"),
        "budget": 420,
        "turns": 16,
    },
    "fleet": {
        "title": "Hermes fleet doctor",
        "policy": "read-only",
        "prompt": FLEET_PROMPT,
        "collect": collect_fleet,
        "statuses": ("ok", "warn", "blocked"),
        "budget": 420,
        "turns": 18,
    },
    "omarchy": {
        "title": "Omarchy bar/plugin doctor",
        "policy": "read-only",
        "prompt": OMARCHY_PROMPT,
        "collect": collect_omarchy,
        "statuses": ("ok", "warn", "blocked"),
        "budget": 360,
        "turns": 16,
    },
    "ci": {
        "title": "Release / CI guardian",
        "policy": "read-only",
        "prompt": CI_PROMPT,
        "collect": collect_ci,
        "statuses": ("ok", "warn", "blocked"),
        "budget": 300,
        "turns": 14,
    },
    "security": {
        "title": "Security audit",
        "policy": "read-only",
        "prompt": SECURITY_PROMPT,
        "collect": collect_security,
        "statuses": ("ok", "warn", "blocked"),
        "budget": 360,
        "turns": 16,
    },
    "ask": {
        "title": "Bar assistant",
        "policy": "read-only",
        "prompt": ASK_PROMPT,
        "collect": collect_ask,
        "statuses": ("ok", "warn", "blocked"),
        "budget": 420,
        "turns": 18,
        "needs_query": True,
    },
    "tune": {
        "title": "Self-tuning analyst",
        "policy": "read-only",
        "prompt": TUNE_PROMPT,
        "collect": collect_tune,
        "statuses": ("ok", "warn", "blocked"),
        "budget": 420,
        "turns": 18,
    },
}


# --------------------------------------------------------------------------- prompt + parse


def build_context(job: str, trigger: str, query: str) -> dict:
    spec = JOBS[job]
    ctx = {"job": job, "title": spec["title"], "policy": spec["policy"], **now_block()}
    try:
        extra = spec["collect"](trigger, query)
    except Exception as exc:  # collector must never abort the run
        extra = {"collector_error": clean_text(exc, 200)}
    ctx.update(extra)
    return ctx


def build_prompt(job: str, trigger: str, query: str) -> str:
    spec = JOBS[job]
    ctx = build_context(job, trigger, query)
    body = json.dumps(ctx, ensure_ascii=False, indent=1)
    if len(body.encode("utf-8")) > MAX_BODY:
        for key in ("log_tail", "guard_logdiff", "fine_tune_latest"):
            ctx.pop(key, None)
        ctx["context_truncated"] = True
        body = json.dumps(ctx, ensure_ascii=False, indent=1)
        if len(body.encode("utf-8")) > MAX_BODY:
            ctx["guard_brief"] = {"truncated": True}
            ctx["run"] = {"truncated": True}
            body = json.dumps(ctx, ensure_ascii=False, indent=1)
    statuses = "|".join(spec["statuses"])
    rules = COMMON_RULES.replace("POLICY below", f"POLICY ({spec['policy']}) below").replace("<STATUSES>", statuses)
    return (
        f"{spec['prompt']}\n\n{rules}\n"
        f"JOB: {job} — {spec['title']} (trigger={trigger}, policy={spec['policy']}, statuses: {statuses})\n"
        f"MEASURED STATE (collected just now):\n{body}\n"
    )


def extract_last_json(text: str, statuses: tuple[str, ...] = ()) -> dict:
    decoder = json.JSONDecoder()
    best = None
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if not isinstance(obj, dict) or "status" not in obj:
            continue
        status = str(obj.get("status") or "").strip().lower()
        # Ignore the prompt's schema placeholder and tool-output JSON that is not a verdict.
        if not status or "|" in status or status.startswith("<"):
            continue
        if statuses and status not in statuses:
            continue
        best = obj
    if best is None:
        raise ValueError("no JSON verdict object in the harness answer")
    return best


def validate(job: str, data: dict) -> dict:
    spec = JOBS[job]
    status = str(data.get("status", "")).strip().lower()
    if status not in spec["statuses"]:
        status = "blocked"
    actions = [clean_text(a, 160) for a in (data.get("actions") or []) if clean_text(a or "", 160)][:12]
    notes = [clean_text(n, 180) for n in (data.get("notes") or []) if clean_text(n or "", 180)][:8]
    out = {
        "status": status,
        "headline": clean_text(data.get("headline") or "", 110) or "no headline",
        "actions": actions,
        "notes": notes,
    }
    if isinstance(data.get("answer"), str) and data["answer"].strip():
        out["answer"] = clean_text(data["answer"], 800)
    return out


# --------------------------------------------------------------------------- commands


def cmd_run(job: str, trigger: str, query: str, print_prompt: bool = False) -> int:
    if job not in JOBS:
        print(f"unknown job '{job}'. Known: {', '.join(JOBS)}", file=sys.stderr)
        return 2
    spec = JOBS[job]
    backend = harness_backend()
    if spec.get("needs_query") and not query.strip() and not print_prompt:
        doc = {
            "at": int(time.time()), "trigger": trigger, "agent": backend, "job": job,
            "status": "blocked", "headline": "ask job needs --query TEXT", "actions": [], "notes": [],
            "state": "blocked", "duration_s": 0,
        }
        write_atomic(harness_file(job), json.dumps(doc, ensure_ascii=False, indent=1))
        return 0

    prompt = build_prompt(job, trigger, query)
    if print_prompt:
        print(prompt)
        return 0

    lock = acquire_lock()
    if lock is None:
        # A harness run is already supervising; never run two.
        return 0

    base = {"at": int(time.time()), "trigger": trigger, "agent": backend, "job": job}
    budget = int(os.environ.get("OMARCHY_GUARD_HARNESS_BUDGET") or spec["budget"])
    turns = int(os.environ.get("OMARCHY_GUARD_HARNESS_TURNS") or spec["turns"])
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    blocked_tctl = wait_until_cool()
    if blocked_tctl is not None:
        doc = {
            **base,
            "status": "blocked",
            "headline": f"thermal guard: Tctl {blocked_tctl:.1f}°C >= {thermal_limit_c():.0f}°C — wait for cooldown",
            "actions": [],
            "notes": [
                f"thermal preflight blocked {backend} before launch; start at <= 55°C",
                "override: OMARCHY_GUARD_IGNORE_THERMAL=1 (not recommended)",
            ],
            "state": "blocked",
            "session_id": "",
            "duration_s": 0,
            "thermal_c": round(blocked_tctl, 1),
        }
        write_atomic(harness_file(job), json.dumps(doc, ensure_ascii=False, indent=1))
        append_log(f"\n=== harness {stamp} job={job} trigger={trigger} thermal-block tctl={blocked_tctl:.1f} ===\n")
        return 0

    prompt_path = state_dir() / f"harness-prompt-{job}.txt"
    write_atomic(prompt_path, prompt)

    env = {**os.environ, "HERMES_HOME": str(hermes_home())}
    if backend == "opencode":
        # Pass the brief by attached file (0600) instead of argv: /proc/<pid>/cmdline
        # is world-readable and the brief can be large.
        cmd = [
            opencode_bin(), "run", "--auto", "--archived",
            "--model", opencode_model(),
            "--title", f"hermes-guard {job} {trigger}",
            "--file", str(prompt_path),
            "Follow the attached guard brief exactly. Return ONLY the required JSON verdict as your final message.",
        ]
    else:
        cmd = [
            hermes_bin(), "chat", "--query-file", str(prompt_path), "--oneshot", "--quiet",
            "--yolo", "-t", "terminal", "--format", "text",
            "--max-turns", str(turns), "--run-budget", str(budget),
        ]
    unit = f"omarchy-guard-{job}-{os.getpid()}"
    cmd = scoped_command(cmd, unit)
    started = time.time()
    rc, raw = run_captured(cmd, budget + 120, env=env, cwd=str(Path.home()),
                           unit=unit if cmd[0].endswith("systemd-run") else "")
    if rc == -1 and raw.startswith("could not launch: "):
        raw = f"could not launch {backend}: {raw[len('could not launch: '):]}"
    append_log(
        f"\n=== harness {stamp} job={job} trigger={trigger} rc={rc} dur={int(time.time()-started)}s ===\n"
        + raw[-120000:]
    )

    session = ""
    m = re.search(r"session_id:\s*(\S+)", raw)
    if m:
        session = m.group(1).strip()
    raw_statuses = spec.get("statuses")
    allowed_statuses = tuple(str(x) for x in raw_statuses) if isinstance(raw_statuses, (tuple, list)) else ()
    try:
        result = validate(job, extract_last_json(raw, allowed_statuses))
    except ValueError as exc:
        result = {
            "status": "blocked",
            "headline": f"{job} answer unreadable",
            "actions": [],
            "notes": [clean_text(str(exc), 160), clean_text(raw.strip().splitlines()[-1] if raw.strip() else "no output", 160)],
        }
    doc = {
        **base, **result,
        "state": "ok" if result["status"] != "blocked" else "blocked",
        "session_id": session,
        "duration_s": int(time.time() - started),
    }
    write_atomic(harness_file(job), json.dumps(doc, ensure_ascii=False, indent=1))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="harness.py")
    parser.add_argument("command", nargs="?", default="run")
    parser.add_argument("--job", default="guard")
    parser.add_argument("--trigger", default="manual")
    parser.add_argument("--query", default="")
    parser.add_argument("--print-prompt", action="store_true")
    args = parser.parse_args()
    if args.command == "jobs":
        print(json.dumps({k: {"title": v["title"], "policy": v["policy"], "statuses": v["statuses"]} for k, v in JOBS.items()}, indent=1))
        return 0
    if args.command == "show":
        path = harness_file(args.job)
        print(path.read_text(encoding="utf-8") if path.exists() else "{}")
        return 0
    if args.command == "run":
        return cmd_run(args.job, args.trigger, args.query, print_prompt=args.print_prompt)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
