# 贡献指南

欢迎提交问题、修复和文档改进。较大的改动请先通过仓库 issue 讨论；勿在公开反馈中粘贴凭据、真实转录或私人数据。

使用 Python 3.9+、uv 和 Node.js。源码位于 `src/capy/`，网页资源随包安装；`monitor.py` 是源码兼容入口。双语用户可见行为变更请同步更新英文及中文文档。

```bash
uv sync
uv run python -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/test_frontend_controls.js
```

测试使用隔离的临时 Claude 配置目录与假 CLI，不调用真实模型，不更改真实用户服务、任务或电源状态。提交前检查相关定向测试、变更范围和 `git diff --check`。遵循仓库的项目约定并保持改动聚焦。
