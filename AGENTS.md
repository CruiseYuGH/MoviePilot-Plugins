# Repository Guidelines

个人自用的 MoviePilot 插件市场仓库，默认分支 `main`，只维护 V3 插件（`plugins.v3/` + `package.v3.json`）。
上游插件已全部移除，上游文档、CI 与脚本不再随仓库提供，需要查开发规范请直接看
[jxxghp/MoviePilot-Plugins](https://github.com/jxxghp/MoviePilot-Plugins)。

## 目录与元数据约定

- 一个插件对应一个与主类名全小写一致的目录（`class HdskyDice` → `plugins.v3/hdskydice/`），主类定义在 `__init__.py`。
- `plugin_version`、`package.v3.json` 的 `version`、`history` 顶部版本号三者必须一致，`history` 按语义版本降序。
- 图标放 `icons/`，索引里的 `icon` 与插件的 `plugin_icon` 用同一文件名。
- 第三方插件原样收录（`sunnysignin`、`nodelocsignin`）时不改其代码，`plugin_icon` 保持原值，市场列表图标另放 `icons/` 并在索引里引用。
- 只用 `app.sdk.*` 公开契约（配置、日志、缓存、事件、网络、服务）；不导入 `app.core.*`、`app.helper.*`、`app.utils.*`、`app.db.models.*`，不持有 `SessionFactory`。
- 不跨插件导入、不改写 `sys.path`。
- 插件运行数据写入插件数据目录（`get_data_path()`），不写回源码目录，也不建宿主数据库表。
- 额外 Python 依赖写在插件目录的 `pyproject.toml`，不提交插件级锁文件。

## 测试与提交前检查

- 单测放 `tests/v3/<plugin_id>/test_*.py`，严禁放进插件源码目录（插件按整目录下发，测试会被带进运行时副本）。
- 统一 pytest 风格 + `assert`；网络与宿主服务用 mock/桩隔离。
- 提交前运行：

```bash
python -m py_compile plugins.v3/*/*.py tests/v3/*/*.py
python -m pytest tests/v3 -q
git diff --check
```
