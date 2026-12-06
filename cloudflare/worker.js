/**
 * Cloudflare Worker：定时触发 GitHub Actions 的 workflow_dispatch。
 *
 * 目的：规避 GitHub 公开仓库「60 天无仓库活动 → 自动停用 scheduled workflow」的限制。
 * 由 Cloudflare 的 Cron Trigger 当“闹钟”，到点调用 GitHub REST API 触发 workflow。
 *
 * 需要的 Worker 密钥（用 `wrangler secret put <名称>` 设置）：
 *   GH_PAT        —— GitHub fine-grained PAT，权限仅需 Actions: Read and write。
 *   FETCH_API_KEY —— 手动触发入口的校验口令（仅 fetch 入口需要，Cron 不需要）。
 */

const OWNER = "ladder2sky";
const REPO = "core_asset_rotation";
const WORKFLOW_FILE = "core_asset_rotation.yml";
const REF = "main";

export default {
  // Cron Trigger 到点后执行
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatch(env));
  },

  // 手动触发入口：需带正确口令，避免 URL 泄露后被任意触发。
  // 用法：https://<worker>.workers.dev/?key=<FETCH_API_KEY>，或用请求头 X-Fetch-Key 传递。
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const provided =
      url.searchParams.get("key") || request.headers.get("X-Fetch-Key") || "";

    if (!env.FETCH_API_KEY || provided !== env.FETCH_API_KEY) {
      return json({ ok: false, error: "unauthorized" }, 401);
    }

    const result = await dispatch(env);
    return json(result, 200);
  },
};

function json(obj, status) {
  return new Response(JSON.stringify(obj, null, 2), {
    status,
    headers: { "content-type": "application/json" },
  });
}

async function dispatch(env) {
  const url =
    `https://api.github.com/repos/${OWNER}/${REPO}` +
    `/actions/workflows/${WORKFLOW_FILE}/dispatches`;

  const resp = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_PAT}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      // GitHub 会拒绝没有 User-Agent 的请求，必须带上
      "User-Agent": `${OWNER}-${REPO}-cloudflare-cron`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: REF }),
  });

  const body = await resp.text();
  return { status: resp.status, ok: resp.ok, workflow: WORKFLOW_FILE, body };
}
