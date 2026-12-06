# AgentScope 服务存储改造与初始化方案

生产服务的业务数据和全部 SQLite 数据统一进入一个 MySQL 数据库。Redis 负责登录认证，本地持久卷保存文件。用户打开会话时只读末尾 20 条消息，继续对话时才装载 Agent 执行状态。下表为目标设计，仓库当前的 Alembic 迁移已覆盖其中 14 张业务表。

| MySQL 表的来源 | 数量 | 用途 |
| --- | ---: | --- |
| AgentScope 已有 SQL 模型 | 14 | 接收当前 Redis 业务记录，其中 `sessions` 和 `messages` 需要调整 |
| 从 `analysis.sqlite3` 迁入 | 27 | 分析版本、证据、报告、运行记录、配额与维护 |
| 从 `admission.sqlite3` 迁入 | 2 | Python 执行宿主的配额策略和任务租约 |
| 为会话拆分新增 | 3 | 执行状态、历史业务上下文、大内容引用 |
| 为历史导入新增 | 1 | 批次、断点、校验结果 |
| 合计 | **47** | 另有核心和服务扩展各 1 张 Alembic 版本表，物理表共 **49** 张 |

`maintenance.sqlite3` 也退出运行。它没有用户表，原有的互斥职责由上面 27 张表中的 `analysis_maintenance_runs` 接管。[现有业务表](../../src/agentscope/app/storage/_sql/_tables.py) · [分析主库](analysis_extension/store.py) · [执行准入](analysis_extension/execution_resources.py) · [维护锁](analysis_extension/store_cleanup.py)

## 存储边界

| 组件 | 改造后的数据与职责 |
| --- | --- |
| MySQL | 会话、消息、待处理输入、模型凭据与资源配置，以及三个 SQLite 文件承载的数据和协调职责 |
| 认证 Redis | 沿用 `agentscope:auth:*` 下的账号、密码哈希、权限和带 TTL 的登录会话。各实例使用同一 Redis、认证配置和对外 Cookie 作用域即可共享登录。MySQL 原样使用认证颁发的 `user_id` |
| 本地持久卷 | 工作区和 Markdown 长期记忆、Skill 包、知识库原文件、分析 `blobs/`、`grid-files/`、Python 输入台账及新增的大消息文件。保留原路径映射，持久卷和数据库配套备份 |
| Qdrant | 当前服务配置为进程内 `:memory:`，承载启用知识库后的分块和向量。本机此前盘点未发现业务知识库或文档。切换前再查文档和向量集合，有数据时保留原文件、分块配置与嵌入模型信息，验证重建后再切流 |
| 本体 Elasticsearch | 预算本体服务通过外部 ES 提供检索。继续沿用本体服务的连接和索引 |
| 消息总线 | 当前为 `InMemoryMessageBus`。单实例可继续使用。跨实例处理同一会话时部署共享消息总线，例如独立配置的 `RedisMessageBus`，承载会话锁、SSE 事件和短期重放游标。跨主机还需让执行与恢复节点访问同一批文件 |

业务表 `credentials` 保存调用模型等外部服务所需的凭据。账号登录信息有独立的 Redis 命名空间。迁移工具按业务记录白名单读取 Redis，沿用资源可见性和凭据访问控制，校验报告仅记录计数与校验结果。[服务装配](main.py) · [认证存储](../../src/agentscope/app/auth/_store.py) · [Redis 业务键](../../src/agentscope/app/storage/_redis_storage.py)

## 业务库的 14 张表

