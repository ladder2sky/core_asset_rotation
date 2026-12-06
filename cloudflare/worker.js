/**
 * Cloudflare Worker：定时触发 GitHub Actions 的 workflow_dispatch。
 *
 * 目的：规避 GitHub 公开仓库「60 天无仓库活动 → 自动停用 scheduled workflow」的限制。
 * 由 Cloudflare 的 Cron Trigger 当“闹钟”，到点调用 GitHub REST API 触发 workflow。
 *
 * 需要的 Worker 密钥（用 `wrangler secret put GH_PAT` 设置）：
 *   GH_PAT —— GitHub fine-grained PAT，权限仅需 Actions: Read and write。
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

  // 直接访问 Worker 的 URL 可立即手动触发一次，便于调试
  async fetch(request, env, ctx) {
    const result = await dispatch(env);
    return new Response(JSON.stringify(result, null, 2), {
      headers: { "content-type": "application/json" },
    });
  },
};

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
