"""No credentials, Django, or network required."""

import io
import json
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import migrate
import queries
import source
from planning import build_plan, external_pairs, linked_comment, load_plan, mapping
from source import ImportProblem, capture, dump, snapshot

CREATED = "2024-06-07T10:00:00Z"
MODIFIED = "2024-06-08T11:00:00Z"
CONTENTS = b"pilot\n"
ASSET = {"id": "900", "name": "note.txt", "file_size": len(CONTENTS), "created_at": CREATED, "file_extension": "txt"}


def setUpModule():
    # Never use the operator's private mapping when running synthetic tests.
    folder = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    profile = Path(folder.name) / "profile.json"
    dump(
        profile,
        {"projects_workspace": "Projects", "secondary_workspace": "Product", "secondary_budget": "Product Budget"},
    )
    env = patch.dict(os.environ, MONDAY_IMPORT_PROFILE=str(profile))
    env.start()
    unittest.addModuleCleanup(env.stop)


def column(key, kind, title, text, **fields):
    return {"id": key, "type": kind, "column": {"title": title}, "text": text, "value": None, **fields}


def post(key, replies=None, assets=None):
    return {
        "id": key,
        "creator_id": "2",
        "item_id": "100",
        "body": f"<p>Post &lt;{key}&gt;</p>",
        "text_body": f"Post <{key}>",
        "created_at": CREATED,
        "updated_at": MODIFIED,
        "assets": assets or [],
        "replies": replies or [],
    }


def item(key, parent=None):
    cols = [
        column("s", "status", "Status", "Done", is_done=True, updated_at=MODIFIED),
        column("txt", "text", "Customer", "A & B <script>"),
    ]
    if parent:
        cols[0].update(text="Working on it", is_done=False)
    if not parent:
        cols.extend(
            [
                column("p", "status", "Priority", "High"),
                column("people", "people", "Owners", "T", persons_and_teams=[{"id": "2", "kind": "person"}]),
                column("time", "timeline", "Timeline", "", **{"from": "2024-06-07", "to": "2024-06-08"}),
                column("tags", "tags", "Tags", "Blue", tags=[{"id": "33", "name": "Blue", "color": "#123456"}]),
                column("dep", "dependency", "Depends", None, linked_item_ids=["101"]),
                column("cost", "formula", "Total", None),
                column("files", "file", "File", None, files=[{"__typename": "FileAssetValue", "asset": ASSET}]),
            ]
        )
    return {
        "id": key,
        "name": f"Item {key}",
        "url": f"https://example.monday.com/boards/42/pulses/{key}",
        "state": "active",
        "created_at": CREATED,
        "updated_at": MODIFIED,
        "group": {"id": "sub" if parent else "g"},
        "creator_id": "1",
        "board": {"id": "44" if parent else "42"},
        "parent_item": {"id": parent} if parent else None,
        "assets": [] if parent else [ASSET],
        "column_values": cols,
        "description": None if parent else {"blocks": [{"id": "a", "content": {"delta": [{"insert": "Hello"}]}}]},
        "updates_page": {"updates": [post("400")] if parent is None else [], "cursor": None if parent else "U"},
    }


def fetch(query, **args):
    if query == queries.ACCOUNT:
        return {"version": {"value": queries.API_VERSION}, "account": {"id": "3", "name": "Pilot", "slug": "pilot"}}
    if query == queries.BOARD:
        return {
            "boards": [
                {
                    "id": "42",
                    "name": "Work",
                    "type": "board",
                    "board_kind": "private",
                    "workspace_id": "74",
                    "workspace": {"name": "Engineering"},
                    "state": "active",
                    "groups": [{"id": "g", "title": "Testing"}],
                    "items_count": 1,
                    "columns": [],
                }
            ]
        }
    if query == queries.FIRST:
        return {
            "boards": [
                {"id": "42", "items_page": {"cursor": "P", "items": [{"id": "100", "subitems": [{"id": "101"}]}]}}
            ]
        }
    if query == queries.NEXT and args["cursor"] == "P":
        return {"next_items_page": {"cursor": None, "items": [{"id": "101", "subitems": []}]}}
    if query == queries.ITEMS:
        return {"items": [item("101", "100"), item("100")]}
    if query == queries.FORMULAS:
        return {"items": [{"id": "100", "column_values": [{"id": "cost", "display_value": "19.95"}]}]}
    if query == queries.UPDATES and args == {"id": "100", "cursor": "U"}:
        return {"items": [{"updates_page": {"cursor": None, "updates": [post("401", [post("402", assets=[ASSET])])]}}]}
    if query == queries.USERS:
        return {
            "users": [
                {"id": "1", "name": "Owner", "email": "owner@example.org"},
                {"id": "2", "name": "Writer", "email": "writer@example.org"},
            ]
        }
    if query == queries.BOARD_UPDATES:
        return {"boards": [{"updates": []}]}
    if query == queries.DOWNLOAD and args["ids"] == ["900"]:
        return {"assets": [{"id": "900", "public_url": "https://example.org/temporary?signature=secret"}]}
    raise AssertionError((query, args))


def transfer(url, path, size):
    path.write_bytes(CONTENTS)


def pilot(folder):
    data = snapshot(folder, "42", fetch, transfer)
    dump(folder / "mapping.json", mapping(data))
    return load_plan(folder)


def crm_fetch(query, **args):
    board = dict(fetch(queries.BOARD)["boards"][0], workspace_id="75", workspace={"name": " CRM "})
    empty = dict(board, id="43", name="Quotes", items_count=0)
    if query == queries.INVENTORY:
        rows = [board, empty, dict(board, id="44", type="sub_items_board"), dict(board, id="45", type="custom_object")]
        if "workspaces" not in args:
            rows.append(dict(board, id="46", name="Contacts", workspace_id="74", workspace={"name": "Engineering"}))
        return {"boards": rows if args["state"] == "active" and args["page"] == 1 else []}
    if query == queries.BOARD:
        return {"boards": [{"42": board, "43": empty}[args["id"]]]}
    if query == queries.FIRST and args["id"] == "43":
        return {"boards": [{"id": "43", "items_page": {"cursor": None, "items": []}}]}
    if query == queries.BOARD_UPDATES and args["id"] == "42":
        update = dict(post("403"), item_id=None, creator_id="3")
        return {"boards": [{"updates": [update] if args["page"] == 1 else []}]}
    if query == queries.USERS and "3" in args["ids"]:
        return {"users": [*fetch(query, **args)["users"], {"id": "3", "name": "Board author"}]}
    return fetch(query, **args)


def projects_fetch(query, **args):
    base = dict(fetch(queries.BOARD)["boards"][0], workspace={"name": "Projects"})
    boards = {
        "42": dict(base, name="Budget Plan"),
        "43": dict(base, id="43", name=" Product Budget ", items_count=0),
        "47": dict(base, id="47", name="Budget"),
        "51": dict(base, id="51", name=" Time Off ", items_count=4),
    }
    if query == queries.INVENTORY:
        rows = [*boards.values(), dict(base, id="48", type="custom_object")]
        if "workspaces" not in args:
            rows.append(dict(base, id="49", name="Budget Plan", workspace_id="76", workspace={"name": "Other"}))
        return {"boards": rows if args["state"] == "active" and args["page"] == 1 else []}
    if query == queries.BOARD:
        return {"boards": [boards[args["id"]]]}
    if query == queries.FIRST and args["id"] == "43":
        return {"boards": [{"id": "43", "items_page": {"cursor": None, "items": []}}]}
    if query == queries.FIRST and args["id"] == "51":
        rows = [{"id": str(i), "subitems": []} for i in range(200, 204)]
        return {"boards": [{"id": "51", "items_page": {"cursor": None, "items": rows}}]}
    if query == queries.ITEMS and "200" in args["ids"]:
        rows = []
        for key in args["ids"]:
            row = item(key)
            row.update(board={"id": "51"}, assets=[], column_values=[], updates_page={"cursor": None, "updates": []})
            rows.append(row)
        return {"items": rows}
    return fetch(query, **args)


