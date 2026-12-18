"""Pure, offline conversion of a snapshot and an editable column map."""

import json
from collections import Counter
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from source import (
    ImportProblem,
    all_posts,
    by_id,
    checksum,
    item_files,
    number,
    read,
    require,
)

DEFAULT_STATES = {s.casefold(): s for s in ("Backlog", "Todo", "In Progress", "Done", "Cancelled")}
DEFAULT_STATES.update({"working on it": "In Progress", "to do": "Todo", "not started": "Todo"})
PRIORITIES = {"urgent", "high", "medium", "low", "none"}
ROLES = {
    "status": {"state", "priority"},
    "date": {"start_date", "target_date"},
    "timeline": {"timeline"},
    "people": {"assignees"},
    "tags": {"labels"},
    "dependency": {"blocked_by"},
    "board_relation": {"relates_to"},
    "file": {"files"},
    "text": {"description"},
    "long_text": {"description"},
}


def display(col):
    if col.get("url"):
        return " ".join(part for part in (col.get("url_text"), col["url"]) if part)
    return str(col.get("label") or col.get("display_value") or col.get("text") or "").strip()


def suggestion(col):
    title = col["column"]["title"]
    key = title.strip().casefold()
    kind = col["type"]
    role = "note"
    if kind == "status":
        if key == "priority":
            role = "priority"
        elif key in ("status", "state"):
            role = "state"
    elif kind == "date":
        if key in ("due date", "deadline", "target date", "end date"):
            role = "target_date"
        elif key == "start date":
            role = "start_date"
    elif kind in ("text", "long_text"):
        if key == "description":
            role = "description"
    elif kind in ROLES:
        role = next(iter(ROLES[kind]))
    return {"title": title, "type": kind, "to": role}


def mapping(data):
    groups = {g["id"]: g["title"] for g in data["board"]["groups"]}
    result = {
        "account_id": data["account"]["id"],
        "board_id": data["board"]["id"],
        "modules": groups,
        "users": {},
        "columns": {},
    }
    people = set()
    for item in data["items"]:
        people.add(item["creator_id"])
        people.update(post["creator_id"] for post in all_posts(item))
        schema = result["columns"].setdefault(item["board"]["id"], {})
        for col in item["column_values"]:
            spec = schema.setdefault(col["id"], suggestion(col))
            if col["type"] == "status" and "battery_value" not in col and (label := display(col)):
                key = label.casefold()
                if spec["to"] == "priority":
                    target = key if key in PRIORITIES else ""
                else:
                    target = DEFAULT_STATES.get(key, "Done" if col.get("is_done") else "")
                spec.setdefault("values", {})[label] = target
            for ref in col.get("persons_and_teams") or []:
                if ref["kind"] == "person":
                    people.add(ref["id"])
    for key in sorted(people - {None, ""}):
        result["users"][key] = data["users"].get(key, {}).get("email") or ""
    return result


def text_value(value):
    return str(value) if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def paragraph(value, title=""):
    prefix = f"<strong>{escape(title)}:</strong> " if title else ""
    return f"<p>{prefix}{escape(value).replace(chr(10), '<br>')}</p>"


def attachment_anchor(key):
    # Only the importer can emit these placeholders. Plane creates the actual URLs on upload.
    return f'<a data-monday-asset="{number(key)}">'


def linked_comment(post, urls):
    html = post["html"]
    for key in post["assets"]:
        require(key in urls, f"Missing attachment {key} for comment {post['id']}")
        html = html.replace(attachment_anchor(key), f'<a href="{escape(urls[key])}">')
    return html


