"""Source-only lower bound for refreshing a previous, reviewed board selection."""

from collections import Counter
from math import ceil

import queries
from access import board_snapshots
from source import (
    FORMULA_COLUMNS,
    PAGE,
    batches,
    cached_file,
    checksum,
    item_files,
    read,
    require,
    require_project_board,
)


def board_calls(data, folder):
    # Match the reads in source.capture / snapshot, including the final freshness check.
    rows = data["items"]
    roots = sum(not i["parent_item"] for i in rows)
    calls = Counter(account=1, board=3, item_pages=max(1, ceil(roots / 500)))  # queries.FIRST and NEXT
    calls["board_updates"] = 1 + ceil(len(data["board_updates"]) / PAGE)
    for group in batches(rows):
        calls["items"] += 1
        for schema in {item["board"]["id"] for item in group}:
            columns = {
                c["id"]
                for item in group
                if item["board"]["id"] == schema
                for c in item["column_values"]
                if c["type"] == "formula"
            }
            calls["formulas"] += ceil(len(columns) / FORMULA_COLUMNS)
    for item in rows:
        calls["updates"] += max(0, ceil(len(item["updates"]) / PAGE) - 1)
        if len(item["blocks"]) >= PAGE:
            calls["blocks"] += ceil(len(item["blocks"]) / PAGE)
    calls["users"] = ceil(len(data["users"]) / PAGE)
    calls["inactive_users"] = ceil(sum(bool(u.get("inactive")) for u in data["users"].values()) / PAGE)
    recover = set(data.get("optional_assets", [])) | set(data.get("recover_assets", []))
    if recover:
        listed = {a["id"] for item in rows for a in item_files(item)}
        calls["recovery"] = ceil(len(recover - listed) / PAGE)

    reusable = 0
    for key, asset in data["files"].items():
        path = cached_file(folder, key, asset)
        if path and checksum(path) == asset["sha256"]:
            reusable += 1
    calls["download_urls"] = ceil((len(data["files"]) - reusable) / PAGE)
    return calls, reusable


def access_calls(access):
    # Each paged roster ends with an empty page. The 2026-10 users default is 200.
    total = 1 + 1 + ceil(len(access["users"]) / 200)  # Account + AccessUsers
    for row in access["boards"].values():
        total += 1 + ceil(max(len(row[k]) for k in ("team_subscribers", "team_owners")) / PAGE)
    for row in access["workspaces"].values():
        fields = ("users_subscribers", "owners_subscribers", "teams_subscribers", "team_owners_subscribers")
        total += 1 + ceil(max(len(row[k]) for k in fields) / PAGE)
    return total


def estimate(folder, references, remaining, fetch=None):
    access = read(folder / "access.json")
    boards = board_snapshots(folder)
    require(boards.keys() == access["boards"].keys(), "Snapshot and permission selections differ")
    paths = {key: folder / key for key in boards}
    for ref in references:
        data = read(ref / "snapshot.json")
        require_project_board(data["board"], require_workspace=True)
        key = data["board"]["id"]
        require(key not in boards, "Duplicate board in estimate")
        boards[key], paths[key] = data, ref

    calls = Counter(permissions=access_calls(access))
    reusable = cold_urls = 0
    costs = {}
    for key, data in boards.items():
        require(data["account"]["id"] == access["account_id"], "Wrong source account")
        require(data["api_version"] == access["api_version"] == queries.API_VERSION, "API version changed")
        counts, cached = board_calls(data, paths[key])
        costs[key] = sum(counts.values())
        calls.update(counts)
        reusable += cached
        cold_urls += ceil(len(data["files"]) / PAGE)

    if fetch:
        current = fetch(queries.QUOTA)
        require(current["account"]["id"] == access["account_id"], "Quota is for a different account")
        require(current["version"]["value"] == queries.API_VERSION, "API version changed")
        limit = (current.get("platform_api") or {}).get("daily_limit") or {}
        total, used = limit.get("total"), limit.get("consumption")
        if total is not None and used is not None:
            require(type(total) is int and type(used) is int and min(total, used) >= 0, "Invalid daily limit")
            remaining = max(0, total - used)
    require(remaining is None or remaining >= 0, "Remaining calls must not be negative")
    minimum = sum(calls.values())
    blockers = []
    status = "unknown"
    if remaining is not None:
        status = "estimate_fits" if remaining >= minimum else "insufficient"
        if remaining < minimum:
            blockers.append("Insufficient daily balance. Stage in separate UTC windows before cutover.")
    elif fetch:
        blockers.append("Monday did not report a daily balance. Check with an admin before starting the refresh.")
    return {
        "status": status,
        "remaining_calls": remaining,
        "balance_note": "Monday's usage counter may lag recent requests. A reported balance is not a reservation."
        if fetch
        else None,
        "minimum_requests": minimum,
        "cold_requests": minimum - calls["download_urls"] + cold_urls,
        "reusable_files": reusable,
        "requests_by_operation": dict(calls),
        "requests_by_board": costs,
        "blockers": blockers,
        "scope": "Snapshot refresh with verified file reuse and one batch permission capture. Excludes inventory, "
        "archives, quota checks, edits, retries, extra pages and additional charges for expensive queries.",
    }
