from robert_agent.supervision.application import checks as supervision_checks
from robert_agent.supervision import health as supervision_health
from robert_agent.interfaces.web import auth as web_auth
import argparse
from collections.abc import Sequence
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sys

from robert_agent.persistence import errors as db_errors

from robert_agent import __version__
from robert_agent.runtime import cron, daemon
from robert_agent.operations import diagnostics
from robert_agent.operations import retention
from robert_agent.runtime import cycle as run_once
from robert_agent.readmodels import status
from robert_agent.cli import task_commands
from robert_agent.adapters.services import native as service
from robert_agent.configuration import command as validate_config
from robert_agent.interfaces.web import server as web
from robert_agent.cli import exit_codes
from robert_agent.cli.output import emit_result
from robert_agent.operations.doctor import doctor
from robert_agent.operations.initialize import init_config
from robert_agent.integrations import openclaw
from robert_agent.paths import default_config_path
from robert_agent.resource_files import resource


def _add_config_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default=str(default_config_path()),
        help="Robert configuration path.",
    )


def _add_output_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--output",
        choices=["text", "json"],
        default="text",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="robert",
        description="Robert — Your Repo Teammate",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"robert {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    messaging_parser = subparsers.add_parser("messages", help="Authenticated local messaging bridge.")
    messaging_parser.add_argument("messages_command", choices=["inbox", "respond", "reply", "dispatch", "tasks"])
    _add_config_argument(messaging_parser)
    _add_output_argument(messaging_parser)

    init_parser = subparsers.add_parser(
        "init",
        help="Create a Robert configuration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n"
            "  robert init --non-interactive "
            "--repo example/backend --repo-path /srv/repos/backend "
            "--worker codex --github-account robert-bot "
            "--trusted-actor maintainer"
        ),
    )
    _add_config_argument(init_parser)
    init_parser.add_argument("--non-interactive", action="store_true")
    init_parser.add_argument("--repo")
    init_parser.add_argument("--repo-path")
    init_parser.add_argument("--worker")
    init_parser.add_argument("--github-account")
    init_parser.add_argument("--trusted-actor")
    init_parser.add_argument("--force", action="store_true")
    _add_output_argument(init_parser)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Validate runtime readiness.",
    )
    _add_config_argument(doctor_parser)
    doctor_parser.add_argument("--skip-external", action="store_true")
    _add_output_argument(doctor_parser)

    status_parser = subparsers.add_parser(
        "status",
        help="Show control-plane status.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n  robert status --tasks --quick --output json\n  robert status --db /tmp/robert.sqlite3",
    )
    _add_config_argument(status_parser)
    _add_output_argument(status_parser)
    status_parser.add_argument("--db", help="Read an existing database directly, without loading configuration.")
    status_parser.add_argument("--tasks", action="store_true", help="Include running task elapsed times and stages.")
    status_parser.add_argument("--quick", action="store_true", help="Skip historical execution percentile metrics.")
    status_parser.add_argument("--limit", type=int, default=5, help="Recent/running task limit (1..500).")

    run_parser = subparsers.add_parser("run", help="Run or inspect cycles.")
    run_subparsers = run_parser.add_subparsers(
        dest="run_command",
        required=True,
    )
    run_once_parser = run_subparsers.add_parser(
        "once",
        help="Execute one bounded Robert cycle.",
    )
    _add_config_argument(run_once_parser)
    run_once_parser.add_argument("--dry-run", action="store_true")
    run_once_parser.add_argument("--skip-external", action="store_true")
    run_once_parser.add_argument("--skip-publish", action="store_true")
    run_show_parser = run_subparsers.add_parser(
        "show",
        help="Show one recorded run.",
    )
    _add_config_argument(run_show_parser)
    _add_output_argument(run_show_parser)
    run_show_parser.add_argument("run_id")

    task_commands.add_parsers(subparsers, _add_config_argument, _add_output_argument)

    artifact_parser = subparsers.add_parser(
        "artifact",
        help="Inspect registered artifacts.",
    )
    artifact_show_parser = artifact_parser.add_subparsers(
        dest="artifact_command",
        required=True,
    ).add_parser("show")
    _add_config_argument(artifact_show_parser)
    _add_output_argument(artifact_show_parser)
    artifact_show_parser.add_argument("task_id")
    artifact_show_parser.add_argument("artifact_type")

    config_parser = subparsers.add_parser(
        "config",
        help="Inspect configuration.",
    )
    config_subparsers = config_parser.add_subparsers(
        dest="config_command",
        required=True,
    )
    for name in ["validate", "show", "path"]:
        command_parser = config_subparsers.add_parser(name)
        _add_config_argument(command_parser)
        _add_output_argument(command_parser)

    cron_parser = subparsers.add_parser("cron", help="Run scheduled proposal analysis and daily recommendations.")
    _add_config_argument(cron_parser)
    cron_parser.add_argument("--once", action="store_true", help="Run due scheduled work once and wait for it.")
    cron_parser.add_argument(
        "--reflection",
        choices=("recent_reflection", "architecture_review"),
        help="Run one configured repository reflection now.",
    )
    cron_parser.add_argument("--repo", help="Registered repository for --reflection.")
    cron_parser.add_argument("--dry-run", action="store_true", help="Analyze without saving or filing findings.")

    daemon_parser = subparsers.add_parser("daemon", help="Run the daemon.")
    daemon_run_parser = daemon_parser.add_subparsers(
        dest="daemon_command",
        required=True,
    ).add_parser("run")
    _add_config_argument(daemon_run_parser)
    daemon_run_parser.add_argument("--dry-run", action="store_true")
    daemon_run_parser.add_argument("--once", action="store_true")
    daemon_run_parser.add_argument(
        "--wait-for-lease",
        action="store_true",
        help="Wait for another daemon's lease instead of exiting (used by service managers).",
    )

    supervisor_parser = subparsers.add_parser("supervisor", help="Independently supervise task progress.")
    supervisor_commands = supervisor_parser.add_subparsers(dest="supervisor_command", required=True)
    for name in ("run", "check", "status"):
        sub = supervisor_commands.add_parser(name)
        _add_config_argument(sub)
        _add_output_argument(sub)
        if name == "run":
            sub.add_argument("--once", action="store_true")

    reply = supervisor_commands.add_parser("reply", help="Answer an exact supervisor question.")
    _add_config_argument(reply)
    _add_output_argument(reply)
    reply.add_argument("--workstream-id", required=True)
    reply.add_argument("--decision-id", required=True)
    reply.add_argument("--body", required=True)

    resolve = supervisor_commands.add_parser(
        "resolve-decision", help="Release an exact stranded model claim after stopping its processes."
    )
    _add_config_argument(resolve)
    _add_output_argument(resolve)
    resolve.add_argument("--decision-id", required=True)
    resolve.add_argument("--confirm-process-stopped", action="store_true", required=True)

    manifest = supervisor_commands.add_parser("build-manifest", help="Bind a built wheel to clean Git source.")
    manifest.add_argument("--repo", required=True)
    manifest.add_argument("--wheel", required=True)
    manifest.add_argument("--output-file", required=True)
    _add_output_argument(manifest)
    for name in ("repair-propose", "repair-status", "repair-verify"):
        repair = supervisor_commands.add_parser(name)
        _add_config_argument(repair)
        _add_output_argument(repair)
        repair.add_argument("--incident-id", required=True)
        if name == "repair-verify":
            repair.add_argument("--checkout", required=True)

    service_parser = subparsers.add_parser(
        "service",
        help="Manage the Robert user service.",
    )
    service_subparsers = service_parser.add_subparsers(
        dest="service_command",
        required=True,
    )
    for name in [
        "install",
        "uninstall",
        "start",
        "stop",
        "restart",
        "status",
    ]:
        command_parser = service_subparsers.add_parser(name)
        command_parser.add_argument("--dry-run", action="store_true")
        command_parser.add_argument("--target", choices=["all", "daemon", "supervisor"], default="all")
        _add_output_argument(command_parser)
        if name == "install":
            _add_config_argument(command_parser)

    maintenance_parser = subparsers.add_parser("maintenance", help="Manage diagnostic history.")
    prune_parser = maintenance_parser.add_subparsers(dest="maintenance_command", required=True).add_parser(
        "prune",
        help="Preview expired diagnostics and older no-action detail; --apply performs cleanup.",
    )
    _add_config_argument(prune_parser)
    _add_output_argument(prune_parser)
    prune_parser.add_argument(
        "--apply", action="store_true", help="Delete expired history and compact no-action detail (default: preview)."
    )
    prune_parser.add_argument("--batch-size", type=int, help="Runs, events and leases per transaction (1-500).")
    prune_parser.add_argument(
        "--batches", type=int, default=1, help="Maximum apply transactions (1-1000); preview always shows one batch."
    )

    diagnostics_parser = subparsers.add_parser(
        "diagnostics",
        help="Export safe diagnostics.",
    )
    diagnostics_export = diagnostics_parser.add_subparsers(
        dest="diagnostics_command",
        required=True,
    ).add_parser("export")
    _add_config_argument(diagnostics_export)
    diagnostics_export.add_argument(
        "--output",
        dest="output_path",
        default="robert-diagnostics.zip",
    )

    web_parser = subparsers.add_parser(
        "web",
        help="Run the local Robert web UI.",
    )
    web_commands = web_parser.add_subparsers(
        dest="web_command",
        required=True,
    )
    web_auth_init = web_commands.add_parser("auth-init", help="Create a private HTTP Basic password verifier.")
    web_auth_init.add_argument("--file", required=True)
    web_auth_init.add_argument("--username", required=True)
    _add_output_argument(web_auth_init)
    web_run = web_commands.add_parser("run")
    _add_config_argument(web_run)
    web_run.add_argument("--db")
    web_run.add_argument("--host", default="127.0.0.1")
    web_run.add_argument("--port", type=int, default=8765)
    web_run.add_argument(
        "--public-origin",
        help="Browser-facing HTTP(S) origin for an authenticated reverse proxy.",
    )
    web_run.add_argument("--operator", default="local-operator")
    web_run.add_argument("--basic-auth-file", help="Private JSON password verifier for HTTP Basic authentication.")
    web_run.add_argument("--writable", action="store_true")
    web_run.add_argument("--allow-remote", action="store_true")
    web_run.add_argument("--json", action="store_true")
    web.add_receipt_fx_arguments(web_run)

    openclaw_parser = subparsers.add_parser(
        "openclaw",
        help="Manage the optional OpenClaw integration.",
    )
    openclaw_subparsers = openclaw_parser.add_subparsers(
        dest="openclaw_command",
        required=True,
    )
    openclaw_install = openclaw_subparsers.add_parser("install")
    openclaw_install.add_argument(
        "--plugin-dir",
        default=str(openclaw.DEFAULT_PLUGIN_DIR),
    )
    openclaw_install.add_argument("--dry-run", action="store_true")
    openclaw_install.add_argument("--force", action="store_true")
    openclaw_install.add_argument("--skip-restart", action="store_true")
    _add_output_argument(openclaw_install)
    for name in ["uninstall", "status"]:
        command_parser = openclaw_subparsers.add_parser(name)
        command_parser.add_argument("--dry-run", action="store_true")
        _add_output_argument(command_parser)

    return parser


