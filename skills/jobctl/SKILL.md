---
name: jobctl
description: Run and monitor long-running or background shell commands (training runs, builds, batch jobs) that must survive beyond a single turn or subagent's lifetime - use instead of Bash's run_in_background whenever a task needs to keep running after the current turn ends, be checked on later, or be stopped early.
---

## What this is

`jobctl` is a local daemon + CLI (invoked as `jobctl` on PATH) for launching arbitrary shell commands that need to run detached from any single Claude Code turn or session. It exists because background shells started via Bash's `run_in_background: true` inside a subagent can be silently killed when that subagent's turn ends (a known Claude Code limitation) - `jobctl` processes are parented to a persistent local daemon instead, so they run to completion regardless of which turn, subagent, or session started them.

Use it whenever a task:
- Will run longer than a couple of minutes (training runs, long builds, batch/data jobs, test suites)
- Needs to be dispatched from a subagent but checked on or collected later
- Should be monitorable or stoppable independent of the agent that started it

## Commands

```bash
jobctl submit [--name NAME] [--cwd DIR] [--env K=V]... [--after ID] -- <any command and args>   # returns a job id immediately
jobctl list [--all] [--since DURATION]                               # table of jobs + status: last 24h plus every active job
jobctl status <id>                                                   # full JSON: status, pid, exit_code, timestamps
jobctl logs <id> [--tail N] [--follow]                               # read, or tail, combined stdout+stderr; --follow is bounded (see below)
jobctl stop <id>                                                     # SIGTERM, escalates to SIGKILL after 10s
jobctl pause <id>                                                    # SIGSTOP the process group: freezes it, keeps its memory (incl. VRAM)
jobctl resume <id>                                                   # SIGCONT a paused job, picking up where it froze
jobctl wait <id> [--timeout SECONDS] [--poll SECONDS]                # block until terminal state or timeout (default 540s/2s, clamped to JOBCTL_MAX_WAIT)
jobctl ui                                                            # prints the dashboard URL (http://127.0.0.1:8787)
jobctl daemon status                                                 # is the daemon healthy? pid, port, uptime, the jobd.py it is running from
jobctl daemon restart                                                # stop + start the daemon; running jobs are NOT affected
jobctl daemon stop                                                   # stop the daemon; running jobs are NOT affected
jobctl --host <ssh-alias> <any of the above>                         # run that command on a remote machine over SSH
```

`jobctl list` deliberately shows only the last 24 hours of jobs plus every job still `running`, `stopping` or `paused`, so a long-lived daemon's hundreds of finished jobs don't flood the output - a running job is never hidden, however old it is. Widen the window with `--since 7d` (`s`/`m`/`h`/`d`, a bare number meaning seconds) or drop it with `--all`; a footer tells you how many rows were hidden. `jobctl status <id>` still works for any job, hidden or not.

`jobctl logs <id> --follow` prints the last `--tail` lines (default 200) and then streams only new output, like `tail -f` - it does **not** replay the whole log. It ends with exit 0 when the job reaches a terminal state, or exit 1 when the `JOBCTL_MAX_WAIT` blocking ceiling elapses (45 minutes by default; explained under *Sizing `--timeout`* below) with the job still running. `--tail 0` is therefore the resume mode - new output only, nothing you have already seen - for the call you make after a window ends with the job still running (one call per window, as with `wait` below; never a shell loop around it):

```bash
jobctl logs "$JOB_ID" --follow --tail 0
```

Prefer `--tail N` for a bounded look at a running job (`--tail 20`) over `--follow` when you only need a snapshot; following spends the whole window blocked and returns everything the job emits in it.

The daemon auto-starts on first use of any `jobctl` command - no setup required. It binds to `127.0.0.1` only. `--cwd` is passed straight to the daemon as structured data (not shell-interpreted), so it's the way to run a job in a specific directory without a `cd &&` shell construct - useful since some harness guards refuse "complex" multi-part commands and worktree-pinned sessions can't always `cd` into an arbitrary path.

