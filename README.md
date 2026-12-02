# pairwise-keep-screen-awake

## 领域

应用开发

## 主题

屏幕常亮与前后台

## 说明

常亮按引用计数、恢复按前台重申请、释放按页面退出。

## 目录

- `mobile/__init__.py`
- `mobile/wakekeep.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_wakekeep.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
