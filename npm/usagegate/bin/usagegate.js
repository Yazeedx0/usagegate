#!/usr/bin/env node
// UsageGate demo launcher: `npx usagegate demo` starts an isolated local Docker stack.
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync, chmodSync, copyFileSync } from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const packageRoot = path.resolve(__dirname, "..");
const packageVersion = JSON.parse(readFileSync(path.join(packageRoot, "package.json"), "utf8")).version;

function findRepoRoot() {
  const candidates = [
    process.cwd(),
    path.resolve(packageRoot, "..", ".."),
  ];
  for (let dir of candidates) {
    for (let i = 0; i < 6; i += 1) {
      if (existsSync(path.join(dir, "compose.demo.yaml")) && existsSync(path.join(dir, "Dockerfile"))) {
        return dir;
      }
      const parent = path.dirname(dir);
      if (parent === dir) break;
      dir = parent;
    }
  }
  return null;
}

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { stdio: options.capture ? "pipe" : "inherit", encoding: "utf8", cwd: options.cwd, env: { ...process.env, ...(options.env || {}) } });
  if (result.error) throw result.error;
  if (!options.allowFailure && result.status !== 0) {
    const detail = options.capture ? (result.stderr || result.stdout || "") : "";
    throw new Error(`${command} ${args.join(" ")} failed (${result.status})\n${detail}`);
  }
  return result;
}

function portFree(port) {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.once("error", () => resolve(false));
    server.once("listening", () => server.close(() => resolve(true)));
    server.listen(port, "127.0.0.1");
  });
}

async function freePort(start) {
  for (let port = start; port < start + 100; port += 1) {
    if (await portFree(port)) return port;
  }
  throw new Error("no free port available");
}

function renderCompose(repoRoot) {
  let text;
  if (repoRoot) {
    text = readFileSync(path.join(repoRoot, "compose.demo.yaml"), "utf8");
    return text.replaceAll("context: .", `context: ${repoRoot}`);
  }
  text = readFileSync(path.join(packageRoot, "assets", "compose.demo.yaml"), "utf8");
  // Installed from npm without a checkout: remove build blocks and use the published image.
  const lines = text.split("\n");
  const out = [];
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    const stripped = line.trim();
    const indent = line.length - line.trimStart().length;
    if (stripped === "build:" && indent >= 2) {
      i += 1;
      while (i < lines.length) {
        const child = lines[i];
        const childIndent = child.length - child.trimStart().length;
        if (child.trim() && childIndent <= indent) {
          i -= 1;
          break;
        }
        i += 1;
      }
      continue;
    }
    out.push(line);
  }
  return out.join("\n");
}

function parseArgs(argv) {
  const args = { _: [], port: 8491, dir: path.join(os.homedir(), ".usagegate", "demo"), noOpen: false, clean: false, traffic: false, requests: 1000, budget: "10" };
  for (let i = 0; i < argv.length; i += 1) {
    const item = argv[i];
    if (item === "--port") { args.port = Number(argv[++i]); }
    else if (item === "--dir") { args.dir = argv[++i]; }
    else if (item === "--no-open") { args.noOpen = true; }
    else if (item === "--clean") { args.clean = true; }
    else if (item === "--requests") { args.requests = Number(argv[++i]); }
    else if (item === "--budget") { args.budget = argv[++i]; }
    else if (item === "traffic") { args.traffic = true; }
    else { args._.push(item); }
  }
  return args;
}

function compose(baseArgs, extra) {
  return ["compose", "--project-name", "usagegate-demo", "--env-file", path.join(baseArgs.dir, ".env"), "-f", path.join(baseArgs.dir, "compose.yaml"), ...extra];
}

async function waitReady(port, timeoutSeconds = 240) {
  const deadline = Date.now() + timeoutSeconds * 1000;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`http://127.0.0.1:${port}/readyz`);
      if (response.ok) return true;
    } catch { /* not ready yet */ }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  return false;
}

