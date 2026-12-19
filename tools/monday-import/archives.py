"""Write verified, archive-only Monday exports without running any Plane code."""

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

import queries
from source import (
    ImportProblem,
    all_posts,
    archive_kind,
    board_record,
    checksum,
    digest,
    download,
    inventory,
    number,
    project_archives,
    require,
    snapshot,
)


def archive_rows(info, workspace_id, kind):
    return {
        row["id"]: row
        for state in ("active", "archived")
        for row in info[state]
        if row.get("workspace_id") == workspace_id
        and (kind == "crm" or (state == "active" and row["type"] == "board" and archive_kind(row) == kind))
    }


def archive_board(archive, directory, fetch, board_id, manifest):
    folder = directory / board_id
    board = board_record(fetch, queries.BOARD, board_id)
    require(
        archive_kind(board) == manifest["kind"] and board["workspace_id"] == manifest["workspace_id"],
        "Board changed workspace or archive scope",
    )
    data = snapshot(folder, board_id, fetch, download, board=board)
    require(data["account"]["id"] == manifest["account"]["id"], "Monday account changed during archive")
    require(data["board"] == board, f"Board {board_id} changed during archive; freeze edits and try again")
    items = data["items"]
    roots = sum(not item["parent_item"] for item in items)
    require(board["items_count"] in (None, roots, len(items)), f"Archive item count mismatch on board {board_id}")
    posts = sum(1 for item in [*items, {"updates": data["board_updates"]}] for _ in all_posts(item))
    prefix = f"boards/{board_id}"
    archive.write(folder / "snapshot.json", f"{prefix}/snapshot.json")
    for key in data["files"]:
        archive.write(folder / "files" / number(key), f"{prefix}/files/{key}")
    return {
        "id": board_id,
        "name": board["name"],
        "items": len(items),
        "subitems": len(items) - roots,
        "comments": posts,
        "files": len(data["files"]),
        "snapshot_sha256": checksum(folder / "snapshot.json"),
    }


def verify_archive(path, manifest):
    with ZipFile(path) as archive:
        require(json.loads(archive.read("manifest.json")) == manifest, "Archive manifest mismatch")
        for board in manifest["boards"]:
            prefix = f"boards/{board['id']}"
            name = f"{prefix}/snapshot.json"
            raw = archive.read(name)
            require(hashlib.sha256(raw).hexdigest() == board["snapshot_sha256"], f"Archive snapshot mismatch: {name}")
            data = json.loads(raw)
            for key, asset in data["files"].items():
                with archive.open(f"{prefix}/files/{key}") as stream:
                    require(digest(stream) == asset["sha256"], f"Archive attachment mismatch: {key}")


def archive_boards(fetch, kind, workspace_id=None, *, selected_board=None):
    info = inventory(fetch, workspace_id)
    candidates = {number(b["workspace_id"]) for b in info["active"] if b["type"] == "board" and archive_kind(b) == kind}
    if workspace_id is not None:
        candidates &= {workspace_id}
    require(candidates, f"No visible active boards for archive-{kind}")
    require(len(candidates) == 1, "Multiple matching workspaces. Select one with --workspace-id")
    workspace_id = candidates.pop()
    rows = archive_rows(info, workspace_id, kind)
    boards = sorted(number(k) for k, row in rows.items() if row["type"] == "board" and row["state"] == "active")
    if expected := project_archives().get(kind):
        names = [rows[key]["name"].strip().casefold() for key in boards]
        require(
            sorted(names) == sorted(title.casefold() for title in expected),
            f"Expected exactly one active board per title in the projects workspace: {', '.join(expected)}",
        )
    require(selected_board is None or selected_board in boards, "Selected board missing from active archive inventory")
    output = Path.cwd() / f"monday-{kind}-{workspace_id}.zip"
    require(not output.exists(), f"Monday archive already exists: {output}. Move it before capturing again")
    manifest = {
        "kind": kind,
        "account": info["account"],
        "api_version": info["api_version"],
        "workspace_id": workspace_id,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "boards": [],
        "metadata_only": [r for k, r in rows.items() if k not in boards and r["type"] != "sub_items_board"],
    }
    try:
        with tempfile.TemporaryDirectory(prefix=f".monday-{kind}-", dir=output.parent) as temp:
            path = Path(temp) / output.name
            with ZipFile(path, "x", compression=ZIP_DEFLATED) as archive:
                path.chmod(0o600)
                for board_id in boards:
                    with tempfile.TemporaryDirectory(dir=temp) as stage:
                        manifest["boards"].append(archive_board(archive, Path(stage), fetch, board_id, manifest))
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            latest = inventory(fetch, workspace_id)
            require(
                latest["account"]["id"] == info["account"]["id"] and archive_rows(latest, workspace_id, kind) == rows,
                "Archive inventory changed during capture; freeze edits and try again",
            )
            verify_archive(path, manifest)
            # Publish only a complete archive, without replacing an earlier backup.
            os.link(path, output)
    except (OSError, BadZipFile) as exc:
        raise ImportProblem(f"Cannot create Monday archive: {exc}") from None
    return {
        "status": "archived",
        "archive": str(output),
        "boards": len(boards),
        "metadata_only": len(manifest["metadata_only"]),
        **{key: sum(board[key] for board in manifest["boards"]) for key in ("items", "subitems", "comments", "files")},
    }
