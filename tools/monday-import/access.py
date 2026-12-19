"""Read-only Monday permission snapshot and offline project access planning."""

from collections import defaultdict

import queries
from source import (
    account,
    by_id,
    checksum,
    item_files,
    number,
    numbered,
    read,
    referenced_files,
    require,
    require_project_board,
)


def email_domains(values):
    require(isinstance(values, list) and values, "Specify at least one internal email domain")
    domains = sorted({value.strip().casefold() for value in values})
    for domain in domains:
        require(
            domain != "plane.invalid" and all(label.replace("-", "").isalnum() for label in domain.split(".")),
            "Invalid internal domain. Repeat --email-domain for each domain",
        )
    return domains


def membership_pages(page_at, fields):
    """Monday paginates each team/workspace roster independently."""
    roster = {field: set() for field in fields}
    fixed = None
    page = 1
    while True:
        row = dict(page_at(page))
        more = False
        for field in fields:
            ids = by_id(row.pop(field))
            require(roster[field].isdisjoint(ids), f"Overlap in {field}; freeze edits and recapture permissions")
            roster[field].update(ids)
            more |= bool(ids)
        if fixed is None:
            fixed = row
        require(fixed == row, "Permissions changed during capture")
        if not more:
            return dict(row, **{field: sorted(ids) for field, ids in roster.items()})
        page += 1


def capture_access(fetch, boards):
    """Collect actual membership inputs, including people who have never touched an item."""
    owner = account(fetch)
    selected = by_id(boards)
    require(selected, "Choose at least one project board")
    spaces, rules = {}, {}
    for key, board in selected.items():
        require_project_board(board, require_workspace=True)
        require(board["type"] == "board" and board["state"] == "active", "Select active project boards")
        space = board["workspace_id"]
        if space and space not in spaces:
            spaces[space] = membership_pages(
                lambda page, space=space: by_id(
                    fetch(queries.ACCESS_WORKSPACE, id=number(space), page=page)["workspaces"], [space]
                )[space],
                ("users_subscribers", "owners_subscribers", "teams_subscribers", "team_owners_subscribers"),
            )
        rule = membership_pages(
            lambda page, key=key: by_id(fetch(queries.ACCESS_BOARD, id=number(key), page=page)["boards"], [key])[key],
            ("team_subscribers", "team_owners"),
        )
        require(
            (rule["workspace_id"], rule["board_kind"]) == (space, board["board_kind"]),
            f"Board {key} visibility changed during capture",
        )
        for field in ("subscribers", "owners"):
            rule[field] = sorted(by_id(rule[field]))
        rules[key] = rule
    users = by_id(numbered(lambda page: fetch(queries.ACCESS_USERS, page=page)["users"]))
    require(users, "No active Monday users returned")
    for person in users.values():
        person["teams"] = sorted(by_id(person["teams"]))
    return {
        "account_id": owner["id"],
        "api_version": queries.API_VERSION,
        "boards": rules,
        "workspaces": spaces,
        "users": users,
    }