| 表 | 一行代表什么 | 初始化和约束 |
| --- | --- | --- |
| `agents` | 智能体的所有者、来源、模型及资源默认配置 | 保留原 ID、共享范围、继承标记、模板和版本信息 |
| `credentials` | 一份外部服务凭据 | 保留原 ID 和所有者，核对模型配置里的引用 |
| `mcps` | 一个已登记的 MCP 服务 | `(user_id, name)` 唯一，保留配置和智能体对它的绑定 |
| `skills` | 一个已登记的 Skill 及制品引用 | `(user_id, name)` 唯一，检查引用的本地制品 |
| `channels` | 一个外部消息渠道、机器人身份及配置 | 平台机器人 ID 全局唯一，保留渠道与来源会话关联 |
| `schedules` | 一条定时任务 | 按用户和智能体归属，保留调度状态和时间 |
| `teams` | 一组团队成员及其会话关系 | 保留主会话、成员会话和角色，导入后双向核对 |
| `sops` | 一份流程定义 | 保留定义、节点与版本信息，以现有记录为准 |
| `sop_runs` | 一次流程执行 | 关联流程、阶段、会话和恢复状态 |
| `knowledge_bases` | 知识库配置、分块与嵌入设置 | 空环境建空表，历史环境导入实际记录 |
| `knowledge_documents` | 一个知识库文档的元数据、原文件引用和处理状态 | 先导入所属知识库，再导入文档，保留处理租约、重试状态 |
| `sessions` | 会话列表中的一项 | 所有者、智能体、标题、来源、团队、原始配置、可恢复状态摘要、创建和更新时间、`next_msg_seq`。列表按原有创建时间倒序 |
| `messages` | 会话中的一条用户或助手消息 | 保留 `(session_id, msg_id)` 主键，新增 `seq`、角色、轻量有序内容及版本。唯一索引 `(session_id, seq)` |
| `message_queues` | 一个会话待处理的用户输入及消费状态 | 保留待处理、已认领、暂停、删除标记、消费回执和队列版本。历史消息和待消费输入分开导入 |

`sessions` 提供按 `(user_id, agent_id, created_at, id)` 的列表索引。拆分后原 `sessions.payload` 只留轻量配置，完整执行状态只保存在检查点及其引用中。SQL 适配器实现专用的 `list_session_summaries` 和 `get_session_summary`，直接读取轻量列。单项查询也用于消息接口的归属校验。等待授权、外部结果、后台工具等摘要与执行状态同事务更新。实时运行状态仍取自消息总线。共享智能体的查询保留现有授权和默认值继承逻辑。[会话摘要](../../src/agentscope/app/storage/_session_summary.py) · [当前 SQL 默认读取路径](../../src/agentscope/app/storage/_base.py)

## 会话拆分与消息分页

| 新表 | 主键或唯一键 | 内容与读写时机 |
| --- | --- | --- |
| `session_states` | 主键 `session_id` | 一行保存当前 Agent 检查点，包括压缩上下文、模型摘要、工具及中间状态、当前输入集引用、格式版本、`row_version`。恢复或执行时按需读取 |
| `session_business_contexts` | 主键 `(session_id, context_ref)`，唯一 `(session_id, position)` | 一行保存一个历史业务上下文，包括轮次、原有顺序、业务范围、交付状态和可选 `input_set_ref`。保留当前选中和多选上下文的原始语义 |
| `chat_content_refs` | 唯一 `(session_id, object_kind, object_id, slot_no)`，索引 `digest` | 指向消息块或检查点中外置的内容。保存原类型、位置、SHA-256、字节数、编码和相对文件键。通过所属会话和对象鉴权后读取原文 |

此前本机抽查的 77.68 MiB 会话里，77.56 MiB 位于分析中间状态。当前状态与五个历史上下文各复制了同一组 384 个输入，共约 76.36 MiB。该会话另有 17 条独立历史消息，合计 11.19 MiB，最大一条约 9.21 MiB，主要是工具返回。

