"""Coordinated pre- and post-import steps for explicitly selected private projects."""

import uuid
from collections import Counter

from access import email_domains
from accounts import monday_email, pending, receipt_members, save_links, site
from destination import Destination, check_length, fingerprint, normal
from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Q
from django.db.models.functions import Lower
from plane.db.models import IssueRelation, Profile, ProjectMember, User, WorkspaceMember
from plane.db.models.project import ROLE, ProjectNetwork
from plane.db.models.user import get_default_onboarding
from planning import external_pairs, load_order, load_plan
from source import number, read, require


def load_batch(folder, *, operator=None):
    config = read(folder / "batch.json")
    entries = config["projects"]
    require(entries, "Choose at least one board")
    access = read(folder / "access.json") if (folder / "access.json").is_file() else None
    require(access or not config.get("excluded_users"), "excluded_users requires a Monday permission snapshot")
    if access:
        require(entries.keys() == access["boards"].keys(), "Project selection and permission snapshot differ")
    plans, projects = {}, {}
    accounts = set()
    for board, entry in entries.items():
        projects[board] = uuid.UUID(entry["project"])
        plan = load_plan(folder / number(board), include_members=True, operator=operator)
        require(plan["report"]["board_id"] == board, f"Snapshot does not match board {board}")
        require(not plan["report"]["blockers"], f"Resolve plan blockers for board {board}")
        if access:
            require("members" not in entry, "Do not combine manual member lists with Monday permissions")
        else:
            members = entry.get("members")
            require(
                isinstance(members, list)
                and len(members) == len(set(members))
                and set(members) == plan["members"].keys(),
                f"Board {board}: approved IDs must match mapped Monday members; use null for attribution only",
            )
        accounts.add(plan["source"].rsplit(":", 1)[0])
        plans[board] = plan
    require(len(accounts) == 1, "Use only one Monday account in a batch")
    require(len(set(projects.values())) == len(projects), "Use a separate Plane project per board")
    load_order(plans)
    approved = set()
    for pair in config.get("allow_different_members", []):
        require(isinstance(pair, list) and len(pair) == 2 and set(pair) <= entries.keys(), "Invalid board pair")
        approved.add(tuple(sorted(pair)))
    return plans, projects, approved


def run_batch(args):
    require(not settings.DATABASE_ROUTERS, "Disable read replicas for the one-shot process (ENABLE_READ_REPLICA=0)")
    plans, projects, approved = load_batch(args.folder, operator=args.operator)
    boards, pairs = external_pairs(plans)
    counts = Counter(tuple(sorted((boards[a], boards[b]))) for a, b in pairs)
    require(approved <= counts.keys(), "Only connected board pairs may be approved")
    writing = args.command in ("provision-members", "apply-links")
    membership = args.command in ("check-members", "provision-members")
    with transaction.atomic(durable=True):
        if not writing:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
        targets = {}
        for board, project_id in sorted(projects.items(), key=lambda pair: pair[1]):
            plan = plans[board]
            targets[board] = target = Destination(
                plan,
                args.workspace,
                project_id,
                args.operator,
                writing=writing,
                verifying=not membership,
                proposed={normal(p["email"]) for p in plan["members"].values()} if membership else None,
            )
            require(target.project.network == ProjectNetwork.SECRET.value, f"Board {board} needs a private project")
        if membership:
            return members(args, targets, counts, writing)
        return links(args, targets, pairs, counts, approved)


def identities(targets, domains):
    people, email_ids = {}, {}
    for board, target in targets.items():
        for key, person in target.plan["members"].items():
            email = monday_email(person, domains)
            name = person["name"].strip()
            check_length(User, "display_name", name, f"Monday member {key}")
            require(email_ids.setdefault(email, key) == key, "Duplicate Monday email across IDs")
            entry = people.setdefault(key, {"email": email, "name": name, "boards": [], "project_roles": {}})
            require((email, name) == (entry["email"], entry["name"]), f"Conflicting Monday identity for {key}")
            entry["boards"].append(board)
            entry["project_roles"][board] = person.get("role", "member")
    return people


