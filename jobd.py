#!/usr/bin/python3
"""Local job daemon: run detached long-running commands, track status, tail logs, stop them.

Bound to 127.0.0.1 only — not for remote/multi-user use. State lives on disk under
$JOBCTL_STATE_DIR/jobs/<id>/ (default ~/.jobctl) as meta.json + log, so it survives daemon
restarts; a background watcher reconciles process liveness so nothing goes untracked if the
daemon itself gets restarted while jobs are running.

Each job runs under a supervisor — this same file re-invoked as `jobd.py --supervise <id>` —
that spawns the command, waits on it, and records the exit code to supervisor.json. The
supervisor lives exactly as long as the job, so exit codes survive daemon restarts and
crashes instead of depending on the daemon holding a Popen handle. Submit still confirms the
command actually started before returning an id: daemon and supervisor share a pipe whose
closure means "exec succeeded" and whose contents are the exec error.

One writer per file: the daemon is the only writer of meta.json, and the supervisor is the
only writer of supervisor.json; the daemon composes the supervisor's record into meta.json
during reconciliation. Two writers of one file would lose updates to read-modify-write races.
"""
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# $JOBCTL_STATE_DIR gives a daemon its own port file, pid file, log and jobs — everything
# that makes one instance distinct from another. Setting $JOBCTL_PORT alone does not: the
# port is still recorded in the shared directory, so a second daemon would redirect the CLI
# that the first one's jobs belong to.
STATE_DIR = os.path.expanduser(os.environ.get("JOBCTL_STATE_DIR") or "~/.jobctl")
JOBS_DIR = os.path.join(STATE_DIR, "jobs")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
PORT = int(os.environ.get("JOBCTL_PORT", "8787"))
STOP_GRACE_SECS = 10
# Statuses a job is not finished in. "paused" belongs here: a SIGSTOPped job is frozen, not
# finished, so nothing may treat it as terminal. "queued" belongs here for the mirror-image
# reason: a job waiting on `--after` has not started yet, so nothing may treat it as finished
# either — but unlike the others it has no process, so it can be signalled only by the daemon.
ACTIVE_STATUSES = ("running", "stopping", "paused", "queued")
# How long submit_job waits for the supervisor to confirm the command started. Generous: it
# only has to cover interpreter startup on a loaded machine, and is never reached in practice.
SUBMIT_CONFIRM_SECS = 10

os.makedirs(JOBS_DIR, exist_ok=True)  # creates STATE_DIR too, wherever it points

lock = threading.Lock()
# job_id -> the *supervisor's* subprocess.Popen, only for jobs launched by this daemon
# instance. It exists to poll()-reap supervisors so they never linger as zombies, and as a
# liveness signal. It is NOT a source of exit codes — poll() returns the supervisor's exit
# status, not the job's; the job's exit code comes only from supervisor.json.
popens = {}
# job_ids whose process group this daemon SIGKILLed (stop escalation). SIGKILL cannot be
# ignored, so it takes the supervisor down with the job and no result gets recorded; this
# set lets reconcile_job report the -9 the daemon itself inflicted instead of "unknown".
sigkilled = set()
# job_ids the watcher reconciles each tick: every job whose record is in ACTIVE_STATUSES. A
# terminal record never changes again, so reading thousands of them every tick would cost work
# in proportion to every job ever submitted rather than to the jobs that can still move.
# Seeded from disk when the daemon starts, added to whenever write_meta records an active
# status, and pruned by the watcher once a reconcile finds the job terminal or its record gone.
active_jobs = set()


def job_dir(job_id):
    return os.path.join(JOBS_DIR, job_id)


