# One-time Monday to Plane migration

Start with **one representative active board**. Pick one with completed and open work, subitems,
custom columns, a conversation with replies and a file. Nothing runs in the Plane web app. There
is no scheduled sync, new API route or database migration. The extraction and mapping steps use
only Python 3.9+ and the standard library. The separate, operator-run load uses the deployed
Plane Python environment, models and object storage. It does not need a Plane token.

## 1. Inventory, backup and pilot

Use a Monday account that can read every intended board, including private boards. A
[personal V2 token](https://developer.monday.com/api-reference/docs/authentication) inherits
that account's access. Check the inventory with board owners; a missing board might be invisible
to this account. Don't paste tokens into chat, pass them as arguments, or commit exports.
Use a private directory outside the repository. The files and previews contain customer data.

From the repo root, in zsh:

```sh
umask 077
read -rs 'MONDAY_API_TOKEN?Monday API token: '
export MONDAY_API_TOKEN
python3 tools/monday-import/migrate.py inventory
```

Add `--workspace-id NUMBER` to restrict the list. Review the active and archived lists by
workspace. Select an active entry with `type: board`; entries with `type: sub_items_board`
store subitems of a parent board and must not be loaded as separate projects. Replace the
board ID below. The destination directory must be new or empty.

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
then downloads asset bytes to `files/<id>`. An API error with partial data stops capture. When
Monday requests a rate-limit delay the tool waits that long. If file download stops, repeat
`snapshot` with the same account, board and directory to resume from `pending.json`. Completed
files are checked against their saved hashes before reuse. If a file is damaged, move that
file out of the staging directory and resume to download it again.
The tool checks the board again after downloading files. If it changed during the transfer,
it refreshes the item and comment metadata and reuses bytes only for an identical file
inventory. If that inventory changed, the board changed during metadata collection, or a
cursor expired, freeze edits and recapture to a fresh directory.
Only `snapshot.json` plus `mapping.json` and the checked files form a usable input.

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
permissions, reactions and historical activity logs are not recreated. Formulas, mirrors and
rollups are static values, not live calculations. Each work item has a source link. Don't retire
Monday until board owners accept the differences and any separate archives.

Files repeated in a gallery and a comment are attached once per work item. If distinct files
on the same item share a name, their Monday IDs distinguish them. Original names remain in
the snapshot. Missing state mappings are blockers, not a request to use the project default.

### File policy

Use the API image with work-item attachment support. `ATTACHMENT_SIZE_LIMIT` is the maximum
file size in bytes; if unset it follows `FILE_SIZE_LIMIT`. Choose a value at least as large
as the largest file to load. Set it in the production Compose environment, or in both
`.env` and `apps/api/.env` for development. Rebuild the API, web and proxy images for the
change. Other uploads keep their original limit. HTML reports retain their original bytes
and filename and are served as downloads, not inline pages.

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

plane_import() {
  local step="$1"
  shift
  docker compose --env-file "$PLANE_ENV" -f docker-compose.prod.yml run --rm --no-deps \
    -e DJANGO_SETTINGS_MODULE=plane.settings.production -e ENABLE_READ_REPLICA=0 -e PYTHONPATH=/code \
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
comment descriptions. It avoids per-write HTTP activity fanout. Items inherit the project's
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
whole file. Open it signed out, set a password, then sign in with the Monday address. Plane's
password reset timeout applies; the file records the UTC expiry. To get fresh links, keep the
original signed receipt in the JSON and choose a new output filename:

```sh
account_import refresh-activations /private/activation-links.json --output /private/new-links.json
```

Refresh is read-only in Plane. It reports how many recipients it skipped: people who have set
a password or signed in, or whose account, address or memberships no longer qualify. A skipped
recipient does not block the rest. No file is written when nobody qualifies. Previous links
can still work until expiry or first successful password setup. Delete the private files after
everyone has joined.

## Tests and source contracts

From this directory, `python3 -B -m unittest -v test_migration` uses synthetic responses only.
For the database suite, in an isolated Plane test environment from `apps/api`:

```sh
DJANGO_SETTINGS_MODULE=plane.settings.test ENABLE_READ_REPLICA=0 \
  PYTHONPATH="$PWD/../../tools/monday-import" python -B manage.py test test_plane_import
```

The API is pinned to [2026-10](https://developer.monday.com/api-reference/docs/api-versioning).
Revalidate [the public schema](https://developer.monday.com/api-reference/docs/introduction-to-graphql)
before changing versions. Source contracts: [pagination](https://developer.monday.com/api-reference/docs/querying-board-items),
[active items](https://developer.monday.com/api-reference/reference/items-page),
[hierarchy](https://developer.monday.com/api-reference/docs/working-with-multi-level-boards),
[updates](https://developer.monday.com/api-reference/reference/updates),
[files](https://developer.monday.com/api-reference/reference/files-1),
[formula restrictions](https://developer.monday.com/api-reference/reference/formula),
[rate limits](https://developer.monday.com/api-reference/docs/rate-limits) and
[partial errors](https://developer.monday.com/api-reference/docs/error-handling).
