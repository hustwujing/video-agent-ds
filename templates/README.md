# 模板目录

- `platform/` 保存模型路由和适配策略。
- `shared_assets/` 保存画风、字幕和剪辑预设。
- `scripts/` 提供模板编译、校验和索引工具。
- 部署时将自有分镜和角色素材分别放入 `blueprints/` 和 `characters/`，并用 `scripts/build_catalog.py` 生成目录索引。