def write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def apply_meta_defaults(meta):
    """Fill in every field a job record carries, leaving values already present untouched.

    This is the single definition of the record's shape: `submit_job` builds a new record
    through it and `read_meta` backfills existing ones. meta.json outlives the code that
    wrote it -- a job submitted weeks ago, by a daemon predating a field, is still listed
    and still reconciled today -- so a field added here reaches those older records instead
    of raising KeyError in whatever reads them next. Defaults are built per call, so no
    caller can mutate a shared one, and setdefault leaves the caller's key order intact.
    """
    defaults = {
        "status": "running",
        "pid": None,
        "job_pid": None,
        "env": {},
        "ended_at": None,
        "exit_code": None,
        # Pause bookkeeping: paused_at is the open interval's start (None when not paused),
        # paused_secs the total of the closed ones. Runtime is wall clock minus both, so a job
        # parked overnight does not report the parking as work.
        "paused_at": None,
        "paused_secs": 0.0,
        # Deferred start: "after" is the job this one waits on (None if it waits on nothing),
        # "queued_at" when it was submitted. A queued job has no pid and no started_at — the
        # watcher fills started_at in at the moment it actually spawns the command.
        "after": None,
        "queued_at": None,
    }
    for key, value in defaults.items():
        meta.setdefault(key, value)
    return meta


def read_meta(job_id):
    path = os.path.join(job_dir(job_id), "meta.json")
    with open(path) as f:
        return apply_meta_defaults(json.load(f))


def write_meta(job_id, meta):
    write_json_atomic(os.path.join(job_dir(job_id), "meta.json"), meta)
    # Tracked here, at the one place a status is written, so no path that records an active
    # status can leave the job unwatched: a submit, and also a transition racing the watcher
    # (pause_job or stop_job acting on a read taken just before the job ended).
    if meta["status"] in ACTIVE_STATUSES:
        with lock:
            active_jobs.add(job_id)


def supervisor_path(job_id):
    return os.path.join(job_dir(job_id), "supervisor.json")


