#!/usr/bin/env node
// duplicate-check.mjs — 发布重复判定（2026-10-30）：
// 发布前调用服务端 `GET /open-api-public/v1/gallery/works/duplicate-check`（需 STS 凭证），
// 判定同类型（正式/临时）+ 同活动 + [同名 | 同仓库] 是否已占用；命中输出重复作品信息供用户确认替换。
// 用法: node duplicate-check.mjs --creds-file ./sts-creds.json --training-camp-id <id> --work-name <name>
//                               [--git-url <url>] [--is-temp]
// 退出码: 0 = 判定成功（无论是否命中）；1 = 请求/参数失败；2 = 参数错误。
// 契约 stdout（判定成功且 exit 0）:
//   #duplicate=no
//   #duplicate=yes id=<workId> name=<作品名> activity=<活动名> gitUrl=<仓库> workUrl=<展示链接> matchedBy=<name|repo>
// 判定成功但没命中重复：exit 0 + `#duplicate=no` → 正常继续发布。
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const isWin = process.platform === "win32";
if (isWin) {
  process.stdout.setDefaultEncoding?.("utf8");
  process.stderr.setDefaultEncoding?.("utf8");
}

const thisDir = path.dirname(fileURLToPath(import.meta.url));
const api = path.join(thisDir, "api.mjs");
const argv = process.argv.slice(2);
const cli = { credsFile: null, trainingCampId: "", workName: "", gitUrl: "", isTemp: false };

function printHelp() {
  console.log(`duplicate-check.mjs — 发布前重复判定（2026-10-30）

用法:
  node duplicate-check.mjs --creds-file ./sts-creds.json --training-camp-id <id> --work-name <名称> [--git-url <URL>] [--is-temp]

参数:
  --creds-file <json>   STS 临时凭证（Step 1 gen_sts.py 落盘，含 _refresh 可自动刷新）
  --training-camp-id    目标活动 ID
  --work-name           拟发布作品名
  --git-url             正式作品仓库 URL（临时作品不需要；传了临时也不影响，按 isTemp 分流）
  --is-temp             判定临时作品（缺省=正式作品）
`);
}

for (let i = 0; i < argv.length; i++) {
  const a = argv[i];
  if (a === "-h" || a === "--help") { printHelp(); process.exit(0); }
  else if (a === "--creds-file") cli.credsFile = argv[++i];
  else if (a === "--training-camp-id") cli.trainingCampId = (argv[++i] ?? "").trim();
  else if (a === "--work-name") cli.workName = (argv[++i] ?? "").trim();
  else if (a === "--git-url") cli.gitUrl = (argv[++i] ?? "").trim();
  else if (a === "--is-temp") cli.isTemp = true;
  else { console.error(`❌ 未知参数: ${a}`); printHelp(); process.exit(2); }
}

if (!cli.credsFile || !cli.trainingCampId || !cli.workName) {
  console.error("❌ 缺少必要参数：--creds-file / --training-camp-id / --work-name 必填");
  printHelp();
  process.exit(2);
}

const queryParts = [`trainingCampId=${encodeURIComponent(cli.trainingCampId)}`, `workName=${encodeURIComponent(cli.workName)}`];
if (cli.gitUrl) queryParts.push(`gitUrl=${encodeURIComponent(cli.gitUrl)}`);
if (cli.isTemp) queryParts.push("isTemp=1");

const args = [api, "GET", "/v1/gallery/works/duplicate-check", "--prefix", "open-api-public",
  "--creds-file", cli.credsFile, "--auto-refresh", "--query", queryParts.join("&")];

try {
  const raw = execFileSync(process.execPath, args, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
  const nlIdx = raw.indexOf("\n");
  const statusLine = nlIdx >= 0 ? raw.slice(0, nlIdx) : raw;
  const body = nlIdx >= 0 ? raw.slice(nlIdx + 1) : "";
  if (!statusLine.includes("200")) {
    // 服务端非 200（如 401/400）：原样输出完整响应供排查
    process.stdout.write(raw);
    process.exit(1);
  }
  const resp = JSON.parse(body);
  const d = resp?.data;
  if (!d || d.isDuplicate !== true) {
    console.log(`#duplicate=no`);
    process.exit(0);
  }
  const w = d.work ?? {};
  console.log(`#duplicate=yes id=${w.id ?? ""} name=${w.name ?? ""} activity=${w.activityName ?? ""} gitUrl=${w.gitUrl ?? ""} workUrl=${w.workUrl ?? ""} matchedBy=${w.matchedBy ?? ""}`);
  process.exit(0);
} catch (e) {
  process.stdout.write((e.stdout?.toString() || "") + (e.stderr?.toString() || ""));
  console.error("\n重复判定请求失败（api.mjs 非 200 或异常）");
  process.exit(1);
}