"""Record independently observed errors from native review controller code."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sys

import robert_agent
from robert_agent.execution.stages import attempt_is_active
from robert_agent.foundation.contracts.execution import NATIVE_REVIEW_CONTROLLERS
from robert_agent.persistence import database, errors, transactions
from robert_agent.persistence.stores.attempts import record_controller_failure


def _loaded_sources():
    """Capture the controller files before the loaded code starts doing work."""
    try:
        root = Path(robert_agent.__file__).resolve().parent
    except (OSError, RuntimeError, ValueError):
        return {}
    main = sys.modules.get("__main__")
    main_name = getattr(getattr(main, "__spec__", None), "name", None)
    sources = {}
    for module in NATIVE_REVIEW_CONTROLLERS:
        loaded = main if module == main_name else sys.modules.get(module)
        filename = getattr(loaded, "__file__", None)
        if not filename:
            continue
        source = root.joinpath(*module.split(".")[1:]).with_suffix(".py")
        try:
            if Path(filename).resolve() == source:
                sources[module] = (loaded.__dict__, filename, sha256(source.read_bytes()).hexdigest())
        except (OSError, RuntimeError, ValueError):
            continue
    return sources


def _failure_site(exc, sources):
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
    source = sources.get(module)
    if not source or namespace is not source[0] or frame.tb_frame.f_code.co_filename != source[1]:
        return None
    return {
        "module": module,
        "function": frame.tb_frame.f_code.co_qualname,
        "line": frame.tb_lineno,
        "exception": type(exc).__name__,
        "source_sha256": source[2],
    }


@contextmanager
def observe_native_crash(db_path, task_id, attempt_id):
    """Record a crash site without changing the coordinator's failure outcome."""
    sources = _loaded_sources()
    try:
        yield
    except Exception as exc:
        try:
            if site := _failure_site(exc, sources):
                with closing(database.connect(db_path, timeout=0.1)) as conn, conn:
                    transactions.begin(conn, immediate=True)
                    if attempt_is_active(conn, task_id, attempt_id):
                        record_controller_failure(conn, task_id, attempt_id, json.dumps(site, sort_keys=True))
        except (OSError, errors.Error, ValueError):
            # The original exception still describes the coordinator's failure.
            pass
        raise