def read_supervisor(job_id):
    """The supervisor's record for a job, or {} if none exists (yet, or ever — old jobs)."""
    try:
        with open(supervisor_path(job_id)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def list_job_ids():
    if not os.path.isdir(JOBS_DIR):
        return []
    return sorted(os.listdir(JOBS_DIR))


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def report_status(status_fd, message):
    """Report the outcome of the exec to submit_job, then close its end of the pipe.

    An empty message means success: the daemon's read sees EOF and nothing else. A failing
    write is not worth reacting to — the daemon has stopped listening (its confirmation
    timed out), and the job's fate is recorded on disk either way.
    """
    if status_fd is None:
        return
    try:
        if message:
            os.write(status_fd, message.encode())
    except OSError:
        pass
    finally:
        os.close(status_fd)


def supervise(job_id, status_fd=None):
    """Run as a job's supervisor: spawn the command, wait for it, record its exit code.

    The daemon spawns this (`jobd.py --supervise <id>`) instead of the command itself, so
    the exit code is recorded by a process that lives exactly as long as the job — a daemon
    restart or crash between submit and exit no longer loses it. This function writes
    supervisor.json and only supervisor.json; meta.json belongs to the daemon.

    status_fd, when given, is the write end of the pipe submit_job blocks on to learn
    whether the command really started: closing it unwritten is the success signal, and any
    bytes written to it are the exec error. It is optional so `--supervise` stays runnable
    by hand.
    """
    # Ignore SIGTERM before spawning anything: stop_job SIGTERMs the whole group, and the
    # supervisor must outlive the child by a moment to record how it died.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    meta = read_meta(job_id)
    env = dict(os.environ)
    # A job's stdout is a file, not a tty, so Python block-buffers it and prints nothing
    # readable until 4KB has accumulated or the process exits — `jobctl logs` on a healthy
    # 12-hour run would sit empty for hours. Default it on here, in the one place a job's
    # environment is composed, so an HTTP submit that bypasses the CLI gets it too. It goes
    # *before* the update so meta["env"] wins: `--env PYTHONUNBUFFERED=` sets it empty, and
    # Python honours only a non-empty value, which makes that a genuine opt-out with no
    # special-casing. Never reorder these two lines.
    env["PYTHONUNBUFFERED"] = "1"
    env.update(meta.get("env") or {})
    logf = open(os.path.join(job_dir(job_id), "log"), "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            meta["cmd"],  # a list, straight to Popen — no shell in between, ever
            cwd=meta["cwd"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            # No start_new_session: the child shares the supervisor's process group, so
            # stop_job's killpg on the supervisor reaches the job and its descendants.
            # SIG_IGN dispositions survive exec, so the child must reset SIGTERM to
            # default or it would inherit the supervisor's immunity and every stop would
            # escalate to SIGKILL. preexec_fn runs post-fork in the child; it is unsafe
            # only in threaded processes, and the supervisor is single-threaded.
            preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL),
            # Popen closes inherited fds in the child by default and nothing here passes
            # status_fd along, so the command does not inherit it — required, not incidental:
            # a copy held by a long-running job would keep the pipe from ever reaching EOF and
            # every submit would block for SUBMIT_CONFIRM_SECS. Never add pass_fds here.
        )
    except Exception as exc:
        # Record the terminal result *before* reporting the failure, so the job is already
        # terminal on disk by the time submit turns this into a 400 — a job that never ran
        # must never be left sitting at "running". 127 is the shell's "command not found".
        logf.write(f"jobctl: could not execute {meta['cmd'][0]!r}: {exc}\n".encode())
        write_json_atomic(supervisor_path(job_id), {"exit_code": 127, "ended_at": time.time()})
        report_status(status_fd, str(exc) or exc.__class__.__name__)
        return 0
    report_status(status_fd, "")  # exec succeeded: EOF alone says so, so write nothing
    write_json_atomic(supervisor_path(job_id), {"job_pid": proc.pid})
    rc = proc.wait()
    write_json_atomic(supervisor_path(job_id),
                      {"job_pid": proc.pid, "exit_code": rc, "ended_at": time.time()})
    return 0


def submit_job(name, cmd, cwd, env_overrides, after=None):
    """Create a job record and start it, or — with `after` — queue it for the watcher to start.

    Queueing is a record with no process: status "queued", no pid, and no started_at until the
    watcher actually spawns the command, so a job's runtime never counts the time it spent
    waiting. The dependency is only checked for existence; it may itself still be queued, which
    is what lets a chain of jobs be submitted in one go.
    """
    if after and not os.path.isdir(job_dir(after)):
        # Raised before anything is created, so a submit naming a job that does not exist
        # leaves no half-formed record behind — it becomes do_POST's 400 and nothing else.
        raise ValueError(f"unknown job {after}")

    job_id = f"{name}-{uuid.uuid4().hex[:8]}" if name else uuid.uuid4().hex[:12]
    d = job_dir(job_id)
    os.makedirs(d, exist_ok=True)

    meta = apply_meta_defaults({
        "id": job_id,
        "name": name,
        "cmd": cmd,
        "cwd": cwd,
        "env": env_overrides or {},  # applied by the supervisor on top of its inherited env
        "started_at": None if after else time.time(),
        "status": "queued" if after else "running",
        "after": after,
        "queued_at": time.time() if after else None,
    })
    write_meta(job_id, meta)
    # Touch the log so reads never 404 in the moment before the supervisor opens it. The
    # supervisor writes it; the daemon keeps no handle on it.
    open(os.path.join(d, "log"), "ab").close()

    if after:
        return job_id
    return start_job(job_id)


def start_job(job_id):
    """Spawn the supervisor for an existing job record and confirm the command really started.

    Split out of submit_job so that a job the watcher releases from the queue goes through
    exactly the same spawn, the same confirmation and the same failure handling as one started
    at submit time. The record already exists; this adds the supervisor's pid to it, or — when
    no supervisor could be started at all — records the job terminal and re-raises.
    """
    meta = read_meta(job_id)
    d = job_dir(job_id)

    # The exec now happens in the supervisor, one process further away, so the daemon's own
    # Popen succeeding no longer proves the command ran. This pipe carries that news back:
    # the supervisor closes it on success and writes the error to it on failure, so submit
    # stays synchronous — a returned id means the command started, and a bad executable or
    # cwd fails the submit call itself, exactly as it did before there was a supervisor.
    r, w = os.pipe()
    try:
        try:
            proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--supervise", job_id,
                 "--status-fd", str(w)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # group leader: pgid == pid, and signals aimed at the daemon don't reach it
                pass_fds=(w,),  # os.pipe() fds are non-inheritable (PEP 446); this is what hands w over
            )
        except Exception as exc:
            # The daemon failed to create a supervisor at all, so no supervisor exists to own
            # supervisor.json for this job. The daemon therefore records the terminal state in
            # meta.json, the file it does own. Without this the job would keep "running" and a
            # null pid forever: reconcile_job reads a null pid as "proves nothing".
            with open(os.path.join(d, "log"), "ab", buffering=0) as logf:
                logf.write(f"jobctl: could not start a supervisor: {exc}\n".encode())
            meta["status"] = "exited"
            meta["exit_code"] = 127
            meta["ended_at"] = time.time()
            write_meta(job_id, meta)
            raise
        finally:
            # Close the parent's write end the moment the child has its copy. EOF arrives only
            # once every copy is closed, so holding this one would make the read below block
            # for the full SUBMIT_CONFIRM_SECS on every single submit.
            os.close(w)

        # "pid" is the *supervisor's* pid, deliberately: stop_job needs the process-group leader
        # for killpg, and liveness checks need a process that lives exactly as long as the job.
        # The command's own pid surfaces as "job_pid", folded in from supervisor.json.
        meta["pid"] = proc.pid
        write_meta(job_id, meta)
        with lock:
            popens[job_id] = proc

        ready, _, _ = select.select([r], [], [], SUBMIT_CONFIRM_SECS)
        if ready:
            err = os.read(r, 4096)
            if err:
                # Bytes mean exec failed, and the supervisor recorded the job terminal before
                # writing them. Raising here becomes do_POST's 400 with the OS error in it.
                raise RuntimeError(err.decode(errors="replace"))
        # EOF (or, in the pathological case, a timed-out wait) — the job is under way. A slow
        # confirmation is never a reason to discard a job that may well be running: fall back
        # to the asynchronous behavior and return the id.
        return job_id
    finally:
        os.close(r)


