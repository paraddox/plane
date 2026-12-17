import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const require = createRequire(import.meta.url);
const source = readFileSync(new URL("../core/components/coordination/project-settings.tsx", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, esModuleInterop: true },
});
const exports = {};
const mocks = {
  swr: ([key]) => ({
    data: key === "coordination-policy" ? { enabled: false, default_mode: "manual", agents_configured: false } : [],
  }),
  "@/services/coordination.service": { CoordinationService: function () {} },
  "./helpers": { coordinationError: String },
  "./project-agents": { ProjectAgents: () => null },
  "@plane/propel/button": {
    Button: ({ children, variant: _variant, ...props }) => createElement("button", props, children),
  },
};
runInNewContext(outputText, { exports, require: (specifier) => mocks[specifier] ?? require(specifier) });

test("project policy has no repository setup or timed worker authority", () => {
  const html = renderToStaticMarkup(
    createElement(exports.CoordinationProjectSettings, {
      workspaceSlug: "workspace",
      projectId: "project",
      canAdmin: true,
    })
  );
  assert.match(html, /Agent execution enabled/);
  assert.match(html, /Default work item mode/);
  assert.match(html, /<input(?=[^>]*value="manual")[^>]*checked/);
  assert.match(html, /<input(?=[^>]*value="agent")[^>]*disabled/);
  assert.match(html, /Create release/);
  assert.doesNotMatch(
    html,
    /Repositories|Repository \(owner\/name\)|Base branch|Credential lifetime|Execution lease|Add repository|Required CI checks|Context references/
  );
});

test("task selector distinguishes inheritance from both overrides and gates unconfigured agents", () => {
  const selector = readFileSync(
    new URL("../core/components/coordination/task-execution-select.tsx", import.meta.url),
    "utf8"
  );
  const compiled = ts.transpileModule(selector, {
    compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, esModuleInterop: true },
  });
  const module = {};
  const policy = { enabled: true, agents_configured: false, default_mode: "manual" };
  const imports = { ...mocks, swr: () => ({ data: policy }) };
  runInNewContext(compiled.outputText, { exports: module, require: (name) => imports[name] ?? require(name) });
  const render = (value) => renderToStaticMarkup(createElement(module.TaskExecutionSelect, { projectId: "p", value }));
  assert.match(render(), /value="inherit" selected="">Default: Manual/);
  assert.match(render(), /value="agent" disabled/);
  assert.match(render("agent"), /Agent mode is unavailable in this project/);
  policy.agents_configured = true;
  assert.match(render("agent"), /value="agent" selected="">Agent/);
  policy.default_mode = "agent";
  assert.match(render("inherit"), /value="inherit" selected="">Default: Agent/);
  assert.match(render("manual"), /value="manual" selected="">Manual/);
  policy.agents_configured = false;
  assert.match(render("manual"), /value="inherit" disabled="">Default: Agent/);
  assert.match(render("inherit"), /Agent mode is unavailable in this project/);
  assert.doesNotMatch(render("manual"), /Agent mode is unavailable in this project/);
});

test("changing the creation project preserves execution overrides, not the previous project's release", () => {
  const reset = readFileSync(new URL("../../../packages/utils/src/work-item/modal.ts", import.meta.url), "utf8");
  const compiled = ts.transpileModule(reset, { compilerOptions: { module: ts.ModuleKind.CommonJS } });
  const module = {};
  const imports = { "@plane/constants": { DEFAULT_WORK_ITEM_FORM_VALUES: { release_id: null } }, "lodash-es": {} };
  runInNewContext(compiled.outputText, { exports: module, require: (name) => imports[name] ?? require(name) });
  for (const mode of ["manual", "agent", "inherit"]) {
    const resetData = module.getUpdateFormDataForReset("new", {
      project_id: "old",
      execution_mode: mode,
      release_id: "old-release",
    });
    assert.equal(resetData.execution_mode, mode);
    assert.equal(resetData.release_id, null);
    assert.equal(resetData.project_id, "new");
  }
});

test("execution controls require an open, independent task and an owner or project admin", () => {
  const permissions = readFileSync(new URL("../core/hooks/store/use-task-permissions.ts", import.meta.url), "utf8");
  const compiled = ts.transpileModule(permissions, { compilerOptions: { module: ts.ModuleKind.CommonJS } });
  const module = {};
  const issue = { created_by: "owner", assignee_ids: ["assignee"], state_id: "state" };
  const state = { group: "started" };
  const data = { contract: { status: "manual" }, inherited_from: null };
  let actor = "member";
  const imports = {
    "@plane/constants": {
      EUserPermissions: { ADMIN: "admin", MEMBER: "member" },
      EUserPermissionsLevel: { PROJECT: "project" },
    },
    "./user": {
      useUser: () => ({ data: { id: actor } }),
      useUserPermissions: () => ({
        allowPermissions: (roles) => roles.includes(actor === "admin" ? "admin" : "member"),
      }),
    },
    "./use-project-state": { useProjectState: () => ({ getStateById: () => state }) },
    "./use-issue-detail": { useIssueDetail: () => ({ issue: { getIssueById: () => issue } }) },
    "@/hooks/use-task-overview": { useTaskOverview: () => ({ data }) },
  };
  runInNewContext(compiled.outputText, { exports: module, require: (name) => imports[name] ?? require(name) });
  const permissionsForTask = () => module.useTaskPermissions("workspace", "project", "task");
  assert.equal(permissionsForTask().canEditIntent, true);
  assert.equal(permissionsForTask().canChangeMode, false);
  for (actor of ["owner", "assignee", "admin"]) assert.equal(permissionsForTask().canChangeMode, true);
  for (state.group of ["completed", "cancelled"]) assert.equal(permissionsForTask().canChangeMode, false);
  state.group = "started";
  data.inherited_from = "parent";
  assert.equal(permissionsForTask().canChangeMode, false);
  data.inherited_from = null;
  for (data.contract.status of ["merging", "merged"]) assert.equal(permissionsForTask().canChangeMode, false);
  data.contract.status = "ready";
  issue.archived_at = "2026-01-01";
  assert.equal(permissionsForTask().canChangeMode, false);
});
