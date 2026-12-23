# omarchy-hermes-guard

**A Hermes Agent update, from the Omarchy bar — with a DeepSeek overseer reading the whole run.**

`hermes-update-guard` already gates an update with preflight, a WAL-safe backup and a verify pass,
and writes each stage to `guard-run.json`. This plugin puts that on the bar: one mark, one control
room, one **START** button. While the guard runs, a DeepSeek overseer reads the measured state and
the log tail and answers three things — did this run pass, what (if anything) is wrong, and which
one of a fixed set of moves should the operator make next. The operator picks one. The model never
names a command.

<p align="center"><img src="assets/flow.svg" width="100%" alt="omarchy-hermes-guard flow: 01 START (bar mark HG, click opens the control room, START runs hermes-update-guard update --detached --close-desktop) → 02 GUARD (preflight, export, backup, update, verify; guard-run.json; one stage at a time) → 03 OVERSEER (hermes-update-guard overseer --json + run state + log tail → DeepSeek; it reads, never runs) → 04 CHOOSE (verdict clear / watch / stop; choices retry, quarantine, verify, open_log, stop) → 05 TUNE (keep N restore points, full backup on/off, close desktop on/off; applied to the next START only). What the overseer may not do: it never names a command — it answers an action id from a fixed allowlist; the widget maps that id to a command it owns."></p>

## Install

```bash
omarchy plugin add https://github.com/MCPVOT/omarchy-hermes-guard.git --enable
omarchy bar put mcpvot.guard --section right
```

Requirements:

