import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import test from "node:test";
import ts from "typescript";

const source = await readFile(new URL("../app/components/managed-robot-controls.tsx", import.meta.url), "utf8");
const transpile = (source) => ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText.replace(/from "(react(?:\/jsx-runtime)?)"/g, (_, name) => `from "${import.meta.resolve(name)}"`);
const voiceSource = await readFile(new URL("../app/components/voice-agent-panel.tsx", import.meta.url), "utf8");
const voiceModule = `data:text/javascript;base64,${Buffer.from(transpile(voiceSource)).toString("base64")}`;
const contractSource = await readFile(new URL("../app/robot-contract.ts", import.meta.url), "utf8");
const contractModule = `data:text/javascript;base64,${Buffer.from(transpile(contractSource)).toString("base64")}`;
const js = transpile(source)
  .replace('from "./voice-agent-panel"', `from "${voiceModule}"`)
  .replace('from "../robot-contract"', `from "${contractModule}"`);
const { ManagedRobotControls } = await import(`data:text/javascript;base64,${Buffer.from(js).toString("base64")}`);

function render(runtime = {}, servers = {}) {
  return renderToStaticMarkup(createElement(ManagedRobotControls, {
    snapshot: {
      online: true,
      state: {
        nav2: { robot_interface: "malbut_manager_v1" },
        target: {
          runtime: {
            state: "RUNNING", mode: "navigation", ready: false,
            message: "연결 확인 중", localization: { mode: "LOCALIZATION" }, ...runtime,
          },
          servers: { manager: true, autoslam: true, ...servers },
        },
      },
    },
    deviceId: "robot-a", isOwner: true, busy: false, sendCommand: async () => true, goal: null,
  }));
}

function button(html, label) {
  const tag = html.match(new RegExp(`<button([^>]*)>${label}</button>`));
  assert.ok(tag, `Missing button: ${label}`);
  return tag[1];
}

test("aggregate connection readiness is displayed without gating other features", () => {
  const html = render({ waiting: ["init:malbut_stt"] });
  assert.match(html, /연결 확인 중/);
  assert.match(html, /init:malbut_stt/);
  assert.doesNotMatch(button(html, "자동 지도 만들기"), /disabled/);
  assert.doesNotMatch(button(html, "앞에 보이는 사람 따라가기"), /disabled/);
});

test("AutoSLAM may start with AMCL but still requires its own server", () => {
  assert.doesNotMatch(button(render(), "자동 지도 만들기"), /disabled/);
  assert.match(button(render({}, { autoslam: false }), "자동 지도 만들기"), /disabled/);
  assert.match(button(render({ localization: { mode: "SWITCHING" } }), "자동 지도 만들기"), /disabled/);
});

test("Bringup start is distinct from requesting SLAM", () => {
  assert.match(button(render(), "Bringup 시작"), /disabled/);
  assert.doesNotMatch(button(render({ state: "STOPPED" }), "Bringup 시작"), /disabled/);
});

test("the built-in blank map is visibly distinct from saved maps", () => {
  const html = render({ localization: { mode: "LOCALIZATION", map: "blank_map.yaml", local_only: true } });
  assert.match(html, /<option value="@blank">빈 지도 \(저장 지도 없이 사용\) \(사용 중\)<\/option>/);
  assert.doesNotMatch(html, /blank_map\.yaml/);
});
