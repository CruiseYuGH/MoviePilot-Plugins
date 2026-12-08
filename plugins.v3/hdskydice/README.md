# HDSky 掷骰子

把自建的 HDSky 掷骰子面板搬进 MoviePilot V3，直接在 MP 里跟轮次、看统计、按策略下注。

## 能力

- **跟随开奖**：每 N 秒拉一次 `forums.php?action=viewforum&forumid=71`，覆盖三种情况——已有开奖时间就等到点后抓结果；只有「待定」就持续重拉；新一轮还没生成就重拉列表并主动探测 `topicid+1`。结果优先读列表标题的 `【 大 6,3,2 】`，列表没更新时抓主题页正文的 `本轮开奖: 6,3,2 大` 兜底。
- **统计**：1/2/3 号位 1-6 点分布、和值分布、形态分布（实测 vs 理论）、当前盘面（大小连续 / 顺子遗漏 / 豹子遗漏）。
- **下注**：大 / 小 / 顺子 / 豹子可多选，同一轮多选拆成多条回帖，按间隔逐条发送。
- **队列**：连续 N 轮按配置下一组，支持**固定 / 递增 / 倍注**，命中即停或跑满轮数，单条金额上限 1000 万防止倍注失控。
- **收益**：按配置赔率互斥结算（含本金），实盘与模拟分开统计 ROI 与命中率。
- **推送**：每期开奖结果推送到 MP 已配置的通知渠道。

## 安装

1. 把 `hdskydice/` 放进 MoviePilot 的插件目录（或在插件市场填自己的仓库地址）。
2. 插件市场搜索「HDSky 掷骰子」，安装并启用。
3. 配置里粘贴 `hdsky.me` 的 Cookie，保存。
4. 详情页点「检测 Cookie」确认登录态，再点「立即刷新」。

### 导入历史开奖

把原面板的 `seed/hdsky_draws_raw.jsonl` 拷到插件数据目录下，标准路径是：

```
/config/plugins/HdskyDice/hdsky_draws_raw.jsonl
```

MoviePilot 的配置根目录在容器里就是 `/config`，所以宿主机上通常是
`<你的 MP 配置目录>/plugins/HdskyDice/hdsky_draws_raw.jsonl`。放好后不用重启，
到插件详情页点「导入历史数据」即可，2.8 万期一次入库。

插件会按以下顺序自动找文件，所以放错一层也能认出来：

1. 配置里「历史数据文件」填的绝对路径（填相对路径则相对插件数据目录）
2. 插件数据目录及其 `seed/`、`hdsky-dashboard/seed/` 子目录
3. 同级的小写目录 `plugins/hdskydice/` 与 `plugins/hdskydice/seed/`
4. 以上目录下深度有限的递归搜索

文件名依次尝试 `hdsky_draws_raw.jsonl`、`hdsky_draws.jsonl`、`draws_raw.jsonl`、`draws.jsonl`。
详情页「历史数据」卡片会显示实际导入的文件路径；日志里给的路径就是应当放的位置。

## 配置

| 项 | 默认 | 说明 |
| --- | --- | --- |
| Cookie | 空 | 必填，失效后页面会提示 |
| 代理地址 | 空 | 需要代理才能访问 `hdsky.me` 时填 |
| 轮询间隔 | 30 秒 | 10-600，不要调太小 |
| 开奖后延迟 | 30 秒 | 到点后等多久再抓结果 |
| 统计期数 | 50 | 1-10000，超过实际期数按实际统计 |
| 下注项 | `大:1000` | 写法 `大:1000,小:500` |
| 连续轮数 | 3 | 1-200 |
| 投注方式 | 固定 | 固定 / 递增 / 倍注 |
| 多条间隔 | 30 秒 | 同一轮多条回帖的间隔 |
| 实盘下注 | 关 | **打开才会真的回帖** |
| 赔率 | 2 / 5 / 10 | 大小 / 顺子 / 豹子，含本金 |

## 远程命令

| 命令 | 说明 |
| --- | --- |
| `/骰子` | 当前轮次、开奖时间、近 6 期 |
| `/下注 大 1000` | 即时单条下注（实盘模式下即视为确认） |
| `/停注` | 停止自动下注队列 |

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `plugin/HdskyDice/state` | 轮次 + 统计 + 队列 + 收益 |
| GET | `plugin/HdskyDice/history?limit=50` | 开奖流水 |
| GET | `plugin/HdskyDice/refresh` | 立即抓一次 |
| GET | `plugin/HdskyDice/check_cookie` | 检测登录态 |
| POST | `plugin/HdskyDice/import_seed?path=` | 导入历史 jsonl，不传 path 自动扫描 |
| POST | `plugin/HdskyDice/bet?option=大&amount=1000` | 手动下注 |
| POST | `plugin/HdskyDice/queue_start` | 按配置启动队列 |
| GET | `plugin/HdskyDice/queue_stop` | 停止 |
| GET | `plugin/HdskyDice/queue_resume` | 继续 |
| GET | `plugin/HdskyDice/queue_finish` | 结束 |

## 数据

全部落在插件数据目录，不碰宿主数据库：

- `draws.jsonl` 开奖流水（追加写）
- `bets.json` 下注流水
- `queue.json` 队列状态
- `events.json` 运行日志

## 注意

- 轮询和回帖频率别调激进，容易触发论坛限制。
- 实盘前先用模拟模式跑几轮，确认评论格式和轮次都对。
- 统计只反映历史样本，不代表下一期结果。
