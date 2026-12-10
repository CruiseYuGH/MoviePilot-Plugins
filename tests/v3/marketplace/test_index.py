"""市场索引与插件源码的一致性检查。

两个新收录的第三方插件（NodelocSignin / SunnySignin）代码原样保留，
这里只保证索引键、类名、目录名、版本号三者不漂移。
"""
import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INDEX = ROOT / "package.v3.json"
PLUGINS_DIR = ROOT / "plugins.v3"
ICONS_DIR = ROOT / "icons"


def _index() -> dict:
    return json.loads(INDEX.read_text(encoding="utf-8"))


def _class_attrs(plugin_id: str) -> dict:
    source = (PLUGINS_DIR / plugin_id.lower() / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    assert classes, f"{plugin_id} 未定义主类"
    main = classes[0]
    attrs = {}
    for node in main.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            if isinstance(node.value, ast.Constant):
                attrs[node.targets[0].id] = node.value.value
    return {"class_name": main.name, **attrs}


@pytest.mark.v3
def test_index_entries_have_plugin_directories():
    for plugin_id in _index():
        assert (PLUGINS_DIR / plugin_id.lower() / "__init__.py").is_file(), plugin_id


@pytest.mark.v3
def test_class_name_matches_index_key_and_directory():
    for plugin_id in _index():
        attrs = _class_attrs(plugin_id)
        assert attrs["class_name"] == plugin_id, plugin_id
        assert (PLUGINS_DIR / plugin_id.lower()).is_dir(), plugin_id


@pytest.mark.v3
def test_version_tri_consistency():
    for plugin_id, meta in _index().items():
        attrs = _class_attrs(plugin_id)
        assert attrs.get("plugin_version") == meta["version"], plugin_id
        assert next(iter(meta["history"])) == f"v{meta['version']}", plugin_id


@pytest.mark.v3
def test_icon_files_exist():
    for plugin_id, meta in _index().items():
        assert (ICONS_DIR / meta["icon"]).is_file(), plugin_id


@pytest.mark.v3
def test_no_test_files_inside_plugin_directories():
    """插件按整目录下发，测试文件不能混进运行时副本。"""
    for plugin_id in _index():
        plugin_dir = PLUGINS_DIR / plugin_id.lower()
        assert not list(plugin_dir.rglob("test_*.py")), plugin_id
        assert not list(plugin_dir.rglob("conftest.py")), plugin_id


@pytest.mark.v3
def test_imported_plugins_avoid_forbidden_host_modules():
    forbidden = ("app.core", "app.helper", "app.utils", "app.db.models")
    for plugin_id in ("NodelocSignin", "SunnySignin"):
        source = (PLUGINS_DIR / plugin_id.lower() / "__init__.py").read_text(encoding="utf-8")
        for prefix in forbidden:
            assert f"from {prefix}" not in source, f"{plugin_id} 导入了 {prefix}"
            assert f"import {prefix}" not in source, f"{plugin_id} 导入了 {prefix}"