class CommentHTML(HTMLParser):
    """Rebuild editor markup without importing remote embeds, mention actions or source attributes."""

    tags = frozenset(
        [
            "p",
            "strong",
            "b",
            "em",
            "i",
            "u",
            "del",
            "br",
            "ul",
            "ol",
            "li",
            "pre",
            "code",
            "blockquote",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "table",
            "thead",
            "tbody",
            "tr",
            "th",
            "td",
            "div",
        ]
    )

    def __init__(self, assets, files):
        super().__init__()
        self.originals = {asset["id"]: asset["name"] for asset in assets}
        self.names = {key: files[key]["name"] for key in self.originals}
        self.referenced = set()
        self.parts = []
        self.has_content = False
        self.link = None
        self.linked_images = []
        self.file_link = None

    def attachment(self, key):
        return f"{attachment_anchor(key)}{escape(self.names[key])}</a>"

    def handle_data(self, data):
        text = data.replace("\ufeff", "")
        if self.file_link:
            if text.strip() and text.strip() != self.file_link:
                self.parts.append(f" ({escape(text)})")
            return
        self.parts.append(escape(text))
        if text.strip():
            self.has_content = True
            if self.link is not None:
                self.link = ""

    def handle_starttag(self, tag, attrs):
        if self.file_link:
            return
        if tag in self.tags:
            self.parts.append(f"<{tag}>")
        elif tag in ("a", "img"):
            attrs = dict(attrs)
            asset = attrs.get("data-asset_id")
            if asset in self.names:
                attachment = f"[Attachment: {self.attachment(asset)}]"
                # The image and its enclosing link can point to different destinations.
                if tag == "img" and self.link is not None:
                    self.linked_images.append(f" {attachment}")
                else:
                    self.parts.append(attachment)
                self.referenced.add(asset)
                self.has_content = True
                if tag == "a":
                    self.file_link = self.originals[asset]
            elif tag == "img":
                self.handle_data(attrs.get("alt") or "")
            elif "data-mention-id" not in attrs and not asset:
                href = attrs.get("href") or ""
                try:
                    url = urlsplit(href)
                    if url.scheme in ("https", "http") and url.hostname and not url.username and not url.password:
                        self.parts.append(f'<a href="{escape(href)}">')
                        self.link = href
                except ValueError:
                    pass  # Keep the visible label even if the source URL is malformed.

    def handle_endtag(self, tag):
        if tag == "a":
            if self.link is not None:
                if self.link:
                    self.parts.append(escape(self.link))
                    self.has_content = True
                self.parts.append("</a>")
                self.parts.extend(self.linked_images)
                self.linked_images.clear()
            self.link = self.file_link = None
        elif tag in self.tags and tag != "br" and not self.file_link:
            self.parts.append(f"</{tag}>")

    def close(self):
        super().close()
        if self.link is not None:
            self.handle_endtag("a")


def attachment_files(data):
    # References can repeat in the item gallery, file columns and comment bodies.
    # Only distinct assets with the same name on the same item need disambiguation.
    files = {key: asset.copy() for key, asset in data["files"].items()}
    for key, asset in files.items():
        asset["created_at"] = time_value(asset.get("created_at"), key)
    used = {asset["name"].casefold() for asset in files.values()}
    for item in data["items"]:
        keys = {asset["id"] for asset in item_files(item)}
        counts = Counter(files[key]["name"].casefold() for key in keys)
        for key in sorted(keys):
            name = files[key]["name"]
            if counts[name.casefold()] > 1:
                while name.casefold() in used:
                    name = f"{key}-{name}"
                files[key]["name"] = name
                used.add(name.casefold())
    return files


def block_text(block):
    value = block["content"]
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, dict):
        delta = value.get("delta")
        if isinstance(delta, dict):
            delta = delta.get("ops")
        if isinstance(delta, list) and all(isinstance(op, dict) and "insert" in op for op in delta):
            return "".join(text_value(op["insert"]) for op in delta)
        if isinstance(value.get("text"), str):
            return value["text"]
    return text_value(value)


def time_value(value, key):
    if not value:
        return None
    try:
        # The standalone export also runs on macOS Python 3.9, which does not parse Z.
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))  # noqa: FURB162
    except ValueError:
        raise ImportProblem(f"Invalid timestamp on {key}: {value}") from None
    require(timestamp.tzinfo, f"Missing timezone on {key}: {value}")
    return timestamp.isoformat()