def close_pause_interval(meta):
    """Fold an open pause interval into paused_secs, in place. No-op if none is open."""
    if meta.get("paused_at") is None:
        return
    meta["paused_secs"] = (meta.get("paused_secs") or 0.0) + (time.time() - meta["paused_at"])
    meta["paused_at"] = None


def reconcile_job(job_id):
    """Compose the supervisor's record into meta.json, however this daemon finds the job.

    Precedence: a terminal meta.json is final; an exit_code recorded in supervisor.json is
    authoritative, whichever daemon instance launched the job; otherwise the job is still
    running unless the supervisor is provably gone, which means it died without recording.
    Writes meta.json only when something actually changed — the watcher calls this for
    every active job every 2 seconds, and must not continuously rewrite quiescent metadata.
    """
    meta = read_meta(job_id)
    # A queued job is active but has no process at all, so there is no liveness to check and
    # no supervisor record to fold in; start_queued_jobs is the only thing that moves it on.
    if meta["status"] == "queued" or meta["status"] not in ACTIVE_STATUSES:
        return meta

    # Liveness first, supervisor.json second. A dead supervisor can never write again, so a
    # record read after the liveness check is complete. The opposite order could read "no
    # result yet", then find the supervisor dead, and wrongly conclude the exit code was
    # lost when it was recorded between the two looks.
    with lock:
        proc = popens.get(job_id)
    if proc is not None:
        supervisor_alive = proc.poll() is None  # reaps the supervisor; NOT the job's exit code
    else:
        # Daemon restarted since submit — fall back to PID liveness of the supervisor.
        # A pid of None proves nothing: submit_job may not have recorded it yet.
        supervisor_alive = meta["pid"] is None or pid_alive(meta["pid"])

    sup = read_supervisor(job_id)
    changed = False
    if sup.get("job_pid") is not None and meta.get("job_pid") != sup["job_pid"]:
        meta["job_pid"] = sup["job_pid"]
        changed = True

    if "exit_code" in sup:
        meta["exit_code"] = sup["exit_code"]
        meta["ended_at"] = sup.get("ended_at") or time.time()
    elif not supervisor_alive:
        # Died without recording: a crash, or SIGKILL. If this daemon sent the SIGKILL it
        # knows exactly how the job died; otherwise the code is genuinely unknown.
        with lock:
            killed_by_us = job_id in sigkilled
        meta["exit_code"] = -signal.SIGKILL if killed_by_us else None
        meta["ended_at"] = meta.get("ended_at") or time.time()
    else:
        if changed:
            write_meta(job_id, meta)
        return meta

    # A job killed while paused (an external SIGKILL, say) ends with its pause still open;
    # close it here or its runtime would count the frozen time as work forever.
    close_pause_interval(meta)
    meta["status"] = "stopped" if meta["status"] == "stopping" else "exited"
    write_meta(job_id, meta)
    with lock:
        sigkilled.discard(job_id)
    return meta


