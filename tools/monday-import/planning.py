"""Pure, offline conversion of a snapshot and an editable column map."""

import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from access import project_access
from source import (
    ImportProblem,
    all_posts,
    block_content,
    by_id,
    checksum,
    image_asset,
    import_profile,
    item_files,
    number,
    read,
    referenced_files,
    require,
    require_project_board,
    required_project_name,
    workspace_name,
)

DEFAULT_STATES = {s.casefold(): s for s in ("Backlog", "Todo", "In Progress", "Done", "Cancelled")}
DEFAULT_STATES.update({"working on it": "In Progress", "to do": "Todo", "not started": "Todo", "completed": "Done"})
MOVE_STATUS = "moved to feature backlog"
REVIEWED_STATES = {
    "active": ("In Progress", "started"),
    "awaiting review": ("Awaiting review", "started"),
    "blocked": ("Blocked", "started"),
    "cnn": ("Change not needed", "cancelled"),
    "cold": ("Cold", "backlog"),
    "fixed": ("Done", "completed"),
    "fixing": ("In Progress", "started"),
    "implemented": ("Implemented", "started"),
    "ir (info req)": ("Information requested", "unstarted"),
    MOVE_STATUS: ("Move review", "unstarted"),
    "on hold": ("On hold", "started"),
    "ongoing": ("In Progress", "started"),
    "paused": ("On hold", "started"),
    "placeholder": ("Placeholder", "backlog"),
    "planned": ("Planned", "unstarted"),
    "planning": ("Planning", "started"),
    "poc": ("Proof of concept", "started"),
    "postponed": ("Postponed", "backlog"),
    "ready for dev": ("Todo", "unstarted"),
    "ready to start": ("Todo", "unstarted"),
    "refining": ("Refining", "started"),
    "review": ("In review", "started"),
    "rip": ("Abandoned or obsolete", "cancelled"),
    "tagged": ("Ready for testing", "started"),
    "to be reviewed": ("Awaiting review", "started"),
    "under observation": ("Under observation", "started"),
    "under review": ("In review", "started"),
    "waiting": ("Waiting", "unstarted"),
}
PRIORITIES = {"urgent", "high", "medium", "low", "none"}
STATUS_OVERRIDES = {"tasks": {"to do", "done"}, "projects": {"planning", "completed"}}
SECONDARY_LABELS = {"status task": ("QA", "#336699"), "test status": ("Test result", "#0D9488")}
ROLES = {
    "status": {"state", "priority", "label"},
    "dropdown": {"priority", "label"},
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
    if kind in ("status", "dropdown"):
        if key == "priority":
            role = "priority"
        elif key in SECONDARY_LABELS:
            role = "label"
        elif kind == "status" and key in ("status", "state", "dev status"):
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


def suggested_value(col, role, label, *, trust_name=False):
    key = label.casefold()
    if role == "label":
        prefix, color = SECONDARY_LABELS[col["column"]["title"].strip().casefold()]
        return {"label": f"{prefix}: {label}", "color": color}
    if role == "priority":
        if key.rstrip("\ufe0f") in ("critical", "critical \u26a0"):
            return "urgent"
        return key if key in PRIORITIES else {"label": label, "color": "#60646C"}
    reviewed = REVIEWED_STATES.get(key)
    target = reviewed[0] if reviewed else DEFAULT_STATES.get(key, "")
    if not trust_name and col.get("is_done") is not None and col["is_done"] != (target == "Done"):
        return ""
    return target


def mapping(data):
    board = data["board"]
    require_project_board(board)
    overrides = set()
    if workspace_name(board) == import_profile()["secondary_workspace"].casefold():
        overrides = STATUS_OVERRIDES.get(board["name"].strip().casefold(), set())
    groups = {}
    taken = set()
    for group in data["board"]["groups"]:
        name = group["title"].strip()
        if name.casefold() in taken:
            name = f"{name} ({group['id']})"
        groups[group["id"]] = name
        taken.add(name.casefold())
    result = {
        "account_id": data["account"]["id"],
        "board_id": data["board"]["id"],
        "modules": groups,
        "allow_missing_assets": sorted(set(data.get("optional_assets", [])) - data["files"].keys()),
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
            if (
                (col["type"] == "status" or spec["to"] in ("priority", "label"))
                and "battery_value" not in col
                and (label := display(col))
            ):
                trust_name = (
                    label.casefold() in overrides
                    and item["board"]["id"] == board["id"]
                    and spec["title"].strip().casefold() == "status"
                )
                target = suggested_value(col, spec["to"], label, trust_name=trust_name)
                values = spec.setdefault("values", {})
                if values.setdefault(label, target) != target:
                    values[label] = ""
            for ref in col.get("persons_and_teams") or []:
                if ref["kind"] == "person":
                    people.add(ref["id"])
    for schema in result["columns"].values():
        if any(s["to"] == "timeline" for s in schema.values()):
            for spec in schema.values():
                if spec["to"] == "start_date":
                    spec["fallback"] = True
        candidates = [s for s in schema.values() if s["to"] == "state" and s.get("values")]
        if len(candidates) > 1:
            for spec in candidates:
                spec["to"] = "review"
    for key in sorted(people - {None, ""}):
        person = data["users"].get(key, {})
        historical = person.get("inactive") or key.startswith("-")
        result["users"][key] = None if historical else (person.get("email") or "")
    return result


def text_value(value):
    return str(value) if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def paragraph(value, title=""):
    prefix = f"<strong>{escape(title)}:</strong> " if title else ""
    return f"<p>{prefix}{escape(value).replace(chr(10), '<br>')}</p>"


def attachment_anchor(key):
    # Only the importer can emit these placeholders. Plane creates the actual URLs on upload.
    return f'<a data-monday-asset="{number(key)}">'


def linked_html(html, keys, urls):
    for key in keys:
        require(key in urls, f"Missing attachment {key}")
        html = html.replace(attachment_anchor(key), f'<a href="{escape(urls[key])}">')
    require("<a data-monday-asset=" not in html, "Unresolved attachment link")
    return html


def linked_comment(post, urls):
    return linked_html(post["html"], post["assets"], urls)


def attachment_text(key, files):
    if key not in files:
        return f"[Unavailable Monday attachment: {number(key)}]"
    if "board_id" in files[key]:
        return f"{attachment_anchor(key)}Attachment from another project</a>"
    return f"[Attachment: {attachment_anchor(key)}{escape(files[key]['name'])}</a>]"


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
        self.files = files
        self.external_images = 0
        self.originals = {asset["id"]: asset["name"] for asset in assets}
        self.names = {key: files[key]["name"] for key in self.originals}
        self.referenced = set()
        self.parts = []
        self.has_content = False
        self.link = None
        self.link_start = None
        self.linked_images = []
        self.file_link = None

    def attachment(self, key):
        return f"{attachment_anchor(key)}{escape(self.names[key])}</a>"

    def handle_data(self, data):
        text = data.replace("\ufeff", "")
        if self.file_link:
            if "board_id" in self.files[self.file_link]:
                return
            original = self.originals.get(self.file_link, self.names[self.file_link])
            if text.strip() and text.strip() != original:
                self.parts.append(f" ({escape(text)})")
            return
        self.parts.append(escape(text))
        if text.strip():
            self.has_content = True
            if self.link is not None:
                self.link = ""

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (self.link is not None or self.file_link is not None):
            # Monday can auto-link text inside a link. Finish the outer anchor first.
            self.handle_endtag("a")
        if self.file_link:
            preview = dict(attrs).get("data-asset_id") if tag == "img" else None
            if not preview or preview == self.file_link:
                return
            self.parts.append(" ")
        if tag in self.tags:
            self.parts.append(f"<{tag}>")
        elif tag in ("a", "img"):
            attrs = dict(attrs)
            asset = attrs.get("data-asset_id")
            if asset:
                attachment = attachment_text(asset, self.files)
                if asset in self.files:
                    self.names.setdefault(asset, self.files[asset].get("name"))
                    if "board_id" in self.files[asset] and self.link is not None:
                        # Do not keep an outer Monday URL around a restricted image.
                        del self.parts[self.link_start]
                        self.parts.extend(self.linked_images)
                        self.linked_images.clear()
                        self.link = None
                # The image and its enclosing link can point to different destinations.
                if tag == "img" and self.link is not None:
                    self.linked_images.append(f" {attachment}")
                else:
                    self.parts.append(attachment)
                self.referenced.add(asset)
                self.has_content = True
                if tag == "a" and asset in self.names:
                    self.file_link = asset
            elif tag == "img":
                self.external_images += 1
                self.handle_data((attrs.get("alt") or "").strip() or "[External image not imported]")
            elif "data-mention-id" not in attrs and not asset:
                href = attrs.get("href") or ""
                try:
                    url = urlsplit(href)
                    web = url.scheme in ("https", "http") and url.hostname and not url.username and not url.password
                    mail = url.scheme == "mailto" and "@" in url.path and not (url.query or url.netloc or url.fragment)
                    if web or mail:
                        self.link_start = len(self.parts)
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


def attachment_files(data, item_keys):
    # References can repeat in the item gallery, file columns and comment bodies.
    # Only distinct assets with the same name on the same item need disambiguation.
    files = {key: asset.copy() for key, asset in data["files"].items()}
    for key, asset in files.items():
        asset["created_at"] = time_value(asset.get("created_at"), key)
    used = {asset["name"].casefold() for asset in files.values()}
    for keys in item_keys.values():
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
    value = block_content(block)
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
            if parser.external_images:
                warnings.add(f"Post {key}: {parser.external_images} external images kept as alt text or placeholders")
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


def apply_reviewed_moves(config, rows, pending, required_state_groups, external_relations):
    """Only explicit item IDs establish a move; titles and subitems do not."""
    moves = config.get("feature_backlog_moves")
    if moves is not None:
        require(isinstance(moves, dict), "Invalid Feature backlog move mapping")
        require(number(moves.get("board_id")) != config["board_id"], "Feature backlog must be another board")
        matches = moves.get("matches")
        require(
            isinstance(matches, dict) and matches.keys() <= pending, "Expected items marked Moved to Feature Backlog"
        )
        for key, targets in matches.items():
            require(isinstance(targets, list) and targets, f"Missing Feature backlog destination for {key}")
            ids = {number(target) for target in targets}
            require(
                len(ids) == len(targets) and ids.isdisjoint(rows), f"Invalid Feature backlog destinations for {key}"
            )
            rows[key]["state"] = "Moved"
            required_state_groups["Moved"] = "cancelled"
            external_relations.update((key, target) for target in ids)
            pending.remove(key)
    if pending:
        name, group = REVIEWED_STATES[MOVE_STATUS]
        required_state_groups[name] = group


def build_plan(data, config, *, access=None, operator=None):
    board = data["board"]
    require_project_board(board)
    require(
        (config["account_id"], config["board_id"]) == (data["account"]["id"], board["id"]),
        "Mapping is for a different account or board",
    )
    warnings, errors = set(), set()
    references = {}
    audience = None
    if access is not None:
        audience = project_access(access, data, operator=operator)
        references = access["references"][board["id"]]
        # Attribution is not authority. Historical users who lost access retain a byline only.
        mapped = {}
        for key, email in config["users"].items():
            member = audience["members"].get(key)
            eligible = member or key == audience["existing_operator"]
            if eligible and email:
                require(
                    email.strip().casefold()
                    == access["users"][key]["email"].strip().casefold()
                    == (data["users"].get(key, {}).get("email") or "").strip().casefold(),
                    f"Conflicting Monday email for {key}",
                )
            mapped[key] = email if eligible else None
        config = dict(config, users=mapped)
    modules = config["modules"]
    group_titles = {g["id"]: g["title"] for g in board["groups"]}
    require(set(modules) == group_titles.keys(), "Set each group's module or null")
    names = [v for v in modules.values() if v is not None]
    if not all(name.strip() for name in names) or len({name.casefold() for name in names}) != len(names):
        errors.add("Provide unique, nonempty module names or set unused modules to null")
    if data["board_updates"]:
        warnings.add(f"{len(data['board_updates'])} board-wide posts retained in snapshot only")
    rows, labels, relations = {}, {}, {}
    required_state_groups = {}
    external_relations = set()
    move_review = set()
    item_keys, missing, cross_files = {}, set(), {}
    require(isinstance(config.get("allow_missing_assets", []), list), "allow_missing_assets must be a list of IDs")
    allowed = {number(key) for key in config.get("allow_missing_assets", [])}
    for item in data["items"]:
        refs = referenced_files(item)
        cross_files[item["id"]] = sorted(refs & references.keys())
        item_keys[item["id"]] = {asset["id"] for asset in item_files(item)} | (refs & data["files"].keys())
        for key in refs - data["files"].keys() - references.keys():
            missing.add(key)
            message = f"Item {item['id']}: unavailable Monday attachment {key}"
            if key in allowed:
                warnings.add(f"{message}; placeholder approved")
            else:
                errors.add(f"{message}; recapture with --recover-asset or review allow_missing_assets")
    require(allowed <= missing, "Only missing referenced files can be approved for placeholders")
    require(
        references.keys() == {k for keys in cross_files.values() for k in keys}
        and data["files"].keys().isdisjoint(references),
        "Cross-project file references changed. Refresh the permission snapshot",
    )
    for ref in references.values():
        require(number(ref["board_id"]) != board["id"], "Cross-project reference must target another board")
        number(ref["item_id"])
    files = attachment_files(data, item_keys)
    render_files = {**files, **references}
    note_columns = Counter()
    skipped_assignments = Counter()
    left_unassigned = 0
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
        description = []
        for block in item["blocks"]:
            if block.get("type") == "image":
                asset = image_asset(block)
                if asset:
                    description.append(f"<p>{attachment_text(asset, render_files)}</p>")
                else:
                    description.append(paragraph("[External image not imported]"))
                    warnings.add(f"Item {key}: description image without a Monday asset")
            else:
                description.append(paragraph(block_text(block)))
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
            "files": sorted(item_keys[key]),
            "comments": comments(data, config, item, render_files, warnings, errors),
        }
        if cross_files[key]:
            row["file_references"] = cross_files[key]
        fallback_dates = {}
        skipped_people = set()
        for col in item["column_values"]:
            schema = item["board"]["id"]
            spec = config["columns"][schema][col["id"]]
            role, kind = spec["to"], col["type"]
            title, value = col["column"]["title"], display(col)
            location = f"{schema}/{col['id']} ({title})"
            if role == "review" and kind == "status":
                errors.add(f"{location}: competing workflow columns; choose state or note for each")
                role = "note"
            require(
                spec["type"] == kind and role in {"note"} | ROLES.get(kind, set()),
                f"Invalid mapping for {location}: {role}",
            )
            fallback = spec.get("fallback", False)
            require(
                isinstance(fallback, bool) and (not fallback or role in ("start_date", "target_date")),
                f"Invalid date fallback for {location}",
            )
            if "battery_value" in col:
                # A rolled-up count is not the parent's own workflow state.
                warnings.add(f"{location}: status rollups are retained as text, not used as the task state")
                role = "note"
                value = value or text_value(col["battery_value"])
            if role in ("priority", "label") and value:
                target = spec.get("values", {}).get(value, "")
                if role == "label":
                    require(target is None or isinstance(target, dict), f"Map {location} value {value!r} to a label")
                if target is None:
                    role = "note"
                elif isinstance(target, dict):
                    name, color = target["label"].strip(), target["color"]
                    require(name and re.fullmatch(r"#[a-fA-F0-9]{6}", color), f"Invalid label for {location}: {value}")
                    label = f"{role}:" + hashlib.sha256(name.encode()).hexdigest()
                    tag = {"id": label, "name": name, "color": color}
                    require(labels.setdefault(label, tag) == tag, f"Conflicting colors for label {name}")
                    row["labels"].append(label)
                    if name != value:
                        notes.append(paragraph(value, title))
                    continue
            if role in ("state", "priority") and value:
                mapped = spec.get("values", {}).get(value)
                if (
                    not isinstance(mapped, str)
                    or not mapped.strip()
                    or (role == "priority" and mapped not in PRIORITIES)
                ):
                    errors.add(f"Map {location} value {value!r} to a Plane {role}")
                    if role == "state":
                        row["state"] = None
                elif role in row:
                    errors.add(f"Item {key}: multiple columns provide {role}")
                else:
                    row[role] = mapped
                    if value.casefold() != mapped.casefold() and DEFAULT_STATES.get(value.casefold()) != mapped:
                        notes.append(paragraph(value, title))
                    if role != "state":
                        continue
                    if value.casefold() == MOVE_STATUS:
                        require(
                            mapped == REVIEWED_STATES[MOVE_STATUS][0], "Map moves by item ID in feature_backlog_moves"
                        )
                        move_review.add(key)
                        continue
                    reviewed = REVIEWED_STATES.get(value.casefold())
                    if reviewed and mapped == reviewed[0]:
                        required_state_groups[mapped] = reviewed[1]
                        completed = reviewed[1] == "completed"
                    else:
                        completed = mapped == "Done" if mapped in DEFAULT_STATES.values() else col.get("is_done")
                    if completed:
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
                        target = fallback_dates if fallback else row
                        if field in target and target[field] != day:
                            errors.add(f"Item {key}: conflicting {field} values")
                        target[field] = day
                        if fallback:
                            value = value or day
                if not fallback and not col.get("time") and any(dates.values()):
                    continue
            if role == "description" and value:
                description.append(paragraph(value))
                continue
            if role == "assignees" and col.get("persons_and_teams"):
                preserve = []
                for ref in col["persons_and_teams"]:
                    who = ref["id"]
                    assigned = config["users"].get(who, "") if ref["kind"] == "person" else None
                    if assigned:
                        row["assignees"].append(assigned.strip().casefold())
                    else:
                        if ref["kind"] == "person":
                            skipped_people.add(who)
                        name = data["users"].get(who, {}).get("name") if ref["kind"] == "person" else None
                        preserve.append(f"{name or ref['kind']} ({who})")
                        if assigned is None:
                            warnings.add(f"{ref['kind']} {who} retained as text, not assigned")
                        else:
                            errors.add(f"Map assignee {who} to a project member email or null")
                if not preserve:
                    continue
                value = " / ".join(filter(None, [value, ", ".join(preserve)]))
            if role == "labels" and col.get("tags"):
                for tag in col["tags"]:
                    labels[tag["id"]] = tag
                    row["labels"].append(tag["id"])
                continue
            if kind in ("dependency", "board_relation") and col.get("linked_item_ids"):
                outside = []
                for other in col["linked_item_ids"]:
                    if role == "note" or other not in item_ids or other == key:
                        outside.append(other)
                        if other != key and role == "relates_to":
                            external_relations.add((key, number(other)))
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
                warnings.add(f"Item {key}: linked Monday IDs retained in text: {', '.join(outside)}")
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
            if kind == "direct_doc" and not value and col.get("value"):
                metadata = col["value"]
                if isinstance(metadata, str):
                    metadata = json.loads(metadata)
                if isinstance(metadata, dict) and "files" in metadata:
                    entries = metadata["files"] or []
                    if not entries or (
                        item["blocks"] and all(e.get("fileType") == "MONDAY_DOC_ITEM_DESCRIPTION" for e in entries)
                    ):
                        continue
            if kind in ("formula", "mirror") and not value:
                warnings.add(f"{location}: empty calculated values; verify these in Monday")
            if not value and col.get("value") not in (None, "", "null"):
                value = text_value(col["value"])
            if value:
                notes.append(paragraph(value, title))
                note_columns[location] += 1
        for field, stamp in fallback_dates.items():
            row.setdefault(field, stamp)
        if row.get("start_date") and row.get("target_date") and row["start_date"] > row["target_date"]:
            errors.add(f"Item {key}: start date after due date")
        row["html"] = prefix + "".join(description + notes) or "<p></p>"
        row["labels"] = sorted(set(row["labels"]))
        row["assignees"] = sorted(set(row["assignees"]))
        skipped_assignments.update(skipped_people)
        if skipped_people and not row["assignees"]:
            left_unassigned += 1
        rows[key] = row
    apply_reviewed_moves(config, rows, move_review, required_state_groups, external_relations)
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
        "required_project_name": required_project_name(board),
        "counts": counts,
        "attachment_size_required": max((files[f]["file_size"] for ids in item_keys.values() for f in ids), default=0),
        "missing_assets": sorted(missing),
        "external_relations": len(external_relations),
        "description_columns": dict(note_columns),
        "source_counts": {"reported": reported, "top_level": roots, "unique_files": len(data["files"])},
        "states": dict(Counter(row.get("state", "(project default)") or "(unmapped)" for row in rows.values())),
        "required_state_groups": required_state_groups,
        "move_review": sorted(move_review),
        "warnings": sorted(warnings),
        "blockers": sorted(errors),
    }
    if moves := config.get("feature_backlog_moves"):
        report["feature_backlog_moves"] = moves
    if audience is not None:
        report["project_roles"] = dict(Counter(audience["roles"].values()))
        report["proposed_roles"] = dict(Counter(member["role"] for member in audience["members"].values()))
        report["existing_operator"] = audience["existing_operator"]
        report["text_only"] = {
            "work_item_authors": sum(row["author"] is None for row in rows.values()),
            "comment_authors": sum(post["author"] is None for post in posts),
            "assignments": sum(skipped_assignments.values()),
            "viewer_assignments": sum(
                count for key, count in skipped_assignments.items() if audience["roles"].get(key) == "viewer"
            ),
            "work_items_left_unassigned": left_unassigned,
        }
        report["access_review"] = audience["review"]
        report["file_references"] = [
            {"item": row["id"], "post": post_id, "asset": key, **references[key]}
            for row in rows.values()
            for post_id, html in [(None, row["html"]), *((post["id"], post["html"]) for post in row["comments"])]
            for key in row.get("file_references", [])
            if attachment_anchor(key) in html
        ]
        require(
            {(ref["item"], ref["asset"]) for ref in report["file_references"]}
            == {(item, key) for item, keys in cross_files.items() for key in keys},
            "A cross-project reference was lost while rebuilding the markup",
        )
    return {
        "source": f"monday:{data['account']['id']}:{board['id']}",
        "modules": modules,
        "labels": labels,
        "board_kind": board["board_kind"],
        "rows": list(rows.values()),
        "files": files,
        "report": report,
        "relations": [(a, b, kind) for (a, b), kind in sorted(relations.items())],
        "external_relations": sorted(external_relations),
        **({"access": audience, "references": references} if audience is not None else {}),
    }


