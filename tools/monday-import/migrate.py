"""One-shot Monday to Plane migration. See README.md for pilot and cutover."""

import argparse
import json
import os
import sys
import uuid
from collections import Counter
from pathlib import Path

import queries
from access import board_snapshots, capture_access, prepare_access
from archives import archive_boards
from planning import external_pairs, load_order, load_plan, mapping
from quota import estimate
from source import (
    ImportProblem,
    archive_kind,
    board_is_empty,
    board_record,
    dump,
    import_profile,
    inventory,
    inventory_only,
    number,
    read,
    request,
    require,
    require_project_board,
    required_project_name,
    snapshot,
)

BATCH = {
    "check-members": "Preview reviewed project members and new Monday accounts",
    "provision-members": "Create approved memberships and private activation links",
    "check-links": "Preview cross-project relationships after all boards are loaded",
    "apply-links": "Add the approved cross-project relationships",
    "verify-links": "Reconcile all cross-project relationships, read-only",
}


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("inventory", help="List visible active and archived boards, read-only")
    listing.add_argument("--workspace-id", help="Limit to one Monday workspace")
    quota = commands.add_parser("quota", help="Estimate the Monday requests for a batch refresh before cutover")
    quota.add_argument("folder", type=Path, help="Previous batch with access.json and checked snapshots")
    quota.add_argument(
        "--reference-snapshot", action="append", type=Path, default=[], help="Also budget for refreshing this board"
    )
    budget = quota.add_mutually_exclusive_group()
    budget.add_argument("--remaining-calls", type=int, help="Known available Monday daily balance")
    budget.add_argument(
        "--check-account", action="store_true", help="Read the daily balance from Monday when available"
    )
    scopes = {"crm": "the CRM workspace", "budgets": "the financial boards", "time-off": "the time off board"}
    for kind, scope in scopes.items():
        archive = commands.add_parser(f"archive-{kind}", help=f"Archive {scope} to a private ZIP here, outside Plane")
        archive.add_argument("--workspace-id", help="Select one workspace if several match")
        archive.set_defaults(archive_kind=kind)
    capture = commands.add_parser("snapshot", help="Read one Monday board and its files into a private directory")
    capture.add_argument("--board", required=True, help="Monday board ID")
    capture.add_argument("--reuse-files-from", type=Path, help="Reuse checked bytes from an earlier board snapshot")
    capture.add_argument(
        "--recover-asset", action="append", default=[], metavar="ID", help="Also capture this referenced Monday file"
    )
    capture.add_argument(
        "--recover-or-placeholder",
        action="append",
        default=[],
        metavar="ID",
        help="Try this referenced file and allow a visible placeholder only if Monday omits its ID",
    )
    capture.add_argument("folder", type=Path)
    plan = commands.add_parser("plan", help="Offline dry run with no Plane connection")
    plan.add_argument("folder", type=Path)
    plan.add_argument("--preview", action="store_true", help="Include transformed tasks and comments (private)")
    permissions = commands.add_parser("snapshot-access", help="Capture project audiences and resolve shared files")
    permissions.add_argument("folder", type=Path, help="Parent of the board snapshot directories")
    domain_help = "Exact internal Monday email domain. Repeat for each allowed domain"
    permissions.add_argument("--email-domain", action="append", required=True, help=domain_help)
    permissions.add_argument(
        "--reference-snapshot", action="append", type=Path, default=[], help="An already imported source board folder"
    )
    batch = commands.add_parser("plan-batch", help="Reconcile all boards and permission differences offline")
    batch.add_argument("folder", type=Path)
    for offline in (plan, batch):
        offline.add_argument("--operator", help="Existing Plane administrator email for attribution preview")
    refresh = commands.add_parser(
        "refresh-activations", help="Generate new links for still-unclaimed imported accounts"
    )
    refresh.add_argument("previous", type=Path, help="Private JSON from activate-accounts or provision-members")
    refresh.add_argument("--output", required=True, type=Path, help="New private JSON file")
    for command, help_text in (
        ("check", "Check an empty manual Plane project, read-only"),
        ("apply", "Write the approved board into the checked project"),
        ("verify", "Compare Plane records and file bytes, read-only"),
        ("check-accounts", "Check imported placeholders against Monday emails, read-only"),
        ("activate-accounts", "Convert checked placeholders and write private password setup links"),
        *BATCH.items(),
    ):
        target = commands.add_parser(command, help=help_text)
        target.add_argument("folder", type=Path)
        target.add_argument("--workspace", required=True, help="Plane workspace slug")
        if command not in BATCH:
            target.add_argument("--project", required=True, type=uuid.UUID, help="Plane project UUID")
        target.add_argument("--operator", required=True, help="Project administrator email")
        if command in ("check-accounts", "activate-accounts", "check-members", "provision-members"):
            target.add_argument("--email-domain", action="append", required=True, help=domain_help)
        if command in ("check-members", "provision-members"):
            target.add_argument(
                "--previous-activations",
                type=Path,
                help="Renew eligible users from a signed activation file when adding them to new projects",
            )
        if command in ("apply", "activate-accounts", "provision-members", "apply-links"):
            target.add_argument("--confirm", required=True, help="Digest from the matching check")
        if command in ("activate-accounts", "provision-members"):
            target.add_argument("--output", required=True, type=Path, help="New private JSON file")
    return cli


