# pairwise-split-pane-resizer

## 领域

应用开发

## 主题

分栏拖动与布局持久化

## 说明

宽度按容器比例、极限按最小约束夹取、保存按拖动节流。

## 目录

- `desktop/__init__.py`
- `desktop/splitpane.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_splitpane.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