def author(data, config, row, warnings, errors):
    key = row["creator_id"]
    email = config["users"].get(key, "")
    if email:
        return email, ""
    if key and email is not None:
        errors.add(f"Map user {key} to a member email, or set it to null for attribution only")
    warnings.add(f"Creator {key or 'unknown'}: attributed in text; the Plane operator will own the record")
    name = data["users"].get(key, {}).get("name") or "Unknown"
    return None, paragraph(f"{name} ({key or 'unknown'})", "Monday author")


def comments(data, config, item, files, warnings, errors):
    result = []
    for update in item["updates"]:
        require(update["item_id"] in (None, item["id"]), f"Update {update['id']} belongs to another item")
        for post in [update, *(update["replies"] or [])]:
            key = number(post["id"])
            email, header = author(data, config, post, warnings, errors)
            parser = CommentHTML(post["assets"] or [], files)
            parser.feed(post["body"] or "")
            parser.close()
            body = "".join(parser.parts) if parser.has_content else paragraph(post["text_body"] or "")
            contents = header + body
            remaining = [parser.attachment(asset) for asset in parser.names if asset not in parser.referenced]
            if remaining:
                contents += f"<p><strong>Work item attachments:</strong> {', '.join(remaining)}</p>"
            if not parser.has_content and not post["text_body"] and not parser.names:
                warnings.add(f"Post {key} has no displayable text. Review its original HTML in the snapshot")
            result.append(
                {
                    "id": key,
                    "parent": None if post is update else update["id"],
                    "author": email,
                    "html": contents,
                    "assets": list(parser.names),
                    "created_at": time_value(post["created_at"], key),
                    "updated_at": time_value(post["updated_at"], key),
                }
            )
    return result


def parents(data):
    items = by_id(data["items"])
    graph = TopologicalSorter()
    for key, item in items.items():
        parent = (item["parent_item"] or {}).get("id")
        if parent:
            require(parent in items, f"Missing parent {parent} of item {key}")
            graph.add(key, parent)
        else:
            require(item["board"]["id"] == data["board"]["id"], f"Missing parent on subitem {key}")
            graph.add(key)
    try:
        return [items[key] for key in graph.static_order()]
    except CycleError as exc:
        raise ImportProblem(f"Circular parent links: {exc.args[1]}") from None