def external_pairs(plans):
    """Resolve symmetric board connections only within the selected snapshots."""
    boards = {}
    for board, plan in plans.items():
        for row in plan["rows"]:
            key = row["id"]
            require(key not in boards, f"Ambiguous Monday item ID {key} in selected boards")
            boards[key] = board
    pairs = set()
    for board, plan in plans.items():
        if moves := plan.get("report", {}).get("feature_backlog_moves"):
            for targets in moves["matches"].values():
                for target in targets:
                    require(
                        boards.get(target) == moves["board_id"],
                        f"Missing Feature backlog item {target} on expected board",
                    )
        for key, other in plan["external_relations"]:
            require(other in boards, f"Missing related Monday item {other} referenced from {board}/{key}")
            require(boards.get(key) == board and boards[other] != board, f"Invalid cross-board link {key}/{other}")
            pairs.add(tuple(sorted((key, other))))
    return boards, pairs


def load_order(plans):
    """Source attachments and moved items must exist before their referencing board is written."""
    graph = TopologicalSorter()
    for board, plan in plans.items():
        graph.add(board)
        if moves := plan["report"].get("feature_backlog_moves"):
            if moves["matches"]:
                require(moves["board_id"] in plans, "Missing Feature backlog board")
                graph.add(board, moves["board_id"])
        for key, ref in plan.get("references", {}).items():
            origin = ref["board_id"]
            if ref["previous"]:
                require(origin not in plans, f"Source of {key} cannot be both an existing and a new project")
                continue
            require(origin in plans, f"Missing source board {origin} for attachment {key}")
            source = plans[origin]
            asset = source["files"].get(key)
            require(
                source["source"].rsplit(":", 1)[0] == plan["source"].rsplit(":", 1)[0]
                and asset
                and asset["sha256"] == ref["sha256"]
                and asset["file_size"] == ref["size"]
                and [row["id"] for row in source["rows"] if key in row["files"]] == [ref["item_id"]],
                f"Source item or file changed for attachment {key}",
            )
            graph.add(board, origin)
    try:
        return list(graph.static_order())
    except CycleError as exc:
        raise ImportProblem(f"Circular import dependencies: {exc.args[1]}") from None


