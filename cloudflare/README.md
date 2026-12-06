# Cloudflare Worker 定时触发器

用 Cloudflare 的 Cron Trigger 定时调用 GitHub Actions 的 `workflow_dispatch` API，
替代 yaml 里的 `schedule`，从而规避 GitHub 公开仓库「60 天无仓库活动自动停用 scheduled workflow」的限制。

## 1. 准备 GitHub Token

新建一个 **fine-grained PAT**（Fine-grained personal access token）：

- Repository access：只勾选 `ladder2sky/core_asset_rotation`
- Permissions：**Actions → Read and write**（只需这一项）

> 不要复用之前配 Secrets 用的那个 Token，单独建一个权限更小的更安全。

## 2. 安装并登录 Wrangler

```powershell
npm install -g wrangler
wrangler login
```

## 3. 部署 Worker

在本目录（`cloudflare/`）下执行：

```powershell
wrangler deploy
```

## 4. 写入 Token 密钥

```powershell
wrangler secret put GH_PAT
```

粘贴第 1 步生成的 PAT，回车即可。

## 5. 验证

- **手动触发一次**：浏览器打开 Worker 的访问地址（`wrangler deploy` 输出里会给出），
  正常应返回 `{"status":204,"ok":true,...}`。
  同时去 GitHub 仓库的 Actions 页面，应能看到一次由 `workflow_dispatch` 触发的运行。
- **Cron 生效**：`wrangler deploy` 后 Cron Trigger 会自动生效，到点即触发。
  修改定时时间只需改 `wrangler.toml` 里的 `crons` 再重新 `wrangler deploy`。

## 说明

- Cron 表达式用 **UTC**：北京 10:15 = `15 2 * * 1-5`。
- 该方案只依赖 GitHub 的 `workflow_dispatch`，**不依赖 `schedule`**，
  所以仓库的 `.github/workflows/core_asset_rotation.yml` 里的 `schedule` 已注释掉，避免双跑。
- 如果以后想换回 GitHub 自带定时，把 yaml 里的 `schedule` 取消注释、并 `wrangler delete` 本 Worker 即可。
