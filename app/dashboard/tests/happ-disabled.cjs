const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const ts = require("typescript");

const source = fs.readFileSync("src/components/happPreview/happPreview.ts", "utf8");
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
const moduleContext = { exports: {} };
vm.runInNewContext(code, moduleContext);
const { previewAnnounce, previewServers } = moduleContext.exports;
const settings = { sub_client_note: "обычное", sub_disabled_announce_text: "", sub_disabled_server_text: [] };
assert.equal(previewAnnounce(settings, "disabled"), "Подписка выключена");
assert.equal(previewServers(settings, "disabled", [], false)[0].name, "Подписка выключена");