def load_plan(folder, *, include_accounts=False, include_members=False, for_import=False, operator=None):
    data = read(folder / "snapshot.json")
    require_project_board(data["board"], require_workspace=for_import or include_members or include_accounts)
    require(not (folder / "files").is_symlink(), "Invalid asset directory")
    for key, asset in data["files"].items():
        path = folder / "files" / number(key)
        require(checksum(path) == asset["sha256"] and path.stat().st_size == asset["file_size"], f"Damaged asset {key}")
    config = read(folder / "mapping.json")
    access_file = folder.parent / "access.json"
    access = read(access_file) if access_file.is_file() else None
    batch_file = folder.parent / "batch.json"
    if access is not None and batch_file.is_file():
        access["excluded_users"] = read(batch_file).get("excluded_users", [])
    plan = build_plan(data, config, access=access, operator=operator)
    if include_members and access is not None:
        plan["members"] = plan["access"]["members"]
    elif include_members:
        # A mapping may also contain unused entries. Only consider identities that
        # actually author a record or are assigned by a mapped people column.
        used = set()
        for item in data["items"]:
            used.add(item["creator_id"])
            used.update(post["creator_id"] for post in all_posts(item))
            schema = config["columns"][item["board"]["id"]]
            for col in item["column_values"]:
                if schema[col["id"]]["to"] == "assignees":
                    used.update(ref["id"] for ref in col.get("persons_and_teams") or [] if ref["kind"] == "person")
        plan["members"] = {}
        for key in sorted(used - {None, ""}):
            email = config["users"].get(key)
            if email:
                person = data["users"].get(key)
                require(person and person["id"] == number(key) and not person.get("inactive"), f"Invalid member {key}")
                require(
                    email.strip().lower() == (person.get("email") or "").strip().lower(), f"Email mismatch for {key}"
                )
                plan["members"][key] = person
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
