import assert from "node:assert/strict";
import { join } from "node:path";
import { test } from "node:test";

import { backendAuthority, buildSidecarEnv, mergeLaunchEnv, resolveBackendBinding } from "./process-tree";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { createServer } from "node:net";
import { reserveRandomPort } from "./random-port";
import { toBackendUrl } from "../protocol/stream-proxy";

/** 在临时数据根验证只读解析，确保不触碰用户配置。 */
async function withConfig(raw: string | undefined, body: (dir: string) => Promise<void>): Promise<void> {
  const dir = await mkdtemp(join(tmpdir(), "octop-binding-"));
  try {
    if (raw !== undefined) await writeFile(join(dir, "config.json"), raw);
    await body(dir);
    if (raw !== undefined) assert.equal(await readFile(join(dir, "config.json"), "utf8"), raw);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}

test("后端逐字段遵循环境、配置、默认值且不写回", async () => {
  await withConfig(undefined, async (dir) => {
    assert.deepEqual(await resolveBackendBinding(dir, {}), { bindHost: "127.0.0.1", connectHost: "127.0.0.1", port: 8088 });
  });
  await withConfig('{"bind_host":"0.0.0.0","host":"legacy","port":9000}', async (dir) => {
    assert.deepEqual(await resolveBackendBinding(dir, { OCTOP_PORT: "9100" }), { bindHost: "0.0.0.0", connectHost: "127.0.0.1", port: 9100 });
    assert.deepEqual(await resolveBackendBinding(dir, { OCTOP_BIND_HOST: "localhost" }), { bindHost: "localhost", connectHost: "localhost", port: 9000 });
    for (const value of ["", " ", "invalid", "1.5", "-1", "65536", "0x10", "1e3"]) {
      assert.equal((await resolveBackendBinding(dir, { OCTOP_PORT: value, OCTOP_BIND_HOST: " " })).port, 9000);
    }
    assert.equal((await resolveBackendBinding(dir, { OCTOP_PORT: "0" })).port, 0);
  });
  await withConfig('{"host":"::","port":0}', async (dir) => {
    assert.deepEqual(await resolveBackendBinding(dir, {}), { bindHost: "::", connectHost: "::1", port: 0 });
  });
});

test("配置端口接受后端支持的整数字符串，环境端口优先", async () => {
  for (const [value, expected] of [["9000", 9000], ["0", 0], [" +9_000 ", 9000]] as const) {
    await withConfig(JSON.stringify({ port: value }), async (dir) => {
      assert.equal((await resolveBackendBinding(dir, {})).port, expected);
      assert.equal((await resolveBackendBinding(dir, { OCTOP_PORT: "invalid" })).port, expected);
      assert.equal((await resolveBackendBinding(dir, { OCTOP_PORT: "9100" })).port, 9100);
      assert.equal((await resolveBackendBinding(dir, { OCTOP_PORT: "0" })).port, 0);
    });
  }
});

test("有效环境字段覆盖无效配置字段", async () => {
  for (const port of [-1, "invalid", "65536"]) {
    await withConfig(JSON.stringify({ bind_host: false, port }), async (dir) => {
      assert.deepEqual(await resolveBackendBinding(dir, { OCTOP_BIND_HOST: "::1", OCTOP_PORT: "8089" }), { bindHost: "::1", connectHost: "::1", port: 8089 });
    });
  }
});

test("坏 JSON、非对象和非法字段明确失败且不改写", async () => {
  for (const raw of ["{", "null", "[]", "1", '{"bind_host":false}', ...["invalid", "", " ", "1.5", "0x10", "1e3", "9__000", "-1", "65536", -1, 65536, 1.5, true].map((port) => JSON.stringify({ port }))]) {
    await withConfig(raw, async (dir) => { await assert.rejects(resolveBackendBinding(dir, {})); });
  }
});

test("进程环境优先且登录 shell 补缺，地址支持 IPv6", () => {
  const env = mergeLaunchEnv({ OCTOP_PORT: "9200", OCTOP_BIND_HOST: " " }, { OCTOP_PORT: "9300", OCTOP_BIND_HOST: "::" });
  assert.equal(env.OCTOP_PORT, "9200");
  assert.equal(env.OCTOP_BIND_HOST, "::");
  assert.equal(backendAuthority("::1", 8088), "[::1]:8088");
  assert.equal(toBackendUrl(8088, "/api/health", "?a=1", "::1"), "http://[::1]:8088/api/health?a=1");
  assert.equal(toBackendUrl(9000, "/api/health", "", "example.local"), "http://example.local:9000/api/health");
});

test("显式零端口可随机，固定端口冲突不换端口", async () => {
  assert.ok(await reserveRandomPort("127.0.0.1", 0));
  const server = createServer();
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const address = server.address();
    assert.ok(address && typeof address === "object");
    await assert.rejects(reserveRandomPort("127.0.0.1", address.port), { code: "EADDRINUSE" });
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

/**
 * Desktop builds carry no account system, so the sidecar env has to pin the
 * setup-password gate off. The access-token TTL stays at the server default:
 * the shell renews sessions with a device credential instead of a long token.
 */

function env(overrides: NodeJS.ProcessEnv = {}): NodeJS.ProcessEnv {
  return buildSidecarEnv(
    { PATH: "/usr/bin", OCTOP_PORT: "1", OCTOP_REQUIRE_SETUP_PASSWORD: "1", ...overrides },
    { octopHome: "/tmp/home", portableDir: "/tmp/portable", port: 51234, bindHost: "127.0.0.1" },
  );
}

test("buildSidecarEnv disables the wizard password gate", () => {
  assert.equal(env().OCTOP_REQUIRE_SETUP_PASSWORD, "0");
});

test("buildSidecarEnv leaves the access token TTL to the server", () => {
  assert.equal(env().OCTOP_ACCESS_TOKEN_TTL, undefined);
});

test("buildSidecarEnv keeps the identity and loopback pins", () => {
  const built = env();
  assert.equal(built.OCTOP_DESKTOP_SHELL, "1");
  assert.equal(built.OCTOP_SHELL_SHUTDOWN_STDIN, "1");
  assert.equal(built.OCTOP_HOME, "/tmp/home");
  // Built with node:path, so the separator follows the host.
  assert.equal(built.OCTOP_GREEN_PACKAGES, join("/tmp/portable", "packages"));
  assert.equal(built.OCTOP_BIND_HOST, "127.0.0.1");
  assert.equal(built.OCTOP_PORT, "51234");
  assert.equal(built.PYTHONNOUSERSITE, "1");
  assert.equal(built.PYTHONPYCACHEPREFIX, join("/tmp/home", "pyc"));
  assert.equal(built.PATH, "/usr/bin");
});

test("buildSidecarEnv drops an inherited PYTHONPATH", () => {
  assert.equal(env({ PYTHONPATH: "/opt/site-packages" }).PYTHONPATH, undefined);
});