1. 在持久化边界将每个不同的输入集冻结到现有 `input_sets` 对应的 `analysis_input_sets`。集合内将完全相同的查询上下文只存一次，保留 384 个选择各自的顺序、角色、来源和上下文引用。当前状态与历史上下文共用经校验的输入集引用。同内容已有记录可复用，旧记录缺少引用时显式补建并固定证据。保留历史不可变文件和原有外部 ref。
2. 普通消息正文和小型结构化块可以直接存 MySQL。沿用有序 JSON 内容可保留文字、提示、工具调用和返回的原始次序。独立纯文本列可使用 `TEXT` 或 `MEDIUMTEXT`。首轮试点以序列化后的 **64 KiB** 作为单块及整行轻量内容的外置触发值，根据压测调整。超限时保留预览和引用，完整内容写入 `chat-content/` 下的不可变文件。检查点剩余的大字段沿用同一机制。MySQL 的普通 `TEXT` 上限为 65,535 字节，8.4 服务端默认单包为 64 MiB。[字符串类型](https://dev.mysql.com/doc/refman/8.4/en/string-type-syntax.html) · [单包限制](https://dev.mysql.com/doc/refman/8.4/en/packet-too-large.html)
3. 前端显式请求轻量消息视图。点击工具结果时按 `session_id + msg_id + slot_no` 取完整内容，保留原有可见性规则。现有要求完整 `Msg` 的客户端、模型执行和导出使用可还原原始块的读取接口。压缩后的 Agent 上下文从检查点恢复，消息列表从 `messages` 读取。
4. 每个会话从 `seq=1` 起编号。新消息在事务内锁定会话计数行、确认 `msg_id`、分配序号并写入。流式检查点、重试及同 ID 更新保留原序号，以版本阻止过期写入覆盖较新的回复。大文件确认可读后，在同一数据库事务内替换该对象的轻量内容和引用。[InnoDB 计数器行锁](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html)

**打开会话展示末尾 20 条。** 先完成归属校验，再沿 `(session_id, seq)` 从新到旧最多查 21 条。多出的一条用来判断 `has_more`，其余最多 20 条翻转为时间正序返回，界面定位到底部。上滚时用当前最早消息的 `msg_id` 作为 `before`，在同一会话解析出序号，只查更小的序号，插入列表顶部并保持阅读位置。例如共 53 条，依次加载 **34–53、14–33、1–13**。

复用现有 `before`、`has_more` 和 SSE `event_cursor` 契约，将历史默认页大小从 50 调为 20。普通上滚、定位旧回复、SSE 重连共用按消息 ID 合并的逻辑。末页与重放游标继续在同一检查点锁下取得，加载旧页保留当前重放游标。连接恢复后保留已加载的旧页。[历史消息接口](../../src/agentscope/app/_router/_session.py) · [前端历史读取](../web_ui/frontend/src/hooks/useMessages.ts)

## 分析库的 27 张表

下列映射保留历史 ref、版本和关联键。分析所有者 `owner` 是由原 `user_id、agent_id、session_id` 计算的摘要，导入时按现有算法复核。跨会话的相同文件可复用字节，授权仍需检查所属业务记录。[所有者和摘要算法](analysis_extension/models.py)

| 原 SQLite 表 | 目标 MySQL 表 | 内容或关键约束 |
| --- | --- | --- |
| `blobs` | `analysis_blobs` | SHA-256、大小、创建时间。原 JSON 文件保存在持久卷，摘要唯一 |
| `captures` | `analysis_captures` | 工具回执的所有者、ref 和文件摘要，索引 `(owner, created_at)` |
| `source_views` | `analysis_source_views` | 捕获记录对应的来源视图、列和粒度等数据，按 owner、capture 和 ref 查询 |
| `input_sets` | `analysis_input_sets` | 冻结输入集，`(owner, ref)` 唯一，指向不可变内容 |
| `pins` | `analysis_pins` | 保留证据的引用，按引用方和 capture 去重。引用方可为输入集、分析版本或其他已登记引用 |
| `analyses` | `analysis_versions` | 分析草案、发布版本、基线和内容摘要，`(owner, aid, revision)` 唯一 |
| `heads` | `analysis_heads` | 每个 `(owner, aid)` 的已发布版本及下一版本号，发布时校验预期基线 |
| `requests` | `analysis_requests` | `(owner, phase, request_key)` 幂等，同键同内容返回原 ref，异内容报冲突 |
| `presentations` | `analysis_presentations` | 已发布版本的展示、报告或导出引用，保留原顺序和内容摘要 |
| `publication_proposals` | `analysis_publication_proposals` | 待发布或待修复的提案及其分析版本 |
| `document_checks` | `analysis_document_checks` | 按 owner、版本、内容摘要、视口宽度保存文档检查结果 |
| `document_check_requirements` | `analysis_document_check_requirements` | 按 owner、分析、数据摘要及检查类型保存覆盖要求 |
| `semantic_reviews` | `analysis_semantic_reviews` | 语义审查缓存的键、内容摘要和创建时间 |
| `report_reviews` | `analysis_report_reviews` | 一份报告的当前审查结果及更新时间 |
| `report_review_history` | `analysis_report_review_history` | 报告历史审查版本，保留 `(owner, ref, digest)` |
| `review_materials` | `analysis_review_materials` | 审查材料与内容摘要 |
| `action_runs` | `analysis_action_runs` | 从哪个分析发起了什么动作、运行状态及详情 |
| `action_events` | `analysis_action_events` | 每次动作的事件、状态和时间。保留原事件 ID，后续从已导入最大 ID 之后分配 |
| `python_runs` | `analysis_python_runs` | Python 运行记录、输入输出及执行结果摘要 |
| `python_pending` | `analysis_python_pending` | 尚待完成或恢复的运行和截止时间，为到期扫描建索引 |
| `native_results` | `analysis_native_results` | 原生工具结果、调用轮次与顺序，索引 `(owner, turn_key, sequence)` |
| `turn_progress` | `analysis_turn_progress` | 每轮的阶段、重试和补做进度，`(owner, turn_key)` 唯一 |
| `active_analysis_turns` | `analysis_active_turns` | 最后受理的问题、消息和可恢复检查点，每个 owner 一行 |
| `publication_waiters` | `analysis_publication_waiters` | 按用户、智能体、会话和轮次登记待唤醒的发布 |
| `maintenance_runs` | `analysis_maintenance_runs` | 每个存储卷、任务的上次完成时间，增加持有者、租约到期时间、递增的持锁代次 |
| `blob_usage` | `analysis_blob_usage` | 按存储卷记录分析 blob 的实际占用和内容变更序号，支持配额和清理复核 |
| `blob_write_commit` | `analysis_blob_write_commit` | 文件写入标记的提交回执，按卷和标记区分并发操作，供崩溃后对账 |

原 SQLite 的 `TEXT` 混用了标识符、摘要和 JSON。MySQL 对筛选和关联字段建独立列，对结构化详情使用 JSON，可变大内容使用轻量行加内容摘要。本机只读抽查中，`source_views.data` 和 `turn_progress.data` 最大分别为 535,086 和 609,385 字节，这两列迁移时要逐行判断大小。若将新字段外置到分析 blob，须将其摘要加入保留关系和配额核算。历史文件按原字节验 SHA-256，已发布证据保持原摘要。

## 执行配额与维护锁

| 原 SQLite 数据 | 目标 | 初始化与并发规则 |
| --- | --- | --- |
| `admission.sqlite3.policy` | `execution_host_policies` | 每个执行资源池一行，主键 `executor_id`。同一 Docker 宿主或资源池的所有 worker 使用相同稳定 ID，保存原配置指纹、有效 CPU、内存及并发额度 |
| `admission.sqlite3.leases` | `execution_leases` | 以运行租约 ID 为唯一键。保留执行宿主、会话、原 PID、容器、申请顺序、状态、CPU、内存及截止时间。索引 `(executor_id, state, deadline)` 和 `(executor_id, session, state)` |
| `maintenance.sqlite3` 的独占事务 | `analysis_maintenance_runs` 的租约列 | 按 `(volume_id, name)` 抢占。使用数据库时间续租，每次接管递增代次。每批删除前在事务中核验持有者、有效期、代次和最新引用 |

本机盘点时 `policy` 有 1 条，`leases` 为 0 条。正式迁移以停写快照为准。宿主标识由部署配置提供，服务进程重启后沿用同一标识。

准入、认领、释放、切换策略时先锁定对应 `execution_host_policies` 行，再核对总额度、单会话额度及队列先后，最后提交租约变化。Docker 操作在事务外执行，容器回收由匹配执行宿主和容器标签的 worker 完成。保留 `QUEUED`、`RUNNING`、`CLEANUP_PENDING` 的语义。多个实例共享数据库后，避免让每个等待者都按现有 50 ms 的本地间隔访问 MySQL，可用有上限的退避和唤醒后复核。上线对比排队延迟和数据库请求数。[准入与轮询](analysis_extension/execution_resources.py) · [容器与过期执行恢复](analysis_extension/execution_recovery.py)

文件采用同卷临时文件写入、刷新后原子改名、再提交数据库引用。写入方与清理方针对同一卷使用相同的数据库协调行。扫描在事务外，真正删除前在短事务里复核变更序号、标记、文件身份和所有引用，并与并发重新引用互斥。故障后允许有待回收文件，读取端始终能通过已提交引用定位完整文件。分析 blob、消息文件、网格文件分别按各自的引用与保留规则核对。[现有写入协议](analysis_extension/store.py) · [现有保留关系与文件清理](analysis_extension/store_cleanup.py)

## 新环境如何初始化

1. **准备数据库、账号和持久卷。** 建议以 MySQL 8.4、InnoDB、`utf8mb4`、UTC 为部署基线。迁移账号执行 DDL，应用账号仅持有所需的数据读写权限。标识符和唯一键需保留大小写及末尾空格语义。摘要使用 `BINARY(32)` 或等价的定长 ASCII，API 保留原十六进制表示。审查联合索引的最大字节数。业务时间使用 `DATETIME(6)`，并发更新使用整型版本号。[MySQL 排序规则](https://dev.mysql.com/doc/refman/8.4/en/charset-binary-collations.html) · [InnoDB 索引限制](https://dev.mysql.com/doc/refman/8.4/en/innodb-limits.html) · [时间精度](https://dev.mysql.com/doc/refman/8.4/en/fractional-seconds.html)

   ```sql
   CREATE DATABASE IF NOT EXISTS agentscope
     CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;

   SELECT @@version, @@default_storage_engine, @@innodb_page_size, @@max_allowed_packet;
   SHOW CREATE DATABASE agentscope;
   ```

2. **安装驱动并由部署作业执行迁移。** 核心服务使用项目的 `storage-sql` 依赖及异步 MySQL 驱动，例如 `asyncmy`。由部署系统注入 `AGENTSCOPE_SQL_URL`，格式为 `mysql+asyncmy://…/agentscope?charset=utf8mb4`。在仓库根目录可运行以下现有命令。当前 head 为 `0005_message_queues`，只覆盖 14 张业务表。MySQL 的多条 DDL 有隐式提交，发布时记录实际 revision，遇到中断按表和索引状态恢复。[项目迁移入口](../../src/agentscope/app/storage/_sql/_alembic/env.py) · [MySQL DDL 提交行为](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html)

   ```powershell
   .\.venv\Scripts\python.exe -m alembic -c src/agentscope/app/storage/_sql/_alembic/alembic.ini upgrade head
   .\.venv\Scripts\python.exe -m alembic -c src/agentscope/app/storage/_sql/_alembic/alembic.ini current
   ```

3. **实施时补齐两条迁移链。** 核心沿用 `alembic_version`，在 0005 之后调整 `sessions`、`messages`、并发版本和时间精度，增加 `session_states`、`chat_content_refs`。兼容已有 SQL 数据库时先加可空列，分批回填旧 `payload`，按原 `(created_at, msg_id)` 顺序赋 `seq`，再补唯一约束。服务扩展新增独立 Alembic 配置和 `analysis_alembic_version`，负责 27 张分析表、2 张执行表、`session_business_contexts` 和 `storage_migration_progress`。部署作业先执行核心迁移，再执行下面拟定的扩展命令。此扩展配置在实施阶段交付。两条链都到目标版本后才启动副本，副本使用 `create_tables=False, auto_migrate=False`。

   ```powershell
   .\.venv\Scripts\python.exe -m alembic -c examples/agent_service/migrations/alembic.ini upgrade head
   .\.venv\Scripts\python.exe -m alembic -c examples/agent_service/migrations/alembic.ini current
   ```

4. **种子数据只初始化运行所需行。** 为每个持久卷幂等创建 `analysis_blob_usage` 和 `analysis_maintenance_runs` 的清理任务行，初态为未持锁。空分析目录的用量为 0，有旧文件时按当前配额口径扫描分析 `blobs/` 的实际字节数。按执行宿主登记 `execution_host_policies`，已有有效租约时核对配置指纹。新系统的租约、发布等待、消息、分析记录为空。第一个会话创建时再初始化消息序号和检查点。管理员按现有认证启动流程在 Redis 初始化，保持所有实例配置一致。
5. **连接应用并做空库演练。** 业务装配改为 `AsyncSQLAlchemyStorage`，分析中间件、HTTP 路由、发布恢复、定时维护、Python 执行及容器回收共用明确配置的 MySQL 存储入口与连接池。去除依赖 SQLite 文件存在与否的启动条件。同步分析接口可先用 SQLAlchemy Core 加同步 MySQL 驱动在工作线程访问，避免阻塞异步服务。生产统计导出和回归工具读取线上来源的路径也改为该入口。在无 SQLite 文件的独立数据目录中完成登录、首轮对话、分析、发布、恢复及清理，重复运行初始化后行数和历史版本应保持正确。[分析中间件](analysis_extension/bootstrap.py) · [分析 HTTP 路由](analysis_extension/router.py) · [后台维护](analysis_extension/maintenance.py) · [统计导出](../../scripts/export_analysis_capability_usage.py)

## 已有环境如何导入和切换

首批按单机可安排维护窗口设计。先在副本上完整演练并测时。正式迁移使用停写后的统一快照，认证 Redis 可以继续服务。若已产生 MySQL 新写入，回退要处理这部分增量。

| 顺序 | 工作 | 完成条件 |
| --- | --- | --- |
| 1. 盘点 | 按 `RedisStorage.KeyConfig` 枚举业务原始记录和消息 List，另核对索引。盘点三个 SQLite 文件、持久卷、配置指纹及外部引用，按源快照、目标表、外置文件和备份估算磁盘峰值 | 找出跨用户 ID 冲突、名称冲突、过长标识、过期记录、孤儿行、缺失文件。当前 SQL 多数表假设 ID 全局唯一，若旧数据只在用户内唯一，先调整所属表及其子表键后再导入 |
| 2. 取一致快照 | 暂停提问、调度、渠道、索引 worker、Python 准入和自动清理，等待在途提交完成。记录暂挂任务。冻结业务写入后取得 Redis 备份、SQLite 一致性备份和文件快照 | 三种来源对应同一停写边界。备份含 SQLite 已提交的 WAL 内容及恢复台账，旧文件在验收期受保护 |
| 3. 导入资源及会话基本信息 | 按原 ID、原时间导入凭据、智能体、资源、KB 与文档等记录。先建会话和团队等相互关联记录的主体，再补关系列 | 共享资源可见性、继承规则和工作区相对路径可还原。Redis 的 Set、名称 Hash、消息 ID Set 用于核对，在 SQL 内由查询和唯一索引承接。若业务键设置了 TTL，按来源保留到期语义 |
| 4. 导入分析与执行控制 | 先登记分析 blob、捕获、来源和版本，再导入输入集、pins、heads、幂等键、展示、审查和运行记录。补上未发布版本族的序号分配行，发布头保持原值。将旧宿主映射到稳定 `executor_id`，导入 policy 和仍有效的 leases | 每个来源表有去向。旧 `rowid` 参与业务排序的记录回填显式顺序列。保留事件 ID、截止时间和原状态。旧维护锁随旧进程退出，新租约初态空闲，保留上次成功清理时间 |
| 5. 导入状态和消息 | 按会话流式读取 Redis List 并赋 `seq=1…N`，下一序号为 `N+1`。拆分运行态、业务上下文与大块，按原记录重建轻量摘要。导入真实的消息队列及回执 | 每条历史消息恢复后与原始内容等价，次序与 List 一致。超大状态在迁移进程内拆解后入库。原记录内缺失的引用先补建、验证归属再提交 |
| 6. 校验后切读写 | 用只读接口检查列表、末页、历史报告和归属，用隔离演练库做续聊及恢复。所有校验通过后统一启用 MySQL 业务、分析和执行存储，然后恢复后台任务 | 新旧服务始终只有一侧接收业务写入。原租约在对应宿主上核实容器和运行记录后才续接或结案，已完成的外部调用不会因切换再次提交 |

`storage_migration_progress` 的唯一键为 `(run_id, source, entity, shard)`，记录快照标识、映射版本、最后提交的位置、读写条数、校验摘要、状态和错误摘要。分片按确定的主键范围或快照清单划分，消息可按会话和列表位置恢复。数据与进度在同一目标事务提交，重跑遇到同键同内容即复用，异内容列入差异。Redis 扫描允许重复和索引缺项，最终按冻结清单和唯一 ID 对账。文件先落盘再登记，迁移批次同时限制条数和字节数。

SQLite 原有的 `BEGIN IMMEDIATE`、`INSERT OR REPLACE`、`rowid` 和 `PRAGMA data_version` 需要逐处替换。版本分配、发布头推进、幂等检查和证据固定使用明确的行锁、唯一键和事务。配额更新与文件标记提交保留崩溃恢复语义。应用内捕获 `sqlite3.Error` 的路径改接同一存储异常接口。后台发布恢复从 MySQL 等待表启动。[分析事务与发布](analysis_extension/store.py) · [清理并发判断](analysis_extension/store_cleanup.py) · [后台发布恢复](analysis_extension/publication_recovery.py)

## 验收与回退

| 项目 | 可以放行业务写入的条件 |
| --- | --- |
| 数据及文件 | 按用户、会话、表和业务状态核对数量、ID、时间及完整内容校验。拆分项按还原后的逻辑记录比较。所有有效摘要指向可读文件，发布头、pins 和引用均可追溯。联合恢复一份 MySQL 备份与对应持久卷备份 |
| 会话体验 | 覆盖 0、1、20、21、40、53 条，以及同一时间多条消息的情况。末页顺序、上滚、定位旧回复、SSE 重连、同 ID 追加内容均正确。列表与末页请求的 SQL 不读执行大字段，轻量历史请求不打开大文件。工具展开能按授权取回完整结果 |
| 大会话与性能 | 对 77.68 MiB 样本核对完整历史、当前状态和五个历史上下文，验证 384 项的顺序与来源，再做续聊、展开工具结果和后台恢复。在相同数据、机器与并发下比较列表、末页、检查点提交和租约认领的 P50/P95、读写字节及慢查询。用 `EXPLAIN` 核对列表与游标翻页命中索引 |
| 全部 SQLite 退出生产 | 用未挂载三个 SQLite 文件的新目录启动并重启服务。完成来源采集、并发分析发布、Python 排队和超时回收、两个维护进程竞争、持锁者中途退出和旧持有者恢复。确认数据和租约持久化至 MySQL，运行目录未新建 SQLite 文件 |
| 授权与恢复 | 原登录态可访问原有会话，其他用户无法读取会话、报告和大内容。共享智能体、跨实例认证、排队消息、已暂停步骤和发布等待均保持语义。在受控环境中断导入并重跑，核对结果一致 |

切换前或只读验证期发现差异，可将业务入口指回仍处于停写点的旧源。开放 MySQL 写入后，先停新写、记录边界并备份，再通过已演练的反向转换补回新增及变更的消息、状态、分析记录、租约与文件引用，对账后才切回。反向转换尚未就绪时，采用 MySQL 的备份恢复或前向修复。回退操作只处理业务命名空间，认证 Redis 继续承载最新登录态。