def pause_job(job_id):
    """SIGSTOP the job's process group, freezing it without losing any of its memory.

    Returns (meta, error). An error means the transition does not apply to the job's current
    state, which the handler reports as 409 rather than swallowing: pausing a job that already
    exited is a mistake worth hearing about, not a silent no-op.

    The signal reaches the supervisor too — SIGSTOP cannot be ignored or handled — so the
    supervisor freezes mid-`proc.wait()`. That is harmless by design: nothing is waiting on it,
    and the wait resumes on SIGCONT with the job's exit code still recorded by the one process
    guaranteed to outlive it.
    """
    meta = reconcile_job(job_id)
    if meta["status"] != "running":
        return meta, f"cannot pause a job that is {meta['status']}"
    pid = meta["pid"]
    if not pid or not pid_alive(pid):
        return meta, "cannot pause: the job's process group is gone"
    try:
        os.killpg(pid, signal.SIGSTOP)
    except OSError as exc:
        return meta, f"cannot pause: {exc}"
    meta["status"] = "paused"
    meta["paused_at"] = time.time()
    write_meta(job_id, meta)
    return meta, None


def resume_job(job_id):
    """SIGCONT a paused job's process group and put the frozen interval on its pause tally."""
    meta = reconcile_job(job_id)
    if meta["status"] != "paused":
        return meta, f"cannot resume a job that is {meta['status']}"
    pid = meta["pid"]
    if not pid or not pid_alive(pid):
        return meta, "cannot resume: the job's process group is gone"
    try:
        os.killpg(pid, signal.SIGCONT)
    except OSError as exc:
        return meta, f"cannot resume: {exc}"
    close_pause_interval(meta)
    meta["status"] = "running"
    write_meta(job_id, meta)
    return meta, None


def stop_job(job_id):
    meta = read_meta(job_id)
    if meta["status"] not in ACTIVE_STATUSES:
        return meta
    if meta["status"] == "queued":
        # Nothing was ever spawned, so there is nothing to signal: the record going terminal
        # here is also what keeps the watcher from ever starting it.
        meta["status"] = "stopped"
        meta["ended_at"] = time.time()
        write_meta(job_id, meta)
        return meta
    pid = meta["pid"]
    if pid and pid_alive(pid):
        if meta["status"] == "paused":
            # A stopped process acts on nothing: the SIGTERM below would sit pending until
            # something continued it, the whole grace period would elapse untouched, and every
            # stop of a paused job would escalate to SIGKILL. Thaw it first, so it dies the
            # ordinary way and records the ordinary -15.
            try:
                os.killpg(pid, signal.SIGCONT)
            except OSError:
                pass
            close_pause_interval(meta)
        meta["status"] = "stopping"
        write_meta(job_id, meta)
        try:
            os.killpg(pid, signal.SIGTERM)  # the supervisor ignores this; the job does not
        except OSError:
            pass

        def escalate():
            time.sleep(STOP_GRACE_SECS)
            if pid_alive(pid):
                # SIGKILL takes the supervisor down too, so no result will be recorded —
                # note that we did it, before sending it, so reconcile can report -9.
                with lock:
                    sigkilled.add(job_id)
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
                # Give the group a moment to die so the reconcile below lands terminal.
                for _ in range(20):
                    if not pid_alive(pid):
                        break
                    time.sleep(0.1)
            reconcile_job(job_id)

        threading.Thread(target=escalate, daemon=True).start()
    else:
        # The supervisor is already gone — let reconciliation pick up whatever it recorded
        # (a finished-but-not-yet-reconciled job still has a real exit code on disk).
        return reconcile_job(job_id)
    return meta