- [`hermes-update-guard`](https://github.com/MCPVOT/hermes-update-guard) on `PATH` (built against
  **0.8.9**, which adds `status --json`; older binaries still work with the widget's file fallback)
- `python3` (the overseer bridge is stdlib-only — no pip install)
- an OpenRouter key: `OPENROUTER_API_KEY` in the environment, `~/.hermes/profiles/mcpvot/.env` or
  `~/.hermes/.env`. The model defaults to `deepseek/deepseek-v4.1-flash-1214`.

## The bar mark

| mark | colour | meaning |
| --- | --- | --- |
| `HG` | grey | idle — no run recorded |
| `HG▸` | cyan | a run is in progress (`preflight…`, `backup…`, `update…`) |
| `HG` | green | the last run is **verified** — `exit_code` 0, no blockers, no failed stage |
| `HG!` | red | the last run stopped (blockers, a failed stage, or a non-zero exit) |
| `HG?` | amber | interrupted — a stage is `active` but the state file stopped moving |

## The control room

<p align="center"><img src="docs/guard-verified.png" width="420" alt="verified: HERMES GUARD verified, five green stage bars, START GUARDED UPDATE, OVERSEER · DEEPSEEK clear with notes, TUNE row, log tail"></p>

<p align="center"><img src="docs/guard-stopped.png" width="420" alt="stopped: backup stage red, blocker line, OVERSEER · DEEPSEEK stop with three choice buttons: Quarantine stale markers, Open update log, Leave as is"></p>

A click (or `omarchy-shell mcpvot.guard toggle`) opens the card:

- **header** — `HERMES GUARD`, the state word, the guard version
- **stage rail** — `preflight · export · backup · update · verify`, each lit from the guard's own
  `guard-run.json`; the active one pulses (motion is `Style.duration`, so it holds still when
  animations are off)
- **START** — runs `hermes-update-guard update --detached`, plus the flags the TUNE row sets
- **ASK** — re-reads the state through the overseer right now
- **DASH** — opens/focuses the `hermes-update-guard dashboard` watch window (same viewer the guard opens on update; single instance)
- **OPENCODE** — runs OpenCode (`scripts/harness.py`; Hermes Agent remains behind `OMARCHY_GUARD_HARNESS_BACKEND=hermes`) to supervise the run and apply safe fixes itself
- **blocker line** — the first blocker (red), the first warning (amber), or the last `verify` output
- **OVERSEER · DEEPSEEK** — verdict (`clear` / `watch` / `stop` / `unknown`) with the age of the
  reading, a one-line headline, up to four notes, and — when the verdict is `stop` — up to three
  **choice buttons**
- **TUNE** — `keep N`, `✓ full backup`, `✓ close desktop`
- **OPENCODE OVERSEER** — status (`clear` / `watching` / `fixed` / `blocked`), age, headline, actions taken and notes from OpenCode
- **log tail** — the last four lines of `guard-update.log`, trimmed to fit

### Generic job framework

`scripts/harness.py run --job <name>` runs a job-specific agent turn (OpenCode CLI by default;
`OMARCHY_GUARD_HARNESS_BACKEND=hermes` selects Hermes Agent) with its own prompt,
policy, statuses, turn/budget limits, context collector, lock (`harness.lock`) and log
(`harness.log`). `guard` (default) writes `harness.json`; other jobs write `harness-<job>.json`.
`guard` remains the widget/dashboard contract; all jobs are read-only unless their prompt says
`safe-fix`, and each has an explicit safety policy.

| job | policy | what it does |
|---|---|---|
| `guard` | safe-fix | supervise a guarded update; verify/quarantine/bless-drift/repair/retry once (default; widget triggers) |
| `health` | safe-fix | system doctor: failed units, fans/thermal, disk, plugins/QML, guard drift, gateway |
| `logs` | read-only | nightly log digest: recurring warnings/errors across profiles, new vs noise, suggested fixes |
| `kernel` | read-only | kernel-update postflight: EC module vermagic/load, fan curve, thermal guard |
| `backup` | safe-fix (refresh only) | verify omarchy-custom archive + guard restore point manifest; refresh stale backup |
| `fleet` | read-only | Hermes fleet doctor: context health, dup rows, unknown/queued admissions, scratch bloat |
| `omarchy` | read-only | Omarchy bar/plugin doctor: validate plugins, shell JSON/layout, QML warnings |
| `ci` | read-only | repo vs origin, open PR checks, installed binary vs repo version |
| `security` | read-only | SSH config, listening ports, sensitive file perms; never prints secrets |
| `ask` | read-only | answer a question (`--query "..."`) with read-only exploration |
| `tune` | read-only | analyze `fine-tune.jsonl` trends, propose concrete code/config fixes |

```bash
python3 scripts/harness.py jobs                         # list jobs
python3 scripts/harness.py run --job health             # system doctor
python3 scripts/harness.py run --job ask --query "why is disk usage growing?"
python3 scripts/harness.py show --job health            # last JSON result
```

### OpenCode oversight

The DeepSeek overseer only reads and offers buttons. **OpenCode** is a real coding-agent turn
with tools and a bounded budget (`scripts/harness.py`; OpenCode CLI `opencode run --auto
--archived` by default, Hermes Agent with `OMARCHY_GUARD_HARNESS_BACKEND=hermes`):

1. builds a compact brief from `hermes-update-guard overseer --json`, `guard-run.json`, the recent
   log tail and the tuning file
2. runs OpenCode (`opencode run --auto --archived --model openrouter/deepseek/deepseek-v4.1-flash-1214#high --title … --file <brief> "Follow the attached guard brief exactly…"`)
   or, for the Hermes backend, `hermes chat --query-file … --oneshot --quiet --yolo --max-turns N --run-budget S`
3. parses the final JSON verdict and writes `~/.local/state/omarchy-guard/harness.json`
   (also read by the dashboard window)

It is **operator-triggered** (OPENCODE button or `harness.py run`); it does not start automatically.
The DeepSeek overseer may offer a `harness` choice when a failure needs diagnosis and a safe repair.
The prompt carries the guard's hard rules: never run raw `hermes update` / `--force`, never edit
receipts/markers to fake a pass, never touch an active run, no gateway restarts mid-update. Safe
fixes it may run: `quarantine --apply`, `verify`, low-risk local repairs, and at most one guarded
retry after a fix. Every command it runs is listed in `actions`.

**Safety around the agent run:** the brief is passed as a 0600 attached file, not in argv;
`harness.log` is redacted and rotates at 2 MB; a timeout kills the named scope and the process
group; and the agent runs under `systemd-run --user --scope --unit=omarchy-guard-<job>-<pid>
-p CPUQuota=75% -p CPUQuotaPeriodSec=10ms` on Linux. Before launching, `harness.py` waits for the
package to read **under 70 °C three times in a row** (up to 3 min, then refuses with the reading).
The quota was chosen by measurement on the EVO-X2: the previous 200% at systemd's default 100 ms
period peaked at 88 °C, 75% with a 10 ms period at 80 °C. The Tctl sensor is found by name (`k10temp`, `Tctl`), not by hwmon number.
Overrides: `OMARCHY_GUARD_IGNORE_THERMAL=1`, `OMARCHY_GUARD_THERMAL_BLOCK_C=<C>`,
`OMARCHY_GUARD_CPU_QUOTA=<systemd quota>`, `OMARCHY_GUARD_NO_CPU_SCOPE=1`.

## Status contract and liveness

The guard now exposes one read-only contract:

```bash
hermes-update-guard status --json   # schema_version 1
```

It returns `phase`, the last `run` (with `guard_pid_alive`, and `guard_pid_verified` from
`/proc/<pid>/cmdline`, never a recycled PID; a finished run is always `alive=false`), `baseline`
age, the proven `backup` target (device, fstype, mount, free bytes, or a refusal reason),
`thermal.tctl_c`, `updater` (the newest receipt's failed stages and owed steps, because
`outcome: success` is written even when every build failed), and — inside `run` — `first_verdict`
(what the run itself concluded, kept after a later re-verify passes) and `thermal_peak_c`.
`phase` is `running | interrupted | verified | failed | unknown`; `interrupted` is an unfinished
run whose guard process is gone.

The widget polls it while open or while a run is live (5 s) and uses it for:

- **PID truth** — whether a run is actually alive, interrupted, or stalled
- **Tctl badge** in the header (green < 55 °C, amber 55–70 °C, red ≥ 70 °C), shown only while
  the reading is under 15 s old: a stale reading is never reported as the current temperature
- **START** — sends `hermes-update-guard update --detached` **unwrapped**. The guard (0.9.0+)
  owns temperature and CPU: it waits for ≤ 65 °C (`HERMES_GUARD_START_C`), re-execs itself into
  its own `hermes-update-guard-<label>-<pid>.scope` (so a gateway restart cannot kill it), runs
  at `CPUQuota=75%` with a 10 ms period, and cuts the quota to 20% when the package reaches
  `HERMES_GUARD_HOT_C` (78 °C). A refused start (another run holds the lock) prints its reason
  and the widget shows it in the blocker line.

## The overseer

The widget never talks to a model itself. It runs [`scripts/overseer.py`](scripts/overseer.py), which:

1. runs `hermes-update-guard overseer --json` — the guard's own measured brief
2. adds `~/.hermes/backups/guard-run.json` (stages, blockers, warnings, exit code) and the tail of
   `guard-update.log`
3. sends that, with the current tuning, to DeepSeek on OpenRouter
4. validates the answer and writes one file the widget reads: `overseer.json`

The read-only overseer runs on **start** (once the new run state actually exists), when the run
**finishes**, after a choice action, and on **ASK**. OpenCode runs only when the
operator clicks **OPENCODE** or picks a `harness` choice, and it never retries or blesses on its own.

### What it may answer

```json
{
  "verdict": "stop",
  "headline": "Backup failed: 2 stale .hermes-update markers blocked the run",
  "notes": ["Run 20261219-231502 exited 1 at backup; nothing was touched, update and verify never ran."],
  "choices": [
    {"action": "quarantine", "label": "Quarantine stale markers", "why": "Moves the 2 stale markers to backups/update-state-quarantine/."},
    {"action": "open_log", "label": "Open update log", "why": "Review the failure detail before deciding on a retry."},
    {"action": "stop", "label": "Leave as is", "why": "Do nothing now."}
  ],
  "tuning": {"keep": null, "no_secrets": null, "close_desktop": true}
}
```

`action` must be one of six ids, and the **widget** maps each id to a command it already owns:

| action | what the widget runs |
| --- | --- |
| `retry` | the same START command, only when the run is not live |
| `quarantine` | `hermes-update-guard quarantine --receipts --apply`, then a fresh reading |
| `verify` | `hermes-update-guard verify`, its last lines shown in the blocker line, then a fresh reading |
| `harness` | starts manual OpenCode oversight (never auto-started, never auto-retries or blesses) |
| `open_log` | `xdg-open` on the update log |
| `stop` | clears the buttons; nothing runs |

Everything the model returns is untrusted text: lengths are capped, the verdict is checked against
`clear|watch|stop`, unknown actions are dropped, the notes are rendered with `Text.PlainText`, and a
failed or malformed answer still writes a document (`verdict: "unknown"`, `error: "…"`) so the card
says so instead of hanging. The system prompt forbids `--force`, receipt edits and "retry while a
run is live"; the allowlist is the part that is enforced.

### Environment overrides

| variable | default |
| --- | --- |
| `OMARCHY_GUARD_MODEL` | `deepseek/deepseek-v4.1-flash-1214` |
| `OMARCHY_GUARD_ENDPOINT` | `https://openrouter.ai/api/v1/chat/completions` |
| `OMARCHY_GUARD_API_KEY` | explicit cloud key override (never printed) |
| `OMARCHY_GUARD_LOCAL_KEY` | bearer sent to a loopback endpoint (default `local`; cloud key is never sent there) |
| `OMARCHY_GUARD_TIMEOUT_S` | 45 cloud / 70 loopback (override) |
| `OMARCHY_GUARD_MAX_TOKENS` | 900 cloud / 512 loopback (override) |
| `OMARCHY_GUARD_STATE_DIR` | `$XDG_STATE_HOME/omarchy-guard` or `~/.local/state/omarchy-guard` |
| `OMARCHY_GUARD_HERMES_HOME` | `$HERMES_HOME` when it looks like a root home, else `~/.hermes` |
| `HERMES_PROFILE` | `mcpvot` (which profile's `.env` is read for the key) |
| `OMARCHY_GUARD_BIN` | `hermes-update-guard` |
| `OPENROUTER_API_KEY` | — read from that profile's `.env` if unset |

### Optional local iGPU mode (draft / fallback)

The overseer can call the EVO-X2 utility lane instead of OpenRouter by pointing it at loopback;
no cloud key is required or sent there, the timeout defaults to 70 s, max_tokens to 512, and the
log tail is trimmed to 8 lines:

```bash
export OMARCHY_GUARD_ENDPOINT=http://127.0.0.1:8082/v1/chat/completions
export OMARCHY_GUARD_MODEL=local-utility
python3 scripts/overseer.py review --trigger manual
```

Local Qwen3-8B is fast (~8 s for a 3k-token prompt) and returns valid JSON, but its state reading
is weaker than cloud `deepseek-v4.1-flash-1214` (tested: repeated an old 46-drift log count while
the current reverify had 4). Keep the default cloud model for safety-critical verdicts; use local
only as an explicit draft/fallback and verify its reading.

## Fine-tune

The TUNE row writes `~/.local/state/omarchy-guard/tuning.json` (`scripts/overseer.py tune keep=3`),
and the next START reads it:

| knob | flag | default |
| --- | --- | --- |
| `keep` — old restore points to keep (`0` = all) | `--keep N` | `0` |
| `no_secrets` — leave `.env` and `auth.json` out of the backup | `--no-secrets` | off (`✓ full backup`) |
| `close_desktop` — close the Hermes desktop app before the update | `--close-desktop` | on |

The overseer can suggest tuning in its `tuning` field (for example `close_desktop: true` while the
desktop is running) — as a recommendation in its notes; the operator's toggle is what changes it.

## Files it reads and writes

| path | who writes it | who reads it |
| --- | --- | --- |
| `~/.hermes/backups/guard-run.json` | the guard | the widget (`stateFile`) |
| `~/.hermes/backups/guard-update.log` | the guard | the widget (tail) |
| `~/.local/state/omarchy-guard/overseer.json` | `scripts/overseer.py` | the widget (`overseerFile`) |
| `~/.local/state/omarchy-guard/tuning.json` | the widget via `scripts/overseer.py tune` | the widget, `scripts/overseer.py` |

The widget starts no process while idle — only a 1 s clock while the card is open or a run is live,
and a 2.5 s re-read of the two JSON files while a run is live.

## Hotkeys and scripts

```bash
omarchy-shell mcpvot.guard toggle     # open/close the card
omarchy-shell mcpvot.guard launch     # the START button, for a Hyprland keybind
omarchy-shell mcpvot.guard review     # ASK — a fresh reading
omarchy-shell mcpvot.guard dashboard  # DASH — open the guard dashboard window
omarchy-shell mcpvot.guard state      # JSON: phase, verifyLine, overseer/action state
```

```conf
bind = SUPER, U, exec, omarchy-shell mcpvot.guard launch
```

## Development

```bash
./scripts/check.sh                                # compile, unit tests, manifest, installed parity
python3 -m unittest discover -s tests -p 'test_*.py' -v
omarchy plugin validate ./omarchy-hermes-guard
omarchy agent look plugin ./omarchy-hermes-guard --out preview.png
python3 scripts/overseer.py --print-prompt        # dry run: what would be sent
python3 scripts/overseer.py review --trigger manual
```

Tests cover the OpenCode parser (including prompt-schema and tool-JSON traps), null-field
validation, log redaction, thermal blocking and scope fallback. `scripts/check.sh` also fails if
the visible UI regresses to the old “harness” wording or if the installed plugin differs from the
repo.

MIT · MCPVOT · the guard itself lives in [MCPVOT/hermes-update-guard](https://github.com/MCPVOT/hermes-update-guard)
