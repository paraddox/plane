import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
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
