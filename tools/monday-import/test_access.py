"""Synthetic permission and cross-project reference checks. No external services."""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import migrate
import queries
from access import capture_access, prepare_access, project_access, reference_index
from planning import build_plan, linked_comment, load_order, mapping
from source import ImportProblem, capture, dump, read
from test_migration import fetch, pilot
from test_migration import setUpModule as setUpModule


def person(key, kind="member", **values):
    return {
        "id": key,
        "kind": kind,
        "status": "ACTIVE",
        "is_deleted": False,
        "is_email_confirmed": True,
        "teams": [],
        "email": f"member{key}@example.org",
        "name": f"Member {key}",
        **values,
    }


def access_for(snapshots):
    users = {
        u["id"]: person(u["id"], name=u["name"], email=u["email"])
        for data in snapshots.values()
        for u in data["users"].values()
    }
    return {
        "api_version": queries.API_VERSION,
        "account_id": "3",
        "email_domains": ["example.org"],
        "users": users,
        "workspaces": {
            "74": {
                "kind": "open",
                "users_subscribers": [],
                "teams_subscribers": [],
                "owners_subscribers": [],
                "team_owners_subscribers": [],
            },
        },
        "boards": {
            key: {
                "id": key,
                "workspace_id": "74",
                "board_kind": data["board"]["board_kind"],
                "owners": ["1"],
                "subscribers": sorted(users),
                "team_owners": [],
                "team_subscribers": [],
                "permissions": "everyone",
            }
            for key, data in snapshots.items()
        },
        "references": reference_index(snapshots, []),
    }


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.batch = Path(temp.name)
        pilot(self.batch / "42")
        dump(self.batch / "access.json", access_for({"42": read(self.batch / "42/snapshot.json")}))

    def estimate(self, *args):
        return migrate.execute(migrate.parser().parse_args(["quota", str(self.batch), *args]))

    def test_quota_is_offline_by_default_and_accounts_for_files_and_permissions(self):
        with patch("migrate.request", side_effect=AssertionError("unexpected network call")):
            result = self.estimate()
            self.assertEqual(result["status"], "unknown")
            # Board: account, three board reads, first IDs, items, formulas, board updates, users.
            # Access: account, workspace, board, one user page and its empty terminator.
            self.assertEqual(result["minimum_requests"], 9 + 5)
            self.assertEqual(result["cold_requests"], 9 + 5 + 1)
            self.assertEqual(result["reusable_files"], 1)
            self.assertTrue(self.estimate("--remaining-calls", "0")["blockers"])
            self.assertEqual(self.estimate("--remaining-calls", "14")["status"], "estimate_fits")
            (self.batch / "42/files/900").unlink()
            self.assertEqual(self.estimate("--remaining-calls", "14")["status"], "insufficient")

    def test_quota_query_checks_identity_and_never_guesses_an_unavailable_balance(self):
        current = fetch(queries.ACCOUNT)
        current["platform_api"] = {"daily_limit": {"total": 1000, "consumption": 999}}
        with patch("migrate.request", return_value=current) as api:
            result = self.estimate("--check-account")
            api.assert_called_once_with(queries.QUOTA)
            self.assertEqual(result["remaining_calls"], 1)
            self.assertTrue(result["blockers"])
            current["platform_api"]["daily_limit"]["consumption"] = 0
            reported = self.estimate("--check-account")
            self.assertIn("may lag", reported["balance_note"])
            self.assertEqual(reported["status"], "estimate_fits")
            current["platform_api"]["daily_limit"]["consumption"] = None
            unavailable = self.estimate("--check-account")
            self.assertEqual(unavailable["status"], "unknown")
            self.assertTrue(unavailable["blockers"])
            current["account"]["id"] = "999"
            with self.assertRaisesRegex(ImportProblem, "account"):
                self.estimate("--check-account")


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.data = capture(fetch, "42")
        self.access = access_for({"42": self.data})
        self.rule = self.access["boards"]["42"]
        self.users = self.access["users"]
        self.rule["subscribers"] = []
        self.users["3"] = person("3", teams=["12"])
        self.users["4"] = person("4", "view_only")
        self.users["5"] = person("5", "guest")
        self.users["6"] = person("6", status="INACTIVE")
        self.users["7"] = person("7", "service_user")
        self.users["8"] = person("8", email="external@notexample.org")

    def main_board(self):
        self.data["board"]["board_kind"] = self.rule["board_kind"] = "public"

    def test_open_main_is_not_a_subscription_list(self):
        self.main_board()
        roles = project_access(self.access, self.data)
        self.assertEqual(roles["roles"], {"1": "admin", "2": "member", "3": "member", "4": "viewer", "8": "member"})
        self.assertEqual(set(roles["members"]), {"1", "2", "3", "4"})
        self.assertIn("external_or_guest", roles["review"]["8"])
        self.assertEqual(roles["members"]["4"]["role"], "member")

    def test_internal_viewers_are_never_promoted_to_admin_or_granted_unrelated_boards(self):
        self.users["4"]["email"] = "Second@Other.Org"
        self.access["email_domains"].append("other.org")
        self.assertNotIn("4", project_access(self.access, self.data)["members"])
        self.rule.update(owners=["1", "4"], subscribers=["5", "8"])
        self.users["8"] = person("8", "view_only", email="outside@notother.org")
        roles = project_access(self.access, self.data)
        self.assertEqual(set(roles["members"]), {"1", "4"})
        self.assertEqual(roles["members"]["4"]["role"], "member")
        self.assertEqual(roles["members"]["4"]["email"], "second@other.org")
        self.assertIn("external_or_guest", roles["review"]["5"])
        self.assertIn("external_or_guest", roles["review"]["8"])
        self.rule.update(permissions="assignee", subscribers=["4"], owners=["1"])
        restricted = project_access(self.access, self.data)
        self.assertNotIn("4", restricted["members"])
        self.assertIn("restricted_board_permissions", restricted["review"]["4"])

    def test_closed_main_includes_workspace_teams_and_direct_board_exceptions(self):
        self.main_board()
        self.access["workspaces"]["74"].update(kind="closed", teams_subscribers=["12"])
        self.rule["subscribers"] = ["2"]
        self.assertEqual(set(project_access(self.access, self.data)["members"]), {"1", "2", "3"})
        self.rule["subscribers"] = []
        self.assertEqual(set(project_access(self.access, self.data)["members"]), {"1", "3"})

    def test_private_uses_only_board_users_and_teams_and_handles_former_authors(self):
        self.access["workspaces"]["74"]["users_subscribers"] = ["2"]
        self.rule.update(team_owners=["12"], subscribers=["5"], owners=["1", "99"])
        plan = build_plan(self.data, mapping(self.data), access=self.access)
        self.assertEqual(set(plan["access"]["members"]), {"1", "3"})
        self.assertEqual(plan["access"]["members"]["3"]["role"], "admin")
        self.assertEqual(plan["access"]["review"]["99"], ["owner_not_active"])
        self.assertFalse(plan["rows"][0]["assignees"])
        self.assertIn("Writer (2)", plan["rows"][0]["comments"][0]["html"])
        self.assertFalse(plan["report"]["blockers"])

    def test_unknown_edit_rules_do_not_promote_contributors(self):
        self.rule.update(team_subscribers=["-1"], permissions="assignee")
        audience = project_access(self.access, self.data)
        self.assertEqual(set(audience["members"]), {"1"})
        self.assertEqual(audience["roles"]["3"], "restricted")
        self.assertNotIn("5", audience["roles"])

    def test_viewers_retain_assignments_and_the_existing_operator_is_not_reprovisioned(self):
        self.main_board()
        self.users["2"]["kind"] = "view_only"
        config = mapping(self.data)
        mapped = build_plan(self.data, config, access=self.access)
        self.assertEqual(mapped["report"]["text_only"]["viewer_assignments"], 0)
        self.assertEqual(mapped["report"]["text_only"]["work_items_left_unassigned"], 0)
        self.assertEqual(mapped["rows"][0]["assignees"], ["writer@example.org"])
        self.assertEqual(mapped["rows"][0]["comments"][0]["author"], "writer@example.org")
        self.assertEqual(mapped["access"]["members"]["2"]["role"], "member")
        kept = build_plan(self.data, config, access=self.access, operator="Writer@example.org")
        self.assertEqual(kept["report"]["existing_operator"], "2")
        self.assertNotIn("2", kept["access"]["members"])
        self.assertEqual(kept["rows"][0]["assignees"], ["writer@example.org"])
        self.assertEqual(kept["report"]["text_only"]["assignments"], 0)
        self.users["2"]["email"] = "other@example.org"
        with self.assertRaisesRegex(ImportProblem, "Conflicting Monday email"):
            build_plan(self.data, config, access=self.access, operator="other@example.org")

    def test_changed_board_or_wrong_account_is_rejected(self):
        self.rule["board_kind"] = "public"
        with self.assertRaisesRegex(ImportProblem, "visibility"):
            project_access(self.access, self.data)
        self.access["account_id"] = "20"
        with self.assertRaisesRegex(ImportProblem, "another Monday"):
            prepare_access({"42": self.data}, self.access, ["example.org"])

    def test_access_command_reads_all_roster_pages_then_plans_offline(self):
        def api(q, **variables):
            page = variables.get("page")
            if q == queries.ACCESS_BOARD:
                return {
                    "boards": [
                        dict(self.rule, owners=[{"id": "1"}], team_subscribers=[{"id": "12"}] if page == 1 else [])
                    ]
                }
            if q == queries.ACCESS_WORKSPACE:
                return {
                    "workspaces": [
                        {
                            "id": "74",
                            "kind": "open",
                            "users_subscribers": [{"id": str(page)}] if page < 3 else [],
                            "owners_subscribers": [],
                            "teams_subscribers": [],
                            "team_owners_subscribers": [],
                        }
                    ]
                }
            if q == queries.ACCESS_USERS:
                return {
                    "users": [dict(self.users[str(page)], teams=[{"id": "12"}] if page == 3 else [])]
                    if page < 4
                    else []
                }
            return fetch(q, **variables)

        with tempfile.TemporaryDirectory() as tmp, patch.object(migrate, "request", api):
            folder = Path(tmp)
            pilot(folder / "42")
            result = migrate.execute(
                migrate.parser().parse_args(
                    ["snapshot-access", tmp, "--email-domain", "Other.ORG", "--email-domain", "example.org"]
                )
            )
            self.assertEqual(result["active_users"], 3)
            data = read(folder / "access.json")
            self.assertEqual(data["email_domains"], ["example.org", "other.org"])
            self.assertEqual(data["workspaces"]["74"]["users_subscribers"], ["1", "2"])
            report = migrate.execute(migrate.parser().parse_args(["plan-batch", tmp]))
            self.assertEqual(report["project_roles"], {"admin": 1, "member": 1})
            self.assertEqual(report["status"], "ready")

    def test_overlapping_membership_pages_cannot_be_accepted(self):
        def api(q, **variables):
            if q == queries.ACCESS_WORKSPACE:
                return {
                    "workspaces": [
                        {
                            "id": "74",
                            "kind": "open",
                            "users_subscribers": [{"id": "1"}],
                            "owners_subscribers": [],
                            "teams_subscribers": [],
                            "team_owners_subscribers": [],
                        }
                    ]
                }
            return fetch(q, **variables)

        with self.assertRaisesRegex(ImportProblem, "Overlap"):
            capture_access(api, [self.data["board"]])


