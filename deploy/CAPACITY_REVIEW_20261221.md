# 2026-12-21 共享配额与后台写入排查

本页记录排查结果和后续工作。只有第一批[对话、媒体准入与导演执行分桶](QUOTA_BUCKETS.md)已经上线。以下数字是排查时的运行配置或实测值，不作为配置默认值。线上抽样未见等待中的行锁，当前库没有可用的历史语句摘要，无法据此估算线上锁等待分位数。

## 第二批 · 媒体执行和沙箱一起处理

- shared/media_queue.py 的 start 在续办时仍锁 media_queue_usage，续办既不检查类别上限也不新增占用。隔离 MySQL 持有 editing 行后，另一连接续办 agent_edit 在 1 秒锁等待上限触发 1205。持有 sandbox 行时，新 agent_edit 同样超时，video_read 可领取。
- 优先消除续办的多余锁。shared/media.py 的 claim 在同一事务内继续尝试候选，失败分支可能保留前一个候选的锁。检查满额、跨账号和跨类别的最坏持锁数，保留超时和租约恢复优先级。
- 拟对 media_queue_usage 和 media_resource_usage 分别评估 16 个逻辑桶，保留账号控制。生图 6、视频 20、发现 4、沙箱 12。editing 类别计数本身不执行同类硬限额，不能借改造增加限额。执行桶随 media_job_queue 持久化，沙箱桶随 media_jobs 持久化。首次领取计一次，暂停、接管、续办不重计。终态释放执行桶，仍需清理的沙箱保留至原清理协议允许释放。验证重复回执、进程退出、超时、取消和离线重建。

## 第三批 · 模型请求

- 优先处理 shared/model_requests.py 的 reserve。非 count_only 路径先取 model_gateway_capacity 全局锁，再等待 sandbox_agent_jobs 预算行。隔离库锁住任务 A 预算行，确认 A 已持全局锁后提交独立任务 B 的本地预留，350 毫秒后 B 仍在等待，解锁后两者完成。未调用外部模型。考虑先验证任务及预算，再短时锁全局并复核授权时效、剩余容量和请求身份。必须检查 finish、expire_one 和撤权的锁序。
- shared/director_model_requests.py 已先校验会话、租约、输入和去重，取得全局锁后复查租约。导演与网关各限 24，在途均含 unknown。先量化短临界区等待，再决定是否分桶。shared/discovery_models.py 的 discovery_model 独立限制 4，保留原请求和速率约束。

## 第四批 · SSE

shared/sse_limit.py 已有 8 桶，集群 32、每实例 16、每账号和每会话各 2。隔离库用 8 桶、集群 8、本地 10，独立账号和会话，统计 db.tx 进入次数。首次成功 5 次，填满后第九次拒绝 26 次（账号和会话各一次，每桶建键、回收、锁定各一次）。这是本地仍有余量时的路径。建议优先削减重复建键与逐桶回收，验证满桶、过期、并发重连和迟到关闭。不可依靠无锁读取授权连接。

## 第五批 · 外部调用和后台任务

- shared/provider_capacity.py 的图片和视频共享 provider 行。隔离库保持图片准入事务未提交，视频检查等待 1 秒触发 1205。集群在途 30（图片 6、视频 24），滚动分钟 20（图片 4、视频 16）。保留跨域原子预算，先测量持锁时间。不可拆成独立总额或重发未决请求。
- shared/material_indexer.py 每轮 acquire 后多次 renew。线上 20 秒窗口两端发布与索引版本均为 5856，状态 ready，material_search_index_state 的 Performance Schema 表 I/O 增量为读 198、写 65。轮询 2 秒，租约 900 秒。先评估合并同轮重复续租，保留远端操作及切换别名前后的租约校验、失主隔离与故障接管。
- material_release_state 保证版本顺序，material_export_control 控制导出小队列（上限 32），material_embedding_budget 保护去重计费，admission_audit_control 协调轮转。保留单一权威，避免按表名统一分桶。

## 验证范围

隔离执行 check_gateway_lifecycle、check_director_model_lifecycle、check_sql_sse、check_provider_domains、test_material_indexer_housekeeping、check_material_exports 共 49 项通过。上述锁等待和事务次数来自额外隔离探针。未做十万用户并发验收。实施前后需在同负载下比较锁等待、每次申请的事务数、尾延迟和持续完成量，验证全局上限、账号公平与原请求对账。