def start_queued_jobs(job_ids):
    """Start every queued job among `job_ids` whose dependency has left the active statuses.

    The dependency's exit code is deliberately irrelevant: `--after` chains work, it does not
    express success, and a job queued behind a run that fails still has to get its turn — the
    alternative silently strands it forever with nothing to say so. A dependency whose record
    has been deleted counts as finished for the same reason.
    """
    for job_id in job_ids:
        try:
            meta = read_meta(job_id)
            if meta["status"] != "queued":
                continue
            after = meta["after"]
            if after and os.path.isdir(job_dir(after)) \
                    and reconcile_job(after)["status"] in ACTIVE_STATUSES:
                continue
            # started_at is written before the spawn, not after: it is what every reader uses
            # to tell a job that has begun from one still waiting.
            meta["started_at"] = time.time()
            meta["status"] = "running"
            write_meta(job_id, meta)
            try:
                start_job(job_id)
            except Exception as exc:
                # No submit call is listening this time, so the error goes where the caller
                # will look for it instead. The record reaches a terminal state without help
                # from here — a supervisor that could not be spawned is recorded exited by
                # start_job itself, and a command that could not be exec'd has its 127 in
                # supervisor.json, folded in by the reconcile pass in this same tick — so all
                # that would otherwise be lost is the reason.
                with open(os.path.join(job_dir(job_id), "log"), "ab", buffering=0) as logf:
                    logf.write(f"jobctl: deferred start failed: {exc}\n".encode())
        except Exception:
            pass


def seed_active_jobs():
    """Track every job whose record on disk is active: the one full scan, at daemon start.

    Jobs outlive the daemon, so a fresh one has to find the jobs an earlier one was watching,
    or a job still running across a restart would never be finalised. A record that cannot be
    read is skipped, as the watcher's own passes always skipped it.
    """
    found = set()
    for job_id in list_job_ids():
        try:
            if read_meta(job_id)["status"] in ACTIVE_STATUSES:
                found.add(job_id)
        except Exception:
            pass
    with lock:
        active_jobs.update(found)


def reconcile_active_jobs(job_ids):
    """Reconcile each of `job_ids`, and stop tracking those that are terminal or gone."""
    for job_id in job_ids:
        try:
            if reconcile_job(job_id)["status"] in ACTIVE_STATUSES:
                continue
        except FileNotFoundError:
            pass  # the job dir or its meta.json was deleted: nothing left to watch
        except Exception:
            continue
        with lock:
            active_jobs.discard(job_id)


def watcher_loop():
    while True:
        with lock:
            job_ids = sorted(active_jobs)
        start_queued_jobs(job_ids)
        reconcile_active_jobs(job_ids)
        # Reap supervisors that exited after their job's meta went terminal: reconcile_job
        # never polls a terminal job's handle again, and an unreaped supervisor would sit
        # as a zombie child of this daemon until it exits. Drop each handle once reaped -
        # otherwise popens grows for the daemon's whole lifetime and this pass re-polls
        # every job ever submitted, every two seconds.
        with lock:
            items = list(popens.items())
        reaped = [job_id for job_id, proc in items if proc.poll() is not None]
        if reaped:
            with lock:
                for job_id in reaped:
                    popens.pop(job_id, None)
        time.sleep(2)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # quiet; state changes are visible via /api/jobs

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code, text):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        qs = parse_qs(parsed.query)

        if parsed.path == "/api/health":
            return self._json(200, {"ok": True})

        if parsed.path == "/api/jobs":
            jobs = [reconcile_job(j) for j in list_job_ids()]
            # A queued job has no started_at yet, so it sorts by when it was queued.
            jobs.sort(key=lambda m: m["started_at"] or m["queued_at"] or 0, reverse=True)
            return self._json(200, jobs)

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "jobs":
            job_id = parts[2]
            if not os.path.isdir(job_dir(job_id)):
                return self._json(404, {"error": "not found"})
            return self._json(200, reconcile_job(job_id))

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs" and parts[3] == "log":
            job_id = parts[2]
            log_path = os.path.join(job_dir(job_id), "log")
            if not os.path.isfile(log_path):
                return self._text(404, "")
            tail = int(qs.get("tail", ["200"])[0])
            with open(log_path, "rb") as f:
                data = f.read().decode(errors="replace")
            # Not `[-tail:]`: `[-0:]` is the whole list, which would turn `--tail 0` into
            # "everything" when the caller asked for nothing.
            lines = data.splitlines()[-tail:] if tail > 0 else []
            return self._text(200, "\n".join(lines))

        # static UI
        rel = parsed.path.lstrip("/") or "index.html"
        safe = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not safe.startswith(STATIC_DIR) or not os.path.isfile(safe):
            return self._text(404, "not found")
        with open(safe, "rb") as f:
            body = f.read()
        self.send_response(200)
        ctype = "text/html" if safe.endswith(".html") else "application/octet-stream"
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""

        if parsed.path == "/api/jobs":
            try:
                payload = json.loads(raw or b"{}")
                cmd = payload["cmd"]
                if not isinstance(cmd, list) or not cmd:
                    raise ValueError("cmd must be a non-empty list")
                name = payload.get("name", "")
                cwd = payload.get("cwd") or os.getcwd()
                env_overrides = payload.get("env") or {}
                after = payload.get("after") or None
                job_id = submit_job(name, cmd, cwd, env_overrides, after)
                return self._json(200, {"id": job_id})
            except Exception as e:
                return self._json(400, {"error": str(e)})

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "jobs" \
                and parts[3] in ("stop", "pause", "resume"):
            job_id, action = parts[2], parts[3]
            if not os.path.isdir(job_dir(job_id)):
                return self._json(404, {"error": "not found"})
            if action == "stop":
                return self._json(200, stop_job(job_id))
            meta, error = (pause_job if action == "pause" else resume_job)(job_id)
            # 409 Conflict, not 400: the request is well formed and the job simply is not in a
            # state this transition applies to. The CLI turns the body into an error line.
            return self._json(409, {"error": error}) if error else self._json(200, meta)

        return self._json(404, {"error": "not found"})