def project_access(snapshot, data, *, operator=None):
    """Derive a project's audience independently of authors and assignees."""
    board = data["board"]
    key = board["id"]
    require(snapshot["account_id"] == data["account"]["id"], "Permission snapshot is for another Monday account")
    require(snapshot["api_version"] == data["api_version"], "Permission and board API versions differ")
    rule = snapshot["boards"].get(key)
    require(
        rule
        and rule["id"] == key
        and rule["workspace_id"] == board["workspace_id"]
        and rule["board_kind"] == board["board_kind"],
        f"Board {key} missing or visibility changed since permission capture",
    )
    space = snapshot["workspaces"].get(rule["workspace_id"]) if rule["workspace_id"] else {"kind": "open"}
    require(space and space["kind"] in ("closed", "open"), f"Board {key}: unknown workspace privacy")
    kind = board["board_kind"]
    require(kind in ("public", "private", "share"), f"Board {key}: unknown board privacy")
    everyone = kind == "public" and space["kind"] == "open"
    direct = set(rule["subscribers"]) | set(rule["owners"])
    teams = set(rule["team_subscribers"]) | set(rule["team_owners"])
    if kind == "public" and not everyone:
        direct.update(space["users_subscribers"], space["owners_subscribers"])
        teams.update(space["teams_subscribers"], space["team_owners_subscribers"])

    domains = email_domains(snapshot["email_domains"])
    excluded = snapshot.get("excluded_users", [])
    require(
        isinstance(excluded, list) and all(isinstance(who, str) and who in snapshot["users"] for who in excluded),
        "excluded_users must be a list of active Monday user ID strings",
    )
    operator = operator.strip().casefold() if operator else None
    roles, members, review = {}, {}, {}
    existing_operator = None
    for who, user in snapshot["users"].items():
        require(user["id"] == number(who), "Mismatched Monday user ID")
        if user["status"] != "ACTIVE" or user["is_deleted"]:
            continue
        account_role = user["kind"]
        if account_role not in ("admin", "member", "view_only", "guest"):
            continue
        assigned = who in direct or not teams.isdisjoint(user["teams"])
        internal = account_role != "guest"
        if not (assigned or (internal and (everyone or "-1" in teams))):
            continue
        owner = who in rule["owners"] or not set(rule["team_owners"]).isdisjoint(user["teams"])
        reasons = []
        address = (user["email"] or "").strip().casefold()
        if not internal or address.count("@") != 1 or address.rsplit("@", 1)[1] not in domains:
            reasons.append("external_or_guest")
        if who in excluded:
            require(address != operator, "The import administrator cannot be in excluded_users")
            reasons.append("excluded_by_operator")
        if not user["is_email_confirmed"]:
            reasons.append("email_unconfirmed")
        if account_role == "view_only":
            role = "viewer"
            if operator and address == operator and "external_or_guest" not in reasons:
                # The destination must already have this administrator. Never provision an exception.
                require(existing_operator is None, "Ambiguous Monday identity for the Plane operator")
                existing_operator = who
            elif rule["permissions"] != "everyone":
                reasons.append("restricted_board_permissions")
            if owner:
                reasons.append("viewer_is_owner")
        elif owner:
            role = "admin"
        elif rule["permissions"] == "everyone":
            role = "member"
        else:
            role = "restricted"
            reasons.append("restricted_board_permissions")
        roles[who] = role
        if reasons:
            review[who] = reasons
        # Keep the source role for audit. Internal viewers are regular members, never administrators.
        if who != existing_operator and not (set(reasons) - {"email_unconfirmed", "viewer_is_owner"}):
            members[who] = {
                "id": who,
                "name": user["name"],
                "email": address,
                "role": "member" if role == "viewer" else role,
            }
    for who in set(rule["owners"]) - roles.keys():
        review[who] = ["owner_not_active"]
    return {
        "members": members,
        "roles": roles,
        "review": review,
        "permissions": rule["permissions"],
        "existing_operator": existing_operator,
    }


def board_snapshots(folder):
    dirs = sorted(p for p in folder.iterdir() if p.name.isdecimal() and p.is_dir())
    require(dirs, "Place project snapshots in separate board ID directories")
    result = {}
    for directory in dirs:
        data = read(directory / "snapshot.json")
        require(data["board"]["id"] == number(directory.name), "Snapshot folder does not match the board ID")
        require_project_board(data["board"], require_workspace=True)
        result[directory.name] = data
    return result


def reference_index(snapshots, previous):
    """Only listed attachments on work items are candidates. Never resolve a post URL."""
    needed = defaultdict(set)
    for board, data in snapshots.items():
        recovered = set(data.get("recover_assets", ())) | set(data.get("optional_assets", ()))
        listed = data["files"].keys() - recovered
        for item in data["items"]:
            for key in referenced_files(item) - listed:
                needed[key].add(board)
    result = {board: {} for board in snapshots}
    origins = {}
    sources = [(data, None) for data in snapshots.values()]
    sources.extend((read(folder / "snapshot.json"), folder) for folder in previous)
    accounts, seen = set(), set()
    for data, folder in sources:
        source = number(data["board"]["id"])
        require(source not in seen, f"Duplicate source board {source}")
        seen.add(source)
        accounts.add(data["account"]["id"])
        require_project_board(data["board"])
        for item in data["items"]:
            for asset in item_files(item):
                key = asset["id"]
                if key not in needed:
                    continue
                file = data["files"][key]
                origin = {
                    "board_id": source,
                    "item_id": number(item["id"]),
                    "sha256": file["sha256"],
                    "size": file["file_size"],
                    "previous": folder is not None,
                }
                require(origins.setdefault(key, origin) == origin, f"Ambiguous source of Monday asset {key}")
                if folder is not None:
                    require(checksum(folder / "files" / number(key)) == file["sha256"], f"Damaged source asset {key}")
                for board in needed[key]:
                    if board == source:
                        continue
                    require(
                        key not in snapshots[board]["files"],
                        f"Asset {key} belongs to board {source}. Recapture board {board} without recovering a copy",
                    )
                    result[board][key] = origin
    require(len(accounts) == 1, "Use only one Monday account for file references")
    return result


def prepare_access(snapshots, permissions, domains, previous=()):
    require(snapshots.keys() == permissions["boards"].keys(), "Select the same boards for permissions and import")
    result = dict(
        permissions,
        email_domains=email_domains(domains),
        references=reference_index(snapshots, previous),
    )
    for data in snapshots.values():
        project_access(result, data)
    return result