def members(args, targets, counts, writing):
    first = next(iter(targets.values()))
    workspace = first.project.workspace
    domains = email_domains(args.email_domain)
    if "access" in first.plan:
        captured = email_domains(read(args.folder / "access.json")["email_domains"])
        require(domains == captured, "Permission email domains changed")
    people = identities(targets, domains)
    emails = {entry["email"] for entry in people.values()}
    users = User.objects.annotate(address=Lower("email")).filter(address__in=emails).order_by("pk")
    if writing:
        users = users.select_for_update()
    existing = {normal(u.email): u for u in users}
    require(len(existing) == len(users), "Ambiguous Plane email")
    user_ids = {u.pk for u in users} | {first.operator.pk}
    workspace_members = WorkspaceMember.objects.filter(workspace=workspace, member_id__in=user_ids)
    project_members = ProjectMember.objects.filter(
        project__in=[t.project for t in targets.values()], member_id__in=user_ids
    )
    if writing:
        workspace_members = workspace_members.select_for_update()
        project_members = project_members.select_for_update()
    roles = {m.member_id: m.role for m in workspace_members if m.is_active}
    require(roles.get(first.operator.pk) == ROLE.ADMIN.value, "Provisioning requires a workspace admin")
    assigned = {(m.project_id, m.member_id): m for m in project_members}
    audiences = {board: set(target.roles) for board, target in targets.items()}
    unconfirmed = set()
    withheld = set()
    viewer_members = set()
    text_only = Counter()
    existing_exceptions = {}
    for board, target in targets.items():
        if "access" not in target.plan:
            continue
        access = target.plan["access"]
        withheld.update(access["roles"].keys() - access["members"].keys() - {access["existing_operator"]})
        text_only.update(target.plan["report"]["text_only"])
        expected = set()
        for key in target.plan["members"]:
            email = people[key]["email"]
            if email in existing:
                expected.add(str(existing[email].pk))
            if access["roles"][key] == "viewer":
                viewer_members.add(key)
            if "email_unconfirmed" in access["review"].get(key, []):
                unconfirmed.add(key)
        additional = sorted(audiences[board] - expected)
        if additional:
            existing_exceptions[board] = additional
        require(not (set(additional) - {str(first.operator.pk)}), f"Board {board}: unexpected existing Plane members")
    for key, entry in people.items():
        user = existing.get(entry["email"])
        if user:
            require(
                user.is_active and not user.is_bot and roles.get(user.pk, 0) >= ROLE.MEMBER.value,
                f"Monday member {key}: existing Plane account is not an active workspace member",
            )
        entry["existing_user"] = str(user.pk) if user else None
        entry["add_to"] = []
        for board in entry["boards"]:
            member = assigned.get((targets[board].project.pk, user.pk)) if user else None
            requested = ROLE[entry["project_roles"][board].upper()].value
            if member is None:
                require(
                    not user or roles[user.pk] != ROLE.ADMIN.value or requested == ROLE.ADMIN.value,
                    f"Review workspace admin privileges for {key} on {board}",
                )
                entry["add_to"].append(board)
                audiences[board].add(entry["existing_user"] or f"monday:{key}")
            else:
                compatible = member.role == requested if "access" in targets[board].plan else member.role >= requested
                require(
                    member.is_active and (compatible or user.pk == first.operator.pk),
                    f"Review project role for {key} on {board}",
                )
    new = sum(entry["existing_user"] is None for entry in people.values())
    renewals = {}
    if args.previous_activations:
        previous_workspace, prior, eligible, _ = receipt_members(args.previous_activations, lock=writing)
        require(str(previous_workspace) == str(workspace.pk), "Activation receipt is for a different workspace")
        allowed = {str(user.pk) for user in eligible}
        renewals = {
            key: prior[entry["existing_user"]]
            for key, entry in people.items()
            if entry["add_to"] and entry["existing_user"] in allowed
        }
    origin = site() if new or renewals else None
    result = {
        "projects": {board: target.identity for board, target in targets.items()},
        "new_accounts": new,
        "renewed_users": sorted(renewals),
        "new_memberships": sum(len(entry["add_to"]) for entry in people.values()),
        "different_members": [[a, b] for a, b in sorted(counts) if audiences[a] != audiences[b]],
        "unconfirmed_emails": sorted(unconfirmed),
        "withheld": sorted(withheld),
        "viewer_members": sorted(viewer_members),
        "text_only": dict(text_only),
        "existing_exceptions": existing_exceptions,
        "access_review": {b: t.plan["access"]["review"] for b, t in targets.items() if "access" in t.plan},
        "site": origin,
        "email_domains": domains,
        "lifetime_seconds": settings.ACCOUNT_ACTIVATION_TIMEOUT if origin else None,
    }
    digest = fingerprint(
        ["members", result, people, renewals, {k: t.digest for k, t in targets.items()}, sorted(roles.items())]
    )
    if not writing:
        return dict(result, status="ready", confirm=digest, people=people)
    require(args.confirm == digest, "Members or target changed. Run check-members again")
    config = read(args.folder / "batch.json")
    require(
        set(config.get("reviewed_unconfirmed", [])) == unconfirmed,
        "Review the unconfirmed internal email addresses before granting access",
    )
    require(
        set(config.get("reviewed_withheld", [])) == withheld,
        "Review withheld access and text-only assignments before granting access",
    )
    recipients, scopes = {}, {}
    for key, entry in people.items():
        user = existing.get(entry["email"])
        if not user:
            user = User(email=entry["email"], username=uuid.uuid4().hex, display_name=entry["name"])
            user.set_unusable_password()
            user.save(force_insert=True)
            Profile.objects.create(
                user=user,
                last_workspace_id=workspace.pk,
                is_onboarded=True,
                onboarding_step=dict.fromkeys(get_default_onboarding(), True),
            )
            WorkspaceMember.objects.create(workspace=workspace, member=user, role=ROLE.MEMBER.value)
        if entry["existing_user"] is None or key in renewals:
            recipients[str(user.pk)] = user.email
            scopes[str(user.pk)] = {
                **renewals.get(key, {}),
                **{str(targets[b].project.pk): ROLE[entry["project_roles"][b].upper()].value for b in entry["add_to"]},
            }
        for board in entry["add_to"]:
            ProjectMember.objects.create(
                project=targets[board].project, member=user, role=ROLE[entry["project_roles"][board].upper()].value
            )
    if not recipients:
        return dict(result, status="provisioned", links=0)
    eligible = pending(workspace.pk, recipients, scopes, lock=True)
    require(len(eligible) == new + len(renewals), "Activation recipients do not match approved memberships")
    return dict(result, status="provisioned", **save_links(args.output, origin, workspace.pk, eligible, scopes))


