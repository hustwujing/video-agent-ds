# 素材与模板逐源复核（未部署）

固定源 a2c51887 的 templates/scripts/validate_templates.py 新增无本地角色／蓝图目录
的干净克隆分支；仍校验共享资源和适配策略，跳过真实素材包及试编译。源保留 Git
中的 catalog_index.json，小白的 .gitignore 已排除该派生文件，线上检索由 MySQL／
Milvus 承载，不能复制本机索引作为新的业务权威。

目标同脚本补齐干净克隆分支，保留共享编辑预设、字幕／音效引用及模型适配校验；
成功提示明确只验证共享配置，未检查素材包和集中索引。不读写 SQL／Redis／Milvus，
不生成 catalog_index.json，不增加服务、队列或缓存；线上 readiness 原规则保持。
存在任一本地包目录即进入完整包校验，单个缺省目录不造成枚举异常，也不能被当作
完全无素材而跳过完整校验。

上传路径继续为 materials.prepare_upload→describe→material_v3.validate_blueprint→
validate_single_blueprint(strict_prompt_placeholders=True)。本次干净克隆分支只在
validate_all 内，不放宽每个上传包的 schema、角色槽位、占位符或文件校验。
源删除媒体文件只影响 Git 布局，不授权删除已有素材版本、历史绑定或对象原件。

专项执行真实 Python CLI 的正常干净克隆、坏共享预设、坏模型策略和存在本地
错误包四种场景。修复前 4 项中 3 项失败：目录枚举异常掩盖共享配置诊断；修复后
`test_template_clean_checkout` 4/4 通过（0.138 秒）。原有 `test_material_v3`
的两个实际 V3 包用例，以及 `InvalidMaterialCases` 的旧蓝图版本、V3 缺字段、
角色缺 visual_domain、非法角色标识四项回归合计 6/6 通过（1.114 秒），未跳过。
使用自有临时目录和隔离 SQL；没有读写生产素材，也没有更改索引。
日志保留于私有 `.data/source-review/template-clean-checkout-before.log`、
`template-clean-checkout-final.log`、`template-package-regression.log`。
不将离线检查算作线上索引或十万到达容量验证。其余 M12 描述、筛选、预览、示例
和版本保留仍按总矩阵验收。
