"""No credentials, Django, or network required."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import migrate
import queries
import source
from planning import build_plan, linked_comment, load_plan, mapping
from source import ImportProblem, capture, dump, snapshot

CREATED = "2024-06-07T10:00:00Z"
MODIFIED = "2024-06-08T11:00:00Z"
CONTENTS = b"pilot\n"
ASSET = {"id": "900", "name": "note.txt", "file_size": len(CONTENTS), "created_at": CREATED, "file_extension": "txt"}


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
        out = io.StringIO()
        with redirect_stdout(out), patch("source.build_opener", side_effect=AssertionError):
            self.assertEqual(migrate.main(["plan", str(self.folder)]), 0)
        self.assertEqual(json.loads(out.getvalue())["counts"]["subitems"], 1)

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
        with patch.dict("os.environ", {"MONDAY_API_TOKEN": "test"}), patch("source.build_opener") as opener:
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(ImportProblem, "denied"):
                source.request(queries.ACCOUNT)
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
        report = build_plan(data, mapping(data))["report"]
        self.assertTrue(any("conflicting start_date" in msg for msg in report["blockers"]))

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