def live_daemon():
    """Return (pid, port) of a daemon already serving STATE_DIR, or None if the state is stale.

    Two independent signals must agree before we call the directory occupied: the recorded pid
    is alive *and* the recorded port answers a health check. A live pid alone is not enough —
    pid numbers get recycled, so a stale daemon.pid whose number an unrelated process inherited
    would wedge this state directory shut forever, which is worse than the takeover it prevents.
    Anything missing, unreadable or unresponsive therefore means stale: proceed and take over.
    """
    try:
        with open(os.path.join(STATE_DIR, "daemon.pid")) as f:
            pid = int(f.read().strip())
        with open(os.path.join(STATE_DIR, "daemon.port")) as f:
            port = int(f.read().strip())
    except (OSError, ValueError):
        return None
    if not pid_alive(pid):
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as resp:
            if resp.status != 200 or not json.loads(resp.read()).get("ok"):
                return None
    except Exception:
        return None
    return pid, port


def main():
    owner = live_daemon()
    if owner:
        print(f"error: a jobd daemon (pid {owner[0]}) is already serving {STATE_DIR} on port "
              f"{owner[1]}; set JOBCTL_STATE_DIR to a scratch directory to run an isolated one",
              file=sys.stderr)
        return 1

    # Bind before recording anything. daemon.port is the pointer every CLI follows, so a start
    # that dies on an in-use port must not have overwritten a working daemon's on its way out.
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        print(f"error: could not bind 127.0.0.1:{PORT} ({exc}); set JOBCTL_PORT to a free port, "
              "and JOBCTL_STATE_DIR too if you want an independent daemon", file=sys.stderr)
        return 1

    with open(os.path.join(STATE_DIR, "daemon.port"), "w") as f:
        f.write(str(PORT))
    with open(os.path.join(STATE_DIR, "daemon.pid"), "w") as f:
        f.write(str(os.getpid()))

    seed_active_jobs()
    threading.Thread(target=watcher_loop, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    # Supervisor mode: one process per job, spawned by submit_job. Dispatched ahead of the
    # daemon path so a supervisor never tries to bind the port or take over the state dir.
    if len(sys.argv) >= 3 and sys.argv[1] == "--supervise":
        # `--status-fd N` is optional so `--supervise <id>` stays runnable on its own.
        status_fd = (int(sys.argv[4]) if len(sys.argv) == 5 and sys.argv[3] == "--status-fd"
                     else None)
        sys.exit(supervise(sys.argv[2], status_fd))
    sys.exit(main())