def capacity_fetch(query, **args):
    board = dict(fetch(queries.BOARD)["boards"][0], name="Capacity", workspace={"name": "My Team"}, items_count=0)
    if query == queries.INVENTORY:
        return {"boards": [board] if args["state"] == "active" and args["page"] == 1 else []}
    if query == queries.BOARD:
        return {"boards": [board]}
    if query == queries.FIRST:
        return {"boards": [{"id": board["id"], "items_page": {"cursor": None, "items": []}}]}
    return fetch(query, **args)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.folder)

    def invoke(self, *args, query=crm_fetch, download=transfer):
        with (
            patch("migrate.request", side_effect=query),
            patch("source.build_opener", side_effect=AssertionError("Unexpected network request")),
            patch("archives.download", side_effect=download),
            patch("migrate.mapping", side_effect=AssertionError("Archives must never generate a Plane mapping")),
        ):
            return migrate.execute(migrate.parser().parse_args(list(args)))

    def test_workspace_zip_preserves_raw_history_files_and_empty_boards(self):
        result = self.invoke("archive-crm")
        output = Path(result["archive"])
        self.assertEqual(list(self.folder.iterdir()), [output])
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual((result["boards"], result["items"], result["comments"], result["files"]), (2, 2, 4, 1))
        with zipfile.ZipFile(output) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(
                set(archive.namelist()),
                {
                    "manifest.json",
                    "boards/42/snapshot.json",
                    "boards/42/files/900",
                    "boards/43/snapshot.json",
                },
            )
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["workspace_id"], "75")
            self.assertEqual(manifest["metadata_only"][0]["id"], "45")
            data = json.loads(archive.read("boards/42/snapshot.json"))
            self.assertEqual(data["items"][0]["updates"][1]["replies"][0]["id"], "402")
            self.assertEqual(data["board_updates"][0]["id"], "403")
            self.assertEqual(data["items"][1]["parent_item"]["id"], "100")
            self.assertEqual(data["users"]["2"]["name"], "Writer")
            self.assertEqual(data["users"]["3"]["name"], "Board author")
            self.assertEqual(archive.read("boards/42/files/900"), CONTENTS)
            self.assertNotIn("signature=", json.dumps(data))
            self.assertEqual(json.loads(archive.read("boards/43/snapshot.json"))["items"], [])
        before = source.checksum(output)
        with self.assertRaisesRegex(ImportProblem, "already exists"):
            self.invoke("archive-crm")
        self.assertEqual(source.checksum(output), before)

    def test_snapshot_of_one_crm_board_routes_to_whole_workspace_without_staging_plane_data(self):
        result = self.invoke("snapshot", "--board", "42", "unused")
        self.assertEqual(result["boards"], 2)
        self.assertEqual(list(self.folder.iterdir()), [Path(result["archive"])])

    def test_budget_zip_is_separate_and_only_includes_the_two_financial_boards(self):
        crm = self.invoke("archive-crm")
        result = self.invoke("archive-budgets", query=projects_fetch)
        path = self.folder / "monday-budgets-74.zip"
        self.assertEqual(set(self.folder.iterdir()), {Path(crm["archive"]), path})
        self.assertEqual(result["boards"], 2)
        self.assertEqual(result["metadata_only"], 0)
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual([b["id"] for b in manifest["boards"]], ["42", "43"])
            data = json.loads(archive.read("boards/42/snapshot.json"))
            cost = next(c for c in data["items"][0]["column_values"] if c["id"] == "cost")
            self.assertEqual(cost["display_value"], "19.95")
            self.assertEqual(data["items"][0]["updates"][1]["replies"][0]["id"], "402")
            self.assertEqual(archive.read("boards/42/files/900"), CONTENTS)
            with self.assertRaisesRegex(ImportProblem, "archive-only"):
                mapping(data)

    def test_snapshot_of_either_financial_board_archives_both(self):
        for key in ("42", "43"):
            with self.subTest(key=key):
                result = self.invoke("snapshot", "--board", key, "unused", query=projects_fetch)
                self.assertEqual(result["boards"], 2)
                self.assertEqual(list(self.folder.iterdir()), [Path(result["archive"])])
                Path(result["archive"]).unlink()

    def test_incomplete_or_duplicate_budget_selection_stops_before_capture(self):
        for duplicate in (False, True):

            def inventory(query, **args):
                data = projects_fetch(query, **args)
                if query == queries.INVENTORY and data["boards"]:
                    if duplicate:
                        data["boards"].append(dict(data["boards"][0], id="50"))
                    else:
                        del data["boards"][1]
                return data

            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(ImportProblem, "exactly one"):
                self.invoke("archive-budgets", query=inventory)
            self.assertFalse(list(self.folder.iterdir()))

    def test_time_off_has_its_own_private_zip_and_never_stages_a_project(self):
        crm = self.invoke("archive-crm")
        budgets = self.invoke("archive-budgets", query=projects_fetch)
        result = self.invoke("snapshot", "--board", "51", "unused", query=projects_fetch)
        path = self.folder / "monday-time-off-74.zip"
        self.assertEqual(set(self.folder.iterdir()), {Path(crm["archive"]), Path(budgets["archive"]), path})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((result["boards"], result["items"], result["metadata_only"]), (1, 4, 0))
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json", "boards/51/snapshot.json"})
            self.assertEqual(json.loads(archive.read("manifest.json"))["kind"], "time-off")
            data = json.loads(archive.read("boards/51/snapshot.json"))
            self.assertEqual([row["id"] for row in data["items"]], ["200", "201", "202", "203"])
            with self.assertRaisesRegex(ImportProblem, "archive-time-off"):
                mapping(data)
        with self.assertRaisesRegex(ImportProblem, "already exists"):
            self.invoke("archive-time-off", query=projects_fetch)

    def test_time_off_duplicate_stops_before_capture(self):
        def duplicate(query, **args):
            data = projects_fetch(query, **args)
            if query == queries.INVENTORY and data["boards"]:
                data["boards"].append(dict(data["boards"][0], id="52", name="Time off"))
            return data

        with self.assertRaisesRegex(ImportProblem, "exactly one"):
            self.invoke("archive-time-off", query=duplicate)
        self.assertFalse(list(self.folder.iterdir()))

    def test_task_board_and_similar_names_are_normal_projects(self):
        for workspace, name in (
            ("My Team", "Capacity Planning"),
            ("Other", "Capacity"),
            ("Projects", "Budget"),
            ("Projects", "Product Budget Review"),
            ("Other", "Budget Plan"),
            ("Other", "Time off"),
            ("Projects", "Time off requests"),
        ):
            with self.subTest(workspace=workspace, name=name):
                data = capture(fetch, "42")
                data["board"].update(workspace={"name": workspace}, name=name)
                self.assertFalse(build_plan(data, mapping(data))["report"]["blockers"])

    def test_capacity_stays_in_inventory_without_a_zip_or_project(self):
        (board,) = self.invoke("inventory", query=capacity_fetch)["active"]
        self.assertEqual(board["name"], "Capacity")
        self.assertEqual(board["migration_action"], "inventory-only")
        result = self.invoke("snapshot", "--board", board["id"], "unused", query=capacity_fetch)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["board_id"], board["id"])
        self.assertFalse(list(self.folder.iterdir()))

    def test_capacity_with_new_content_requires_review_instead_of_skipping(self):
        for change in (queries.FIRST, queries.BOARD_UPDATES, queries.BOARD):

            def changed(query, **args):
                data = capacity_fetch(query, **args)
                if query == change == queries.FIRST:
                    data["boards"][0]["items_page"]["items"] = [{"id": "100", "subitems": []}]
                if query == change == queries.BOARD_UPDATES and args["page"] == 1:
                    data["boards"][0]["updates"] = [post("403")]
                if change == queries.BOARD and query in (queries.INVENTORY, queries.BOARD) and data["boards"]:
                    data["boards"][0]["items_count"] = 1
                return data

            with self.subTest(change=change):
                (board,) = self.invoke("inventory", query=changed)["active"]
                self.assertEqual(board["migration_action"], "review")
                with self.assertRaisesRegex(ImportProblem, "review"):
                    self.invoke("snapshot", "--board", board["id"], "unused", query=changed)
                self.assertFalse(list(self.folder.iterdir()))

    def test_non_crm_board_named_contacts_still_gets_a_project_mapping(self):
        def contacts(query, **args):
            data = fetch(query, **args)
            if query == queries.BOARD:
                data["boards"][0]["name"] = "Contacts"
            return data

        with patch("migrate.request", side_effect=contacts), patch("source.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.side_effect = [CONTENTS, b""]
            result = migrate.execute(migrate.parser().parse_args(["snapshot", "--board", "42", "pm"]))
        self.assertEqual(source.read(Path(result["mapping"]))["board_id"], "42")
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "pm"])

    def test_crm_does_not_enter_offline_plans_or_batch_memberships(self):
        pilot(self.folder)
        data = source.read(self.folder / "snapshot.json")
        data["board"]["workspace"] = {"name": "Crm"}
        (self.folder / "snapshot.json").write_text(json.dumps(data))
        with self.assertRaisesRegex(ImportProblem, "archive-only"):
            mapping(data)
        with self.assertRaisesRegex(ImportProblem, "archive-only"):
            load_plan(self.folder)
        with self.assertRaisesRegex(ImportProblem, "archive-only"):
            load_plan(self.folder, include_members=True)
        with self.assertRaisesRegex(ImportProblem, "archive-only"):
            load_plan(self.folder, include_accounts=True)
        del data["board"]["workspace"]
        (self.folder / "snapshot.json").write_text(json.dumps(data))
        with self.assertRaisesRegex(ImportProblem, "identify the Monday workspace"):
            load_plan(self.folder, include_accounts=True)

    def test_transfer_failure_does_not_leave_partial_archive_or_raw_crm_data(self):
        with self.assertRaisesRegex(ImportProblem, "Wrong size"):
            self.invoke("archive-crm", download=lambda url, path, size: path.write_bytes(b""))
        self.assertFalse(list(self.folder.iterdir()))

    def test_wrong_workspace_refuses_publication(self):
        def moved(query, **args):
            data = crm_fetch(query, **args)
            if query == queries.BOARD and args["id"] == "43":
                data["boards"][0]["workspace_id"] = "74"
            return data

        with self.assertRaisesRegex(ImportProblem, "workspace"):
            self.invoke("archive-crm", query=moved)
        self.assertFalse(list(self.folder.iterdir()))

    def test_inventory_change_before_publication_aborts_the_whole_archive(self):
        def changed(query, **args):
            data = crm_fetch(query, **args)
            if query == queries.INVENTORY and args.get("workspaces") and data["boards"]:
                data["boards"].pop(1)
            return data

        with self.assertRaisesRegex(ImportProblem, "inventory changed"):
            self.invoke("archive-crm", query=changed)
        self.assertFalse(list(self.folder.iterdir()))

    def test_ambiguous_workspaces_require_selection(self):
        def ambiguous(query, **args):
            data = crm_fetch(query, **args)
            if query == queries.INVENTORY and "workspaces" not in args and data["boards"]:
                data["boards"].append(dict(data["boards"][0], id="47", workspace_id="76"))
            return data

        with self.assertRaisesRegex(ImportProblem, "--workspace-id"):
            self.invoke("archive-crm", query=ambiguous)
        self.assertFalse(list(self.folder.iterdir()))
        result = self.invoke("archive-crm", "--workspace-id", "75", query=ambiguous)
        self.assertEqual(Path(result["archive"]), self.folder / "monday-crm-75.zip")


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_pilot(self):
        plan = pilot(self.folder)
        self.assertEqual(
            plan["report"]["counts"],
            {
                "work_items": 2,
                "subitems": 1,
                "modules": 1,
                "labels": 1,
                "comments": 3,
                "replies": 1,
                "relations": 1,
                "attachments": 1,
                "attachment_bytes": len(CONTENTS),
            },
        )
        self.assertEqual(plan["report"]["blockers"], [])
        self.assertNotIn("signature=", (self.folder / "snapshot.json").read_text())
        parent, child = plan["rows"]
        self.assertEqual(child["parent"], parent["id"])
        self.assertEqual(child["group"], "g")
        self.assertEqual(plan["relations"], [("100", "101", "blocked_by")])
        self.assertEqual(parent["state"], "Done")
        self.assertEqual(child["state"], "In Progress")
        self.assertEqual(parent["priority"], "high")
        self.assertEqual(parent["assignees"], ["writer@example.org"])
        self.assertEqual(parent["comments"][-1]["parent"], "401")
        self.assertIn("A &amp; B &lt;script&gt;", parent["html"])
        self.assertIn("19.95", parent["html"])
        self.assertIn("&lt;402&gt;", parent["comments"][-1]["html"])

    def test_dry_run_never_requires_django_or_network(self):
        pilot(self.folder)
        profile = self.folder / "profile.json"
        dump(profile, {"projects_workspace": "Delivery", "secondary_workspace": "QA", "secondary_budget": "QA Budget"})
        out = io.StringIO()
        with (
            patch.dict(os.environ, MONDAY_IMPORT_PROFILE=str(profile)),
            redirect_stdout(out),
            patch("source.build_opener", side_effect=AssertionError),
        ):
            self.assertEqual(migrate.main(["plan", str(self.folder)]), 0)
            self.assertEqual(source.archive_kind({"name": "QA Budget", "workspace": {"name": "Delivery"}}), "budgets")
            board = {"name": "Tasks", "type": "board", "workspace": {"name": "QA"}}
            self.assertEqual(source.required_project_name(board), "QA Tasks")
        self.assertEqual(json.loads(out.getvalue())["counts"]["subitems"], 1)

    def test_missing_or_incomplete_private_profile_stops_before_capture(self):
        path = self.folder / "incomplete.json"
        dump(path, {"projects_workspace": "Delivery"})
        for value in ("", str(path)):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, MONDAY_IMPORT_PROFILE=value),
                redirect_stderr(io.StringIO()),
                patch("migrate.request", side_effect=AssertionError),
            ):
                self.assertEqual(migrate.main(["inventory"]), 1)
                with self.assertRaises(ImportProblem):
                    migrate.execute(migrate.parser().parse_args(["inventory"]))

    def test_comment_keeps_tables_links_and_code_without_active_content(self):
        data = capture(fetch, "42")
        update = data["items"][0]["updates"][0]
        update["body"] = (
            '<p style="color:red"><strong>Result</strong>: '
            '<a href="https://example.org/a?b=1&amp;c=2" target="_blank">details</a></p>'
            "<table><tbody><tr><td>12 &amp; 13</td><td>OK</td></tr></tbody></table>"
            '<pre>x &lt; y</pre><a href="javascript:void(0)">text</a>'
            '<a data-mention-id="12" href="https://example.org/member">@owner</a>'
        )
        html = build_plan(data, mapping(data))["rows"][0]["comments"][0]["html"]
        self.assertIn('<a href="https://example.org/a?b=1&amp;c=2">details</a>', html)
        self.assertIn("<td>12 &amp; 13</td><td>OK</td>", html)
        self.assertIn("<pre>x &lt; y</pre>", html)
        self.assertIn("@owner", html)
        self.assertNotIn("/member", html)
        self.assertNotIn("javascript:", html)
        self.assertNotIn("style=", html)

    def test_duplicate_upload_names_are_distinct_in_comments_and_replies(self):
        data = capture(fetch, "42")
        item = data["items"][0]
        second = dict(ASSET, id="901")
        data["files"]["901"] = second
        update = item["updates"][1]
        update.update(assets=[second], body='<a data-asset_id="901" href="https://example.org/temp">note.txt</a>')
        update["replies"][0].update(body='<img data-asset_id="900" src="https://example.org/temp">', text_body="")
        plan = build_plan(data, mapping(data))
        row = plan["rows"][0]
        self.assertEqual(row["files"], ["900", "901"])
        self.assertNotEqual(plan["files"]["900"]["name"], plan["files"]["901"]["name"])
        self.assertEqual(data["files"]["900"]["name"], "note.txt")
        for post, key in zip(row["comments"][1:], ["901", "900"]):
            name = plan["files"][key]["name"]
            self.assertTrue(name.endswith(".txt"))
            self.assertEqual(post["html"].count(name), 1)
            self.assertNotIn("https://example.org/temp", post["html"])
            linked = linked_comment(post, {key: f"/attachments/{key}/"})
            self.assertIn(f'<a href="/attachments/{key}/">{name}</a>', linked)
            self.assertNotIn("data-monday-asset", linked)
            with self.assertRaisesRegex(ImportProblem, "Missing attachment"):
                linked_comment(post, {})
        self.assertEqual(row["comments"][-1]["parent"], update["id"])
        self.assertEqual(plan["report"]["counts"]["attachments"], 2)

    def test_plain_comment_fallback_and_asset_not_in_markup(self):
        data = capture(fetch, "42")
        update = data["items"][0]["updates"][0]
        update.update(body="", text_body="First\n<second>", assets=[ASSET])
        html = build_plan(data, mapping(data))["rows"][0]["comments"][0]["html"]
        self.assertIn("First<br>&lt;second&gt;", html)
        self.assertIn(ASSET["name"], html)

    def test_links_without_labels_and_custom_file_captions_remain_visible(self):
        data = capture(fetch, "42")
        update = data["items"][0]["updates"][0]
        update.update(
            body='<p><a href="https://example.org/run"></a> <a data-asset_id="900">Test log</a></p>',
            assets=[ASSET],
        )
        html = build_plan(data, mapping(data))["rows"][0]["comments"][0]["html"]
        self.assertIn('href="https://example.org/run">https://example.org/run</a>', html)
        self.assertIn("Test log", html)
        self.assertIn(ASSET["name"], html)

    def test_linked_images_keep_both_destinations_without_nesting_anchors(self):
        data = capture(fetch, "42")
        update = data["items"][0]["updates"][0]
        for caption in ("", "Read the report"):
            with self.subTest(caption=caption):
                update.update(
                    body=f'<p><a href="https://example.org/report">{caption}<img data-asset_id="900" src="https://example.org/preview"></a></p>',
                    assets=[ASSET],
                )
                post = build_plan(data, mapping(data))["rows"][0]["comments"][0]
                self.assertEqual(
                    linked_comment(post, {"900": "/files/900/"}),
                    f'<p><a href="https://example.org/report">{caption or "https://example.org/report"}</a>'
                    ' [Attachment: <a href="/files/900/">note.txt</a>]</p>',
                )

    def test_resume_download_and_tamper_detection(self):
        with self.assertRaises(OSError):
            snapshot(self.folder, "42", fetch, lambda *_: (_ for _ in ()).throw(OSError("offline")))
        self.assertFalse((self.folder / "snapshot.json").exists())
        with self.assertRaisesRegex(ImportProblem, "another account or board"):
            snapshot(self.folder, "43", fetch, transfer)
        pilot(self.folder)
        (self.folder / "files" / "900").write_bytes(b"edited")
        with self.assertRaisesRegex(ImportProblem, "Damaged asset"):
            load_plan(self.folder)

    def test_refresh_reuses_only_verified_bytes_and_captures_fresh_history(self):
        baseline = self.folder / "before"
        pilot(baseline)
        calls = []

        def changed(query, **args):
            calls.append(query)
            result = fetch(query, **args)
            if query == queries.ITEMS:
                result["items"][1]["updates_page"]["updates"].append(post("404"))
            return result

        fresh = self.folder / "fresh"
        args = migrate.parser().parse_args(
            ["snapshot", "--board", "42", "--reuse-files-from", str(baseline), str(fresh)]
        )
        with patch("migrate.request", changed):
            migrate.execute(args)
        self.assertNotIn(queries.DOWNLOAD, calls)
        self.assertEqual(load_plan(fresh)["report"]["counts"]["comments"], 4)
        self.assertEqual(load_plan(baseline)["report"]["counts"]["comments"], 3)
        self.assertFalse((fresh / "files/900").samefile(baseline / "files/900"))

    def test_refresh_rejects_wrong_account_and_does_not_copy_corrupt_or_changed_assets(self):
        baseline = self.folder / "before"
        pilot(baseline)
        path = baseline / "snapshot.json"
        data = source.read(path)
        for field in ("account", "board"):
            path.write_text(json.dumps({**data, field: {"id": "999"}}))
            with self.assertRaisesRegex(ImportProblem, "another account or board"):
                snapshot(self.folder / field, "42", fetch, transfer, reuse_files_from=baseline)
        for reason in ("metadata", "checksum", "missing"):
            path.write_text(json.dumps(data))
            if reason == "metadata":
                previous = source.read(path)
                previous["files"]["900"]["created_at"] = MODIFIED
                path.write_text(json.dumps(previous))
            elif reason == "checksum":
                (baseline / "files/900").write_bytes(b"x" * len(CONTENTS))
            else:
                (baseline / "files/900").unlink()
            downloads = []

            def again(url, dest, size):
                downloads.append(dest.name)
                transfer(url, dest, size)

            folder = self.folder / reason
            snapshot(folder, "42", fetch, again, reuse_files_from=baseline)
            self.assertEqual(downloads, ["900"])
            self.assertEqual((folder / "files/900").read_bytes(), CONTENTS)

    def test_daily_exhaustion_stops_without_a_cursor_sleep(self):
        error = {"errors": [{"extensions": {"code": "DAILY_LIMIT_EXCEEDED", "retry_in_seconds": 39553}}]}
        with (
            patch.dict("os.environ", {"MONDAY_API_TOKEN": "test"}),
            patch("source.build_opener") as opener,
            patch("source.time.sleep") as pause,
        ):
            opener.return_value.open.return_value = io.BytesIO(json.dumps(error).encode())
            with self.assertRaisesRegex(ImportProblem, "00:00 UTC"):
                source.request(queries.ACCOUNT)
            pause.assert_not_called()
            opener.return_value.open.assert_called_once()

    def test_respect_exhausted_minute_budgets_before_next_call(self):
        response = io.BytesIO(b'{"data":{"ok":true}}')
        response.headers = {"RateLimit": '"minuteRate";r=0;t=7, "concurrency";r=1;t=50, "complexityMinute";r=0;t=15'}
        with (
            patch.dict("os.environ", {"MONDAY_API_TOKEN": "test"}),
            patch("source.build_opener") as opener,
            patch("source.time.monotonic", side_effect=[100, 103]),
            patch("source.time.sleep") as pause,
        ):
            opener.return_value.open.side_effect = [response, io.BytesIO(b'{"data":{"ok":true}}')]
            source.request(queries.ACCOUNT)
            pause.assert_not_called()
            source.request(queries.BOARD)
            pause.assert_called_once_with(12)

    def test_long_429_cannot_sleep_through_cursor_expiry(self):
        limited = HTTPError("https://api.monday.com/v2", 429, "", {"Retry-After": "39553"}, io.BytesIO())
        with (
            patch.dict("os.environ", {"MONDAY_API_TOKEN": "test"}),
            patch("source.build_opener") as opener,
            patch("source.time.sleep") as pause,
        ):
            opener.return_value.open.side_effect = [limited]
            with self.assertRaisesRegex(ImportProblem, "39553s"):
                source.request(queries.ACCOUNT)
            pause.assert_not_called()
            opener.return_value.open.assert_called_once()

    def test_short_429_retries_after_the_server_delay_only(self):
        for headers, body in (({"Retry-After": "7"}, b""), ({}, b'{"errors":[{"extensions":{"retry_in_seconds":7}}]}')):
            limited = HTTPError("https://api.monday.com/v2", 429, "", headers, io.BytesIO(body))
            with (
                patch.dict("os.environ", {"MONDAY_API_TOKEN": "test"}),
                patch("source.build_opener") as opener,
                patch("source.time.sleep") as pause,
            ):
                opener.return_value.open.side_effect = [limited, io.BytesIO(b'{"data":{"ok":true}}')]
                self.assertEqual(source.request(queries.ACCOUNT), {"ok": True})
                pause.assert_called_once_with(7)

    def test_nested_links_and_image_only_post_are_not_lost(self):
        data = capture(fetch, "42")
        first, second = data["items"][0]["updates"]
        first["body"] = (
            '<a href="https://first.example"><a href="https://second.example">Second</a></a>'
            '<a href="mailto:owner@example.org">Contact</a>'
        )
        second.update(body='<p><img src="https://other.example/animation.gif"></p>', text_body="")
        plan = build_plan(data, mapping(data))
        link, image = plan["rows"][0]["comments"][:2]
        self.assertIn('<a href="https://first.example">https://first.example</a>', link["html"])
        self.assertIn('<a href="https://second.example">Second</a>', link["html"])
        self.assertIn('<a href="mailto:owner@example.org">Contact</a>', link["html"])
        self.assertIn("External image", image["html"])
        self.assertNotIn("other.example", image["html"])
        self.assertTrue(any("401" in text for text in plan["report"]["warnings"]))

    def test_markup_only_assets_must_be_accounted_for(self):
        def extra(query, **args):
            if query == queries.ASSETS:
                self.assertEqual(args["ids"], ["901"])
                return {"assets": [dict(ASSET, id="901", name="photo.png")]}
            if query == queries.DOWNLOAD:
                return {"assets": [{"id": key, "public_url": "https://example.org/file"} for key in args["ids"]]}
            response = fetch(query, **args)
            if query == queries.ITEMS:
                update = response["items"][1]["updates_page"]["updates"][0]
                update["body"] = (
                    '<img data-asset_id="900" src="https://untrusted.example/a">'
                    '<img data-asset_id="901" src="https://untrusted.example/b">'
                    '<a data-asset_id="902" href="https://untrusted.example/c">Manual</a>'
                )
            return response

        with self.assertRaisesRegex(ImportProblem, "not referenced"):
            capture(extra, "42", recover_assets=["903"])
        data = snapshot(self.folder, "42", extra, transfer, recover_assets=["901"])
        config = mapping(data)
        plan = build_plan(data, config)
        self.assertTrue(any("902" in msg for msg in plan["report"]["blockers"]))
        config["allow_missing_assets"] = ["902"]
        dump(self.folder / "mapping.json", config)
        plan = load_plan(self.folder)
        self.assertFalse(plan["report"]["blockers"])
        row = plan["rows"][0]
        self.assertEqual(row["files"], ["900", "901"])
        html = linked_comment(row["comments"][0], {"900": "/a", "901": "/b"})
        self.assertIn('href="/a"', html)
        self.assertIn('href="/b"', html)
        self.assertIn("Unavailable Monday attachment: 902", html)
        self.assertIn("Manual", html)
        self.assertNotIn("untrusted", html)
        self.assertEqual(plan["report"]["attachment_size_required"], len(CONTENTS))

    def test_optional_recovery_uses_placeholders_only_for_reviewed_unreturned_ids(self):
        def extra(query, **args):
            if query == queries.ASSETS:
                self.assertEqual(args["ids"], ["901", "902"])
                return {"assets": [dict(ASSET, id="901", name="recovered.png")]}
            if query == queries.DOWNLOAD:
                return {"assets": [{"id": key, "public_url": "https://example.org/file"} for key in args["ids"]]}
            response = fetch(query, **args)
            if query == queries.ITEMS:
                update = response["items"][1]["updates_page"]["updates"][0]
                update["body"] = '<img data-asset_id="901"><img data-asset_id="902"><img data-asset_id="903">'
            return response

        with self.assertRaisesRegex(ImportProblem, "not referenced"):
            capture(extra, "42", optional_assets=["904"])
        with self.assertRaisesRegex(ImportProblem, "missing.*902"):
            capture(extra, "42", recover_assets=["902"], optional_assets=["901"])
        approved = ["901", "902"]
        with self.assertRaises(OSError):
            snapshot(
                self.folder, "42", extra, lambda *_: (_ for _ in ()).throw(OSError("offline")), optional_assets=approved
            )
        with self.assertRaisesRegex(ImportProblem, "Recovery IDs changed"):
            snapshot(self.folder, "42", extra, transfer, optional_assets=["901"])
        data = snapshot(self.folder, "42", extra, transfer, optional_assets=approved)
        config = mapping(data)
        self.assertEqual(config["allow_missing_assets"], ["902"])
        plan = build_plan(data, config)
        self.assertEqual(len(plan["report"]["blockers"]), 1)
        self.assertIn("903", plan["report"]["blockers"][0])
        self.assertIn("901", plan["rows"][0]["files"])
        self.assertIn("Unavailable Monday attachment: 902", plan["rows"][0]["comments"][0]["html"])

    def test_inactive_authors_preserve_identity_without_access(self):
        def inactive(query, **args):
            if query == queries.USERS:
                return {"users": fetch(query, **args)["users"][:1]}
            if query == queries.INACTIVE_USERS:
                self.assertEqual(args["ids"], ["2"])
                return {"users": [{"id": "2", "name": "Former Writer"}]}
            return fetch(query, **args)

        data = capture(inactive, "42")
        data["items"][0]["updates"][1]["creator_id"] = "-7"
        cfg = mapping(data)
        self.assertEqual(cfg["users"], {"1": "owner@example.org", "2": None, "-7": None})
        plan = build_plan(data, cfg)
        self.assertFalse(plan["report"]["blockers"])
        row = plan["rows"][0]
        self.assertEqual(row["assignees"], [])
        self.assertIn("Former Writer (2)", row["comments"][0]["html"])
        self.assertIn("Former Writer (2)", row["html"])
        self.assertIn("(-7)", row["comments"][1]["html"])

    def test_attachment_link_and_nested_preview_can_use_different_file_ids(self):
        data = capture(fetch, "42")
        data["files"]["901"] = dict(ASSET, id="901", name="Preview.png")
        update = data["items"][0]["updates"][0]
        update["body"] = '<a data-asset_id="900"><img data-asset_id="901"></a>'
        row = build_plan(data, mapping(data))["rows"][0]
        html = linked_comment(row["comments"][0], {"900": "/original", "901": "/preview"})
        self.assertIn('href="/original"', html)
        self.assertIn('href="/preview"', html)

    def test_approved_recovery_must_not_change_on_resume_or_hide_a_missing_file(self):
        def extra(query, **args):
            if query == queries.ASSETS:
                return {"assets": []}
            response = fetch(query, **args)
            if query == queries.ITEMS:
                response["items"][1]["updates_page"]["updates"][0]["body"] = '<img data-asset_id="901">'
            return response

        with self.assertRaisesRegex(ImportProblem, "missing.*901"):
            capture(extra, "42", recover_assets=["901"])
        with self.assertRaises(OSError):
            snapshot(self.folder, "42", extra, lambda *_: (_ for _ in ()).throw(OSError("offline")))
        with self.assertRaisesRegex(ImportProblem, "Recovery IDs changed"):
            snapshot(self.folder, "42", extra, transfer, recover_assets=["901"])

    def test_resume_checks_completed_downloads_before_sealing(self):
        def interrupted(query, **args):
            if query == queries.BOARD and (self.folder / "files" / "900").exists():
                raise OSError("offline")
            return fetch(query, **args)

        with self.assertRaises(OSError):
            snapshot(self.folder, "42", interrupted, transfer)
        path = self.folder / "files" / "900"
        path.write_bytes(b"x" * len(CONTENTS))
        with self.assertRaisesRegex(ImportProblem, "Damaged asset 900"):
            snapshot(self.folder, "42", fetch, transfer)
        self.assertFalse((self.folder / "snapshot.json").exists())
        path.write_bytes(CONTENTS)
        snapshot(self.folder, "42", fetch, lambda *_: self.fail("Repeated a completed download"))
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_edit_during_download_refreshes_content_without_repeating_transfer(self):
        downloads = []

        def refreshing(query, **args):
            result = fetch(query, **args)
            if query == queries.DOWNLOAD:
                downloads.append(args["ids"])
            if downloads and query == queries.BOARD:
                result["boards"][0]["updated_at"] = MODIFIED
            if downloads and query == queries.ITEMS:
                result["items"][0]["name"] = "Updated during download"
            return result

        data = snapshot(self.folder, "42", refreshing, transfer)
        self.assertEqual(downloads, [["900"]])
        self.assertEqual(data["board"]["updated_at"], MODIFIED)
        self.assertIn("Updated during download", [row["name"] for row in data["items"]])
        self.assertEqual(data["files"]["900"]["sha256"], source.checksum(self.folder / "files" / "900"))

    def test_changed_files_during_download_do_not_seal_a_stale_snapshot(self):
        def changing(query, **args):
            result = fetch(query, **args)
            if (self.folder / "files" / "900").exists():
                if query == queries.BOARD:
                    result["boards"][0]["updated_at"] = MODIFIED
                if query == queries.ITEMS:
                    result["items"][0]["assets"] = [dict(ASSET, id="902")]
            return result

        with self.assertRaisesRegex(ImportProblem, "Attachment inventory changed"):
            snapshot(self.folder, "42", changing, transfer)
        self.assertFalse((self.folder / "snapshot.json").exists())

    def test_partial_graphql_data_never_imported(self):
        response = io.BytesIO(b'{"errors":[{"message":"denied"}],"data":{"items":[]}}')
        response.headers = {"RateLimit": '"minuteRate";r=0;t=7'}
        with (
            patch.dict("os.environ", {"MONDAY_API_TOKEN": "test"}),
            patch("source.build_opener") as opener,
            patch("source.time.sleep") as pause,
        ):
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(ImportProblem, "denied"):
                source.request(queries.ACCOUNT)
            pause.assert_not_called()
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.get_header("Api-version"), queries.API_VERSION)

    def test_missing_records_and_repeated_pages_abort(self):
        with self.assertRaisesRegex(ImportProblem, "101"):
            capture(lambda q, **kw: {"items": [item("100")]} if q == queries.ITEMS else fetch(q, **kw), "42")
        with self.assertRaisesRegex(ImportProblem, "cursor"):
            list(source.cursor_pages({"cursor": "abc"}, lambda c: {"cursor": c}))
        with self.assertRaisesRegex(ImportProblem, "overlap"):
            source.numbered(lambda p: [{"id": "1"}])

    def test_first_page_requests_board_id_for_identity_check(self):
        # Item IDs alone cannot identify the board, especially on an empty page.
        self.assertRegex(queries.FIRST.split("items_page")[0], r"\{\s*id\b")

    def test_child_storage_board_cannot_be_imported_as_a_project(self):
        def subitems(q, **kwargs):
            result = fetch(q, **kwargs)
            if q == queries.BOARD:
                result["boards"][0]["type"] = "sub_items_board"
            return result

        with self.assertRaisesRegex(ImportProblem, "parent board"):
            capture(subitems, "42")

    def test_timeline_timestamps_match_date_columns_by_calendar_day(self):
        data = capture(fetch, "42")
        columns = data["items"][0]["column_values"]
        timeline = next(col for col in columns if col["type"] == "timeline")
        timeline.update({"from": "2025-07-03T00:00:00+03:00", "to": "2025-07-21T00:00:00Z"})
        columns.insert(0, column("start", "date", "Start date", "", date="2025-07-03"))
        plan = build_plan(data, mapping(data))
        self.assertEqual(plan["report"]["blockers"], [])
        self.assertEqual(plan["rows"][0]["start_date"], "2025-07-03")
        self.assertEqual(plan["rows"][0]["target_date"], "2025-07-21")
        timeline["from"] = "2025-07-04T00:00:00+00:00"
        config = mapping(data)
        self.assertEqual(build_plan(data, config)["rows"][0]["start_date"], "2025-07-04")
        config["columns"]["42"]["start"]["fallback"] = False
        report = build_plan(data, config)["report"]
        self.assertTrue(any("conflicting start_date" in msg for msg in report["blockers"]))

    def test_timeline_fallback_does_not_depend_on_column_order_or_drop_other_dates(self):
        data = capture(fetch, "42")
        columns = data["items"][0]["column_values"]
        standalone = column("start", "date", "Start date", "", date="2024-06-02")
        columns.append(standalone)
        config = mapping(data)
        self.assertTrue(config["columns"]["42"]["start"]["fallback"])
        for order in (columns, list(reversed(columns))):
            data["items"][0]["column_values"] = order
            plan = build_plan(data, config)
            self.assertFalse(plan["report"]["blockers"])
            self.assertEqual(plan["rows"][0]["start_date"], "2024-06-07")
            self.assertIn("2024-06-02", plan["rows"][0]["html"])
        data["items"][0]["column_values"] = [standalone]
        self.assertEqual(build_plan(data, config)["rows"][0]["start_date"], "2024-06-02")

    def test_populated_workflow_per_schema_and_ambiguous_columns_need_review(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0].update(text="")
        root["column_values"].append(column("dev", "status", "Dev Status", "Done", is_done=True))
        child["column_values"][0]["column"]["title"] = "State"
        plan = build_plan(data, mapping(data))
        self.assertEqual(plan["report"]["states"], {"Done": 1, "In Progress": 1})
        self.assertFalse(plan["report"]["blockers"])
        root["column_values"].append(column("task", "status", "State", "Backlog", is_done=False))
        config = mapping(data)
        self.assertTrue(any("workflow" in msg for msg in build_plan(data, config)["report"]["blockers"]))
        config["columns"]["42"]["dev"]["to"] = "state"
        config["columns"]["42"]["task"]["to"] = "note"
        plan = build_plan(data, config)
        self.assertFalse(plan["report"]["blockers"])
        self.assertIn("Backlog", plan["rows"][0]["html"])

    def test_cnn_means_change_not_needed_for_dev_status_and_subitem_status(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0]["column"]["title"] = "Dev Status"
        root["column_values"][0].update(text="CNN", is_done=False)
        child["column_values"][0].update(text="cnn", is_done=False)
        root["column_values"].append(column("qa", "status", "Status Task", "Done", is_done=True))
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"Change not needed": 2})
        self.assertEqual(plan["report"]["required_state_groups"], {"Change not needed": "cancelled"})
        for row in plan["rows"]:
            self.assertNotIn("completed_at", row)
            self.assertIn("cnn", row["html"].casefold())
        self.assertIn("Status Task", plan["rows"][0]["html"])

    def test_cnn_in_a_non_workflow_field_does_not_cancel_the_task(self):
        data = capture(fetch, "42")
        data["items"][0]["column_values"].append(column("other", "status", "Customer", "CNN", is_done=False))
        plan = build_plan(data, mapping(data))
        self.assertEqual(plan["rows"][0]["state"], "Done")
        self.assertIn("CNN", plan["rows"][0]["html"])
        self.assertFalse(plan["report"]["required_state_groups"])

    def test_rip_is_distinct_from_cnn_and_does_not_count_as_completed(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0] = column("dev", "status", "Dev Status", "RIP", is_done=False)
        root["column_values"].append(column("qa", "status", "Status Task", "Done", is_done=True))
        child["column_values"][0].update(text="CNN", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"Abandoned or obsolete": 1, "Change not needed": 1})
        self.assertEqual(
            plan["report"]["required_state_groups"],
            {"Abandoned or obsolete": "cancelled", "Change not needed": "cancelled"},
        )
        self.assertIn("RIP", plan["rows"][0]["html"])
        for row in plan["rows"]:
            self.assertNotIn("completed_at", row)

    def test_saved_pilot_state_names_do_not_inherit_the_replacement_states_groups(self):
        data = capture(fetch, "42")
        for item, name in zip(data["items"], ("CNN", "RIP")):
            item["column_values"][0].update(text=name, is_done=False)
        config = mapping(data)
        config["columns"]["42"]["s"]["values"]["CNN"] = "CNN"
        config["columns"]["44"]["s"]["values"]["RIP"] = "RIP"
        plan = build_plan(data, config)
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"CNN": 1, "RIP": 1})
        self.assertEqual(plan["report"]["required_state_groups"], {})

    def test_qa_rip_never_cancels_development_even_on_a_qa_only_subitem(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0]["column"]["title"] = "Dev Status"
        root["column_values"].append(column("qa", "status", "Status Task", "RIP", is_done=False))
        child["column_values"][0] = column("qa", "status", "Status Task", "RIP", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertFalse(plan["report"]["required_state_groups"])
        self.assertEqual(plan["rows"][0]["state"], "Done")
        self.assertTrue(plan["rows"][0]["completed_at"])
        self.assertNotIn("state", plan["rows"][1])
        for row in plan["rows"]:
            self.assertIn("Status Task", row["html"])
            self.assertIn("RIP", row["html"])

    def test_tagged_build_is_ready_for_testing_only_in_the_tagged_workflow(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0]["column"]["title"] = "Dev Status"
        root["column_values"].append(column("qa", "status", "Status Task", "Tagged", is_done=False))
        child["column_values"][0] = column("dev", "status", "Dev Status", "Tagged", is_done=False)
        child["column_values"].append(column("qa", "status", "Status Task", "Backlog", is_done=False))
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["required_state_groups"], {"Ready for testing": "started"})
        done, ready = plan["rows"]
        self.assertEqual(done["state"], "Done")
        self.assertTrue(done["completed_at"])
        self.assertIn("Status Task:</strong> Tagged", done["html"])
        self.assertEqual(ready["state"], "Ready for testing")
        self.assertNotIn("completed_at", ready)
        self.assertIn("Dev Status:</strong> Tagged", ready["html"])
        self.assertIn("Status Task:</strong> Backlog", ready["html"])

    def test_implemented_stays_open_until_verified(self):
        data = capture(fetch, "42")
        data["items"][0]["column_values"][0].update(text="implemented", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"Implemented": 1, "In Progress": 1})
        self.assertEqual(plan["report"]["required_state_groups"], {"Implemented": "started"})
        self.assertNotIn("completed_at", plan["rows"][0])

    def test_cold_stays_distinct_in_backlog_with_independent_qa_status(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0] = column("dev", "status", "Dev Status", "Cold", is_done=False)
        root["column_values"].append(column("qa", "status", "Status Task", "Waiting", is_done=False))
        child["column_values"][0].update(text="Backlog", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"Cold": 1, "Backlog": 1})
        self.assertEqual(plan["report"]["required_state_groups"], {"Cold": "backlog"})
        self.assertNotIn("completed_at", plan["rows"][0])
        self.assertIn("Status Task:</strong> Waiting", plan["rows"][0]["html"])

    def test_waiting_is_unstarted_only_for_the_development_workflow(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0] = column("dev", "status", "Dev Status", "Waiting", is_done=False)
        root["column_values"].append(column("qa", "status", "Status Task", "Working on it", is_done=False))
        child["column_values"][0].update(text="Todo", is_done=False)
        child["column_values"].append(column("qa", "status", "Status Task", "Waiting", is_done=False))
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"Waiting": 1, "Todo": 1})
        self.assertEqual(plan["report"]["required_state_groups"], {"Waiting": "unstarted"})
        waiting, todo = plan["rows"]
        self.assertNotIn("completed_at", waiting)
        self.assertIn("Status Task:</strong> Working on it", waiting["html"])
        self.assertIn("Status Task:</strong> Waiting", todo["html"])

    def test_blocked_is_started_but_a_qa_blocker_does_not_reopen_development(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0] = column("dev", "status", "Dev Status", "RIP", is_done=False)
        root["column_values"].append(column("qa", "status", "Status Task", "Blocked", is_done=False))
        child["column_values"][0].update(text="Blocked", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(
            plan["report"]["required_state_groups"], {"Abandoned or obsolete": "cancelled", "Blocked": "started"}
        )
        abandoned, blocked = plan["rows"]
        self.assertEqual(abandoned["state"], "Abandoned or obsolete")
        self.assertIn("Status Task:</strong> Blocked", abandoned["html"])
        self.assertEqual(blocked["state"], "Blocked")
        self.assertNotIn("completed_at", blocked)

    def test_on_hold_variants_share_one_started_state_across_workflow_columns(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0] = column("dev", "status", "Dev Status", "On hold", is_done=False)
        root["column_values"].append(column("qa", "status", "Status Task", "Waiting", is_done=False))
        child["column_values"][0].update(text="On Hold", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"On hold": 2})
        self.assertEqual(plan["report"]["required_state_groups"], {"On hold": "started"})
        self.assertIn("Status Task:</strong> Waiting", plan["rows"][0]["html"])
        for row in plan["rows"]:
            self.assertNotIn("completed_at", row)

    def test_paused_development_joins_on_hold_but_paused_qa_does_not_reopen_done_work(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0]["column"]["title"] = "Dev Status"
        root["column_values"].append(column("qa", "status", "Status Task", "Paused", is_done=False))
        child["column_values"][0] = column("dev", "status", "Dev Status", "Paused", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["required_state_groups"], {"On hold": "started"})
        done, paused = plan["rows"]
        self.assertEqual(done["state"], "Done")
        self.assertTrue(done["completed_at"])
        self.assertIn("Status Task:</strong> Paused", done["html"])
        self.assertEqual(paused["state"], "On hold")
        self.assertNotIn("completed_at", paused)
        self.assertIn("Dev Status:</strong> Paused", paused["html"])

    def test_postponed_stays_in_backlog_when_qa_is_paused_or_blocked(self):
        data = capture(fetch, "42")
        for item, qa in zip(data["items"], ("Paused", "Blocked")):
            item["column_values"][0] = column("dev", "status", "Dev Status", "Postponed", is_done=False)
            item["column_values"].append(column("qa", "status", "Status Task", qa, is_done=False))
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"Postponed": 2})
        self.assertEqual(plan["report"]["required_state_groups"], {"Postponed": "backlog"})
        for row in plan["rows"]:
            self.assertNotIn("completed_at", row)
        self.assertIn("Status Task:</strong> Paused", plan["rows"][0]["html"])
        self.assertIn("Status Task:</strong> Blocked", plan["rows"][1]["html"])

    def test_poc_is_a_started_state_only_in_workflow_columns(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"].append(column("release", "status", "Target release", "PoC", is_done=False))
        root["column_values"].append(column("version", "status", "Version", "POC", is_done=False))
        child["column_values"][0] = column("dev", "status", "Dev Status", "PoC", is_done=False)
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["required_state_groups"], {"Proof of concept": "started"})
        done, prototype = plan["rows"]
        self.assertEqual(done["state"], "Done")
        self.assertIn("Target release:</strong> PoC", done["html"])
        self.assertIn("Version:</strong> POC", done["html"])
        self.assertEqual(prototype["state"], "Proof of concept")
        self.assertNotIn("completed_at", prototype)
        self.assertIn("Dev Status:</strong> PoC", prototype["html"])

    def test_queued_and_active_reviews_remain_distinct_from_qa_review(self):
        for queued, active in (("Awaiting Review", "Review"), ("To be reviewed", "Under review")):
            with self.subTest(queued=queued, active=active):
                data = capture(fetch, "42")
                root, child = data["items"]
                root["column_values"][0] = column("dev", "status", "Dev Status", queued, is_done=False)
                child["column_values"][0].update(text=active, is_done=False)
                plan = build_plan(data, mapping(data))
                self.assertFalse(plan["report"]["blockers"])
                self.assertEqual([row["state"] for row in plan["rows"]], ["Awaiting review", "In review"])
                self.assertEqual(
                    plan["report"]["required_state_groups"], {"Awaiting review": "started", "In review": "started"}
                )
                self.assertTrue(all("completed_at" not in row for row in plan["rows"]))
                self.assertIn(active, plan["rows"][1]["html"])

        data = capture(fetch, "42")
        root = data["items"][0]
        root["column_values"][0]["column"]["title"] = "Dev Status"
        root["column_values"].append(column("qa", "status", "Status Task", "To be reviewed", is_done=False))
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["rows"][0]["state"], "Done")
        self.assertTrue(plan["rows"][0]["completed_at"])
        self.assertIn("Status Task:</strong> To be reviewed", plan["rows"][0]["html"])

    def test_qa_and_test_results_are_distinct_labels_even_without_a_development_state(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0]["column"]["title"] = "Dev Status"
        child["column_values"] = []
        for item in (root, child):
            item["column_values"].append(column("qa", "status", "Status Task", "To be reviewed", is_done=False))
            item["column_values"].append(column("result", "status", "Test status", "test failed", is_done=False))
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["rows"][0]["state"], "Done")
        self.assertNotIn("state", plan["rows"][1])
        self.assertEqual(len(plan["labels"]), 3)
        for row in plan["rows"]:
            names = {plan["labels"][key]["name"] for key in row["labels"]}
            self.assertTrue({"QA: To be reviewed", "Test result: test failed"} <= names)
            self.assertIn("Status Task:</strong> To be reviewed", row["html"])
            self.assertIn("Test status:</strong> test failed", row["html"])

    def test_other_project_workflow_labels_keep_their_lifecycle_and_original_text(self):
        for label, expected, group in (
            ("Ready to start", "Todo", "unstarted"),
            ("Ready for Dev", "Todo", "unstarted"),
            ("Active", "In Progress", "started"),
            ("Fixing", "In Progress", "started"),
            ("Ongoing", "In Progress", "started"),
            ("Fixed", "Done", "completed"),
            ("Placeholder", "Placeholder", "backlog"),
            ("Planning", "Planning", "started"),
            ("Planned", "Planned", "unstarted"),
            ("Refining", "Refining", "started"),
            ("Under observation", "Under observation", "started"),
            ("IR (Info req)", "Information requested", "unstarted"),
        ):
            with self.subTest(label=label):
                data = capture(fetch, "42")
                data["items"][0]["column_values"][0].update(text=label, is_done=group == "completed")
                plan = build_plan(data, mapping(data))
                self.assertFalse(plan["report"]["blockers"])
                row = plan["rows"][0]
                self.assertEqual(row["state"], expected)
                self.assertEqual(plan["report"]["required_state_groups"][expected], group)
                self.assertEqual(bool(row.get("completed_at")), group == "completed")
                if label != expected:
                    self.assertIn(label, row["html"])

    def test_feature_backlog_moves_are_per_item_and_keep_history_and_split_links(self):
        data = capture(fetch, "42")
        for item in data["items"]:
            item["column_values"][0].update(text="Moved to Feature Backlog", is_done=False)
        config = mapping(data)
        review = build_plan(data, config)
        self.assertFalse(review["report"]["blockers"])
        self.assertEqual(review["report"]["states"], {"Move review": 2})
        self.assertEqual(review["report"]["move_review"], ["100", "101"])
        config["feature_backlog_moves"] = {"board_id": "43", "matches": {"100": ["200", "201"]}}
        plan = build_plan(data, config)
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["report"]["states"], {"Moved": 1, "Move review": 1})
        self.assertEqual(plan["report"]["move_review"], ["101"])
        self.assertEqual(plan["report"]["required_state_groups"], {"Moved": "cancelled", "Move review": "unstarted"})
        self.assertEqual(plan["external_relations"], [("100", "200"), ("100", "201")])
        for index, row in enumerate(plan["rows"]):
            original = review["rows"][index]
            self.assertNotIn("completed_at", row)
            self.assertIn("Moved to Feature Backlog", row["html"])
            self.assertEqual(row["comments"], original["comments"])
            self.assertEqual(row["files"], original["files"])
            self.assertEqual(row["parent"], original["parent"])

    def test_reviewed_moves_must_match_the_status_and_destination_board(self):
        data = capture(fetch, "42")
        data["items"][0]["column_values"][0].update(text="Moved to Feature Backlog", is_done=False)
        config = mapping(data)
        for other, matches in (
            ("42", {"100": ["200"]}),
            ("43", {"101": ["200"]}),
            ("43", {"100": []}),
            ("43", {"100": ["200", "200"]}),
            ("43", {"100": ["101"]}),
        ):
            config["feature_backlog_moves"] = {"board_id": other, "matches": matches}
            with self.subTest(matches=matches, other=other), self.assertRaises(ImportProblem):
                build_plan(data, config)
        config["feature_backlog_moves"] = {"board_id": "43", "matches": {"100": ["200"]}}
        plan = build_plan(data, config)
        self.assertEqual(plan["report"]["required_state_groups"], {"Moved": "cancelled"})
        target = {"rows": [{"id": "200"}], "external_relations": []}
        with self.assertRaisesRegex(ImportProblem, "Feature backlog"):
            external_pairs({"42": plan, "44": target})
        self.assertEqual(external_pairs({"42": plan, "43": target})[1], {("100", "200")})

    def test_completion_mismatches_and_mixed_priorities(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][0]["is_done"] = False
        child["column_values"][0].update(text="To Do", is_done=True)
        root["column_values"][2]["text"] = "Custom"
        child["column_values"].append(column("dp", "dropdown", "Priority", "Critical"))
        child["column_values"].append(column("other", "dropdown", "Components", "High"))
        config = mapping(data)
        self.assertEqual(config["columns"]["44"]["other"]["to"], "note")
        self.assertEqual(config["columns"]["44"]["dp"]["values"]["Critical"], "urgent")
        self.assertEqual(len(build_plan(data, config)["report"]["blockers"]), 2)
        config["columns"]["42"]["s"]["values"]["Done"] = "Done"
        config["columns"]["44"]["s"]["values"]["To Do"] = "Todo"
        config["columns"]["42"]["p"]["values"]["Custom"] = None
        plan = build_plan(data, config)
        self.assertFalse(plan["report"]["blockers"])
        self.assertIn("Custom", plan["rows"][0]["html"])
        self.assertNotIn("priority", plan["rows"][0])
        self.assertEqual(plan["rows"][1]["priority"], "urgent")

    def test_approved_status_flag_exceptions_are_limited_to_the_secondary_workspace(self):
        for board, label, expected, completed in (
            ("Tasks", "To Do", "Todo", False),
            ("Tasks", "Done", "Done", True),
            ("Projects", "Planning", "Planning", False),
            ("Projects", "Completed", "Done", True),
        ):
            with self.subTest(board=board, label=label):
                data = capture(fetch, "42")
                data["board"].update(name=board, workspace={"name": "Product"})
                data["items"][0]["column_values"][0].update(text=label, is_done=not completed)
                plan = build_plan(data, mapping(data))
                self.assertFalse(plan["report"]["blockers"])
                self.assertEqual(plan["rows"][0]["state"], expected)
                self.assertEqual(bool(plan["rows"][0].get("completed_at")), completed)
                data["board"]["workspace"]["name"] = "My Team"
                self.assertTrue(build_plan(data, mapping(data))["report"]["blockers"])

    def test_nonstandard_priorities_become_labels_without_ranking_them(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        root["column_values"][2]["text"] = "Prio 0"
        child["column_values"].append(column("dp", "dropdown", "Priority", "Nice to have"))
        plan = build_plan(data, mapping(data))
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(
            [plan["labels"][row["labels"][-1]]["name"] for row in plan["rows"]], ["Prio 0", "Nice to have"]
        )
        self.assertFalse(any("priority" in row for row in plan["rows"]))

    def test_duplicate_group_titles_get_distinct_modules(self):
        data = capture(fetch, "42")
        data["board"]["groups"].append({"id": "second", "title": "testing "})
        config = mapping(data)
        self.assertFalse(build_plan(data, config)["report"]["blockers"])
        self.assertIn("second", config["modules"]["second"])

    def test_only_server_requested_rate_delay_retries(self):
        limited = io.BytesIO(b'{"errors":[{"extensions":{"retry_in_seconds":7}}],"data":{"items":[]}}')
        complete = io.BytesIO(b'{"data":{"version":{"value":"2026-10"}}}')
        with (
            patch.dict("os.environ", {"MONDAY_API_TOKEN": "test"}),
            patch("source.build_opener") as opener,
            patch("source.time.sleep") as pause,
        ):
            opener.return_value.open.side_effect = [limited, complete]
            self.assertEqual(source.request(queries.ACCOUNT)["version"]["value"], queries.API_VERSION)
            pause.assert_called_once_with(7)

    def test_rollup_is_not_a_state_and_links_survive(self):
        data = capture(fetch, "42")
        cols = data["items"][0]["column_values"]
        cols[0].update(text="50%", battery_value=[{"count": 1, "key": "done"}])
        cols.append(column("link", "link", "Brief", "Doc", url="https://example.org/brief", url_text="Doc"))
        config = mapping(data)
        config["modules"]["g"] = None
        row = build_plan(data, config)["rows"][0]
        self.assertNotIn("state", row)
        self.assertIn("50%", row["html"])
        self.assertIn("Testing", row["html"])
        self.assertIn("https://example.org/brief", row["html"])

    def test_parent_order_and_deeper_hierarchy(self):
        data = capture(fetch, "42")
        root, child = data["items"]
        grandchild = {**child, "id": "102", "parent_item": {"id": "101"}}
        data["items"] = [grandchild, child, root]
        for row in data["items"]:
            row["board"] = {"id": "42"}
        plan = build_plan(data, mapping(data))
        self.assertEqual([row["id"] for row in plan["rows"]], ["100", "101", "102"])
        root["parent_item"] = {"id": "102"}
        with self.assertRaisesRegex(ImportProblem, "Circular"):
            build_plan(data, mapping(data))
        root["parent_item"] = {"id": "103"}
        with self.assertRaisesRegex(ImportProblem, "Missing parent"):
            build_plan(data, mapping(data))

    def test_unknown_user_and_state_need_decisions(self):
        data = capture(fetch, "42")
        data["items"][0]["column_values"][0].update(text="Stuck", is_done=False)
        del data["users"]["2"]
        config = mapping(data)
        plan = build_plan(data, config)
        self.assertTrue(any("Stuck" in msg for msg in plan["report"]["blockers"]))
        self.assertEqual(plan["report"]["states"], {"(unmapped)": 1, "In Progress": 1})
        self.assertTrue(any("assignee" in msg for msg in plan["report"]["blockers"]))
        config["users"]["2"] = None
        config["columns"]["42"]["s"]["values"]["Stuck"] = "Waiting"
        plan = build_plan(data, config)
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(plan["rows"][0]["assignees"], [])
        self.assertIn("Monday author", plan["rows"][0]["comments"][0]["html"])

    def test_outside_links_and_missing_files_are_reported(self):
        data = capture(fetch, "42")
        cols = data["items"][0]["column_values"]
        cols.append(column("related", "board_relation", "Reference", None, linked_item_ids=["700"]))
        cols[-2]["files"].append({"__typename": "FileAssetInvalidValue", "asset_id": "800"})
        plan = build_plan(data, mapping(data))
        self.assertTrue(any("800" in msg for msg in plan["report"]["blockers"]))
        self.assertIn("700", plan["rows"][0]["html"])
        self.assertEqual(plan["external_relations"], [("100", "700")])
        config = mapping(data)
        config["columns"]["42"]["related"]["to"] = "note"
        self.assertEqual(build_plan(data, config)["external_relations"], [])
        self.assertIn("700", build_plan(data, config)["rows"][0]["html"])

    def test_cross_board_sources_must_be_unambiguous_and_complete(self):
        plans = {"42": {"rows": [{"id": "100"}], "external_relations": [("100", "200")]}}
        with self.assertRaisesRegex(ImportProblem, "Missing related Monday item"):
            external_pairs(plans)
        plans["43"] = {"rows": [{"id": "200"}], "external_relations": [("200", "100")]}
        self.assertEqual(external_pairs(plans)[1], {("100", "200")})
        plans["44"] = {"rows": [{"id": "200"}], "external_relations": []}
        with self.assertRaisesRegex(ImportProblem, "Ambiguous"):
            external_pairs(plans)

    def test_only_the_two_reviewed_tasks_boards_have_required_project_names(self):
        boards = [
            {"id": "42", "type": "board", "workspace": {"name": "My Team"}, "name": "Tasks"},
            {"id": "43", "type": "board", "workspace": {"name": "Product"}, "name": "Tasks"},
            {"id": "44", "type": "board", "workspace": {"name": "Other"}, "name": "Tasks"},
            {"id": "45", "type": "board", "workspace": {"name": "My Team"}, "name": "Other Tasks"},
        ]

        def listing(query, **args):
            if query == queries.INVENTORY and args["state"] == "active" and args["page"] == 1:
                return {"boards": [dict(row) for row in boards]}
            return fetch(query, **args) if query == queries.ACCOUNT else {"boards": []}

        with patch("migrate.request", side_effect=listing):
            rows = migrate.execute(migrate.parser().parse_args(["inventory"]))["active"]
        expected = ["My Team Tasks", "Product Tasks", None, None]
        self.assertEqual([row.get("required_project_name") for row in rows], expected)
        for board, name in zip(boards, expected):
            data = capture(fetch, "42")
            data["board"].update(board)
            data["items"][0]["board"]["id"] = board["id"]
            plan = build_plan(data, mapping(data))
            self.assertEqual(plan["report"].get("required_project_name"), name)
            self.assertEqual(plan["source"], f"monday:3:{board['id']}")
            self.assertEqual(data["board"]["name"], board["name"])

    def test_incomplete_capture_is_blocked_even_if_file_column_maps_to_text(self):
        data = capture(fetch, "42")
        data["board"]["items_count"] = 3
        data["items"][0]["column_values"][-1]["files"].append(
            {"__typename": "FileAssetInvalidValue", "asset_id": "111"}
        )
        config = mapping(data)
        config["columns"]["42"]["files"]["to"] = "note"
        report = build_plan(data, config)["report"]
        self.assertTrue(any("reports 3" in msg for msg in report["blockers"]))
        self.assertTrue(any("111" in msg for msg in report["blockers"]))

    def test_inventory_includes_archived_and_workspace_filter(self):
        def listing(q, **kwargs):
            if q == queries.ACCOUNT:
                return fetch(q)
            self.assertEqual(kwargs["workspaces"], ["74"])
            return {"boards": [{"id": kwargs["state"]}] if kwargs["page"] == 1 else []}

        report = source.inventory(listing, "74")
        self.assertEqual(report["archived"], [{"id": "archived"}])

    def test_account_inventory_omits_workspace_filter_instead_of_sending_null(self):
        def listing(q, **kwargs):
            if q == queries.ACCOUNT:
                return fetch(q)
            self.assertNotIn("workspaces", kwargs)
            return {"boards": [{"id": "1"}, {"id": "2"}] if kwargs["page"] == 1 else []}

        report = source.inventory(listing, None)
        self.assertEqual(len(report["active"]), 2)
