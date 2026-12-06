"""Record independently observed errors from native review controller code."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path

import robert_agent
from robert_agent.execution.stages import attempt_is_active
from robert_agent.foundation.contracts.execution import NATIVE_REVIEW_CONTROLLERS
from robert_agent.persistence import database, errors, transactions
from robert_agent.persistence.stores.attempts import record_controller_failure


def _failure_site(exc):
    if type(exc) not in (AssertionError, AttributeError, KeyError, TypeError):
        return None
    frame = exc.__traceback__
    while frame.tb_next:
        if frame.tb_frame.f_code.co_qualname == "StageCoordinator.validate_output":
            return None
        frame = frame.tb_next
    namespace = frame.tb_frame.f_globals
    module = namespace.get("__name__", "")
    if module == "__main__":
        module = getattr(namespace.get("__spec__"), "name", "")
    if module not in NATIVE_REVIEW_CONTROLLERS:
        return None
    source = Path(robert_agent.__file__).resolve().parent.joinpath(*module.split(".")[1:]).with_suffix(".py")
    if Path(frame.tb_frame.f_code.co_filename).resolve() != source:
        return None
    return {
        "module": module,
        "function": frame.tb_frame.f_code.co_qualname,
        "line": frame.tb_lineno,
        "exception": type(exc).__name__,
        "source_sha256": sha256(source.read_bytes()).hexdigest(),
    }


@contextmanager
def observe_native_crash(db_path, task_id, attempt_id):
    """Record a crash site without changing the coordinator's failure outcome."""
    try:
        yield
    except Exception as exc:
        try:
            if site := _failure_site(exc):
                with closing(database.connect(db_path, timeout=0.1)) as conn, conn:
                    transactions.begin(conn, immediate=True)
                    if attempt_is_active(conn, task_id, attempt_id):
                        record_controller_failure(conn, task_id, attempt_id, json.dumps(site, sort_keys=True))
        except (OSError, errors.Error, ValueError):
            # The original exception still describes the coordinator's failure.
            pass
        raise
