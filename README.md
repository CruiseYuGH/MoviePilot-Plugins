# MoviePilot-Plugins（自建插件市场）

个人自用的 MoviePilot 插件市场仓库，fork 自
[jxxghp/MoviePilot-Plugins](https://github.com/jxxghp/MoviePilot-Plugins)，
上游插件已全部移除，只保留自己维护的插件。

## 插件列表

| 插件 ID | 名称 | 版本 | 说明 |
| --- | --- | --- | --- |
| `CrabPTDaily` | 蟹黄堡每日任务 | 1.0.0 | 每天自动完成蟹黄堡（mr.crabpt.vip）的随机签到、每日拼手气红包与积分抽奖，先查状态再动手，可设保留积分；首页仪表板看当日战果。 |
| `HdskyDice` | HDSky 掷骰子 | 1.1.1 | 跟随 HDSky 掷骰子轮次抓开奖，统计位置点数与形态分布，支持自动下注队列与收益结算。Cookie / UA / 代理从站点管理读取，默认模拟模式。 |
| `SkyRelief` | HDSky 救济金 | 1.2.0 | 按「上次领取 + 7 天」的同一时刻才动：读魔力后按轮下「豹子 10w」把余额压空，到救济金帖回帖申请，一分钟后再读首页核对到账，到账后可用救济金继续押注压空。未到点不读站点。默认模拟模式。 |
| `NodeLocSignin` | NodeLoc 签到 | 1.3.7 | 每天自动完成 NodeLoc（nodeloc.com）签到，Cookie 留空自动读站点管理，先查状态再提交，记录今日积分与连续天数。第三方插件原样收录。 |
| `SunnySignin` | SunnyPT 签到 | 1.1.5 | SunnyPT（sunnypt.top）每日签到，账号密码换 Token 并复用，记录魔力、连续天数、累计天数、补签卡与排名，支持 2FA 与代理。第三方插件原样收录。 |

## 目录结构

```text
MoviePilot-Plugins/
├── plugins.v3/
│   ├── hdskydice/          # 插件源码，目录名 = 主类名小写
│   │   ├── __init__.py     # HdskyDice 主类：生命周期 / 表单 / 详情页 / 仪表板 / API
│   │   ├── engine.py       # 轮次状态机 + 下注队列
│   │   ├── analytics.py    # 统计与收益结算
│   │   ├── client.py       # 论坛页面解析与回帖
│   │   ├── store.py        # 数据持久化
│   │   └── README.md       # 插件使用说明
│   └── crabptdaily/        # 蟹黄堡每日任务
│       ├── __init__.py     # CrabPTDaily 主类
│       ├── client.py       # /prod-api 客户端（登录、签到、红包、抽奖）
│       ├── tasks.py        # 三项任务的编排与跳过条件
│       ├── store.py        # token / 当日状态 / 流水
│       └── README.md
├── plugins.v3/skyrelief/       # HDSky 救济金
│   ├── __init__.py             # SkyRelief 主类：配置 / 详情页 / API / 仪表板
│   ├── flow.py                 # 状态机：查资格 → 压空 → 领取 → 核对
│   ├── client.py               # 读魔力、找轮次、回帖
│   ├── store.py                # 流程状态、下注流水、执行记录
│   └── README.md
├── plugins.v3/sunnysignin/     # SunnyPT 签到（第三方，原样收录）
│   ├── __init__.py             # SunnySignin 主类（登录 / 签到 / 通知 / API）
│   ├── dist/assets_sunny100/   # 预构建 Vue 前端（remoteEntry.js 由宿主加载）
│   ├── frontend/               # 前端源码
│   └── README.md
├── plugins.v3/nodelocsignin/   # NodeLoc 签到（第三方，原样收录）
│   ├── __init__.py             # NodelocSignin 主类（Cookie 读取 / 签到 / API）
│   ├── dist/assets_v137/       # 预构建 Vue 前端
│   ├── frontend/               # 前端源码
│   └── README.md
├── tests/v3/               # 单测（不放进插件目录，插件会整目录下发）
├── icons/                  # 插件图标
├── package.v3.json         # 市场索引
└── pytest.ini
```

## 接入 MoviePilot

在 MoviePilot 的 `PLUGIN_MARKET` 配置里加上本仓库（与官方市场用英文逗号分隔）：

```text
https://github.com/jxxghp/MoviePilot-Plugins,https://github.com/CruiseYuGH/MoviePilot-Plugins
```

市场只读取 `main` 分支的 `package.v3.json`。

## 新增插件的约定

- 插件目录名必须是主类名全小写，主类定义在目录的 `__init__.py`。
- `plugin_version`、`package.v3.json` 的 `version`、`history` 顶部版本号三者必须一致，`history` 按语义版本倒序。
- 只用 `app.sdk.*`（配置、日志、缓存、事件、网络、服务），不导入 `app.core.*` / `app.helper.*` / `app.db.models.*`。
- 运行数据写入插件数据目录（`get_data_path()`），不写回源码目录；不操作宿主数据库表。
- 测试放 `tests/v3/<插件ID>/`，提交前跑 `python -m py_compile` 与 `python -m pytest tests/v3 -q`。

## 免责声明

本仓库仅个人自用，不向官方市场提交。上游仓库明确不接受赌博类插件，因此该类插件只存在于本仓库。
