import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const source = readFileSync(new URL("../ce/hooks/use-file-size.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } });

function limits(config) {
  const exports = {};
  runInNewContext(outputText, {
    exports,
    require: (name) => (name === "@plane/constants" ? { MAX_FILE_SIZE: 512 } : { useInstance: () => ({ config }) }),
  });
  return exports.useFileSize;
}

test("work item attachments can be larger without changing editor uploads", () => {
  const size = limits({ file_size_limit: 1024, attachment_size_limit: 2048 });
  assert.equal(size("attachment").maxFileSize, 2048);
  assert.equal(size().maxFileSize, 1024);
});

test("attachments fall back to the instance limit or the app default", () => {
  assert.equal(limits({ file_size_limit: 1024 })("attachment").maxFileSize, 1024);
  assert.equal(limits(undefined)("attachment").maxFileSize, 512);
});

test("both attachment picker variants render a single accessible button and a sibling file input", () => {
  const require = createRequire(import.meta.url);
  const mocks = {
    "mobx-react": { observer: (component) => component },
    "@plane/i18n": { useTranslation: () => ({ t: () => "Attach" }) },
    "@plane/propel/button": { Button: ({ children, disabled }) => createElement("button", { disabled }, children) },
    "@plane/propel/icons": { PlusIcon: () => null },
    "@plane/propel/toast": {},
    "@/hooks/store/use-issue-detail": { useIssueDetail: () => ({}) },
    "@/plane-web/hooks/use-file-size": { useFileSize: limits({ attachment_size_limit: 2048 }) },
    "./helper": { useAttachmentOperations: () => ({}) },
  };
  function load(name) {
    const url = new URL(`../core/components/issues/issue-detail-widgets/${name}.tsx`, import.meta.url);
    const code = ts.transpileModule(readFileSync(url, "utf8"), {
      compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS },
    });
    const exports = {};
    runInNewContext(code.outputText, { exports, require: (id) => mocks[id] ?? require(id) });
    return exports;
  }
  mocks["../widget-button"] = load("widget-button");
  const { IssueAttachmentActionButton } = load("attachments/quick-action-button");
  for (const showLabel of [true, false]) {
    const html = renderToStaticMarkup(createElement(IssueAttachmentActionButton, { showLabel, disabled: true }));
    assert.equal(html.match(/<button/g)?.length, 1);
    assert.match(html, /<input[^>]*type="file"[^>]*\/><button[^>]*disabled/);
    assert.match(html, /Attach/);
  }
});
