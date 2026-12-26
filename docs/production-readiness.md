# Production readiness: manual project launch

Review date: 2026-12-26. Base: `origin/main` at `9797f038d` (through PR #14).
**Hold invitations and the live Monday import.** The candidate passed the isolated
rehearsal below. It has not been deployed. Existing VPS settings do not automatically
select the new storage server or broker.

## Launch gates

1. **Redirect HTTP before onboarding.** Configure a [Cloudflare Single Redirect](https://developers.cloudflare.com/rules/url-forwarding/single-redirects/create-dashboard/)
   scoped to the Plane hostname: `http://<host>/*` to `https://<host>/${1}`, preserve the
   query string, status 308. The candidate also redirects [forwarded HTTP](https://developers.cloudflare.com/fundamentals/reference/http-headers/#x-forwarded-proto)
   to the configured HTTPS origin. Keep the listener private. Verify the public result,
   not just the origin, before distributing links.
2. **A clean rebuild or restore of main failed.** Corepack selected a different pnpm
   version during the image build, and the unversioned `minio/minio` pull was denied.
   The deployer pulls infrastructure before migrations. Preserve the running storage
   image and explicitly select and test the replacement before deploying.
3. **Prove recovery on a copy of the real backup.** Validating compressed streams
   for the database dump and volume archives does not prove that the
   database, uploads, broker and encrypted mail settings can be recovered together.
4. **Test two-step sign-in.** Verify Microsoft 365 delivery and administrator
   recovery before requiring codes or activating the team.

## Release sequence

### Prepare and rehearse

- Review and ship the candidate as one tested release. Save the previous application
  images, storage image (including its ID), release configuration and broker node name.
  Keep the private environment and original `SECRET_KEY` separately protected. Both
  API and workers need the same secret to read the stored mail certificate.
- Restore a **copy** of a consistent VPS backup into an isolated network with no
  external mail, webhooks or agent connections. Verify workspace and project counts,
  active memberships, issue and comment totals, an attachment download and checksum,
  and that the configured mail credential can be read without sending. Keep the
  original backup untouched. Do not copy production credentials into this repository.
- Copy only the reviewed `PLANE_STORAGE_IMAGE` and `PLANE_RABBITMQ_4_IMAGE`
  values from [the production example](../.env.production.example)
  into the candidate environment. Never replace the deployed environment with the
  example. Check the exact pinned [Silo](https://github.com/pgsty/silo) image against
  the restored uploads. Keep the same bucket, credentials and volume mount.
- Validate the candidate with
  `docker compose --env-file "$PLANE_ENV" -f docker-compose.prod.yml --profile migrate config --quiet`
  and pre-pull the selected infrastructure images. Build all app images before the
  maintenance window. The [Django 5.2 LTS](https://www.djangoproject.com/download/)
  upgrade includes a migration recording existing many-to-many metadata.
- Rehearse PostgreSQL 15.7 to 15.20 and review the [index maintenance notes](https://www.postgresql.org/docs/release/15.20/).
  Check which index types, operator classes and extensions the target schema uses.

### Cut over without losing queued work

1. Hold ingress and stop producers (including the API and Beat). Let the old worker
   drain. Check RabbitMQ ready and unacknowledged message counts **and** Celery
   active, reserved and scheduled tasks. Stop if anything is outstanding. Stop the
   worker and broker, then take a final consistent backup before changing services.
2. Setting `PLANE_RABBITMQ_4_IMAGE` selects the stable node name `rabbit@plane-mq`
   and a separate Compose volume, `rabbitmq_data_v4`. Verify it is fresh for the
   first 4.4 start. Retain the old `rabbitmq_data` volume and original node name
   for rollback. Update backup coverage to include the new volume. Do not point
   4.4 at 3.13 data for an in-place upgrade. If the broker cannot be drained,
   plan a [supported upgrade path](https://www.rabbitmq.com/docs/upgrade)
   instead. [Broker restores](https://www.rabbitmq.com/docs/backup) need the original
   node identity, not a new random container hostname. Upgrade the worker with the
   broker: the old Celery worker failed to consume on 4.4 even though the broker
   was healthy.
3. Start the selected infrastructure. Run the normal `--profile migrate run --rm migrator`
   step, then start the application and workers. Check `manage.py migrate --check`,
   service health, a real queue consumer and a completed job. A running container
   alone is insufficient. Cold starts now wait for the API, Web, Admin, Spaces and
   Live health checks; keep maintenance in place for in-service restarts too.
4. Test public HTTP with a harmless path and query (no personal data or real tokens).
   Expect one redirect to the **same path and query** on HTTPS, then a successful
   page load. Check HTTPS `/`, `/god-mode/`, `/spaces/`, `/live/health/` and
   `/api/instances/`. Test a sign-in, a manual work item, a comment, the recipient's
   inbox, and an attachment upload and download.
5. Follow [Microsoft 365 setup](microsoft-365-email.md). With authorization, confirm
   receipt of a real test message, not just provider acceptance. Keep a working admin
   session open. With **Passwords** enabled and **Unique codes** off, use **Instance
   admin > Authentication > Email two-step verification**. Confirm the setup code.
   Test a fresh admin and member login, repeat with and without browser trust, and
   revoke trust. Confirm recovery access before closing the original admin session.

### Import and open access

- Keep projects manual. Leave agent execution and external runtimes off until their
  separate environment and provider checks pass. Automated contract tests do not
  establish that a real remote Codex host is connected.
- Freeze Monday edits for the final capture. [Budget the refresh](../tools/monday-import/README.md#budget-the-source-refresh-before-cutover)
  first, refresh inventory and snapshots, and reconcile missing files and approved
  exceptions. Keep CRM and Time off in separate archives. Verify the team accepts
  QA and test results as editable labels, not enforced single-select states.
- Follow [batch cutover](../tools/monday-import/README.md#batch-cutover) against
  the production workspace and empty projects. Regenerate confirmations with this
  importer. Review `check-members` before `provision-members`, then `check`, `apply`
  and `verify` in load order. Run `check-links`, `apply-links` and `verify-links`.
  Use the largest reviewed `attachment_size_required` as `ATTACHMENT_SIZE_LIMIT`
  only on the one-shot containers if needed, including verification.
- Reconcile memberships, task counts, parents, comments, attachment hashes, links
  and mapped creator/assignee subscriptions **before** normal edits. Never reapply
  a loaded board. New subscriptions cover future updates only; existing imports are
  not backfilled. Distribute only the verified instance's activation links, privately.

**Rollback:** Before reopening writes, return to the previous images and environment
with their matching database, uploads, cache and broker snapshot. Recheck health,
sign-in, the queue and attachment downloads. After accepting writes, stop and
reconcile new records and files before restoring; do not overwrite new work.

## Evidence from the isolated candidate

- All six production app images built for Linux amd64. Python dependency checks,
  Django system checks, migration consistency, and 990 API and importer tests
  (62 subtests) passed, including Spaces feedback, immediate mail retries and
  partial cycle updates in summer and winter time.
  Web, services and Live tests and six TypeScript checks passed.
- The rebuilt Admin image became healthy with its bundle present and unhealthy
  with the bundle hidden, even though Nginx still served its default root page.
- A synthetic PostgreSQL dump restored, upgraded from migration 0139 through 0141,
  and retained the test records. Browser and API checks covered manual and agent
  overrides, project settings, releases, key management, task previews, inbox return
  navigation and attachment references.
- Chrome exercised the HTTPS admin activation preview and send to a local mail
  catcher, first password, email code, workspace landing and project access. The
  claimed account was excluded on re-preview. Browser trust, revocation and pending
  codes across restart passed. A real queue worker delivered a test digest locally.
  Graph responses, including [throttling](https://learn.microsoft.com/en-us/graph/throttling),
  were simulated. This was not a live Microsoft 365 deliverability test.
- Queued jobs survived broker recreation with the same node name. In a separate
  Compose cutover, 4.4 started with a clean volume and retained its test vhost on
  recreation. The original 3.13 volume restored its own vhost with the saved node name.
- Synthetic storage tests checked file hashes across the switch and a rollback read, including a
  429,911,283-byte object and HTML downloads. A sample import preserved hierarchy,
  a threaded comment, attachment and subscriptions without notification fan-out.
- A second synthetic board exercised a larger import:
  946 manual tasks including 629 subtasks, 903 assignments and 1,175 comments.
  The import and independent verification passed with 1,849 subscriptions and no
  new notification or email records. This tests record volume, not the actual
  production mappings, file mix or Monday API quota.
- No live import, live email, production changes, paid agent runs or capacity
  benchmark were part of this rehearsal.