def _validated_config(args):
    result = validate_config.validate_config(
        args.config,
        skip_external=getattr(args, "skip_external", False),
    )
    if not result["ok"]:
        raise ValueError(result["safe_error"])
    return result


def _run_once_argv(args):
    argv = [
        "--config",
        str(args.config),
        "--workflow",
        str(resource("workflow.yml")),
    ]
    if args.dry_run:
        argv.append("--dry-run")
    if args.skip_external:
        argv.append("--skip-external")
    if args.skip_publish:
        argv.append("--skip-publish")
    return argv


def _daemon_argv(args):
    argv = [
        "--config",
        str(args.config),
        "--workflow",
        str(resource("workflow.yml")),
    ]
    if args.dry_run:
        argv.append("--dry-run")
    if args.once:
        argv.append("--once")
    if args.wait_for_lease:
        argv.append("--wait-for-lease")
    return argv


def _status_argv(args, suffix):
    if getattr(args, "db", None):
        return ["--db", str(Path(args.db).expanduser()), *suffix]
    validated = _validated_config(args)
    return ["--db", validated["db_path"], *suffix]


def _init_values(args):
    fields = {
        "repo": args.repo,
        "repo_path": args.repo_path,
        "worker": args.worker,
        "github_account": args.github_account,
        "trusted_actor": args.trusted_actor,
    }
    if args.non_interactive:
        return {key: value for key, value in fields.items() if value}
    prompts = {
        "repo": "GitHub repository (owner/name): ",
        "repo_path": "Local repository checkout: ",
        "worker": "Worker command: ",
        "github_account": "GitHub bot account: ",
        "trusted_actor": "Trusted GitHub actor: ",
    }
    return {key: value or input(prompts[key]).strip() for key, value in fields.items()}


