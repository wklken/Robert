"""runtime scan responsibilities."""

import argparse
from robert_agent.foundation.commands import emit
from robert_agent.persistence import errors as db_errors

from robert_agent.application import publication_cycle as delivery_lane
from robert_agent.configuration.validation import validate_config
from robert_agent.work.application import proposal_scan
from robert_agent.work.application import synchronization as synchronization
from robert_agent.operations import scan_batches as scan_batch_operations


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--publish", action="store_true")
    action.add_argument("--proposals", action="store_true")
    action.add_argument("--list-batches", action="store_true")
    action.add_argument("--retry-batch")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--refresh-context", action="store_true")
    args = parser.parse_args(argv)
    if args.list_batches or args.retry_batch:
        result = scan_batch_operations.manage_batches(args.config, retry=args.retry_batch, dry_run=args.dry_run)
    elif args.proposals:
        config = validate_config(args.config, skip_external=True)
        result = (
            {"ok": True, "status": "dry_run"}
            if args.dry_run
            else proposal_scan.scan(config)
            if config["ok"]
            else config
        )
    elif args.publish:
        result = delivery_lane.publish(args.config, dry_run=args.dry_run)
    else:
        try:
            result = synchronization.scan(args.config, refresh_context=args.refresh_context)
        except db_errors.OperationalError as exc:
            if not db_errors.database_busy(exc):
                raise
            result = {"ok": False, "status": "database_busy", "retry_after_seconds": 30, "poll_interval_seconds": 30}
    return emit(result, 0 if result.get("ok") else 3)


if __name__ == "__main__":
    raise SystemExit(main())