async function demo(args) {
  if (args.clean) {
    if (existsSync(path.join(args.dir, "compose.yaml"))) {
      run("docker", compose(args, ["down", "-v", "--remove-orphans"]), { allowFailure: true });
    }
    console.log("Demo stack stopped and volumes removed.");
    return 0;
  }
  if (run("docker", ["--version"], { capture: true, allowFailure: true }).status !== 0) {
    throw new Error("Docker is required. Install Docker Desktop/Engine and retry.");
  }
  if (run("docker", ["compose", "version"], { capture: true, allowFailure: true }).status !== 0) {
    throw new Error("Docker Compose v2 plugin is required.");
  }
  if (args.traffic) {
    run("docker", compose(args, ["--profile", "tools", "run", "--rm", "--no-deps", "traffic", "python", "-m", "usagegate_server.demo_traffic", "--requests", String(args.requests), "--budget", args.budget]), { cwd: args.dir });
    return 0;
  }
  const started = Date.now();
  const repoRoot = findRepoRoot();
  if (!existsSync(path.join(args.dir, "compose.yaml"))) {
    mkdirSync(args.dir, { recursive: true, mode: 0o700 });
    let port = args.port;
    port = await freePort(port);
    writeFileSync(path.join(args.dir, ".env"), `USAGEGATE_MODE=demo\nUSAGEGATE_PROJECT=usagegate-demo\nUSAGEGATE_PORT=${port}\nUSAGEGATE_ENV=demo\n`, { mode: 0o600 });
    chmodSync(path.join(args.dir, ".env"), 0o600);
    const composeText = renderCompose(repoRoot);
    writeFileSync(path.join(args.dir, "compose.yaml"), composeText, { mode: 0o600 });
    chmodSync(path.join(args.dir, "compose.yaml"), 0o600);
  }
  const envText = readFileSync(path.join(args.dir, ".env"), "utf8");
  const portMatch = envText.match(/^USAGEGATE_PORT=(\d+)$/m);
  let port = portMatch ? Number(portMatch[1]) : 8491;
  if (!repoRoot && run("docker", ["image", "inspect", "usagegate-demo:local"], { capture: true, allowFailure: true }).status !== 0) {
    throw new Error("no UsageGate image is published yet, so it must be built from source:\n  git clone https://github.com/Yazeedx0/usagegate && cd usagegate && node npm/usagegate/bin/usagegate.js demo");
  }
  // A demo that is already running owns its port; moving it would break open dashboards.
  const running = run("docker", compose(args, ["ps", "--status", "running", "--quiet", "api"]), { capture: true, allowFailure: true });
  if (!running.stdout?.trim() && await portFree(port) === false) {
    port = await freePort(port + 1);
    writeFileSync(path.join(args.dir, ".env"), envText.replace(/^USAGEGATE_PORT=.*$/m, `USAGEGATE_PORT=${port}`));
  }
  const buildArgs = ["up", "-d", "--remove-orphans"];
  if (repoRoot) buildArgs.push("--build");
  run("docker", compose(args, buildArgs), { cwd: args.dir });
  if (!(await waitReady(port))) {
    run("docker", compose(args, ["logs", "--tail", "60"]), { allowFailure: true });
    throw new Error(`UsageGate did not become ready at http://localhost:${port}/readyz`);
  }
  const credsResult = run("docker", compose(args, ["run", "--rm", "--no-deps", "--entrypoint", "cat", "init", "/run/usagegate/demo.json"]), { capture: true, allowFailure: true });
  let creds = null;
  try { creds = JSON.parse(credsResult.stdout); } catch { /* optional */ }
  const elapsed = Date.now() - started;
  console.log("✓ Configuration generated");
  console.log("✓ Secure secrets generated");
  console.log("✓ Database initialized");
  console.log("✓ Migrations applied");
  console.log("✓ Workers started");
  console.log("✓ Dashboard ready\n");
  console.log(`Dashboard   http://localhost:${port}`);
  if (creds) {
    const org = creds.organizations && creds.organizations[0];
    console.log(`Login       ${creds.login || "demo"}`);
    if (org) console.log(`Workspace   ${org.name} · ${org.id}`);
    console.log(`Password    ${creds.password}`);
  }
  console.log(`Time to first budget enforcement ready: ${elapsed} ms`);
  console.log("Try: npx usagegate demo traffic --requests 1000 --budget 10");
  if (!args.noOpen) {
    const opener = process.platform === "darwin" ? "open" : "xdg-open";
    run(opener, [`http://localhost:${port}`], { allowFailure: true });
  }
  return 0;
}

function help() {
  console.log(`usagegate ${packageVersion}

Usage:
  usagegate demo [--port 8491] [--dir ~/.usagegate/demo] [--no-open]
  usagegate demo --clean
  usagegate demo traffic [--requests 1000] [--budget 10]
  usagegate version
  usagegate --help

Zero API keys, zero signup, zero external cost: starts an isolated local Docker stack
with a synthetic 90-day dataset and the live UsageGate console.`);
}

const args = parseArgs(process.argv.slice(2));
const command = args._[0];
try {
  if (!command || command === "help" || command === "--help" || command === "-h") {
    help();
    process.exitCode = 0;
  } else if (command === "version" || command === "--version") {
    console.log(`usagegate ${packageVersion}`);
  } else if (command === "demo" || command === "down") {
    if (command === "down") args.clean = true;
    process.exitCode = await demo(args);
  } else {
    console.error(`unknown command: ${command}`);
    help();
    process.exitCode = 1;
  }
} catch (error) {
  console.error(`error: ${error instanceof Error ? error.message : String(error)}`);
  process.exitCode = 1;
}