def plan_batch(folder, operator=None):
    access = read(folder / "access.json")
    selected = {p.name for p in folder.iterdir() if p.is_dir() and p.name.isdecimal()}
    require(selected == access["boards"].keys(), "Project folders changed. Recapture access")
    plans = {board: load_plan(folder / number(board), operator=operator) for board in sorted(selected)}
    _, pairs = external_pairs(plans)
    totals, roles, proposed, text_only = Counter(), Counter(), Counter(), Counter()
    reviews = {}
    for board, plan in plans.items():
        totals.update(plan["report"]["counts"])
        roles.update(plan["report"]["project_roles"])
        proposed.update(plan["report"]["proposed_roles"])
        text_only.update(plan["report"]["text_only"])
        for user, reasons in plan["access"]["review"].items():
            for reason in reasons:
                reviews.setdefault(reason, {}).setdefault(user, []).append(board)
    refs = [dict(board_id=board, origin=ref) for board, p in plans.items() for ref in p["report"]["file_references"]]
    return {
        "projects": len(plans),
        "counts": dict(totals),
        "cross_project_relationships": len(pairs),
        "file_references": refs,
        "distinct_source_files": len({r["origin"]["asset"] for r in refs}),
        "load_order": load_order(plans),
        "project_roles": dict(roles),
        "proposed_roles": dict(proposed),
        "text_only": dict(text_only),
        "access_review": reviews,
        "boards": {board: plan["report"] for board, plan in plans.items()},
        "blockers": [f"{board}: {e}" for board, p in plans.items() for e in p["report"]["blockers"]],
        "status": "blocked"
        if any(p["report"]["blockers"] for p in plans.values())
        else "review"
        if reviews
        else "ready",
    }


def execute(args):
    if args.command != "refresh-activations":
        import_profile()
    if args.command == "quota":
        return estimate(
            args.folder, args.reference_snapshot, args.remaining_calls, request if args.check_account else None
        )
    if args.command == "inventory":
        info = inventory(request, number(args.workspace_id) if args.workspace_id else None)
        for board in info["active"]:
            if inventory_only(board):
                board["migration_action"] = "inventory-only" if board_is_empty(request, board) else "review"
            elif name := required_project_name(board):
                board["required_project_name"] = name
        return info
    if getattr(args, "archive_kind", None):
        return archive_boards(request, args.archive_kind, number(args.workspace_id) if args.workspace_id else None)
    if args.command == "snapshot":
        board = board_record(request, queries.BOARD, number(args.board))
        if inventory_only(board):
            require(board_is_empty(request, board), "Cannot confirm My Team / Capacity is empty; review before cutover")
            return {"status": "skipped", "board_id": args.board, "reason": "inventory-only"}
        if kind := archive_kind(board):
            return archive_boards(request, kind, number(board["workspace_id"]), selected_board=args.board)
        require_project_board(board, require_workspace=True)
        data = snapshot(
            args.folder,
            args.board,
            request,
            recover_assets=args.recover_asset,
            optional_assets=args.recover_or_placeholder,
            board=board,
            reuse_files_from=args.reuse_files_from,
        )
        config = mapping(data)
        dump(args.folder / "mapping.json", config)
        return {
            "board_id": args.board,
            "required_project_name": required_project_name(data["board"]),
            "items": len(data["items"]),
            "files": len(data["files"]),
            "placeholder_assets": config["allow_missing_assets"],
            "mapping": str(args.folder / "mapping.json"),
        }
    if args.command == "plan":
        plan = load_plan(args.folder, operator=args.operator)
        return plan if args.preview else plan["report"]
    if args.command == "snapshot-access":
        path = args.folder / "access.json"
        require(not path.exists(), "Use a fresh batch folder or move the previous access snapshot first")
        snapshots = board_snapshots(args.folder)
        permissions = capture_access(request, [data["board"] for data in snapshots.values()])
        data = prepare_access(snapshots, permissions, args.email_domain, args.reference_snapshot)
        dump(path, data)
        return {"boards": len(snapshots), "active_users": len(data["users"]), "access": str(path)}
    if args.command == "plan-batch":
        return plan_batch(args.folder, operator=args.operator)
    require(os.environ.get("DJANGO_SETTINGS_MODULE"), "Run the target step in Plane's configured API environment")
    import django

    django.setup()
    if args.command == "refresh-activations":
        from accounts import refresh

        return refresh(args.previous, args.output)

    if args.command in BATCH:
        from batch import run_batch

        return run_batch(args)

    from destination import run

    plan = load_plan(
        args.folder,
        include_accounts=args.command in ("check-accounts", "activate-accounts"),
        for_import=args.command in ("check", "apply"),
        operator=args.operator,
    )
    return run(args, plan)


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        result = execute(args)
    except (ImportProblem, FileNotFoundError, FileExistsError, json.JSONDecodeError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        print(f"Check the source data and mapping: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(bool(result.get("report", result).get("blockers")))


if __name__ == "__main__":
    sys.exit(main())