def existing_pairs(issues, expected):
    keys = {issue.pk: key for key, issue in issues.items()}
    rows = IssueRelation.objects.filter(Q(issue_id__in=keys) | Q(related_issue_id__in=keys)).exclude(
        issue__project_id=F("related_issue__project_id")
    )
    found = set()
    for row in rows:
        require(row.issue_id in keys and row.related_issue_id in keys, "Cross-project relationship outside this batch")
        key, other = keys[row.issue_id], keys[row.related_issue_id]
        pair = tuple(sorted((key, other)))
        require(
            pair in expected
            and pair not in found
            and row.relation_type == "relates_to"
            and row.project_id == issues[key].project_id
            and row.workspace_id == issues[key].workspace_id,
            f"Conflicting cross-project relationship {key}/{other}",
        )
        found.add(pair)
    return found


def links(args, targets, pairs, counts, approved):
    issues = {}
    for target in targets.values():
        issues.update(target.verify(check_bytes=False))
    missing = sorted(pairs - existing_pairs(issues, pairs))
    different = {(a, b) for a, b in counts if targets[a].roles.keys() != targets[b].roles.keys()}
    result = {
        "projects": {board: target.identity for board, target in targets.items()},
        "pairs": len(pairs),
        "missing": len(missing),
        "connections": [
            {"boards": [a, b], "count": n, "different_members": (a, b) in different}
            for (a, b), n in sorted(counts.items())
        ],
    }
    if different - approved:
        message = "Projects have different members; review access and explicitly approve each board pair"
        require(args.command == "check-links", message)
        return dict(
            result,
            status="blocked",
            blockers=[message],
            approvals_needed=[list(p) for p in sorted(different - approved)],
        )
    if args.command == "verify-links":
        require(not missing, f"Missing {len(missing)} cross-project relationships")
        return dict(result, status="verified")
    digest = fingerprint(
        ["links", result, missing, {k: t.digest for k, t in targets.items()}, {k: i.pk for k, i in issues.items()}]
    )
    if args.command == "check-links":
        return dict(result, status="ready", confirm=digest)
    require(args.confirm == digest, "Relationships or target changed. Run check-links again")
    operator = next(iter(targets.values())).operator
    IssueRelation.objects.bulk_create(
        [
            IssueRelation(
                project_id=issues[a].project_id,
                workspace_id=issues[a].workspace_id,
                created_by=operator,
                issue=issues[a],
                related_issue=issues[b],
                relation_type="relates_to",
            )
            for a, b in missing
        ]
    )
    require(existing_pairs(issues, pairs) == pairs, "Cross-project relationship mismatch")
    return dict(result, status="linked", created=len(missing), missing=0)