def build_plan(data, config):
    board = data["board"]
    require(
        (config["account_id"], config["board_id"]) == (data["account"]["id"], board["id"]),
        "Mapping is for a different account or board",
    )
    warnings, errors = set(), set()
    modules = config["modules"]
    group_titles = {g["id"]: g["title"] for g in board["groups"]}
    require(set(modules) == group_titles.keys(), "Set each group's module or null")
    names = [v for v in modules.values() if v is not None]
    if not all(name.strip() for name in names) or len({name.casefold() for name in names}) != len(names):
        errors.add("Provide unique, nonempty module names or set unused modules to null")
    if data["board_updates"]:
        warnings.add(f"{len(data['board_updates'])} board-wide posts retained in snapshot only")
    rows, labels, relations = {}, {}, {}
    files = attachment_files(data)
    note_columns = Counter()
    item_ids = set(by_id(data["items"]))
    for item in parents(data):
        key = number(item["id"])
        parent = (item["parent_item"] or {}).get("id")
        group = rows[parent]["group"] if parent else item["group"]["id"]
        require(group in modules, f"Unknown group {group} on {key}")
        require(urlsplit(item["url"]).scheme == "https", f"Invalid source link for {key}")
        require(item["name"].strip(), f"Item {key} has no title")
        email, prefix = author(data, config, item, warnings, errors)
        notes = []
        if modules[group] is None:
            notes.append(paragraph(group_titles[group], "Monday group"))
        description = [paragraph(block_text(b)) for b in item["blocks"]]
        if description:
            warnings.add("Item description blocks are rendered as text; original blocks are in the snapshot")
        row = {
            "id": key,
            "name": item["name"],
            "url": item["url"],
            "parent": parent,
            "group": group,
            "author": email,
            "created_at": time_value(item["created_at"], key),
            "updated_at": time_value(item["updated_at"], key),
            "labels": [],
            "assignees": [],
            "files": sorted({asset["id"] for asset in item_files(item)}),
            "comments": comments(data, config, item, files, warnings, errors),
        }
        for col in item["column_values"]:
            schema = item["board"]["id"]
            spec = config["columns"][schema][col["id"]]
            role, kind = spec["to"], col["type"]
            title, value = col["column"]["title"], display(col)
            location = f"{schema}/{col['id']} ({title})"
            require(
                spec["type"] == kind and role in {"note"} | ROLES.get(kind, set()),
                f"Invalid mapping for {location}: {role}",
            )
            if "battery_value" in col:
                # A rolled-up count is not the parent's own workflow state.
                warnings.add(f"{location}: status rollups are retained as text, not used as the task state")
                role = "note"
                value = value or text_value(col["battery_value"])
            if role in ("state", "priority") and value:
                mapped = spec.get("values", {}).get(value)
                if not mapped or (role == "priority" and mapped not in PRIORITIES):
                    errors.add(f"Map {location} value {value!r} to a Plane {role}")
                    if role == "state":
                        row["state"] = None
                elif role in row:
                    errors.add(f"Item {key}: multiple columns provide {role}")
                else:
                    row[role] = mapped
                    if role == "state" and col.get("is_done"):
                        row["completed_at"] = time_value(col.get("updated_at"), key)
                continue
            if role in ("target_date", "start_date", "timeline"):
                dates = (
                    {"start_date": col.get("from"), "target_date": col.get("to")}
                    if role == "timeline"
                    else {role: col.get("date")}
                )
                for field, stamp in dates.items():
                    if stamp:
                        # Timelines include an offset; Plane stores the day shown in Monday.
                        day = datetime.fromisoformat(stamp.replace("Z", "+00:00")).date().isoformat()  # noqa: FURB162
                        if field in row and row[field] != day:
                            errors.add(f"Item {key}: conflicting {field} values")
                        row[field] = day
                if not col.get("time") and any(dates.values()):
                    continue
            if role == "description" and value:
                description.append(paragraph(value))
                continue
            if role == "assignees" and col.get("persons_and_teams"):
                preserve = False
                for ref in col["persons_and_teams"]:
                    who = ref["id"]
                    assigned = config["users"].get(who, "") if ref["kind"] == "person" else None
                    if assigned:
                        row["assignees"].append(assigned.strip().casefold())
                    else:
                        preserve = True
                        if assigned is None:
                            warnings.add(f"{ref['kind']} {who} retained as text, not assigned")
                        else:
                            errors.add(f"Map assignee {who} to a project member email or null")
                if not preserve:
                    continue
                value = value or text_value(col["persons_and_teams"])
            if role == "labels" and col.get("tags"):
                for tag in col["tags"]:
                    labels[tag["id"]] = tag
                    row["labels"].append(tag["id"])
                continue
            if role in ("blocked_by", "relates_to") and col.get("linked_item_ids"):
                outside = []
                for other in col["linked_item_ids"]:
                    if other not in item_ids or other == key:
                        outside.append(other)
                        continue
                    pair = tuple(sorted((key, other))) if role == "relates_to" else (key, other)
                    if relations.setdefault(pair, role) != role:
                        errors.add(f"Conflicting relationships between {key} and {other}")
                if col.get("dependency_links") and any(
                    d.get("lag") or d.get("dependency_type") for d in col["dependency_links"]
                ):
                    warnings.add(f"{location}: dependency types and lag retained in snapshot only")
                if not outside:
                    continue
                warnings.add(f"Item {key}: external or self links kept in text: {', '.join(outside)}")
                value = f"{value} (IDs: {', '.join(outside)})"
            if kind == "file":
                for entry in col.get("files", []):
                    if entry["__typename"] == "FileAssetInvalidValue":
                        errors.add(f"Item {key}: unavailable asset {entry['asset_id']}")
                    elif "asset" not in entry:
                        notes.append(paragraph(entry.get("url") or text_value(entry), title))
                        warnings.add(f"{location}: linked documents and third-party files kept as references")
                if role == "files" and col.get("files"):
                    continue
                if value and not col.get("files"):
                    warnings.add(f"Item {key}: review file references without downloadable assets in {location}")
            if kind in ("name", "subtasks"):
                continue
            if kind in ("formula", "mirror") and not value:
                warnings.add(f"{location}: empty calculated values; verify these in Monday")
            if not value and col.get("value") not in (None, "", "null"):
                value = text_value(col["value"])
            if value:
                notes.append(paragraph(value, title))
                note_columns[location] += 1
        if row.get("start_date") and row.get("target_date") and row["start_date"] > row["target_date"]:
            errors.add(f"Item {key}: start date after due date")
        row["html"] = prefix + "".join(description + notes) or "<p></p>"
        row["labels"] = sorted(set(row["labels"]))
        row["assignees"] = sorted(set(row["assignees"]))
        rows[key] = row
    posts = [post for row in rows.values() for post in row["comments"]]
    by_id(posts)
    if not rows:
        errors.add("No active work items to import")
    roots = sum(row["parent"] is None for row in rows.values())
    reported = board["items_count"]
    # Classic subitems belong to a hidden board. On multi-level boards they share the root board.
    if reported is None:
        warnings.add("Monday did not return a board count. Reconcile the captured IDs before loading")
    elif reported not in (roots, len(rows)):
        errors.add(f"Monday reports {reported} items, but captured {roots} top-level and {len(rows)} total")
    if posts:
        warnings.add("Mentions are text and embedded files become links to work-item attachments")
    if any(not row["created_at"] for row in [*rows.values(), *posts]):
        warnings.add("Some creation timestamps are unavailable; Plane will record import time for them")
    counts = {
        "work_items": len(rows),
        "subitems": sum(bool(row["parent"]) for row in rows.values()),
        "modules": len(names),
        "labels": len(labels),
        "comments": len(posts),
        "replies": sum(bool(post["parent"]) for post in posts),
        "relations": len(relations),
        "attachments": sum(len(row["files"]) for row in rows.values()),
        "attachment_bytes": sum(data["files"][f]["file_size"] for row in rows.values() for f in row["files"]),
    }
    report = {
        "board_id": board["id"],
        "counts": counts,
        "description_columns": dict(note_columns),
        "source_counts": {"reported": reported, "top_level": roots, "unique_files": len(data["files"])},
        "states": dict(Counter(row.get("state", "(project default)") or "(unmapped)" for row in rows.values())),
        "warnings": sorted(warnings),
        "blockers": sorted(errors),
    }
    return {
        "source": f"monday:{data['account']['id']}:{board['id']}",
        "modules": modules,
        "labels": labels,
        "board_kind": board["board_kind"],
        "rows": list(rows.values()),
        "files": files,
        "report": report,
        "relations": [(a, b, kind) for (a, b), kind in sorted(relations.items())],
    }


def load_plan(folder, *, include_accounts=False):
    data = read(folder / "snapshot.json")
    require(not (folder / "files").is_symlink(), "Invalid asset directory")
    for key, asset in data["files"].items():
        path = folder / "files" / number(key)
        require(checksum(path) == asset["sha256"] and path.stat().st_size == asset["file_size"], f"Damaged asset {key}")
    config = read(folder / "mapping.json")
    plan = build_plan(data, config)
    if include_accounts:
        # Only identities actually used for authorship or assignment can be converted.
        used = set()
        for row in plan["rows"]:
            used.update([row["author"], *row["assignees"], *(post["author"] for post in row["comments"])])
        accounts = {}
        for key, email in config["users"].items():
            if not email or not email.lower().endswith("@plane.invalid"):
                continue
            require(email == f"monday-{number(key)}@plane.invalid" and email in used, f"Unexpected placeholder {key}")
            person = data["users"].get(key)
            require(person and person["id"] == key, f"Missing Monday identity {key}")
            accounts[email] = person
        require(accounts, "No imported placeholders in this mapping")
        plan["accounts"] = accounts
    return plan