`submit` confirms the command actually started before it returns, so a bad executable or `--cwd` fails the `submit` call itself - non-zero exit, no job id, and the OS error on stderr (only if that confirmation takes over 10 seconds is an id returned unconfirmed). Each job runs under a per-job supervisor that records the exit code from outside the daemon's lifetime, so exit codes survive daemon restarts - a `null` exit_code no longer means "the daemon restarted", only that the supervisor itself was killed without recording.

`jobctl pause <id>` freezes a job's whole process group with `SIGSTOP` and `jobctl resume <id>` thaws it with `SIGCONT`. The job stops computing instantly but keeps everything it holds - its process, its memory, and any GPU memory it has allocated - so pausing hands over the CPU, not the VRAM; it is the way to yield a machine briefly without losing hours of a training run. A paused job is still active: it shows in `list`, `wait` keeps blocking on it, and `logs --follow` keeps following. The time spent paused is excluded from the runtime column. `stop` works normally on a paused job (it continues it first, then terminates it), and pausing a job that is not running - or resuming one that is not paused - fails with exit 1 and a message naming the job's actual state.

`--after ID` queues a job behind another one instead of starting it now: it sits at status `queued` — no process, no start time, runtime `-` in `list` — and the daemon starts it the moment job `ID` reaches a terminal state, whatever that state is (`--after` chains work, not success: the dependency's exit code is irrelevant, and a job stopped by `jobctl stop` releases the queue just as a clean exit does). Use it instead of a polling shell wrapper like `while pgrep ...; do sleep 120; done; <cmd>`, which occupies a job slot reading as `running` for hours while it sleeps. `wait` blocks on a queued job exactly as on a running one, so a single `jobctl wait <queued-id>` blocks through both jobs. `jobctl stop` on a queued job marks it `stopped` and it never runs; submitting `--after` an id that does not exist fails the submit itself (exit 1, no job created).

`jobctl daemon status` reports on the daemon itself and never starts one, so it is safe to run just to look. Its point is the `source:` line: a daemon whose `jobd.py` has been moved or deleted keeps serving the API from code in memory while the dashboard silently 404s, and that is otherwise invisible. `jobctl daemon restart` fixes it. Restarting does **not** stop running jobs - they run in their own sessions under their own supervisors, which record exit codes regardless of the daemon - so it is not something to avoid while work is in flight.

`--env KEY=VALUE` sets one variable in the job's environment, on top of the daemon's own. Repeat it per variable (`--env CUDA_VISIBLE_DEVICES=1 --env WANDB_MODE=offline`); the value is split on the first `=` only, so a value may contain `=`, and a repeated key takes its last value. Use it for anything the job reads from the environment - device selection, API keys already in your shell, offline/debug switches - rather than wrapping the command in a shell.

Job logs stream live: `jobctl` sets `PYTHONUNBUFFERED=1` for every job, so a Python job's output reaches the log as it is written and `jobctl logs <id> --tail 20` is a real progress check on a *running* job, not just a post-mortem. Without it a job's file-backed stdout is block-buffered and the log stays empty for hours on a perfectly healthy run - which is exactly the signal the stall check below relies on. This covers Python only; a non-Python program that block-buffers needs its own unbuffered flag or `stdbuf -oL`. Override the default with `--env PYTHONUNBUFFERED=` (empty value) if a job is genuinely slowed by unbuffered writes.

Log output already normalizes bare `\r` to line breaks (Python's line-splitting treats `\r` as a boundary), so `tqdm`-style progress bars show as clean successive lines in `jobctl logs` and the dashboard - no manual `tr '\r' '\n'` needed.

## Running jobs on a remote host

`--host <ssh-alias>` is a global flag that goes **before** the subcommand. It re-runs the same command on that host over SSH, so every pattern below works identically against a remote machine (e.g. a GPU box) - same CLI, same exit codes, streamed output:

```bash
jobctl --host cuda submit --name run-1 -- python train.py --config run-1.yaml
jobctl --host cuda logs <id> --follow --tail 20
jobctl --host cuda wait "$JOB_ID" --timeout 540
```

The alias must be defined in `~/.ssh/config`; connection multiplexing is configured there too, not in `jobctl`. Without `--host`, behavior is exactly as documented everywhere else in this file.

Things that differ remotely:

- **The local daemon is never involved.** A `--host` invocation does not start or contact this machine's jobd, so a job meant for the remote box can never silently run here. The remote `jobctl` auto-starts its own daemon on the remote side.
- **`--cwd` is a remote path.** Locally, omitting `--cwd` defaults the job to the current directory. With `--host`, that default is resolved *on the remote host* (this machine's paths don't exist there) - pass `--cwd /remote/path` explicitly whenever the job needs a specific directory.
- **The blocking ceiling still applies.** `wait` and `logs --follow` block on the remote side, and a locally set `JOBCTL_MAX_WAIT` is forwarded over the hop - so the bound is the same one you get locally, not the remote machine's default.
- **Logs, artifacts, and job ids live on the remote host.** Job ids from `--host cuda submit` are only meaningful to `--host cuda`, and anything the job writes to disk stays on that machine - fetch it with `scp`/`rsync` if you need it locally.
- **`jobctl --host <alias> ui`** prints the remote dashboard URL plus the `ssh -N -L 8788:127.0.0.1:8787 <alias>` command a human runs to reach it from this machine's browser (local port 8788 so it doesn't collide with this machine's own dashboard on 8787).

If `ssh` itself fails (host unreachable, auth failure), `jobctl` reports the alias that failed and exits non-zero - it never falls back to running locally.

## Pattern for subagents: fire-and-forget

A subagent dispatched only to kick off a long job should do exactly this and then return - never `run_in_background` the actual work:

```bash
jobctl submit --name run-N -- python train.py --config run-N.yaml
```

Report the returned job id back to the caller (typically the lead) and end the turn. The lead - or another subagent later - checks progress independently with `jobctl status <id>` / `jobctl logs <id>` / the dashboard, and dispatches follow-on work (e.g. an eval subagent) once `jobctl status` shows `"status": "exited"`.

## Pattern for subagents: waiting on a job

If a subagent's job explicitly includes waiting for completion (e.g. "wait for training to finish, then evaluate"), do **not** poll with a tool call every ~30-60s - that burns a call per tick while wall time barely passes, and it does not out-wait the harness's own reaping of unmanaged background work. Instead use `jobctl wait`, which blocks inside a single foreground Bash call and returns cleanly on either outcome:

```bash
jobctl wait "$JOB_ID" --timeout 240
```

A subagent waits 240 seconds at most per call (see *Sizing `--timeout`* below: its cache lives five minutes). One tool call is one wait. It blocks for up to `--timeout` seconds (default 540, 45 minutes at most) and returns exit 0 once the job reaches a terminal state, or exit 1 with `"timed_out": true` if not. On a timeout, check the log tail (*Detecting a stall* below) and make the same call again. The loop is yours - a tool call per iteration, with a turn between - and never a shell `while` around the wait:

- A shell loop inside one Bash call, or inside a Monitor, returns nothing to you until the job ends. No API request is made in the meantime, so the cache window described below is lost exactly as if the 45-minute bound were not there, and nobody looks at the log between waits.
- Against `--host` it spins without a pause when `ssh` fails, since every failed wait exits non-zero at once.

Set the Bash call's own `timeout` a little above `--timeout`. A background watcher follows the same rule: a single `jobctl wait`, and on the timed-out wake re-arm it if the job is still running. A shell loop belongs only in a script that waits with nobody's context blocked on it, and there `jobctl submit --after ID` usually replaces it.

### Sizing `--timeout` - the cache window, not the harness ceiling

The binding constraint on a single blocking call is not the harness's Bash timeout ceiling. It is your own prompt cache, which is refreshed on every API request you make, and while you sit blocked inside one foreground Bash call you make none. Its lifetime depends on who you are (measured 2026-11-28 from Claude Code transcripts' `usage.cache_creation`): a main session's cache lives **60 minutes** (`ephemeral_1h`), an Agent-tool **subagent's lives 5 minutes** (`ephemeral_5m`). What has to stay under that lifetime is the *start-to-start* interval between requests - block duration, plus the tool return, plus the model turn that follows. Exceed it and your whole context (often 250k+ tokens) is re-written cold at 1.25x input, against a warm read at 0.05x or less, which costs far more than the extra calls you were avoiding.

- **Main session:** block up to the 45-minute bound below.
- **Subagent:** keep every blocking call under four minutes - `jobctl wait <id> --timeout 240`, and `logs --follow` likewise - and wait longer through repeated calls of that size. Twenty-five warm wake-ups cost about what one cold one does.

You cannot get this wrong by accident: `jobctl` enforces the bound rather than trusting advice. Any `--timeout` above `JOBCTL_MAX_WAIT` (default 2700s = 45 minutes, the remainder being margin for the turn) is clamped to it, with a note on stderr; `logs --follow` is bounded the same way. Exit codes are untouched, so a clamped wait that expires is an ordinary timeout: you wake, check the job, and wait again. Do not raise `JOBCTL_MAX_WAIT` to get a longer block - it is the user's setting, sized against the user's cache.

Waking is therefore the intended shape, not a workaround: returning to the model at least every 45 minutes (every four, as a subagent) is what keeps the cache warm through a long run, and each wake-up is a free checkpoint (see below). Within that bound, still size `--timeout` from evidence rather than guessing:

- With no duration estimate yet, start with the 540s default (or shorter; a subagent never above 240) and use what you observe - log growth rate, epoch/step timestamps, a stated ETA in the tool's own output - to size the next call's `--timeout`, rather than jumping straight to the bound.
- Once a job has an evidenced steady rate (e.g. "3 epochs in 6 minutes, 47 to go"), it's reasonable to size `--timeout` to most of the remaining estimate in fewer, larger calls.
- Never pass a multi-thousand-second `--timeout` as a first guess for a job with no prior evidence of how long it runs.

### Detecting a stall vs. a slow job

Every forced wake-up - a clamped wait expiring, or a `--follow` window elapsing - is a natural checkpoint; use it. `jobctl wait` only tells you the process is still alive - it does not know whether it's making progress. Before making the next wait call, compare the job's log against what you saw last cycle (e.g. `jobctl logs <id> --tail 5`, or note the line count from `jobctl status`'s log if you're tracking it). If the tail hasn't changed across two or three consecutive wait cycles for a job that normally emits periodic output, treat that as a likely hang rather than continuing to block on it - report it up instead of consuming another long `--timeout` window on a process that may never return. Jobs with no periodic output at all (silent until they finish) don't give you this signal; for those, size `--timeout` conservatively from any external estimate you have (dataset size, known step count) rather than assuming it'll finish.

## Why this exists

Background shells started via Bash's `run_in_background: true` are tracked by the harness itself, and that tracking has been observed to silently reap jobs mid-run with no error surfaced in the process's own output - independent of wall-clock duration, and apparently more likely with several background tasks alive at once. `jobctl` jobs are parented to a persistent local daemon instead of the harness's own bookkeeping, so none of that applies: job count doesn't matter, and a job only stops when it exits, is `stop`'d, or the machine reboots.

## Human monitoring

Run `jobctl ui` and open the printed URL for a live table of all jobs with per-job log viewing and a Stop button - useful for watching parallel runs and killing one manually so nothing is left orphaned.
