#!/usr/bin/env python3
import argparse
from contextlib import ExitStack, contextmanager
import os
import signal
import threading
import subprocess
import time
from pathlib import Path

from robert_agent import worker_adapters
from robert_agent.adapters.processes import environment as worker_environment
from robert_agent.adapters.processes import model_usage
from robert_agent.adapters.processes import identity as worker_identity
from robert_agent.foundation.commands import emit


_BACKGROUND_PROCESSES: dict[int, subprocess.Popen] = {}
DEFAULT_WORKER_BASH_DEFAULT_TIMEOUT_MS = "300000"
DEFAULT_WORKER_ENV = {
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "SHELL",
    "USER",
}


def tracked_process(pid):
    """Return this dispatcher's retained Popen handle, if still registered."""
    return _BACKGROUND_PROCESSES.get(pid)


def reap_finished_process(pid):
    """Reap a completed child while retaining ownership of running children."""
    process = tracked_process(pid)
    if process is not None and process.poll() is not None:
        _BACKGROUND_PROCESSES.pop(pid, None)


@contextmanager
def defer_termination():
    """Deliver main-thread stop signals after the caller's launch checkpoint."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    pending = []
    previous = {}

    def defer(signum, _frame):
        if signum not in pending:
            pending.append(signum)

    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, defer)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        for signum in pending:
            signal.raise_signal(signum)


def stop_dispatch(recorded):
    """Clean up a launch that lost authority, retaining uncertain identities."""
    if not recorded.get("pid") or recorded.get("cleanup_pending") is False:
        return True
    process = tracked_process(recorded["pid"])
    if process is not None:
        stopped = worker_identity.cleanup_new_process(process)
        if stopped:
            reap_finished_process(process.pid)
        return stopped
    try:
        if recorded.get("process_exited"):
            return not worker_identity.live_process_group(recorded["pid"])
        result = worker_identity.terminate_recorded_identity(recorded)
        return result["status"] != "attention" and not worker_identity.live_process_group(recorded["pid"])
    except (OSError, subprocess.TimeoutExpired):
        return False


def _worker_environment(allowed_names=(), environ=None):
    source = dict(os.environ if environ is None else environ)
    names = (DEFAULT_WORKER_ENV | set(allowed_names)) - {
        "_ROBERT_EXECUTOR_ID",
        "_ROBERT_CONTROL_DEADLINE",
        worker_environment.SIGN_COMMITS_ENV,
    }
    result = {name: source[name] for name in names if name in source}
    result.setdefault(
        "BASH_DEFAULT_TIMEOUT_MS",
        DEFAULT_WORKER_BASH_DEFAULT_TIMEOUT_MS,
    )
    return result


def dispatch_worker(
    task_id,
    attempt_id,
    prompt_path,
    worktree_path=None,
    model="gpt-5.4",
    reasoning_effort="high",
    worker_command="cbc",
    worker_agent="cbc",
    worker_agent_config=None,
    dry_run=True,
    startup_probe_seconds=0.2,
    trusted_environment=None,
    log_dir=None,
    resume=None,
):
    prompt_path = Path(prompt_path)
    try:
        launch = worker_adapters.build_worker_launch(
            prompt_path=prompt_path,
            worktree_path=worktree_path,
            model=model,
            reasoning_effort=reasoning_effort,
            worker_command=worker_command,
            worker_agent=worker_agent,
            worker_agent_config=worker_agent_config,
            resume=resume,
        )
    except Exception as exc:
        return {
            "ok": False,
            "status": "failed_dispatch",
            "task_id": task_id,
            "attempt_id": attempt_id,
            "pid": None,
            "safe_error": f"worker launch config failed: {exc}",
            "error_type": type(exc).__name__,
            "prompt_path": str(prompt_path),
        }
    command = list(launch.command)
    if dry_run:
        return {
            "ok": True,
            "status": "prepared",
            "task_id": task_id,
            "attempt_id": attempt_id,
            "pid": None,
            "command": command,
            "prompt_path": str(prompt_path),
            "worker_agent": launch.agent,
            "worker_launch": launch.metadata(),
        }

    stdout_path = Path(log_dir) / "stdout.log" if log_dir else prompt_path.parent / f"{attempt_id}.stdout.log"
    stderr_path = Path(log_dir) / "stderr.log" if log_dir else prompt_path.parent / f"{attempt_id}.stderr.log"
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    environment = _worker_environment(launch.environment_allowlist)
    environment.update(trusted_environment or {})
    environment.update(launch.environment)
    if launch.agent == "command":
        environment[model_usage.SIDECAR_ENV] = str(model_usage.dispatch_sidecar(stdout_path).absolute())
    try:
        worker_environment.configure_git_signing(environment)
        with ExitStack() as stack:
            prompt_file = stack.enter_context(prompt_path.open("r", encoding="utf-8"))
            stdout_file = stack.enter_context(stdout_path.open("a", encoding="utf-8"))
            stderr_file = stack.enter_context(stderr_path.open("a", encoding="utf-8"))
            proc = subprocess.Popen(
                command,
                cwd=launch.cwd,
                env=environment,
                stdin=prompt_file,
                stdout=stdout_file,
                stderr=stderr_file,
                start_new_session=True,
            )
    except Exception as exc:
        return {
            "ok": False,
            "status": "failed_dispatch",
            "task_id": task_id,
            "attempt_id": attempt_id,
            "pid": None,
            "safe_error": f"worker dispatch failed: {exc}",
            "error_type": type(exc).__name__,
            "command": command,
            "prompt_path": str(prompt_path),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "worker_agent": launch.agent,
            "worker_launch": launch.metadata(),
        }

    def exited_result(returncode):
        if returncode == 0:
            return {
                "ok": True,
                "status": "running",
                "task_id": task_id,
                "attempt_id": attempt_id,
                "pid": proc.pid,
                "returncode": returncode,
                "process_exited": True,
                "command": command,
                "prompt_path": str(prompt_path),
                "stdout_path": str(stdout_path),
                "stderr_path": str(stderr_path),
                "worker_agent": launch.agent,
                "worker_launch": launch.metadata(),
            }
        cleaned_up = worker_identity.cleanup_new_process(proc)
        return {
            "ok": False,
            "status": "failed_dispatch",
            "task_id": task_id,
            "attempt_id": attempt_id,
            "pid": proc.pid,
            "returncode": returncode,
            "process_exited": True,
            "cleanup_pending": not cleaned_up,
            "safe_error": f"worker exited immediately with code {returncode}",
            "command": command,
            "prompt_path": str(prompt_path),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "worker_agent": launch.agent,
            "worker_launch": launch.metadata(),
        }

    if startup_probe_seconds > 0:
        time.sleep(startup_probe_seconds)
    returncode = proc.poll()
    if returncode is not None:
        return exited_result(returncode)
    try:
        identity = worker_identity.capture_process_identity(proc.pid)
    except Exception as exc:
        # Identity capture can lose a fast child after the startup probe.
        # Only our Popen handle can confirm its exit and return code.
        returncode = proc.poll()
        if returncode is not None:
            return exited_result(returncode)
        # The child is in hand, so it can be cleaned up without trusting a
        # possibly reused PID.  Never record an untracked running Worker.
        cleaned_up = worker_identity.cleanup_new_process(proc)
        return {
            "ok": False,
            "status": "failed_dispatch",
            "task_id": task_id,
            "attempt_id": attempt_id,
            "pid": proc.pid,
            "safe_error": "worker process identity could not be captured",
            "error_type": type(exc).__name__,
            "identity_capture_failed": True,
            "cleanup_pending": not cleaned_up,
            "command": command,
            "prompt_path": str(prompt_path),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "worker_agent": launch.agent,
            "worker_launch": launch.metadata(),
        }
    required_identity_fields = (
        "pid",
        "process_group_id",
        "process_start_token",
        "command_fingerprint",
        "identity_source",
    )
    if (
        not isinstance(identity, dict)
        or any(identity.get(field) in (None, "") for field in required_identity_fields)
        or identity.get("process_state") in {"Z", "X", "x"}
        or not worker_identity.validate_identity(identity)
    ):
        returncode = proc.poll()
        if returncode is not None:
            return exited_result(returncode)
        cleaned_up = worker_identity.cleanup_new_process(proc)
        return {
            "ok": False,
            "status": "failed_dispatch",
            "task_id": task_id,
            "attempt_id": attempt_id,
            "pid": proc.pid,
            "safe_error": "worker process identity was incomplete",
            "error_type": "IdentityReadError",
            "identity_capture_failed": True,
            "cleanup_pending": not cleaned_up,
            "command": command,
            "prompt_path": str(prompt_path),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "worker_agent": launch.agent,
            "worker_launch": launch.metadata(),
        }
    _BACKGROUND_PROCESSES[proc.pid] = proc
    return {
        "ok": True,
        "status": "running",
        "task_id": task_id,
        "attempt_id": attempt_id,
        "pid": proc.pid,
        "process_group_id": identity["process_group_id"],
        "process_start_token": identity["process_start_token"],
        "command_fingerprint": identity["command_fingerprint"],
        "identity_source": identity["identity_source"],
        "process_state": identity.get("process_state"),
        "command": command,
        "prompt_path": str(prompt_path),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "worker_agent": launch.agent,
        "worker_launch": launch.metadata(),
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--prompt-path", required=True)
    parser.add_argument("--worktree-path")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument("--reasoning-effort", default="high")
    parser.add_argument("--worker-command", default="cbc")
    parser.add_argument(
        "--worker-agent",
        default="cbc",
        choices=worker_adapters.SUPPORTED_WORKER_AGENTS,
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    result = dispatch_worker(
        task_id=args.task_id,
        attempt_id=args.attempt_id,
        prompt_path=args.prompt_path,
        worktree_path=args.worktree_path,
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        worker_command=args.worker_command,
        worker_agent=args.worker_agent,
        dry_run=args.dry_run,
    )
    return emit(result)


if __name__ == "__main__":
    raise SystemExit(main())
