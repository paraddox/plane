"""Monday snapshot. Nothing in this module imports Plane or sends a mutation."""

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import queries

# Monday's 2026-10 schema defaults items and description blocks to 25 per page.
PAGE = 25
# https://developer.monday.com/api-reference/reference/formula
FORMULA_COLUMNS = 5


class ImportProblem(Exception):
    """Stop before accepting partial data."""


def require(condition, message):
    if not condition:
        raise ImportProblem(message)


def dump(path, value):
    with path.open("x", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write("\n")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def batches(rows, size=PAGE):
    for pos in range(0, len(rows), size):
        yield rows[pos : pos + size]


def number(value):
    require(isinstance(value, str) and value.isascii() and value.isdecimal(), "Invalid Monday ID")
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ImportProblem("Unexpected redirect from Monday API")


class DownloadRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require(urlsplit(newurl).scheme == "https", "Invalid download redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# The importer makes requests sequentially. Defer a server-directed pause until
# the next call so time spent downloading files also counts towards the reset.
_resume_at = None


def remaining_delay(header):
    delays = []
    for policy in header.split(","):
        parts = policy.split(";")
        if parts[0].strip('" ') not in {"minuteRate", "concurrency", "complexityMinute"}:
            continue
        params = dict(part.strip().split("=", 1) for part in parts[1:] if "=" in part)
        if params.get("r") == "0" and params.get("t", "").isdecimal():
            delays.append(int(params["t"]))
    return max(delays, default=0)


def wait_for_limit(result, headers, *, throttled=False):
    delays = [headers.get("Retry-After"), result.get("retry_in_seconds")]
    for error in result.get("errors") or []:
        ext = error.get("extensions") or {}
        if ext.get("code") == "DAILY_LIMIT_EXCEEDED":
            raise ImportProblem(
                "Monday daily limit exhausted. Resume after 00:00 UTC; keep completed snapshots "
                "and pending downloads. Restart any unfinished metadata capture with fresh cursors."
            )
        delays.append(ext.get("retry_in_seconds"))
    delay = max((int(d) for d in delays if str(d).isdecimal()), default=0)
    if not (throttled or delay):
        return False
    delay = max(delay, remaining_delay(headers.get("RateLimit", "")))
    if not delay:
        return False
    # https://developer.monday.com/api-reference/docs/querying-board-items
    require(
        delay < 60 * 60,
        f"Monday requested a {delay}s pause, at least the 60-minute board cursor lifetime. "
        "Keep completed snapshots. Resume unfinished captures after that delay.",
    )
    print(f"Monday requested a {delay}s rate-limit pause", file=sys.stderr)
    time.sleep(delay)
    return True


def request(query, **variables):
    global _resume_at
    token = os.environ.get("MONDAY_API_TOKEN")
    require(token, "Set MONDAY_API_TOKEN in the environment first")
    req = Request(
        "https://api.monday.com/v2",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": token, "API-Version": queries.API_VERSION, "Content-Type": "application/json"},
    )
    if _resume_at is not None:
        delay = _resume_at - time.monotonic()
        _resume_at = None
        if delay > 0:
            print(f"Waiting {delay:.1f}s for Monday's rate limit to reset", file=sys.stderr)
            time.sleep(delay)
    while True:
        try:
            with build_opener(NoRedirect).open(req) as response:
                result = json.load(response)
                headers = getattr(response, "headers", {})
        except HTTPError as exc:
            with exc:
                if exc.code == 429:
                    try:
                        body = json.load(exc)
                    except ValueError:
                        body = None
                    if wait_for_limit(body if isinstance(body, dict) else {}, exc.headers or {}, throttled=True):
                        continue
            raise ImportProblem(f"Monday API returned HTTP {exc.code}") from None
        except (URLError, ValueError, OSError):
            raise ImportProblem("Monday API connection or response failed") from None
        # GraphQL can return a partial result with HTTP 200. Never use partial data.
        if result.get("errors"):
            if wait_for_limit(result, headers):
                continue
            err = result["errors"][0]
            raise ImportProblem(f"Monday: {err.get('message', 'GraphQL error')}")
        require(result.get("data"), "Empty GraphQL response")
        if delay := remaining_delay(headers.get("RateLimit", "")):
            _resume_at = time.monotonic() + delay
        return result["data"]


def account(fetch):
    info = fetch(queries.ACCOUNT)
    require(info["version"]["value"] == queries.API_VERSION, "Monday API version changed; recheck the schema")
    require(info["account"], "Account data is unavailable")
    return info["account"]


def by_id(rows, expected=None):
    require(rows is not None and all(rows), "Monday omitted a requested record")
    result = {row["id"]: row for row in rows}
    require(len(result) == len(rows), "Duplicate Monday IDs; freeze edits and recapture")
    if expected is not None:
        missing = set(expected) - result.keys()
        require(not missing and len(expected) == len(result), f"Unexpected Monday records; missing: {sorted(missing)}")
    return result


def numbered(page_at):
    result = {}
    page = 1
    while True:
        rows = by_id(page_at(page))
        if not rows:
            return list(result.values())
        require(result.keys().isdisjoint(rows), "Page overlap; freeze edits and recapture")
        result.update(rows)
        page += 1


def cursor_pages(first, next_page):
    page = first
    seen = set()
    while True:
        require(page is not None, "Missing Monday page")
        yield page
        cursor = page["cursor"]
        if not cursor:
            return
        require(cursor not in seen, "Monday repeated a cursor")
        seen.add(cursor)
        page = next_page(cursor)


def inventory(fetch, workspace_id):
    info = {"account": account(fetch), "api_version": queries.API_VERSION}
    # Passing null restricts the result to the main workspace; omit the variable for all workspaces.
    filters = {"workspaces": [workspace_id]} if workspace_id else {}
    for state in ("active", "archived"):
        info[state] = numbered(
            lambda page, state=state: fetch(queries.INVENTORY, state=state, page=page, **filters)["boards"]
        )
    return info


def board_record(fetch, query, board_id):
    return by_id(fetch(query, id=board_id)["boards"], [board_id])[board_id]


@lru_cache(maxsize=None)
def _read_profile(path):
    profile = read(Path(path))
    for key in ("projects_workspace", "secondary_workspace", "secondary_budget"):
        require(isinstance(profile.get(key), str) and profile[key].strip(), f"Missing import profile field: {key}")
        profile[key] = profile[key].strip()
    require(profile["secondary_budget"].casefold() not in ("budget plan", "time off"), "Overlapping archive titles")
    return profile


def import_profile():
    path = os.environ.get("MONDAY_IMPORT_PROFILE")
    require(path, "Set MONDAY_IMPORT_PROFILE to the private profile path")
    return _read_profile(path)


def project_archives():
    return {"budgets": ("Budget Plan", import_profile()["secondary_budget"]), "time-off": ("Time off",)}


def workspace_name(board):
    return ((board.get("workspace") or {}).get("name") or "").strip().casefold()


def required_project_name(board):
    if board.get("type") == "board" and board["name"].strip().casefold() == "tasks":
        for workspace in ("My Team", import_profile()["secondary_workspace"]):
            if workspace_name(board) == workspace.casefold():
                return f"{workspace} Tasks"
    return None


def inventory_only(board):
    return (
        board.get("type") == "board"
        and workspace_name(board) == "my team"
        and board["name"].strip().casefold() == "capacity"
    )


def board_is_empty(fetch, board):
    if board["state"] != "active" or board["items_count"] != 0:
        return False
    page = board_record(fetch, queries.FIRST, board["id"])["items_page"]
    if page["items"] != [] or page["cursor"]:
        return False
    # Board-wide posts (including their files) do not require a work item.
    return fetch(queries.BOARD_UPDATES, id=board["id"], page=1)["boards"][0]["updates"] == []


def archive_kind(board):
    workspace = workspace_name(board)
    if workspace == "crm":
        return "crm"
    if workspace == import_profile()["projects_workspace"].casefold():
        name = board["name"].strip().casefold()
        for kind, titles in project_archives().items():
            if any(name == title.casefold() for title in titles):
                return kind
    return None


def require_project_board(board, *, require_workspace=False):
    require(not inventory_only(board), "My Team / Capacity is inventory-only, not a Plane project")
    kind = archive_kind(board)
    require(not kind, f"This board is archive-only. Run archive-{kind} outside Plane")
    if require_workspace:
        require(
            "workspace" in board and (not board.get("workspace_id") or workspace_name(board)),
            "Cannot identify the Monday workspace. Capture a fresh snapshot before importing",
        )


def item_details(fetch, item):
    item_id = item["id"]
    require(item["state"] == "active", f"Item {item_id} is no longer active")
    pages = cursor_pages(
        item.pop("updates_page"),
        lambda cursor: fetch(queries.UPDATES, id=item_id, cursor=cursor)["items"][0]["updates_page"],
    )
    item["updates"] = [post for page in pages for post in page["updates"]]
    by_id(item["updates"])
    description = item.pop("description")
    item["blocks"] = []
    if description:
        blocks = description["blocks"]
        require(blocks is not None, f"Missing description blocks for item {item_id}")
        if len(blocks) == PAGE:
            blocks = numbered(
                lambda page: (
                    blocks
                    if page == 1
                    else fetch(queries.BLOCKS, id=item_id, page=page)["items"][0]["description"]["blocks"]
                )
            )
        item["blocks"] = blocks
    return item


def formulas(fetch, items):
    columns = sorted({col["id"] for item in items for col in item["column_values"] if col["type"] == "formula"})
    ids = [row["id"] for row in items]
    for group in batches(columns, FORMULA_COLUMNS):
        values = by_id(fetch(queries.FORMULAS, ids=ids, columns=group)["items"], ids)
        for item in items:
            results = by_id(values[item["id"]]["column_values"])
            for col in item["column_values"]:
                if col["id"] in group and col["type"] == "formula":
                    col["display_value"] = results[col["id"]]["display_value"]


def all_posts(item):
    for post in item["updates"]:
        yield post
        yield from post["replies"] or []


def item_files(item):
    for col in item["column_values"]:
        for entry in col.get("files", []):
            if "asset" in entry:
                yield entry["asset"]
    yield from item["assets"]
    for post in all_posts(item):
        yield from post["assets"] or []


def block_content(block):
    value = block["content"]
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def image_asset(block):
    if block.get("type") == "image":
        value = block_content(block)
        if isinstance(value, dict) and value.get("assetId") is not None:
            return number(str(value["assetId"]))
    return None


class AssetReferences(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        if tag in ("a", "img") and (asset := dict(attrs).get("data-asset_id")):
            self.ids.add(number(asset))


def referenced_files(item):
    ids = {key for block in item["blocks"] if (key := image_asset(block))}
    for post in all_posts(item):
        if "data-asset_id" in (post["body"] or "").lower():
            parser = AssetReferences()
            parser.feed(post["body"])
            parser.close()
            ids.update(parser.ids)
    return ids


def capture(fetch, board_id, *, recover_assets=(), optional_assets=(), board=None):
    owner = account(fetch)
    board = board or board_record(fetch, queries.BOARD, board_id)
    require(board["id"] == board_id, "Board ID changed during capture")
    require(board["state"] == "active", "Only active boards can be captured")
    require(board["type"] == "board", "Select the parent board; its subitems are captured automatically")
    first = board_record(fetch, queries.FIRST, board_id)["items_page"]
    ids = {}
    for page in cursor_pages(first, lambda cursor: fetch(queries.NEXT, cursor=cursor)["next_items_page"]):
        for row in page["items"]:
            ids[number(row["id"])] = None
            # A multi-level parent can list *all* descendants, not just direct children.
            for sub in row["subitems"] or []:
                ids[number(sub["id"])] = None

    items = []
    authors = set()
    files = {}
    for group in batches(list(ids)):
        result = by_id(fetch(queries.ITEMS, ids=group)["items"], group)
        items.extend(item_details(fetch, result[key]) for key in group)
        # Classic subitems can have a different schema on their hidden board.
        for schema in {item["board"]["id"] for item in result.values()}:
            formulas(fetch, [item for item in result.values() if item["board"]["id"] == schema])

    for item in items:
        authors.add(item["creator_id"])
        authors.update(post["creator_id"] for post in all_posts(item))
        for col in item["column_values"]:
            for ref in col.get("persons_and_teams") or []:
                if ref["kind"] == "person":
                    authors.add(ref["id"])
        for asset in item_files(item):
            key = number(asset["id"])
            require(files.setdefault(key, asset.copy()) == asset, f"Inconsistent metadata for file {key}")

    board_posts = numbered(lambda page: fetch(queries.BOARD_UPDATES, id=board_id, page=page)["boards"][0]["updates"])
    for post in all_posts({"updates": board_posts}):
        authors.add(post["creator_id"])
        for asset in post["assets"] or []:
            key = number(asset["id"])
            require(files.setdefault(key, asset.copy()) == asset, f"Inconsistent metadata for file {key}")

    users = {}
    for group in batches(sorted(x for x in authors if x and x.isdecimal())):
        users.update(by_id(fetch(queries.USERS, ids=group)["users"]))
        missing = sorted(set(group) - users.keys())
        if missing:
            inactive = by_id(fetch(queries.INACTIVE_USERS, ids=missing)["users"])
            require(inactive.keys() <= set(missing), "Unexpected inactive Monday identity")
            for key, person in inactive.items():
                users[key] = {"id": key, "name": person["name"], "inactive": True}

    # A pasted post may point at another board. Only fetch explicitly reviewed IDs
    # through Monday's asset API, never a URL from the post or document itself.
    required = {number(key) for key in recover_assets}
    optional = {number(key) for key in optional_assets}
    require(required.isdisjoint(optional), "Choose one recovery policy per asset")
    approved = required | optional
    if approved:
        referenced = {key for item in items for key in referenced_files(item)}
        require(approved <= referenced, f"Assets not referenced by this board: {sorted(approved - referenced)}")
        for group in batches(sorted(approved - files.keys())):
            found = by_id(fetch(queries.ASSETS, ids=group)["assets"])
            require(found.keys() <= set(group), "Unexpected Monday asset during recovery")
            missing = (required & set(group)) - found.keys()
            require(not missing, f"Unexpected Monday records; missing: {sorted(missing)}")
            files.update(found)
    require(board == board_record(fetch, queries.BOARD, board_id), "Board changed during capture; freeze and retry")
    return {
        "api_version": queries.API_VERSION,
        "account": owner,
        "board": board,
        "items": items,
        "users": users,
        "board_updates": board_posts,
        "files": files,
        "recover_assets": sorted(required),
        "optional_assets": sorted(optional),
    }


def digest(stream):
    sha = hashlib.sha256()
    for data in iter(lambda: stream.read(io.DEFAULT_BUFFER_SIZE), b""):
        sha.update(data)
    return sha.hexdigest()


def checksum(path):
    require(path.is_file() and not path.is_symlink(), f"Missing or invalid asset {path.name}")
    with path.open("rb") as file:
        return digest(file)


def download(url, destination, size):
    require(urlsplit(url).scheme == "https", "Invalid asset URL")
    try:
        # Never pass the GraphQL token to a presigned asset URL or its redirects.
        with build_opener(DownloadRedirect).open(url) as response, destination.open("xb") as file:
            shutil.copyfileobj(response, file)
            require(file.tell() == size, f"Size mismatch for asset {destination.name}")
            return response.headers.get_content_type()
    except (HTTPError, URLError, OSError):
        raise ImportProblem(f"Download failed for asset {destination.name}") from None


def cached_file(directory, key, asset):
    path = directory / "files" / number(key)
    if path.is_file() and not path.is_symlink() and path.stat().st_size == asset["file_size"]:
        return path
    return None


def snapshot(
    folder,
    board_id,
    fetch=request,
    transfer=download,
    *,
    recover_assets=(),
    optional_assets=(),
    board=None,
    reuse_files_from=None,
):
    """Finalize the manifest only after every asset has been downloaded."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not (folder / "snapshot.json").exists(), "Snapshot already exists; choose a fresh directory")
    partial = folder / "pending.json"
    if partial.exists():
        data = read(partial)
        require(
            data["board"]["id"] == board_id and data["account"]["id"] == account(fetch)["id"],
            "Pending snapshot belongs to another account or board",
        )
        require(
            set(data.get("recover_assets", [])) == set(recover_assets)
            and set(data.get("optional_assets", [])) == set(optional_assets),
            "Recovery IDs changed; use a fresh folder",
        )
    else:
        require(not any(folder.iterdir()), "Choose an empty snapshot directory")
        data = capture(fetch, board_id, recover_assets=recover_assets, optional_assets=optional_assets, board=board)
        dump(partial, data)
    directory = folder / "files"
    directory.mkdir(mode=0o700, exist_ok=True)
    require(not directory.is_symlink(), "Invalid asset directory")
    files = data["files"]
    previous = {}
    if reuse_files_from is not None:
        prior = read(reuse_files_from / "snapshot.json")
        require(
            prior["board"]["id"] == board_id and prior["account"]["id"] == data["account"]["id"],
            "File cache belongs to another account or board",
        )
        previous = prior["files"]
    checksums = {}

    def publish(key, path, sha):
        checksums[key] = sha
        # Publish the checksum first so an interruption never leaves an unchecked completed file.
        saved = path.with_suffix(".sha256")
        dump(saved, sha)
        saved.replace(directory / saved.name)
        path.rename(directory / key)

    with tempfile.TemporaryDirectory(dir=folder) as temp:
        missing = []
        for key, asset in files.items():
            path = directory / number(key)
            if path.exists():
                saved = path.with_suffix(".sha256")
                require(path.stat().st_size == asset["file_size"], f"Wrong size for asset {key}")
                checksums[key] = checksum(path)
                require(saved.is_file() and read(saved) == checksums[key], f"Damaged asset {key} on resume")
                continue
            old = previous.get(key)
            if old and old == {**asset, "sha256": old["sha256"]}:
                cached = cached_file(reuse_files_from, key, old)
                if cached:
                    copy = Path(temp) / key
                    shutil.copyfile(cached, copy)
                    if checksum(copy) == old["sha256"]:
                        publish(key, copy, old["sha256"])
                        continue
                    copy.unlink()
            missing.append(key)
        # Only request fresh signed URLs for the remaining IDs, in full batches.
        for group in batches(missing):
            urls = by_id(fetch(queries.DOWNLOAD, ids=group)["assets"], group)
            for key in group:
                path = Path(temp) / key
                transfer(urls[key]["public_url"], path, files[key]["file_size"])
                require(path.stat().st_size == files[key]["file_size"], f"Wrong size for asset {key}")
                publish(key, path, checksum(path))
        # A long transfer or a resumed snapshot can outlive the metadata it started with.
        if board_record(fetch, queries.BOARD, board_id) != data["board"]:
            refreshed = capture(fetch, board_id, recover_assets=recover_assets, optional_assets=optional_assets)
            require(
                refreshed["account"]["id"] == data["account"]["id"] and refreshed["files"] == files,
                "Attachment inventory changed during download; freeze edits and recapture in a fresh directory",
            )
            data = refreshed
        for key, sha in checksums.items():
            data["files"][key]["sha256"] = sha
        manifest = Path(temp) / "snapshot.json"
        dump(manifest, data)
        manifest.rename(folder / manifest.name)
    for key in checksums:
        (directory / f"{key}.sha256").unlink()
    partial.unlink()
    return data