def _emit_and_code(result, output):
    emit_result(result, output=output)
    return exit_codes.SUCCESS if result.get("ok") else exit_codes.INVALID_INPUT


def _run_read_only_command(command, argv, output):
    captured = io.StringIO()
    with redirect_stdout(captured):
        code = command(argv)
    text = captured.getvalue().strip()
    try:
        result = json.loads(text)
    except ValueError:
        result = {
            "ok": False,
            "status": "failed",
            "safe_error": "read-only command returned invalid output",
        }
        code = exit_codes.STATE_FAILURE
    emit_result(result, output=output)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "messages":
            from robert_agent.work.application import messaging, dispatch_requests
            from robert_agent.work.errors import WorkItemValidationError, WorkItemConflictError, WorkItemNotFoundError

            validated = validate_config.validate_config(args.config, skip_external=True)
            if not validated.get("ok"):
                return _emit_and_code(validated, args.output)
            raw = sys.stdin.read(65537)
            if len(raw) > 65536:
                raise ValueError("Message exceeds the input limit.")
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError("Message must be an object.")
            try:
                handlers = {
                    "dispatch": dispatch_requests.handle,
                    "inbox": messaging.inbox,
                    "reply": messaging.reply,
                    "respond": messaging.respond,
                    "tasks": messaging.list_tasks,
                }
                result = handlers[args.messages_command](validated, request)
            except (WorkItemValidationError, WorkItemConflictError, WorkItemNotFoundError) as exc:
                result = {"ok": False, "status": "rejected", "safe_error": str(exc)}
            except db_errors.Error:
                result = {
                    "ok": False,
                    "status": "unavailable",
                    "safe_error": "Messaging storage is unavailable; inspect Robert locally.",
                }
            return _emit_and_code(result, args.output)
        if args.command == "init":
            result = init_config(
                args.config,
                _init_values(args),
                non_interactive=args.non_interactive,
                force=args.force,
            )
            return _emit_and_code(result, args.output)
        if args.command == "doctor":
            return _emit_and_code(
                doctor(args.config, skip_external=args.skip_external),
                args.output,
            )
        if args.command == "supervisor":
            from robert_agent.runtime import supervisor

            if args.supervisor_command == "build-manifest":
                from robert_agent.adapters.processes import runtime_identity

                manifest = runtime_identity.build_manifest(args.repo, args.wheel)
                supervision_health.atomic_json(Path(args.output_file).expanduser(), manifest)
                return _emit_and_code({"ok": True, "status": "recorded", "manifest": manifest}, args.output)
            validated = validate_config.validate_config(args.config, skip_external=True)
            if not validated.get("ok"):
                return _emit_and_code(validated, args.output)
            if args.supervisor_command == "run":
                result = supervisor.run(validated, once=args.once)
            elif args.supervisor_command == "check":
                result = supervision_checks.check(validated)
            elif args.supervisor_command == "reply":
                from robert_agent.supervision.application import decision_control

                result = decision_control.reply(validated, args.workstream_id, args.decision_id, args.body)
            elif args.supervisor_command == "resolve-decision":
                from robert_agent.supervision.application import decision_control

                result = decision_control.resolve_runner(
                    validated, args.decision_id, confirm_process_stopped=args.confirm_process_stopped
                )
            elif args.supervisor_command.startswith("repair-"):
                from robert_agent.workflows.maintenance import repair as supervision_repair

                if args.supervisor_command == "repair-propose":
                    result = supervision_repair.propose(validated, args.incident_id)
                elif args.supervisor_command == "repair-verify":
                    result = supervision_repair.verify(
                        validated,
                        args.incident_id,
                        checkout=args.checkout,
                    )
                else:
                    result = supervision_repair.status(validated, args.incident_id)
            else:
                result = supervision_checks.status(validated)
            return _emit_and_code(result, args.output)
        if args.command == "service":
            platform_name = (
                "darwin"
                if sys.platform == "darwin"
                else ("linux" if sys.platform.startswith("linux") else sys.platform)
            )
            if args.service_command == "install":
                executable = Path(shutil.which("robert") or sys.argv[0]).resolve()
                result = service.install_service(
                    platform_name,
                    executable,
                    args.config,
                    dry_run=args.dry_run,
                    **({"target": args.target} if args.target != "all" else {}),
                )
            elif args.service_command == "uninstall":
                result = service.uninstall_service(
                    platform_name,
                    dry_run=args.dry_run,
                    **({"target": args.target} if args.target != "all" else {}),
                )
            else:
                result = service.control_service(
                    platform_name,
                    args.service_command,
                    dry_run=args.dry_run,
                    **({"target": args.target} if args.target != "all" else {}),
                )
            return _emit_and_code(result, args.output)
        if args.command == "maintenance" and args.maintenance_command == "prune":
            validated = validate_config.validate_config(args.config, skip_external=True)
            if not validated.get("ok"):
                return _emit_and_code(validated, args.output)
            config = validated["maintenance"]
            result = retention.prune_database(
                validated["db_path"],
                apply=args.apply,
                batch_size=args.batch_size if args.batch_size is not None else config["batch_size"],
                max_batches=args.batches,
                run_retention_days=config["retention"]["runs_days"],
                failed_run_retention_days=config["retention"]["failed_runs_days"],
                event_retention_days=config["retention"]["daemon_events_days"],
            )
            emit_result(result, output=args.output)
            if result["ok"]:
                return exit_codes.SUCCESS
            return exit_codes.RETRYABLE if result["status"] == "busy" else exit_codes.STATE_FAILURE
        if args.command == "diagnostics" and args.diagnostics_command == "export":
            result = diagnostics.export_diagnostics(
                args.config,
                args.output_path,
            )
            emit_result(result, output="text")
            return exit_codes.SUCCESS if result.get("ok") else exit_codes.STATE_FAILURE
        if args.command == "web" and args.web_command == "auth-init":
            return _emit_and_code(web_auth.initialize_basic_auth_file(args.file, args.username), args.output)
        if args.command == "web" and args.web_command == "run":
            web_argv = [
                "--host",
                args.host,
                "--port",
                str(args.port),
                "--operator",
                args.operator,
            ]
            if args.db:
                web_argv.extend(["--db", args.db])
            else:
                web_argv.extend(["--config", args.config])
            if args.public_origin is not None:
                web_argv.extend(["--public-origin", args.public_origin])
            if args.basic_auth_file is not None:
                web_argv.extend(["--basic-auth-file", args.basic_auth_file])
            if args.receipt_fx_rate is not None:
                web_argv.extend(["--receipt-fx-rate", args.receipt_fx_rate])
            if args.receipt_fx_date is not None:
                web_argv.extend(["--receipt-fx-date", args.receipt_fx_date])
            if args.writable:
                web_argv.append("--writable")
            if args.allow_remote:
                web_argv.append("--allow-remote")
            if args.json:
                web_argv.append("--json")
            return web.main(web_argv)
        if args.command == "openclaw":
            if args.openclaw_command == "install":
                preflight = openclaw.preflight_openclaw(
                    dry_run=args.dry_run,
                )
                if not preflight["ok"]:
                    return _emit_and_code(preflight, args.output)
                written = openclaw.write_plugin(
                    args.plugin_dir,
                    force=args.force,
                    dry_run=args.dry_run,
                )
                if not written["ok"]:
                    return _emit_and_code(written, args.output)
                installed = openclaw.install_plugin(
                    args.plugin_dir,
                    dry_run=args.dry_run,
                    force=args.force,
                )
                steps = [preflight, written, installed]
                if installed.get("ok") and not args.skip_restart:
                    steps.append(
                        openclaw.restart_gateway(
                            dry_run=args.dry_run,
                        )
                    )
                if installed.get("ok"):
                    steps.append(
                        openclaw.verify_gateway_commands(
                            dry_run=args.dry_run,
                        )
                    )
                ok = all(step.get("ok") for step in steps)
                failed_steps = [step for step in steps if not step.get("ok")]
                result = {
                    "ok": ok,
                    "status": ("planned" if args.dry_run else ("installed" if ok else "failed")),
                    "plugin_dir": str(args.plugin_dir),
                    "steps": steps,
                }
                if failed_steps:
                    result["safe_error"] = failed_steps[0].get(
                        "safe_error",
                        "Robert OpenClaw install failed.",
                    )
            elif args.openclaw_command == "uninstall":
                result = openclaw.uninstall_plugin(
                    dry_run=args.dry_run,
                )
            else:
                result = openclaw.plugin_status(
                    dry_run=args.dry_run,
                )
            return _emit_and_code(result, args.output)
        if args.command == "config":
            if args.config_command == "path":
                return _emit_and_code(
                    {
                        "ok": True,
                        "status": "ready",
                        "config_path": str(args.config),
                    },
                    args.output,
                )
            validated = _validated_config(args)
            if args.config_command == "show":
                from robert_agent.configuration.routes import load_route_policies, resolve_route_config

                validated["effective_routes"] = {
                    repo["full_name"]: {
                        policy["id"]: resolve_route_config(validated, repo, policy) for policy in load_route_policies()
                    }
                    for repo in validated["repos"]
                }
                validated["model_scope"] = (
                    "Route model/effort apply to ordinary automatic execution only; manual and native multi-model execution use each named worker's own settings."
                )
            return _emit_and_code(validated, args.output)
        if args.command == "run" and args.run_command == "once":
            return run_once.main(_run_once_argv(args))
        if args.command == "cron":
            argv = ["--config", str(args.config)]
            if args.once:
                argv.append("--once")
            if args.reflection:
                argv.extend(("--reflection", args.reflection))
            if args.repo:
                argv.extend(("--repo", args.repo))
            if args.dry_run:
                argv.append("--dry-run")
            return cron.main(argv)
        if args.command == "daemon" and args.daemon_command == "run":
            return daemon.main(_daemon_argv(args))
        if args.command == "status":
            return task_commands.run_status(args, _status_argv(args, [])[1])
        if args.command == "task":
            return task_commands.run(args, _status_argv(args, [])[1])
        if args.command == "run" and args.run_command == "show":
            return _run_read_only_command(
                status.main,
                _status_argv(args, ["run", args.run_id]),
                args.output,
            )
        if args.command == "artifact" and args.artifact_command == "show":
            return _run_read_only_command(
                status.main,
                _status_argv(
                    args,
                    ["artifact", args.task_id, args.artifact_type],
                ),
                args.output,
            )
        parser.error(f"command is not wired yet: {args.command}")
    except (OSError, TypeError, ValueError) as exc:
        output = getattr(args, "output", "text")
        emit_result(
            {
                "ok": False,
                "status": "failed",
                "safe_error": str(exc),
            },
            output=output,
        )
        return exit_codes.INVALID_INPUT
    return exit_codes.INVALID_INPUT


if __name__ == "__main__":
    raise SystemExit(main())
