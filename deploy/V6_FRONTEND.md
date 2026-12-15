# V6 前端交互迁移

实施工作树为 `/data3/wujing02/video-agent-ds-source-20261215`。源固定 `80c7105c79b6a9b68cd95278413183d276d0e36d`，已迁基线 `a52a3db0ad79e167b90c4afa1b42e69d6abe7988`。本文记录开发验证，不代表生产发布。

## 实际差异与实现

| 源 GUI 产品行为 | DS 原实现 | V6 处理 |
| --- | --- | --- |
| 角色头像网格 | 所有选项统一图片网格 | 根据已校验 ref_token 和卡片标题显示角色头像网格；稳定 option ID、图片失败手动重试和选择状态保留 |
| 角色独立干声试听 | 只显示角色图片，未冻结干声 | 从精确绑定角色包的首个真实本地干声冻结audio对象，沿现有卡片revision授权媒体URL播放；不预加载、不同角色互斥播放、刷新不重播 |
| 参考视频选择 | 已有真实 video 和 source 外链，但通用网格 | 视频卡独立列表；真实视频仍 controls/playsinline，来源网页仍安全外链，不把封面或网页当视频 |
| 修改要求 | 已有 custom 正文/附件和剧本编辑，名称不清晰 | 增加修改要求入口聚焦原输入，保留4000字符、8附件和原request_id/revision；脚本编辑继续独立重新确认 |
| 资产栏首访展开3秒 | 常驻资产条，按阶段猜25/50/75/100% | 有资产时首次展开3秒；刷新不延长时限；鼠标/键盘浏览后保持展开；后台暂停；目录按钮可随时打开/关闭；删除虚构百分比 |
| 查看全部与资产目录 | 目录及全部文件分页已有 | 查看全部进入现有目录，补剧本/音频目录；全部文件入口仍服务端游标分页，绝不全量扫描 |
| 主导演/分镜师/剪辑师 | 原导演和执行标签 | 保留本轮统一名称改动；不创建子Agent直接问用户通道 |
| 自动语义验收 | 欢迎和演示暗示自动VideoRead，虚构口型/台词通过 | 默认只宣告L0；定向审片保留手动入口。演示明确无真实内容验收，缺ASR证据不显示听验结论 |
| 当前Take技术结果 | 列表只展示旧QC verdict，产物缺L0展示 | 消费后端当前Take的l0_tech_audit；tech_ok=true/false/null分别为技术通过/问题/未完成；旧Take预览不套当前报告 |

源 Node/Pi 控制面、文件路径媒体端点和隐式自动关闭确认不迁入。DS 原SQL卡片权威、权限、分页、草稿、SSE恢复、202受理和取消等待终态保持原协议。修改要求不被解释为付费确认。选项最多12项，资产条最多12张缩略图；提示记忆为sessionStorage最近100个会话，读取上限16Ki字符，存储不可用退回当前页面标记。新增交互没有SQL、Redis、网络请求或周期轮询，只有一个3秒提示计时器。

L0消费契约：`readable_shots[].l0_tech_audit` 和 `artifacts[].l0_tech_audit` 属于当前准确Take，字段为 `tech_ok:bool|null`、`semantic_reviewed:false`、`tech_blockers`、`tech_warnings`。后端最多各16条280字符；界面最多显示12条，不从旧latest_qc_report推导技术成功。原定向审片报告保留历史；仅audit_scope.audio_evidence=asr时展示转写证据，仍不视为口型独立测量。

## 验证证据

在独立随机127.0.0.1端口以静态ThreadingHTTPServer启动frontend，Chromium真实浏览器拦截API为固定fixture，无生产业务写入、无真实模型/供应商调用。以下不是线上或十万用户容量验证：

- node --check：studio.js、interactions.js、新专项脚本。
- check_v4_interactions_client.cjs：媒体/焦点保留、未知请求原ID恢复、旧事件围栏、刷新、上传、202后缓存失败、历史恢复与脚本确认通过。
- check_live_client.cjs：SSE生命周期、恢复快照、角色署名、迟到事件/修订、终态、前台恢复、同会话排队、受理后缓存失败通过。
- check_media_refresh.cjs：20轮更新保持图片节点与请求数、失败手动重试、视频持续播放通过。
- check_pagination_client.cjs：对话/历史/文件/方案/素材分页及实时游标分离通过。
- check_v6_frontend_client.cjs：3秒自动收起不被20轮刷新延长、手动展开保持、资产节点稳定、目录不额外请求、角色/视频布局、修改草稿焦点、320/390宽度、L0三态/证据和旧Take不套新报告。

