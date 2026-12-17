from django.db import migrations, models


MODES = [("manual", "Manual"), ("agent", "Agent")]
TASK_MODES = [("inherit", "Project default"), *MODES]


def completion_guards(*, manual):
    # Keep the merge fence (including required children) independent of the project default.
    guarded = "AND c.status <> 'manual'" if manual else ""
    creating = "AND NEW.status <> 'manual'" if manual else ""
    return f"""
CREATE OR REPLACE FUNCTION coordination_guard_issue_completion() RETURNS trigger AS $$
DECLARE state_group text;
BEGIN
    IF TG_OP = 'UPDATE' AND (
        NEW.state_id IS DISTINCT FROM OLD.state_id OR NEW.deleted_at IS DISTINCT FROM OLD.deleted_at
        OR NEW.parent_id IS DISTINCT FROM OLD.parent_id OR NEW.archived_at IS DISTINCT FROM OLD.archived_at
    ) AND EXISTS (
        SELECT 1 FROM work_item_contracts c WHERE c.issue_id = NEW.id AND c.status = 'merging'
        UNION ALL
        SELECT 1 FROM agent_run_children ch JOIN work_item_contracts c ON c.id = ch.contract_id
        WHERE ch.issue_id = NEW.id AND c.status = 'merging' AND ch.spec_revision = c.spec_revision
    ) THEN
        RAISE EXCEPTION 'Reconcile the in-flight merge before changing task state' USING ERRCODE = '23514';
    END IF;
    IF EXISTS (
        SELECT 1 FROM work_item_contracts c WHERE c.issue_id = NEW.id
        AND c.deleted_at IS NULL {guarded} AND NOT (c.status = 'merged' AND c.merged_sha <> '')
    ) THEN
        SELECT s."group" INTO state_group FROM states s WHERE s.id = NEW.state_id FOR SHARE;
        IF state_group = 'completed' OR NEW.completed_at IS NOT NULL THEN
            RAISE EXCEPTION 'Coordinated work requires a confirmed repository merge before completion'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION coordination_guard_contract_creation() RETURNS trigger AS $$
DECLARE state_group text;
BEGIN
    SELECT s."group" INTO state_group FROM states s JOIN issues i ON i.state_id = s.id
        WHERE i.id = NEW.issue_id FOR SHARE OF s;
    IF state_group = 'completed' {creating} THEN
        RAISE EXCEPTION 'Reopen the work item before adding an agent specification' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION coordination_guard_state_group() RETURNS trigger AS $$
BEGIN
    IF NEW."group" IS DISTINCT FROM OLD."group" OR NEW.deleted_at IS DISTINCT FROM OLD.deleted_at THEN
        IF (NEW."group" = 'completed' AND EXISTS (
            SELECT 1 FROM issues i JOIN work_item_contracts c ON c.issue_id = i.id
            WHERE i.state_id = NEW.id AND c.deleted_at IS NULL {guarded}
            AND NOT (c.status = 'merged' AND c.merged_sha <> '')
        )) OR EXISTS (
            SELECT 1 FROM coordination_merge_attempts m WHERE m.completion_state_id = NEW.id
            AND m.status IN ('prepared', 'uncertain')
        ) OR EXISTS (
            SELECT 1 FROM issues i JOIN agent_run_children ch ON ch.issue_id = i.id
            JOIN work_item_contracts c ON c.id = ch.contract_id
            WHERE i.state_id = NEW.id AND ch.required AND ch.deleted_at IS NULL
            AND ch.spec_revision = c.spec_revision AND c.status = 'merging' AND c.deleted_at IS NULL
        ) THEN
            RAISE EXCEPTION 'State changes cannot bypass an outstanding coordinated merge'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [("db", "0137_codex_sessions_and_conversations")]

    operations = [
        migrations.AddField(
            model_name="draftissue",
            name="execution_mode",
            field=models.CharField(choices=TASK_MODES, default="inherit", max_length=20),
        ),
        migrations.AddField(
            model_name="issue",
            name="execution_mode",
            field=models.CharField(choices=TASK_MODES, default="inherit", max_length=20),
        ),
        migrations.AddField(
            model_name="projectexecutionpolicy",
            name="default_mode",
            field=models.CharField(choices=MODES, default="manual", max_length=20),
        ),
        migrations.AlterField(
            model_name="workitemcontract",
            name="status",
            field=models.CharField(
                choices=[
                    ("manual", "Manual"),
                    ("draft", "Draft"),
                    ("ready", "Ready for Agent"),
                    ("in_progress", "In Progress"),
                    ("awaiting_input", "Awaiting Input"),
                    ("review", "Ready for Review"),
                    ("merging", "Merging"),
                    ("merged", "Done"),
                    ("cancelled", "Cancelled"),
                ],
                default="ready",
                max_length=24,
            ),
        ),
        migrations.RunSQL(completion_guards(manual=True), completion_guards(manual=False)),
        # A rollout must not interrupt a running worker, reopen a merge or dispatch the backlog.
        migrations.RunSQL(
            """
            UPDATE issues i SET execution_mode = 'agent'
            FROM work_item_contracts c WHERE c.issue_id = i.id AND (
                c.status IN ('merging', 'merged') OR EXISTS (
                    SELECT 1 FROM agent_runs r WHERE r.contract_id = c.id AND r.status IN ('active', 'merging')
                )
            );
            UPDATE work_item_contracts c SET status = 'manual',
                auto_merge_authorized = false, auto_merge_revision = NULL,
                auto_merge_authorized_by_id = NULL, auto_merge_authorized_at = NULL
            FROM issues i WHERE i.id = c.issue_id AND i.execution_mode = 'inherit';
            """,
            migrations.RunSQL.noop,
        ),
    ]
