# core_asset_rotation

核心资产轮动策略 · 每日选股。原为自建 VPS 上的 cron 任务，现已迁移到 **GitHub Actions**，
由 **Cloudflare Worker** 定时触发。

> ⚠️ 本仓库是 **public**。任何 Token / Webhook / 口令都**不要**写进代码或文档，
> 只放在 GitHub Secrets、Cloudflare Worker secrets、或本地 `.env`（已在 `.gitignore` 中）。

## 一、做什么

- 脚本：`scripts/core_asset_rotation_ts.py`
- 逻辑：从 10 只 ETF 池 → TuShare 拉历史日线 + AkShare 拉实时价 → 按动量/波动打分 → 选出 top 3 → 输出 CSV → 推送钉钉
- 频率：每个工作日一次，北京时间 **10:15**

## 二、运行链路

```
Cloudflare Worker (Cron: 15 2 * * 1-5 UTC)
        │  POST /actions/workflows/.../dispatches  (workflow_dispatch)
        ▼
GitHub Actions  .github/workflows/core_asset_rotation.yml
        │  python scripts/core_asset_rotation_ts.py --top-n 3
        ▼
   ┌──────────────────┬──────────────────┐
   ▼                  ▼
Artifact (CSV)      钉钉推送通知
```

**为什么不用 GitHub 自带的 `schedule`？**
公开仓库若连续 60 天没有提交/推送等活动，GitHub 会**自动停用** scheduled workflow（且基本无通知）。
因此改为：Worker 的 Cron 主动调用 `workflow_dispatch`，彻底绕开该限制。

## 三、目录结构

```
.github/workflows/core_asset_rotation.yml   # Actions 定义（schedule 已注释，仅 workflow_dispatch）
scripts/core_asset_rotation_ts.py           # 选股主脚本
requirements.txt                            # Python 依赖
cloudflare/worker.js                        # Cloudflare Worker：定时触发 + 手动触发入口
cloudflare/wrangler.toml                    # Worker 配置（Cron 表达式）
cloudflare/README.md                        # Worker 部署步骤（单独说明）
.env                                        # 本地密钥，已 gitignore，不入库
```

## 四、密钥配置

**GitHub Secrets**（Actions 运行时用）：

| 名称 | 用途 |
|---|---|
| `TUSHARE_TOKEN` | TuShare 接口 Token |
| `DINGTALK_WEBHOOK` | 钉钉机器人 Webhook |
| `DINGTALK_SECRET` | 钉钉机器人加签 Secret |

**Cloudflare Worker secrets**（用 `wrangler secret put <名称>` 设置，详见 [cloudflare/README.md](cloudflare/README.md)）：

| 名称 | 用途 |
|---|---|
| `GH_PAT` | GitHub fine-grained PAT，权限仅需 **Actions: Read and write**，用于调 `workflow_dispatch` |
| `FETCH_API_KEY` | 手动触发入口的口令，防止 URL 泄露后被随意触发 |

## 五、定时与手动触发

- **定时**：`cloudflare/wrangler.toml` 里的 `crons = ["15 2 * * 1-5"]`，用 **UTC**；北京 10:15 = UTC 02:15。
- **手动触发**：浏览器打开（每次访问都会在 GitHub 触发一次运行）：
  ```
  https://core-asset-rotation-trigger.fhluke997.workers.dev/?key=<FETCH_API_KEY>
  ```
  不带 `key` 或 key 不对返回 `401`；正确返回 `{"status":204,"ok":true,...}`。

## 六、日常运维

| 需求 | 操作 |
|---|---|
| 看运行结果 / 下载 CSV | GitHub 仓库 → Actions → 选一次运行 → Artifacts 里的 `core-asset-rotation-scores` |
| 看 Worker 是否触发 | `cd cloudflare` → `wrangler tail`（实时边缘日志，走 Cloudflare API） |
| 改定时时间 | 改 `cloudflare/wrangler.toml` 的 `crons` → `wrangler deploy` |
| 改选股数量 | 改 workflow 里的 `--top-n 3` |
| 本地调试 | 见下 |

本地运行：

```powershell
pip install -r requirements.txt
# 在项目根目录建 .env，写入 TUSHARE_TOKEN / DINGTALK_WEBHOOK / DINGTALK_SECRET
python scripts/core_asset_rotation_ts.py --top-n 3
```

## 七、注意事项 / 备忘

- 仓库是 **public**，密钥只放 Secrets / 本地 `.env`。
- 迁移时用过的旧 PAT（Contents/Secrets/Administration 权限）**已不再需要，应吊销**；Worker 只用一个 Actions-only 的新 PAT。
- 若想换回 GitHub 自带定时：取消 `.github/workflows/core_asset_rotation.yml` 里 `schedule` 的注释，并 `wrangler delete` 掉 Worker。
- 并发保护：workflow 设了 `concurrency: core-asset-rotation`，重复触发会排队而非并行。