class ReferencePlanTests(unittest.TestCase):
    def setUp(self):
        self.src = capture(fetch, "42")
        self.src["files"]["900"]["sha256"] = "a" * 64
        self.dst = copy.deepcopy(self.src)
        self.dst["board"]["id"] = "43"
        self.dst["files"] = {}
        root = next(i for i in self.dst["items"] if not i["parent_item"])
        root["board"]["id"] = "43"
        root["assets"] = []
        root["column_values"] = []
        root["updates"][1]["replies"][0]["assets"] = []
        root["updates"][0]["body"] = (
            '<p>before <a data-asset_id="900" href="https://example.org/private">note.txt</a> after</p>'
        )
        root["updates"][1]["body"] = (
            '<a href="https://example.org/private">See <img src="signed" data-asset_id="900"></a>'
        )
        root["blocks"].append({"type": "image", "content": {"assetId": "900"}})
        self.snapshots = {"42": self.src, "43": self.dst}
        self.access = access_for(self.snapshots)

    def test_comment_and_description_use_one_source_without_leaking_details(self):
        plan = build_plan(self.dst, mapping(self.dst), access=self.access)
        self.assertFalse(plan["report"]["blockers"])
        self.assertEqual(len(plan["report"]["file_references"]), 3)
        self.assertEqual(plan["report"]["counts"]["attachments"], 0)
        self.assertFalse(plan["files"])
        comments = plan["rows"][0]["comments"]
        for entry in comments[:2]:
            html = linked_comment(entry, {"900": "/pilot/file-references/opaque/"})
            self.assertIn('href="/pilot/file-references/opaque/"', html)
            self.assertNotRegex(html, "signed|note.txt|private|data-monday")
        self.assertRegex(comments[0]["html"], "before .*Attachment from another project.* after")
        src = build_plan(self.src, mapping(self.src), access=self.access)
        self.assertEqual(load_order({"43": plan, "42": src}), ["42", "43"])
        src["files"]["900"]["sha256"] = "b" * 64
        with self.assertRaisesRegex(ImportProblem, "changed"):
            load_order({"43": plan, "42": src})

    def test_rejects_multiple_sources_and_placeholder_overlap(self):
        other = copy.deepcopy(self.src)
        other["board"]["id"] = "45"
        with self.assertRaisesRegex(ImportProblem, "Ambiguous source"):
            reference_index({**self.snapshots, "45": other}, [])
        config = mapping(self.dst)
        config["allow_missing_assets"] = ["900"]
        with self.assertRaisesRegex(ImportProblem, "Only missing"):
            build_plan(self.dst, config, access=self.access)

    def test_explicit_recovery_cannot_copy_another_boards_asset(self):
        self.dst["recover_assets"] = ["900"]
        self.dst["files"] = copy.deepcopy(self.src["files"])
        with self.assertRaisesRegex(ImportProblem, "without recovering a copy"):
            reference_index(self.snapshots, [])

    def test_pilot_file_is_verified_without_including_the_pilot_in_the_new_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            pilot(directory)
            refs = reference_index({"43": self.dst}, [directory])
            self.assertTrue(refs["43"]["900"]["previous"])
            (directory / "files" / "900").write_bytes(b"edited")
            with self.assertRaisesRegex(ImportProblem, "Damaged source"):
                reference_index({"43": self.dst}, [directory])
