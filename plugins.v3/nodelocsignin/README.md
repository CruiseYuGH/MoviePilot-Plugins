# NodeLoc 签到

MoviePilot V3 插件，每日调用 NodeLoc `/api/v1/checkin` 完成签到。

## 功能

- 先查询今日签到状态，已签到不会重复 POST
- 支持 MoviePilot 站点管理或手动 Cookie
- 记录今日积分、连续天数、累计积分
- 成功、已签到、失败通知
- 支持系统代理与自定义 Cron
- 北京时间 0 点自然重置

## 配置

- `Cookie`：留空自动读取 MoviePilot 站点管理中 `nodeloc.com` / `www.nodeloc.com` 的 Cookie；填写则优先使用手动值
- Cookie 需要包含 `nl_session` 等登录字段
- `执行周期`：默认每天 08:00
- `使用系统代理`：读取 MoviePilot 的 `PROXY` 配置

## 接口

```text
GET  https://www.nodeloc.com/api/v1/checkin
POST https://www.nodeloc.com/api/v1/checkin
```

POST 使用每次生成的 `Idempotency-Key`，避免重复领取。
