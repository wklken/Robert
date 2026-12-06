"""Run the pinned host deployment bridge with a bounded JSON exchange."""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from threading import Event
import time

from robert_agent.adapters.processes import identity as worker_identity
from robert_agent.adapters.processes import model_command
from robert_agent.foundation.contracts.execution import ModelCommandStatus


_TIMEOUT_SECONDS = 20
STATUSES = frozenset({"queued", "running", "applied", "failed", "rolled_back"})


def _trusted_file(arg):
    path = Path(arg)
    resolved = path.resolve(strict=True)
    trusted_users = {0, os.geteuid()}
    for directory in set(path.parents) | set(resolved.parents):
        info = directory.stat()
        if (
            directory.lstat().st_uid not in trusted_users
            or info.st_uid not in trusted_users
            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
        ):
            raise ValueError("deployment bridge directory is writable by another user")
    info = resolved.stat()
    if (
        path.lstat().st_uid not in trusted_users
        or not stat.S_ISREG(info.st_mode)
        or info.st_mode & 0o022
        or info.st_uid not in trusted_users
    ):
        raise ValueError("deployment bridge file is not trusted")
    return str(resolved), [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def pin(command):
    """Bind the executable, its absolute arguments, and the complete argv."""
    argv = list(command)
    if not argv or not Path(argv[0]).is_absolute():
        raise ValueError("deployment bridge requires an absolute executable")
    files = []
    for index, arg in enumerate(argv):
        if Path(arg).is_absolute():
            argv[index], identity = _trusted_file(arg)
            files.append(identity)
    if not os.access(argv[0], os.X_OK):
        raise ValueError("deployment bridge executable cannot be run")
    identity = sha256(json.dumps([argv, files], separators=(",", ":")).encode()).hexdigest()
    return argv, identity


def submit(command, expected_pin, request):
    """Accept only a bounded status tied to the requested deployment ID."""
    try:
        argv, identity = pin(command)
        if identity != expected_pin:
            return "unknown", "deployment_bridge_changed"
        with (
            tempfile.TemporaryDirectory(prefix="robert-deploy-bridge-") as cwd,
            tempfile.TemporaryFile() as request_stream,
        ):
            request_stream.write(json.dumps(request, separators=(",", ":")).encode() + b"\n")
            request_stream.seek(0)
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env={"HOME": cwd, "TMPDIR": cwd, "PATH": os.defpath},
                stdin=request_stream,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            stopped = False
            try:
                status, output = model_command.read_output(proc, time.monotonic() + _TIMEOUT_SECONDS, Event())
                stopped = proc.poll() is not None and not worker_identity.live_process_group(proc.pid)
                if status == ModelCommandStatus.TIMED_OUT:
                    return "unknown", "deployment_bridge_timeout"
                if status != ModelCommandStatus.READ or not stopped:
                    return "unknown", "deployment_bridge_unconfirmed"
            finally:
                proc.stdout.close()
                if not stopped:
                    worker_identity.cleanup_new_process(proc, wait_timeout=0.5)
        answer = json.loads(output)
        if (
            isinstance(answer, dict)
            and {"deployment_id", "status"} <= answer.keys() <= {"deployment_id", "status", "reason"}
            and answer["deployment_id"] == request["deployment_id"]
            and isinstance(answer["status"], str)
            and answer["status"] in STATUSES
        ):
            return answer["status"], None
        return "unknown", "deployment_bridge_invalid_response"
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return "unknown", "deployment_bridge_unconfirmed"
