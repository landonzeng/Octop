import { spawn, type ChildProcess, type SpawnOptions } from "node:child_process";
import { join } from "node:path";
import { readFile } from "node:fs/promises";

/** 桌面后端的监听地址和内部连接地址，二者不能混用。 */
export interface BackendBinding {
  /** Python 实际监听的主机。 */
  bindHost: string;
  /** 桌面内部访问的主机，通配地址转换为对应回环地址。 */
  connectHost: string;
  /** 配置端口；仅显式零值请求随机端口。 */
  port: number;
}

/** 进程环境优先，登录 shell 仅补充未设置或空白的变量。 */
export function mergeLaunchEnv(base: NodeJS.ProcessEnv, shell: NodeJS.ProcessEnv): NodeJS.ProcessEnv {
  const env = { ...shell };
  for (const [key, value] of Object.entries(base)) {
    if (value?.trim() || !env[key]?.trim()) env[key] = value;
  }
  return env;
}

/** 将裸 IPv6 包成 URL authority，TCP 连接仍使用裸地址。 */
export function backendAuthority(host: string, port: number): string {
  return `${host.includes(":") ? `[${host}]` : host}:${port}`;
}

/** 逐字段应用环境变量、只读 config.json 和默认值；非法环境端口不覆盖配置。 */
export async function resolveBackendBinding(octopHome: string, env: NodeJS.ProcessEnv): Promise<BackendBinding> {
  const path = join(octopHome, "config.json");
  let config: Record<string, unknown> = {};
  try {
    const raw: unknown = JSON.parse(await readFile(path, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error("配置必须是 JSON 对象");
    config = raw as Record<string, unknown>;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      throw new Error(`读取后端配置失败 ${path}: ${String(error)}`);
    }
  }
  const hostValue = env.OCTOP_BIND_HOST?.trim() || (config.bind_host ?? config.host ?? "127.0.0.1");
  const rawPort = env.OCTOP_PORT?.trim() ?? "";
  const envPort = /^[+-]?\d+$/.test(rawPort) ? Number(rawPort) : NaN;
  const portValue = Number.isInteger(envPort) && envPort >= 0 && envPort <= 65535 ? envPort : (config.port ?? 8088);
  if (typeof hostValue !== "string" || !hostValue.trim()) throw new Error(`无效的 bind_host: ${String(hostValue)}`);
  // 与后端 int(value.strip()) 保持兼容，同时拒绝小数、进制前缀和空字符串。
  const port = typeof portValue === "string" && /^[+-]?\d(?:_?\d)*$/.test(portValue.trim())
    ? Number(portValue.trim().replaceAll("_", ""))
    : portValue;
  if (typeof port !== "number" || !Number.isInteger(port) || port < 0 || port > 65535) {
    throw new Error(`无效的配置 port: ${String(portValue)}`);
  }
  const bindHost = hostValue.trim();
  const connectHost = bindHost === "0.0.0.0" ? "127.0.0.1" : bindHost === "::" ? "::1" : bindHost;
  return { bindHost, connectHost, port };
}

/**
 * Spawn the Python sidecar as its own process group (POSIX) and tear it down
 * task-safely: graceful stop first, then the whole tree on timeout (§3.1/§3.4).
 */

export interface SidecarLaunch {
  executable: string;
  args: string[];
  env: NodeJS.ProcessEnv;
  cwd: string;
}

/** 构建子进程环境，传递已解析的监听地址和端口，绝不写回配置。 */
export function buildSidecarEnv(
  base: NodeJS.ProcessEnv,
  options: {
    octopHome: string;
    portableDir: string;
    port: number;
    bindHost: string;
  },
): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...base };
  env.OCTOP_HOME = options.octopHome;
  env.OCTOP_GREEN_PACKAGES = joinPortable(options.portableDir);
  env.OCTOP_BIND_HOST = options.bindHost;
  env.OCTOP_PORT = String(options.port);
  env.OCTOP_DESKTOP_SHELL = "1";
  env.OCTOP_SHELL_SHUTDOWN_STDIN = "1";
  env.PYTHONNOUSERSITE = "1";
  // Bytecode must not be written next to the sources. On macOS those sources
  // live inside the app bundle; on Windows they live in the install dir.
  env.PYTHONPYCACHEPREFIX = join(options.octopHome, "pyc");
  // Desktop builds have no account system: the wizard password gate is off, so
  // a fresh install never shows the setup password. The frontend reads
  // `wizard_password_required` from /api/setup/status and hides the field on its
  // own; nothing here is UI-specific.
  //
  // The access-token TTL stays at the server default: the Dashboard renews it
  // while in use (sliding renewal) and the shell holds a device credential for
  // cold starts, so a long-lived token is no longer needed to avoid a sign-in
  // wall.
  env.OCTOP_REQUIRE_SETUP_PASSWORD = "0";
  // The launch.py bootstrap handles runtime + .pth itself; an inherited
  // PYTHONPATH would shadow the bundled site-packages, so drop it.
  delete env.PYTHONPATH;
  return env;
}

function joinPortable(portableDir: string): string {
  return join(portableDir, "packages");
}

export function spawnSidecar(launch: SidecarLaunch): ChildProcess {
  const options: SpawnOptions = { cwd: launch.cwd, env: launch.env, stdio: ["pipe", "pipe", "pipe"] };
  if (process.platform !== "win32") {
    options.detached = true; // own process group → kill the whole tree with one signal
  }
  return spawn(launch.executable, launch.args, options);
}

/** Send SIGTERM to the whole process group (POSIX) or taskkill /T /F on SIGKILL (Windows). */
export function signalTree(child: ChildProcess, signal: "SIGTERM" | "SIGKILL"): void {
  if (process.platform === "win32") {
    // Graceful shutdown on Windows uses stdin EOF; taskkill without /F cannot
    // signal a consoleless Python process.
    if (signal !== "SIGKILL" || child.pid === undefined) return;
    spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"], {
      stdio: "ignore",
    });
    return;
  }
  if (child.pid === undefined) return;
  try {
    process.kill(-child.pid, signal);
  } catch {
    // Group already gone — nothing left to signal.
  }
}

export function isRunning(child: ChildProcess): boolean {
  return child.exitCode === null && child.signalCode === null;
}
