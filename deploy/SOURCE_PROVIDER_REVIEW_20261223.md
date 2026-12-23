# 源项目业务与 Provider 接入复审

复查源项目 updream-video-agent 的 c798b4a5d 和迁移版本 5b3093c、本项目直连前 18b051f 与 bb92ac8。以下 core 路径相对 experiments/video-agent。ai-tool 的 a4a004cba6 只用于核对供应商调用。禁止据此改写创作、审批、交付和扣费规则。

## 这次故障

方案中的模板原片、会话附件和可发给供应商的输入是三种独立记录。没有附件编号不能推断用户缺视频。已有角色参考和定妆图同时出现在编译记录中，也不能推断用户拒绝授权。

本次把镜头输入限制提前反馈到建方案、改方案、读取和定妆确认，保留原镜头。明确选择已验证的完整原片传输时，由平台按当前轮绑定的模板与角色版本读取原件。校验选角凭据、造型、镜头、包摘要、成员内容和撤销状态，存入 BOSS 后在原方案发布事务复核。重复发布复用相同标识。失租、版本变化或提交失败不发布部分附件，不能据此生成或扣款。旧卡不自动作答，已确认订单不重放。

## 分层检查结果

|环节|业务依据|直连差异与处置|
|---|---|---|
|角色、原片与声音|源 core/orchestrator.py 1150、1267、1357、1410–1458、1538 支持选角、分槽、裁剪、去声和排序|本项目同文件 3497、3995–4033 和 shared/direct_gesture.py 限定单个完整音轨样例。ai-tool common/video/happywan.py 29–92 负责组装输入数组，不限定角色。保留用户选择，去声请求不能转为完整音轨外发。|
|参考图|直连前 core/executor.py 774、898、1516 按角色包选图，保留独立输入。迁移版 core/execution/video_stage.py 559 和 route_policy.py 74–116 排除被替代记录|core/shot_compiler.py 428–478 暂存记录数不等于发送数。shared/direct_design.linked 仅接单张定妆。明确报告组合解析限制，不再报授权拒绝。不得擅删角色或任选一张。|
|分镜与续拍|源 core/orchestrator.py 621、2562 和迁移版 execution/runner.py 436、466 按依赖分批|shared/direct_story.py 131–422 与 direct_tail.py 76–99 仍限制图序、声音、续拍额外参考。应按原有依赖、有效输入和顺序还原，禁止把全部图片归为定妆。|
|模型与规格|用户选定模型、画幅、音轨和时长属于方案|本项目 core/orchestrator.py 5766、6739、9247，shared/generation_profiles.py、generation_settings.py、media_capabilities.py、media_validation.py、direct_offers.py 有档位、文生模式和样例规格限制。仅可描述当前可下单范围，不能推定源项目禁止其他创作。仍需逐路线核实。|
|审批和报价|直连前 dsh-worker/tools.py 1427–1456 已有脚本确认与审阅。既有用户明确要求的价格和积分单位单独保留|direct_sales 先编译再请求确认。generation_scope.py 211–221 严格版本检查可能使无关修改也需重确，未放宽。scripts/import_ai_tool_prices.py 59–98 的历史映射及回退不能用于推断供应商成本或新增报价。本次未导价。|
|执行与恢复|本平台明确要求用户积分、交付、供应商执行和平台成本独立|shared/direct_media.py 163–226、344–348 以类型取输入，直接放开多图会覆盖。扩展需同时验证有序列表、审批摘要、请求实体和恢复。direct_execution.py 321–366、679–729 与 credit_settlement.py 84–150 保留不明受理不重发、未交付解冻、迟到不补扣。|

## 验收边界

本次修正重复索要原件、误报拒绝与已支持组合的原件绑定。尚未完成任意角色多图、去声原片换角、任意续拍和模型档位等价接入。单个实测样例不能代表整条业务已恢复。后续按源方案有效输入逐项比对，核查工具回执、用户确认、实际请求与结算，禁止静默改选或绕开确认。

部署和回滚按 [模板原件](providers/template-reference.md) 与 [定妆视频](providers/direct-design-video.md)。无表结构、价格、并发池和实例配置变更。每次绑定仅处理已验证的一图一片，事务外核验和传输，事务内按唯一键及素材版本限量读取。未做十万用户同时到达压测。
