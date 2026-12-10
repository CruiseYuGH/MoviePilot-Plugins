# SunnyPT 签到

MoviePilot V3 插件，每天在 [SunnyPT](https://sunnypt.top) 自动签到，并记录魔力（积分）、连续天数与当日排名。

## 功能

- 账号密码自动登录换取 `accessToken`（走 `AuthSession` Cookie 解 JWT），Token 剩余有效期大于 30 分钟时直接复用，不重复登录
- 提交签到前先查出勤状态，今日已签则跳过 POST，不重复领取
- 记录今日魔力、连续天数、累计天数、补签卡、距离日界的等待与失败退避
- 同日只发一条通知（成功或失败只报一次），带魔力、连续天数、累计天数、补签卡
- 支持系统代理、自定义 Cron、结果推送
- 支持 2FA：填写 TOTP Secret 时自动生成 6 位验证码随登录提交，留空则不带 code

## 配置

- `启用插件`：关掉后只有手动执行
- `用户名` / `密码`：登录用，必填（或用 Token 兜底）
- `2FA Secret`：开启谷歌验证时填写 Base32 Secret，留空表示站点没开二次验证
- `Token`：可选手填 `accessToken`，留空则用账号密码自动登录并缓存
- `执行周期`：默认 `2 0-23 * * *`（每小时第 2 分钟尝试一次，成功后当天静默）
- `使用系统代理`：读取 MoviePilot 的 `PROXY` 配置
- `记录保留天数`：历史记录保留天数，默认 30

## 接口

```text
POST https://sunnypt.top/api/auth/session/login          账号密码换取 accessToken
GET  https://api.sunnypt.top/api/v1/attendance/status    出勤状态（连续/累计天数、补签卡、今日是否已签）
POST https://api.sunnypt.top/api/v1/attendance/check-in  提交签到
GET  https://api.sunnypt.top/api/v1/user/details/info    用户详情（魔力、分享率、做种数等）
```

签到返回 `code = 0` 视为成功，`code = 400001` 视为今日已签到，二者都不会再重试。

## 插件 API

```text
GET  /api/v1/plugin/SunnySignin/workbench   工作台快照（配置、账号信息、历史记录）
POST /api/v1/plugin/SunnySignin/run         立即执行一次签到
POST /api/v1/plugin/SunnySignin/refresh     只刷新账号数据，不签到
```

## 远程命令

```text
/sunnypt    立即执行一次签到
```

## 说明

- 本目录为第三方插件原样收录，代码未做改动，`plugin_icon` 仍由插件自行发布图标到前端静态目录或回退站点公网图标；市场列表图标见仓库 `icons/SunnySignin.png`。
- 运行数据（Token、快照、历史）写入插件数据目录，不落宿主数据库。
