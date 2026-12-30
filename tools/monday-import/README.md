# One-time Monday to Plane migration

Start with **one representative active board**. Pick one with completed and open work, subitems,
custom columns, a conversation with replies and a file. The importer runs outside Plane;
there is no scheduled sync. For cross-project file references, deploy Plane's API and web
changes and apply migration `0139_attachment_references_and_project_access_requests` first.
The extraction and mapping steps use
only Python 3.9+ and the standard library. The separate, operator-run load uses the deployed
Plane Python environment, models and object storage. It does not need a Plane token.
For multiple boards, read **Batch cutover** before creating members or running any loads.

## 1. Inventory, backup and pilot

Use a Monday account that can read every intended board, including private boards. A
[personal V2 token](https://developer.monday.com/api-reference/docs/authentication) inherits
that account's access. Check the inventory with board owners; a missing board might be invisible
to this account. Don't paste tokens into chat, pass them as arguments, or commit exports.
Use a private directory outside the repository. The files and previews contain customer data.

Keep organization-specific titles outside the repository. Create
`$HOME/plane-migration/monday-profile.json` with the exact source names. For example:

```json
{
  "projects_workspace": "Projects",
  "secondary_workspace": "Product",
  "secondary_budget": "Product Budget"
}
```

The projects workspace contains the finance and time-off boards. The secondary workspace
has the second Tasks board and the status exceptions below. Use the same reviewed profile
for every command; do not put credentials in the profile. From the repo root, in zsh:

```sh
umask 077
export MONDAY_IMPORT_PROFILE="$HOME/plane-migration/monday-profile.json"
read -rs 'MONDAY_API_TOKEN?Monday API token: '
export MONDAY_API_TOKEN
python3 tools/monday-import/migrate.py inventory
```

Add `--workspace-id NUMBER` to restrict the list. Review the active and archived lists by
workspace.

Keep **My Team / Capacity** in the inventory, not in the project batch. When its item
count, item list and board-wide posts are all empty, `inventory` marks it with
`migration_action: inventory-only`. Running `snapshot` on it rechecks the board and
returns `skipped` without creating files. If the inventory says `review`, resolve the
new content or inconsistent counts before cutover. Do not create a Plane project for it.

### Archive CRM, financial boards and Time off outside Plane

Run once from a private working directory with the Monday token set as above. For example,
from the repo root:

```sh
IMPORTER="$PWD/tools/monday-import/migrate.py"
mkdir -p "$HOME/plane-migration"
(cd "$HOME/plane-migration" && python3 "$IMPORTER" archive-crm)
(cd "$HOME/plane-migration" && python3 "$IMPORTER" archive-budgets)
(cd "$HOME/plane-migration" && python3 "$IMPORTER" archive-time-off)
```

Each command writes a separate ZIP in its working directory:

- `monday-crm-<workspace-id>.zip`: all visible active boards in the `CRM` workspace.
- `monday-budgets-<workspace-id>.zip`: only `Budget Plan` and `Product Budget` in `Projects`.
  Both must be active and uniquely named. Formula results are saved as snapshot values.
  **Budget** is a regular project board: capture it separately with `snapshot` as below.
- `monday-time-off-<workspace-id>.zip`: only the active `Time off` board in `Projects`.
  The export stops if the board is missing or ambiguous. Keep this personnel archive
  separate from the project import and restrict it to authorized recipients.

Matching ignores case and surrounding spaces. If several workspaces match, add
`--workspace-id NUMBER`. Check the names and board IDs in the inventory before cutover.
Running `snapshot` on an archive-only board captures its entire archive group instead of
writing a project folder. No mapping, project, user, work item or custom field is created
in Plane. Exclude these boards from the batch. New loads require workspace information.

Each ZIP contains `manifest.json` and `boards/<id>/snapshot.json` for each selected board,
including empty boards. The snapshots retain source columns, items, subitems, relationships,
people, updates and replies. Downloaded files are under `boards/<id>/files/<asset-id>`;
the snapshots record their names and SHA-256 hashes. The tool verifies snapshots and files
before publishing the archive and will not overwrite an existing ZIP. Move it before rerunning.
The ZIP is private (mode `0600`), **not encrypted**. The CRM ZIP lists archived boards and
non-board objects as metadata only. Inaccessible, archived or deleted items and the content of
external links are not captured. Check the manifest against the inventory before losing access.

### Capture a project board

Select an active project entry with `type: board`; entries with `type: sub_items_board` store
subitems of a parent board and must not be loaded as separate projects. Replace the board
ID below. The destination directory must be new or empty.

```sh
BOARD=123456789
DATA="$HOME/plane-migration/$BOARD-pilot"
python3 tools/monday-import/migrate.py snapshot --board "$BOARD" "$DATA"
unset MONDAY_API_TOKEN
python3 tools/monday-import/migrate.py plan "$DATA"
python3 tools/monday-import/migrate.py plan "$DATA" --preview > "$DATA/preview.json"
```

The snapshot reads the board, not the whole account. It includes completed tasks that are still
on the board. It enumerates IDs before retrieving details, collects classic and nested subitems,
then downloads asset bytes to `files/<id>`. An API error with partial data stops capture.
Short rate limits follow Monday's reset time. A daily-limit error or a retry delay at least
as long as a [board cursor's lifetime](https://developer.monday.com/api-reference/docs/querying-board-items)
stops capture instead of sleeping with stale cursors. If file download stops, repeat
`snapshot` with the same account, board and directory to resume from `pending.json`. Completed
files are checked against their saved hashes before reuse. If a file is damaged, move that
file out of the staging directory and resume to download it again.
The tool checks the board again after downloading files. If it changed during the transfer,
it refreshes the item and comment metadata and reuses bytes only for an identical file
inventory. If that inventory changed, the board changed during metadata collection, or a
cursor expired, freeze edits and recapture to a fresh directory.
Only `snapshot.json` plus `mapping.json` and the checked files form a usable input.

An item description, update or reply can mention a Monday asset missing from the attachment
list. If the file exists elsewhere in the snapshot the plan links it automatically. For a
file belonging to another project, use `snapshot-access` in **Batch cutover**. Do not recover
it as an attachment in the referencing project. For a reviewed, missing local file only, repeat the capture in a fresh
folder with `--recover-asset ID` (repeat per ID). This uses Monday's asset API, never a URL from
post HTML. Unreturned IDs stop that recovery. For a reviewed ID where a placeholder
is acceptable, use `--recover-or-placeholder ID` instead. Repeat per approved ID.
If Monday returns the asset, download and verify it normally. If a successful query
omits it, the generated mapping permits a visible marker for that ID only. Review
`placeholder_assets` after capture and `missing_assets` in the plan. API, transfer and
checksum errors still stop capture. Supply the same options on resume. The manual
alternative after review is to list a missing ID in `allow_missing_assets`. External
images stay as alt text or an explicit marker.

For the actual cutover, have an admin take a separate
[Monday account backup including files](https://support.monday.com/hc/en-us/articles/360002543719-How-to-export-your-entire-account-s-data).
It excludes archived boards and workdocs; export needed docs separately. A
[board Excel export](https://support.monday.com/hc/en-us/articles/26989749858578-Export-from-monday-to-Excel)
alone misses subitem updates. The tool does **not** unarchive anything, discover archived
items on active boards, or restore deleted content. Decide how to handle these before cutover.

## 2. Review the mapping offline

Edit **only** `mapping.json`, then repeat `plan`. A nonzero exit means blocked or failed.
Reconcile top-level and total counts against Monday. Counts for work items include children;
comments include replies. Review warnings, state distribution, unstructured columns and preview
content, especially for custom statuses and calculated values. Review the destination project
membership separately. The board load never creates accounts, grants access or sends invitations.
Step 4 optionally enables password setup for existing imported placeholders.

| Mapping           | Behavior                                                                                                                                                                                                                                                                                                                                             |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Board             | One empty Plane project selected by UUID, with a matching audience.                                                                                                                                                                                                                                                                                  |
| `modules`         | Group ID to new, unique module name. Set a value to JSON `null` to keep the group as text instead. Children inherit the root group.                                                                                                                                                                                                                  |
| `users`           | Monday person ID to an existing active member's email. An empty string needs a decision. Explicit `null` preserves attribution as text, uses the operator for authorship and skips assignment. Teams are text only.                                                                                                                                  |
| `columns`         | Keyed by source board ID, then column ID. Classic subitems can have a separate schema. Change `to` and `values`, not the original IDs or types.                                                                                                                                                                                                      |
| Status            | Map `to` to `state` or `priority`, and each nonblank label in `values` to the exact Plane state name or one of `urgent`, `high`, `medium`, `low`, `none`. Without a state the project default applies.                                                                                                                                               |
| Other columns     | People: `assignees`; tags: `labels`; date: `start_date` or `target_date`; timeline: `timeline`; text/long text: `description`. Use `note` for text in the description.                                                                                                                                                                               |
| Connections       | `blocked_by` for dependencies and `relates_to` for linked items on this board. Out-of-board IDs stay in text. Scheduling lag and advanced dependency semantics are not replicated.                                                                                                                                                                   |
| Updates and files | Comments retain reply links, mapped authors, timestamps, tables, lists, emphasis, code and web links. Mentions become text. Images and file references become download links to work-item attachments with their original upload dates, not expiring Monday URLs. The operator owns the file records. Linked cloud files and docs remain references. |

The snapshot retains the queried source values, original update HTML, description blocks and
board-wide posts. It isn't a full account archive. Exact styling, view layouts, automations,
fine-grained permissions, reactions and historical activity logs are not recreated. Formulas, mirrors and
rollups are static values, not live calculations. Each work item has a source link. Don't retire
Monday until board owners accept the differences and any separate archives.

Files repeated in a gallery and a comment are attached once per work item. If distinct files
on the same item share a name, their Monday IDs distinguish them. Original names remain in
the snapshot. Missing state mappings are blockers, not a request to use the project default.

### Mapping decisions

- Duplicate group names get a group-ID suffix. Review the suggested module names.
- Inactive people and negative system IDs default to text attribution. Review unknown users
  individually. No access is inferred from historical authorship or assignment.
- Populated Status, State and Dev Status columns are workflow candidates per
  schema. When several compete, replace each `review` with `state` or `note` before loading.
  Leave only one authoritative state column. A blank mapping means the label is unfamiliar
  or its completion flag disagrees with the name; check the destination state group too.
  For the primary Status column in Product, the reviewed names take precedence
  over incorrect flags: Tasks (`To Do` open, `Done` complete) and Projects
  (`Planning` open, `Completed` complete). A completion date comes from the source
  status update when available, never the import time.
- In an authoritative workflow column, `CNN` means **Change not needed** and `RIP` means
  **Abandoned or obsolete**. Create each applicable state separately in Plane's
  **Cancelled** group before loading the affected projects. Check
  `required_state_groups` in the plan: a missing state or the wrong group blocks the load.
  The original code stays in the work item description and no completion date is set.
- `Tagged` means the change is in a build and ready for testing, not that tests passed.
  For `Dev Status`, create **Ready for testing** in Plane's **Started** group.
  A `Tagged` value in QA alone does not reopen a completed development item.
- Create **Implemented** in Plane's **Started** group.
  Requirements with `implemented` status stay open until verification is complete.
- Create **Cold** in Plane's **Backlog** group and **Waiting** in
  **Unstarted**. Both stay open. Only `Dev Status` sets the development state;
  `Waiting` in the QA column alone does not change it.
- Map `Blocked` in the main workflow to a separate **Blocked** state in **Started**.
  A QA blocker alone does not change the development state or create a dependency.
- Map `On hold`, `On Hold` and `Paused` in the main workflow to **On hold** in
  **Started**, distinct from **Blocked**. Preserve the original `Paused` label
  in the description. A QA pause does not change the development state.
- Create **Postponed** in **Backlog**.
  Deferred work stays open and separate from **On hold**.
- Map workflow `PoC` to **Proof of concept**
  in **Started**. Keep `PoC` in Target release and Version as notes, not workflow states.
- Create **Awaiting review** and **In review** separately in **Started**. The first
  covers `Awaiting Review` and `To be reviewed`; the second covers `Review` and
  `Under review`. The QA workflow is independent.
- Other open states: **Placeholder** in **Backlog**; **Planned** and **Information
  requested** (`IR (Info req)`) in **Unstarted**; **Planning**, **Refining** and
  **Under observation** in **Started**. Only create states listed by the project's plan.
  `Ready to start` and `Ready for Dev` use **Todo**. `Active`, `Fixing` and `Ongoing`
  use **In Progress**. `Fixed` uses **Done**.
- Leave `Moved to Feature Backlog` mapped to **Move review**
  (Unstarted). Only reviewed source IDs with confirmed destinations become **Moved**
  (Cancelled, not Done). Add the following field to the source board's `mapping.json`,
  replacing the example IDs with the reviewed board and item IDs:

  ```json
  {
    "feature_backlog_moves": { "board_id": "43", "matches": { "100": ["200", "201"] } }
  }
  ```

  Include both boards in the batch. Import and verify Feature backlog first. Each
  listed destination must exist on that board in the same workspace before the source board
  can load. Review the remaining `move_review` IDs in the plan. Subitems keep their
  own statuses; a parent's move does not close them. The batch link pass below
  adds one `relates_to` per distinct pair, including split moves.

- `Status Task` and `Test status` use the `label` role. They generate independent,
  filterable `QA: ...` and `Test result: ...` project labels. These are editable
  labels, not single-select state fields. Original values also remain in the
  description. Neither sets the development state, even on QA-only subitems.
  Older mapping files keep their original choices; review them before loading.
- A dropdown named Priority also supports `priority`. Critical variants suggest urgent.
  Standard priorities map directly. Other values, including `Prio 0` through `Prio 3`,
  default to project labels without assigning a priority. To override a mapping:

  ```json
  {
    "High": "high",
    "Critical": "urgent",
    "Custom": { "label": "Custom", "color": "#336699" },
    "NA": null
  }
  ```

  This example creates a native label for Custom and keeps NA as text; it does not assign
  either value a priority. Label colors use six-digit hex notation.

- When a schema has both Timeline and Start Date, the generated mapping sets
  `"fallback": true` on Start Date. Timeline takes precedence in either column
  order. The standalone date fills a missing start and stays in the description.
  Other conflicting dates block the load unless a fallback is explicitly selected.

### File policy

Use the API image with work-item attachment support. `ATTACHMENT_SIZE_LIMIT` is the maximum
file size in bytes; if unset it follows `FILE_SIZE_LIMIT`. Use the largest reviewed
`attachment_size_required` in the selected plans if greater than the service limit. Set it
**only on the one-shot API container** for every step, including verification. The examples
below show the optional override; omit the `-e ATTACHMENT_SIZE_LIMIT=...` line to inherit the
normal limit. No web, proxy or service changes are needed. HTML reports retain their original
bytes and filename and are served as downloads, not inline pages.

The importer streams files directly to object storage. Browser uploads also need a proxy
that accepts the whole multipart request. The bundled Caddy image includes the
[S3 form allowance](https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sigv4-HTTPPOSTForms.html)
on storage POSTs. If mounting the Caddyfile without its startup script, set `S3_POST_LIMIT`
to the larger file limit plus 20,480 bytes. Check any upstream ingress limit separately.

## 3. Check and load a disposable Plane project

Create a fresh manual project with **agent execution disabled**, enable Modules if mapped,
and add the intended members and any non-default states. Use a private project for private or
shareable boards. Check for existing module/label names that collide with the import. The
operator must be a human project admin. It is an attribution identity, not authentication:
run only on a trusted host with the intended Plane database and storage credentials.

Use the same Compose config, project name, env file and API image as the target deployment.
Example for this repo's production Compose file, from the repo root, with the reviewed snapshot
at an absolute path on this host. The extra process sees only read-only mounts of the CLI and
snapshot. No service is restarted. Replace the sample values first.

```sh
PLANE_ENV=/path/to/plane.env
WORKSPACE=example
PROJECT=00000000-0000-0000-0000-000000000000
OPERATOR=admin@example.org
IMPORT_BYTES="${REVIEWED_BYTES:?set from verified plans and the service limit}"

plane_import() {
  local step="$1"
  shift
  docker compose --env-file "$PLANE_ENV" -f docker-compose.prod.yml run --rm --no-deps \
    -e DJANGO_SETTINGS_MODULE=plane.settings.production -e ENABLE_READ_REPLICA=0 -e PYTHONPATH=/code \
    -e ATTACHMENT_SIZE_LIMIT="$IMPORT_BYTES" \
    -e MONDAY_IMPORT_PROFILE=/profile.json -v "$MONDAY_IMPORT_PROFILE:/profile.json:ro" \
    -v "$PWD/tools/monday-import:/importer:ro" -v "$DATA:/snapshot:ro" \
    api python -B /importer/migrate.py "$step" /snapshot \
    --workspace "$WORKSPACE" --project "$PROJECT" --operator "$OPERATOR" "$@"
}

plane_import check
```

`check` uses a read-only database transaction. Review the destination identity, permissions,
file limits and report. It doesn't test storage writes. Resolve blockers and run it again.
The digest binds the converted plan, asset hashes, project identity and visibility, membership
and states. Concurrent loads of the same board into one workspace are refused. **Only
`apply` writes board data**. Use the reviewed digest manually, never pipe it automatically.

```sh
plane_import apply --confirm REPLACE_WITH_REVIEWED_DIGEST
plane_import verify
```

The load uses Plane's model save paths for sequence numbers, manual task contracts and
comment descriptions. Mapped creators and assignees subscribe to future updates once per
item. An unmapped author does not subscribe the attribution operator. Importing history
does not enqueue activity notifications or email. Items inherit the project's
manual default, so a deliberate later mode switch can include them. One transaction covers
the board. The tool checks stored file bytes and record relationships before committing.
A repeat against a populated project is refused. `verify` independently reads back records
and attachment bytes. Run it immediately, before enabling agents or editing imported tasks.

On a normal write failure the database rolls back and the tool attempts to delete only its
new uploads. Object storage is not transactional: after a crash or uncertain commit, run
`verify` and reconcile storage before retrying. Don't delete an existing project or blindly
rerun. For production, back up Plane's database and storage together, freeze source edits,
take a fresh snapshot, recheck mappings and repeat the approved workflow. Review representative
tasks, dates, attachments, open/completed counts and user access in the UI before switching over.
Keep the source and backups until signoff; remove the private staging data when no longer needed.

## 4. Optional: convert existing placeholder members

Use this **after** verifying the board, before people start editing it. Keep the mapping used to
load it: `users` must point to `monday-<person ID>@plane.invalid` for the placeholders. The tool
checks the account names and IDs against the snapshot, uses only its Monday emails, and refuses
missing addresses, collisions, other domains, privileged or previously used accounts and members
of other projects. Ordinary email mappings and text-only attributions are not converted.

Check the app origin and password-login settings first. Use the running API's environment,
including the same persistent `SECRET_KEY`. The app URL must be HTTPS or a local test origin.
Loopback links only work on the machine running Plane. Generate links on the intended deployment,
not against another copy of its data. No email or invitation is sent.

```sh
DOMAIN=example.org
PRIVATE="$HOME/plane-migration/activation"
mkdir -m 700 "$PRIVATE"
plane_import check-accounts --email-domain "$DOMAIN"

# Only after reviewing the target, count, source addresses, site and digest:
account_import() {
  docker compose --env-file "$PLANE_ENV" -f docker-compose.prod.yml run --rm --no-deps \
    -e DJANGO_SETTINGS_MODULE=plane.settings.production -e ENABLE_READ_REPLICA=0 -e PYTHONPATH=/code \
    -e ATTACHMENT_SIZE_LIMIT="$IMPORT_BYTES" \
    -e MONDAY_IMPORT_PROFILE=/profile.json -v "$MONDAY_IMPORT_PROFILE:/profile.json:ro" \
    -v "$PWD/tools/monday-import:/importer:ro" -v "$DATA:/snapshot:ro" -v "$PRIVATE:/private" \
    api python -B /importer/migrate.py "$@"
}
account_import activate-accounts /snapshot --workspace "$WORKSPACE" --project "$PROJECT" \
  --operator "$OPERATOR" --email-domain "$DOMAIN" --confirm REPLACE_WITH_ACCOUNT_DIGEST \
  --output /private/activation-links.json
```

Conversion preserves user IDs, names, roles and history. Members land in their existing workspace
after sign-in. No password is assigned or email marked verified. A file creation or write failure
rolls back the batch; files are never overwritten. After a crash, check the database before using
any file. To re-run `verify`, use the reviewed mapping with only the converted members' addresses
changed to their Monday emails. Do not re-run the board load.

Keep the JSON private. **Send only the matching `activation_url` to each person**, never the
whole file. Open it signed out, set a password, then sign in with the Monday address. First-password
links last 14 days or until the account is claimed; the file records the UTC expiry. To get fresh links, keep the
original signed receipt in the JSON and choose a new output filename:

```sh
account_import refresh-activations /private/activation-links.json --output /private/new-links.json
```

Refresh is read-only in Plane. It reports how many recipients it skipped: people who have set
a password or signed in, or whose account, address or memberships no longer qualify. A skipped
recipient does not block the rest. No file is written when nobody qualifies. Previous links
can still work until expiry or first successful password setup. Delete the private files after
everyone has joined.

## Budget the source refresh before cutover

Keep the verified rehearsal snapshots and their `files/` folders private. Do not run a
second full download on the day of migration. Archive excluded boards separately, then
budget the project refresh using the previous batch (`access.json` and board directories).
Include a separate pilot with `--reference-snapshot` only if refreshing it too.

```sh
python3 "$IMPORTER" quota "$PREVIOUS_BATCH" --reference-snapshot "$PREVIOUS_PILOT"
```

By default this is offline. It checks cached file hashes and estimates GraphQL requests
per board, permissions, and the total with and without file reuse. To compare against a
known **remaining** daily balance, add `--remaining-calls NUMBER`. Alternatively add
`--check-account` for one read of [Monday's daily usage](https://developer.monday.com/api-reference/reference/platform-api)
where available. A missing balance is unknown, not zero or a fresh daily allowance.
An insufficient balance or an unavailable `--check-account` balance exits nonzero.
The daily counter can lag even after successful reads. Do not start a production
switch based on `estimate_fits`. An estimate that fits is not a reservation:
additional pages, edits, retries, other integrations and complexity charges can consume
more. Inventory and archive calls are separate. [Daily limits](https://developer.monday.com/api-reference/docs/rate-limits)
reset at 00:00 UTC. Stage boards in separate windows if needed.

1. Keep the existing system available. Agree a source edit freeze for the final capture.
   Refresh into **new** directories, using the same reviewed recovery flags per board:

   ```sh
   python3 "$IMPORTER" snapshot --board "$BOARD" \
     --reuse-files-from "$PREVIOUS_BATCH/$BOARD" "$BATCH/$BOARD"
   ```

   Every refresh reads current items, comments, file metadata and IDs. Only bytes with
   identical account, board, asset metadata and SHA-256 are reused. Missing, changed or
   damaged cache entries are downloaded. Review the new mapping against the previous
   mapping, including approved move links. Never reuse old access rules or Plane IDs.

2. Keep finished snapshots across quota resets. If capture stopped during metadata reads,
   restart that board with fresh cursors. For a pending download, resume as above. Recheck
   the full inventory, including subitem boards, after the freeze. Recapture changed boards;
   timestamps alone cannot establish that all comments or permissions are current.
3. Capture permissions, then **unset the Monday token**. Run `plan-batch`, review the
   results and check file hashes before touching the destination. Project loading, link
   creation, account provisioning and verification are entirely offline from Monday.
   Do not retire the source or switch users until the destination passes verification.

## Batch cutover

Use this instead of creating placeholders for a set of new boards. Keep each board separate,
even where titles or files overlap. Create **empty, private manual projects** and their states
first. The operator must be a workspace admin and a project admin on every target. The source
must be one Monday account. Keep edits, agent execution and membership changes paused.

For the two Monday boards called **Tasks**, use the `required_project_name` shown by
`inventory`, `snapshot` and `plan`. The importer checks the name of the selected project
before granting memberships or loading data. It does not create or rename projects.

| Monday workspace | Plane project | Connections in the reviewed inventory |
| ---------------- | ------------- | ------------------------------------- |
| My Team          | My Team Tasks | 1 to Epics, 2 to Sprints              |
| Product          | Product Tasks | 6 to Projects                         |

Include all five boards in the batch. Keep these connection columns mapped to
`relates_to`. Compare `check-links` with the nine distinct pairs above, investigate
differences against the latest Monday snapshot, and run `verify-links` after applying.
Use board IDs and project UUIDs, never the shared source title, to match the projects.

1. Run the separate archives first. Capture each nonempty project board into
   `$BATCH/<board-id>/` and review its mapping. Keep already imported projects outside this
   directory. With the token from step 1, capture the access rules once for the whole batch.
   Supply one `--reference-snapshot` per previously imported folder that owns linked files.
   Do not use the recovery flags for cross-project files. Repeat `--email-domain` for each
   approved internal domain. Use the same set throughout capture, preview and provisioning.
   For example, in zsh or bash:

   ```sh
   BATCH="$HOME/plane-migration/cutover"
   DOMAINS=(--email-domain example.org --email-domain example.net)
   OPERATOR=admin@example.org
   python3 tools/monday-import/migrate.py snapshot-access "$BATCH" "${DOMAINS[@]}" \
     --reference-snapshot "$PREVIOUS_BOARD_DIRECTORY"
   unset MONDAY_API_TOKEN
   python3 tools/monday-import/migrate.py plan-batch "$BATCH" --operator "$OPERATOR"
   ```

   This writes a private `access.json` with active people, team membership, board rules and
   file origins. The plan runs offline. Keep the whole directory together. Re-capture
   permissions if the audience or source boards change; do not edit the captured facts.
   Review the source roster against the project owners' expectations. The token can only
   see its own account's visible data.
   - Main boards in open workspaces include all active non-guest account users, even
     non-subscribers. Closed workspaces use the workspace users and teams plus direct board
     access. Private and shareable boards use their own subscribers, teams and owners.
   - Active internal board owners with edit rights map to project admins; eligible editors
     and **internal viewers** map to standard, write-capable Plane members. A viewer
     never becomes a project admin from this mapping, even if listed as a board owner.
     Monday account admins are not automatically Plane workspace or project admins.
     Domains match exactly, not by suffix. No access is based on authorship.
   - Guests, external addresses and unsupported restricted roles are held for review.
     Check `text_only`: their bylines and assignment
     names stay in the text, not as grants. An exact matching viewer who is already
     the Plane import administrator can retain assignments without any role change.
     Use the same `--operator` for preview and load. Inactive owners require a replacement
     or an explicit choice to keep only the existing project administrator.
   - Check the proposed roles, missing files, `file_references`, relationships and
     `load_order`. A linked file stays on its original work item. The target receives
     an opaque relative link, not the filename, file bytes or a pre-signed URL. The
     original must be identifiable by Monday account, board, item and file ID in the
     same Plane workspace and its stored bytes must match. Links do not grant access.
     Apply the Plane database migration and deploy the API and web changes together.
     Members can use **Copy reference link** in the attachment menu. Other workspace
     members can request access to the source project. Project admins review requests
     in **Project settings > Members**.

   Create `$BATCH/batch.json` using the UUIDs of the empty private projects:

   ```json
   {
     "excluded_users": [],
     "projects": {
       "42": { "project": "00000000-0000-0000-0000-000000000042" },
       "43": { "project": "00000000-0000-0000-0000-000000000043" }
     }
   }
   ```

   **Decide exclusions before provisioning.** Put Monday user ID strings in `excluded_users`
   to omit people across the entire permission-mapped batch, then rerun `plan-batch` and
   `check-members`. Their attribution remains as text. This does not revoke existing access.
   Keep this file and `access.json` together for all load and verification steps.
   Do not include manual `members` arrays with `access.json`. Only batches without a
   permission snapshot use explicit `members` arrays per board; those must match all
   mapped authors and assignees. Existing access is never silently revoked.

2. Set the variables from step 3 and the site settings from step 4. Use this wrapper once
   for the whole batch. Keep previews and the activation directory private.

   ```sh
   PRIVATE="$HOME/plane-migration/batch-activation"
   mkdir -m 700 "$PRIVATE"
   plane_batch() {
     local step="$1" batch_path=/batch
     shift
     case "$step" in
       check|apply|verify) batch_path="/batch/${BOARD:?select a board}" ;;
     esac
     docker compose --env-file "$PLANE_ENV" -f docker-compose.prod.yml run --rm --no-deps \
       -e DJANGO_SETTINGS_MODULE=plane.settings.production -e ENABLE_READ_REPLICA=0 -e PYTHONPATH=/code \
       -e ATTACHMENT_SIZE_LIMIT="$IMPORT_BYTES" \
       -e MONDAY_IMPORT_PROFILE=/profile.json -v "$MONDAY_IMPORT_PROFILE:/profile.json:ro" \
       -v "$PWD/tools/monday-import:/importer:ro" -v "$BATCH:/batch:ro" -v "$PRIVATE:/private" \
       api python -B /importer/migrate.py "$step" "$batch_path" --workspace "$WORKSPACE" --operator "$OPERATOR" "$@"
   }
   plane_batch check-members "${DOMAINS[@]}"
   ```

   The preview also checks relationship endpoints and lists connected boards with different
   projected memberships. Decide which links to keep before loading anything. Review the
   list of names, addresses, new accounts and projects to grant. Existing accounts
   must already be active workspace members. The tool does not upgrade roles or reactivate users.
   Check `viewer_members` (viewers gaining normal member rights), `existing_exceptions`
   (the import admin), `unconfirmed_emails` and `withheld`. Existing accounts gain access
   when provisioned, without a new invitation. Withholding a link is not an access control.
   Verify each flagged internal address and the access/assignment exceptions with the owner.
   Only after approval, add the exact Monday ID strings as top-level arrays
   `reviewed_unconfirmed` and `reviewed_withheld` in `batch.json`, respectively. An approval
   of withheld IDs does **not** grant them access. Rerun the preview before confirming.
   By default, only **new** accounts get password setup links. No file is written if
   there are no eligible recipients. Follow step 4 for private distribution and refresh.
   The importer sends no email. After verification, distribute links manually or use the
   [instance admin's reviewed activation emails](../../docs/microsoft-365-email.md#optional-activation-emails).

   **Unclaimed pilot accounts:** adding project memberships invalidates the old receipt
   for future refreshes. To keep these users eligible, place the original signed file in
   `$PRIVATE` and pass `--previous-activations /private/pilot-links.json` to **both**
   `check-members` and `provision-members` before granting access. Review the
   `renewed_users` Monday IDs alongside the new accounts. Only unclaimed users gaining
   memberships whose existing access still matches the receipt are included. The new
   private output covers both sets of recipients and binds subsequent refreshes to all
   their approved roles, including the pilot. Use a new filename; keep the original private.

   ```sh
   plane_batch provision-members "${DOMAINS[@]}" --confirm REVIEWED_MEMBER_DIGEST \
     --output /private/new-members.json
   ```

3. Use the batch wrapper for **each** board in `load_order` so that the parent
   `access.json` stays mounted. Do not mount only one board as in the standalone pilot.
   Set `BOARD` to its Monday ID and `PROJECT` to its matching UUID. Each board commits
   separately. Do not retry a board that already loaded.

   ```sh
   plane_batch check --project "$PROJECT"
   plane_batch apply --project "$PROJECT" --confirm REVIEWED_BOARD_DIGEST
   plane_batch verify --project "$PROJECT"
   ```

4. Run `plane_batch check-links`. Connections are matched by original item ID, not title.
   Missing or ambiguous endpoints stop the pass. Opposite directions collapse into one native
   `relates_to` relationship. For intentionally text-only connections, choose `note` in
   the original mapping **before** the board load.

   If the projects have different active members, review who may see the related work items.
   Align access, or, only if approved, add e.g. `"allow_different_members": [["42", "43"]]`
   alongside `projects` in `batch.json` and rerun the preview. No project access is granted
   by the links step. Review the counts and fresh digest before writing:

   ```sh
   plane_batch apply-links --confirm REVIEWED_LINK_DIGEST
   plane_batch verify-links
   ```

   The link pass verifies the imported records and checks cross-project edges in both
   directions. It does not replace the per-board byte checks. Rechecking and applying
   again skips existing identical edges and rejects conflicting or duplicate relationships.

## Tests and source contracts

From this directory, `python3 -B -m unittest -v test_migration test_access` uses synthetic responses only.
For the database suite, in an isolated Plane test environment from `apps/api`:

```sh
DJANGO_SETTINGS_MODULE=plane.settings.test ENABLE_READ_REPLICA=0 \
  PYTHONPATH="$PWD/../../tools/monday-import" python -B manage.py test test_plane_import
```

The API is pinned to [2026-10](https://developer.monday.com/api-reference/docs/api-versioning).
Revalidate [the public schema](https://developer.monday.com/api-reference/docs/introduction-to-graphql)
before changing versions. Source contracts: [users](https://developer.monday.com/api-reference/reference/users),
[boards](https://developer.monday.com/api-reference/reference/boards),
[workspaces](https://developer.monday.com/api-reference/reference/workspaces),
[workspace permissions](https://support.monday.com/hc/en-us/articles/360019180359-Workspace-permissions),
[pagination](https://developer.monday.com/api-reference/docs/querying-board-items),
[active items](https://developer.monday.com/api-reference/reference/items-page),
[hierarchy](https://developer.monday.com/api-reference/docs/working-with-multi-level-boards),
[updates](https://developer.monday.com/api-reference/reference/updates),
[files](https://developer.monday.com/api-reference/reference/files-1),
[formula restrictions](https://developer.monday.com/api-reference/reference/formula),
[rate limits](https://developer.monday.com/api-reference/docs/rate-limits) and
[partial errors](https://developer.monday.com/api-reference/docs/error-handling).