专项首次执行因测试误点遮罩中心被目录面板遮挡而超时，修正为实际关闭按钮后通过；不涉及产品绕过点击。测试服务器在验证后清理。

## 边界及发布验收

角色干声试听已沿既有卡片媒体授权接口补齐，无新增API路由、公共schema或数据库变更。仅真实角色图片卡能附带已绑定本地音频；不使用provider临时URL、猜测地址或透传BOSS key。无本地干声的角色不展示空试听按钮。源显式display_layout暂由既有类型/素材令牌推导，若需要模型选择角色/参考布局，需扩展严格白名单协议并同时验证刷新和历史恢复。

根Agent统一提交、推送、部署；必须publish_frontend.py生成新不可变目录，包含interactions.js，更新ingress root、渲染并nginx -t及reload；检查JS/CSS字节、CSP、缓存策略、真实登录、移动端、参考视频、取消终态与重连。无需数据库变更来支持本界面。L0后端投影和API真实素材/卡片全链路仍需统一真机验收。十万到达目标未在本专项重跑；本变更不增加服务端入口或周期请求，但不能据此声称集群容量已通过。


## 干声冻结与取消边界

`gate_resolver._character`只读取当前精确版本角色包声明的本地音频，`interaction_media.freeze`再次使用绑定素材路径边界验证；`shared.interactions`既有投影和`api.interactions.preview`继续检查owner、conversation、gate、option/index和revision。公开卡片只有kind和授权URL；冻结对象不依赖原本地文件后续变化，旧revision在换选后返回409。没有新增素材列表扫描或授权查询。

每次最多12个选项，角色图片+音频合计不超过64MiB；wav/mp3/m4a/ogg/flac白名单。对象上传使用短命独立进程，流式hash/上传，512MiB地址空间、64MiB文件、128FD、64KiB输出硬边界，SDK零重试和单并发/单IO队列；PDEATHSIG和启动后parent PID复核防父进程退出后继续上传。进程组在取消或超时时回收；沿用DSH_TOOL_TIMEOUT_SECONDS，ask_user起点预留15秒后形成绝对deadline，CLI与所有freeze串行上传共享剩余时间，未新增配置。未知上传只允许复用内容寻址的同一对象，不重新发起模型生成。`interaction.media_upload.failed`记录统一storage_write_failed/storage_write、白名单原因、异常类型及本次字节/时间阈值；不记录路径、原始异常正文或对象密钥。取消后仍按SQL权威终态展示。普通本地ObjectStore临时副本沿既有原子写入机制、单文件64MiB上限；线上远端上传不新增完整文件落盘。

专项证据（自有隔离fixture，不代表线上BOSS/真实音频内容或容量验收）：

- `check_v6_character_audio.py`：真实SQL登录session和媒体鉴权，未登录401/其他owner404/过期session401、原文件变化后冻结WAV的GET/HEAD/Range、刷新旧revision409、新revision仍读冻结字节、非角色注入拒绝、越界本地音频不公开、图片+音频共同64MiB边界。
- `check_v4_preview_tools.py`：保留原11项断言；fixture补齐新V6声明及真实files，未放宽runtime严格校验。
- `test_interaction_media_upload.py`：真实上传子进程同对象重放、期限已耗尽/已取消不spawn、实际HTTP存储挂起时2秒墙钟超时、运行中取消回收、/proc验证三类资源限制、父进程SIGKILL后子进程退出、子进程大小拒绝。未调用模型或真实对象供应商。
- `check_v6_audio_client.cjs`：Chromium真实WAV播放，首次0媒体请求，互斥试听，20轮稳定DOM刷新保持播放，revision变化停止旧音频且不重播，页面退出停止，320/390宽度；API是明确stub。
- 音频实现后重跑原交互与稳定媒体浏览器回归通过。API路由和公开投影复用原实现，无需新增权限绕过。Python共19项通过。
