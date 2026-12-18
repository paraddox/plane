"""One-shot Monday to Plane migration. See README.md for pilot and cutover."""

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

from planning import load_plan, mapping
from source import ImportProblem, dump, inventory, number, request, require, snapshot


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("inventory", help="List visible active and archived boards, read-only")
    listing.add_argument("--workspace-id", help="Limit to one Monday workspace")
    capture = commands.add_parser("snapshot", help="Read one Monday board and its files into a private directory")
    capture.add_argument("--board", required=True, help="Monday board ID")
    capture.add_argument("folder", type=Path)
    plan = commands.add_parser("plan", help="Offline dry run with no Plane connection")
    plan.add_argument("folder", type=Path)
    plan.add_argument("--preview", action="store_true", help="Include transformed tasks and comments (private)")
    refresh = commands.add_parser(
        "refresh-activations", help="Generate new links for still-unclaimed imported accounts"
    )
    refresh.add_argument("previous", type=Path, help="Private JSON from activate-accounts")
    refresh.add_argument("--output", required=True, type=Path, help="New private JSON file")
    for command, help_text in (
        ("check", "Check an empty manual Plane project, read-only"),
        ("apply", "Write the approved board into the checked project"),
        ("verify", "Compare Plane records and file bytes, read-only"),
        ("check-accounts", "Check imported placeholders against Monday emails, read-only"),
        ("activate-accounts", "Convert checked placeholders and write private password setup links"),
    ):
        target = commands.add_parser(command, help=help_text)
        target.add_argument("folder", type=Path)
        target.add_argument("--workspace", required=True, help="Plane workspace slug")
        target.add_argument("--project", required=True, type=uuid.UUID, help="Plane project UUID")
        target.add_argument("--operator", required=True, help="Project administrator email")
        if command in ("check-accounts", "activate-accounts"):
            target.add_argument("--email-domain", required=True, help="Only allow this exact Monday email domain")
        if command in ("apply", "activate-accounts"):
            target.add_argument("--confirm", required=True, help="Digest from the matching check")
        if command == "activate-accounts":
            target.add_argument("--output", required=True, type=Path, help="New private JSON file")
    return cli


def execute(args):
    if args.command == "inventory":
        return inventory(request, number(args.workspace_id) if args.workspace_id else None)
    if args.command == "snapshot":
        data = snapshot(args.folder, number(args.board))
        dump(args.folder / "mapping.json", mapping(data))
        return {
            "board_id": args.board,
            "items": len(data["items"]),
            "files": len(data["files"]),
            "mapping": str(args.folder / "mapping.json"),
        }
    if args.command == "plan":
        plan = load_plan(args.folder)
        return plan if args.preview else plan["report"]
    require(os.environ.get("DJANGO_SETTINGS_MODULE"), "Run the target step in Plane's configured API environment")
    import django

    django.setup()
    if args.command == "refresh-activations":
        from accounts import refresh

        return refresh(args.previous, args.output)

    from destination import run

    plan = load_plan(args.folder, include_accounts=args.command in ("check-accounts", "activate-accounts"))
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
