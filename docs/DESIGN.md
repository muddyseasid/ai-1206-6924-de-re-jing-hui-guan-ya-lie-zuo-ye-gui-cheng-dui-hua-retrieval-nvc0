# 地热井回灌压裂作业规程对话检索与井区权限版本失效 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（对话检索 RAG 与权限版本控制）
- 工程定位：面向地热田现场压裂作业的纯标准库对话检索内核，以 SQLite WAL 持久化规程版本、前置井区 ACL 裁剪、修订链 DAG 解析与 Helmholtz 自由能拒答为核心，输出零引用作废压裂参数的作业核对单。
- 目标场景：地热田压裂工程师在井场进行多轮回灌井压裂、注水限压与温度梯度追问；规程管理人员发布、作废或回滚各井区作业参数修订版并确保所有在线查询与审计缓存即时失效。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `frac_dialog_lexer` | 多轮追问清洗、物理量单位归一与字符/字节偏移映射 | `CLI query` / `POST /api/rag/query` | `src/geothermal_well_rag/frac_dialog_lexer/` | `tests/test_frac_dialog_lexer.py` |
| `wellzone_acl_pruner` | 井区白名单/密级 ACL 前置过滤与半开 UTC 窗口校验 | `POST /api/acl/check` | `src/geothermal_well_rag/wellzone_acl_pruner/` | `tests/test_wellzone_acl_pruner.py` |
| `injection_rev_resolver` | 修订图 Tarjan SCC 消环为 DAG 并彻底阻断作废条文 | `POST /api/rag/query` | `src/geothermal_well_rag/injection_rev_resolver/` | `tests/test_injection_rev_resolver.py` |
| `well_clause_fuser` | BM25 词项 + 地热工况向量 RRF 尺度不变融合与 IPS 纠偏 | `POST /api/rag/query` | `src/geothermal_well_rag/well_clause_fuser/` | `tests/test_well_clause_fuser.py` |
| `thermal_ground_check` | 逐句引文数值核验、温度缩放与 Helmholtz 自由能 OOD 拒答 | `POST /api/rag/query` | `src/geothermal_well_rag/thermal_ground_check/` | `tests/test_thermal_ground_check.py` |
| `geo_edition_vault` | SQLite WAL 乐观锁发版/作废/回滚与跨模块失效广播 | `CLI edition` / `POST /api/editions/publish` | `src/geothermal_well_rag/geo_edition_vault/` | `tests/test_geo_edition_vault.py` |
| `frac_cite_ledger` | SHA-256 哈希链核对单台账与 `os.replace` 原子 JSON 导出 | `GET /api/ledger/receipts` / `POST /api/ledger/export` | `src/geothermal_well_rag/frac_cite_ledger/` | `tests/test_frac_cite_ledger.py` |
| `well_rag_eval` | Recall@K、引文核验率、越权与作废零泄漏离线评测 | `CLI eval` / `POST /api/eval/run` | `src/geothermal_well_rag/well_rag_eval/` | `tests/test_well_rag_eval.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 混杂全半角、零宽控制符、组合重音与 Emoji 的井场追问 | 文本归一化后 Token 与实体切片回溯原文时发生字符及 UTF-8 字节偏移错位 | 构建逐字素簇偏移映射表，严格保持原始字符与字节边界同步投影 | `src/geothermal_well_rag/frac_dialog_lexer/service.py` | `tests/test_frac_dialog_lexer.py::TestFracDialogLexer::test_nfkc_zero_width_and_emoji_offset_alignment` |
| 跨时区时间戳与同井区多版本规程生效窗口紧邻或重叠 | 边界时刻重复计入两版规程，或同域重叠区间静默覆盖 | 统一转换至 UTC 按严格半开区间 `[start, end)` 裁决，并主动检出重叠窗口冲突 | `src/geothermal_well_rag/wellzone_acl_pruner/service.py` | `tests/test_wellzone_acl_pruner.py::TestWellzoneAclPruner::test_strict_half_open_utc_and_overlap_detection` |
| 规程修订链存在自环、交叉互相替代环或已作废压力参数 | 递归追溯最新版本时无限循环，或作废高压参数被误引用 | 运行 Tarjan SCC 算法缩点构 DAG 或严格报错返回环路径，彻底剥离作废与被替代条文 | `src/geothermal_well_rag/injection_rev_resolver/service.py` | `tests/test_injection_rev_resolver.py::TestInjectionRevResolver::test_tarjan_scc_cycle_breaking_and_revoked_block` |
| BM25 词项分值（0..30）与工况向量余弦（-1..1）量纲悬殊 | 直接线性加权导致高量纲路垄断排序，或首屏曝光偏置压制尾部高质条文 | 采用 RRF 倒数秩融合保障单路尺度放大不变性，并叠加 IPS 权重校准排序 | `src/geothermal_well_rag/well_clause_fuser/service.py` | `tests/test_well_clause_fuser.py::TestWellClauseFuser::test_rrf_scale_invariance_against_monopoly` |
| 非地热领域噪声查询、极端 Logits 数值与无依据数值编造 | 直接 `exp` 上下溢出现 `NaN`，或对域外无关问题给出高置信错误压裂参数 | 局部极大值平移 LogSumExp + 温度缩放 + Helmholtz 自由能门限拒答，并逐句校验数值与引文 | `src/geothermal_well_rag/thermal_ground_check/service.py` | `tests/test_thermal_ground_check.py::TestThermalGroundCheck::test_helmholtz_ood_rejection_and_extreme_logits` |
| 首屏曝光位置偏置压制低曝光高质量条款 | 相关性接近的条款因历史曝光低而永远排不进引用名单 | 相对接近带宽（`ips_relevance_epsilon_rel`）内按 IPS 纠偏分确定性重排，带宽外严格保持 RRF 相关性优先 | `src/geothermal_well_rag/well_clause_fuser/service.py` | `tests/test_well_clause_fuser.py::TestWellClauseFuser::test_ips_debias_promotes_low_exposure_only_within_close_band` |
| 多工序追问中协同工序缺依据、补引又挤占主井区引用名额 | 核对单对协同工序查不全，或协同引用无约束地挤掉主井区关键条款 | 主井区保底名额 + 协同图门控的确定性让位仲裁，让位与拒让全部记入 `slot_arbitration` | `src/geothermal_well_rag/rag_orchestrator.py` | `tests/test_end_to_end.py::TestEndToEndGeothermalRag::test_slot_arbitration_yields_main_zone_excess_to_collaborative_op` |
| 操作员追问越权井区/工序，或授权范围内确实没有依据 | 把越权误报成"没查到"诱导越权尝试，或为掩饰而暴露受限条款内容 | 目标一致性地板拒答 + `scope_notice` 三态区分，响应全字段脱敏受限条款标识，ACL 拒绝明细聚合为原因计数 | `src/geothermal_well_rag/rag_orchestrator.py` | `tests/test_end_to_end.py::TestEndToEndGeothermalRag::test_scope_notice_distinguishes_unauthorized_from_not_found` |
| 网络重试/客户端重复提交同一核对单请求 | 台账重复记账、哈希链膨胀，且重试响应与首次签发不一致 | 请求指纹（权限 + `config_hash` + 请求内容）命中即重放原核对单与原回执，事务内兜底去重 | `src/geothermal_well_rag/frac_cite_ledger/service.py`、`src/geothermal_well_rag/rag_orchestrator.py` | `tests/test_end_to_end.py::TestEndToEndGeothermalRag::test_idempotent_retry_returns_original_checklist_without_double_ledger` |
| 多客户端并发发布/作废规程或发版后下游旧缓存继续生效 | 陈旧提交覆盖最新规程，或权限、修订、台账模块仍命中过期 `config_hash` | 在 SQLite WAL `BEGIN IMMEDIATE` 内执行版本乐观锁校验，更新 `config_hash` 并广播失效三下游模块 | `src/geothermal_well_rag/geo_edition_vault/service.py` | `tests/test_geo_edition_vault.py::TestGeoEditionVault::test_optimistic_lock_and_three_module_invalidation` |
| 无相关规程查询或全部预测均为负样本的评测桶 | `ideal=0` 引发除零崩溃，或全负样本桶输出虚假高准确率 | 显式划分 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS` 与 `ALL_NEGATIVE_BUCKET` 状态并安全归零 | `src/geothermal_well_rag/well_rag_eval/service.py` | `tests/test_well_rag_eval.py::TestWellRagEval::test_empty_relevant_and_all_negative_zero_division_guard` |

## 4. 核心一致性与工程不变式
- **权限前置与零作废引用不变式**：检索融合与核对单生成仅能访问通过 `wellzone_acl_pruner` 与 `injection_rev_resolver` 双重过滤的活动条文，任何未授权井区及 `REVOKED`/`SUPERSEDED` 条文不得出现在召回列表或引文集合中。
- **受限条款不暴露不变式**：问答响应的任何字段都不得包含因权限被拒且仍为 `ACTIVE` 的条款标识、标题、正文或参数；越权信息仅以聚合计数（`restricted_match_count`、`denied_summary`）与三态 `scope_notice` 呈现。
- **推断仅排序不变式**：词法器推断的井区与工序只改变融合排序与目标一致性判定，绝不改变 ACL 授权池的成员构成。
- **字符与 UTF-8 字节偏移恒等式**：词法器产出的所有分词与物理量均满足 `raw[char_start:char_end] == raw.encode("utf-8")[byte_start:byte_end].decode("utf-8")`。
- **版本单调与缓存同步不变式**：`geo_edition_vault` 每次发布、作废或回滚都在 `BEGIN IMMEDIATE` 事务内单调递增 `version_num`、更新 `config_hash`，并清零 `wellzone_acl_pruner`、`injection_rev_resolver` 与 `frac_cite_ledger` 的旧版本缓存。
- **请求幂等不变式**：权限与 `config_hash` 未变时，同一请求指纹的重试必须返回首次签发的核对单与原台账回执，台账条目数不得增加；任一变化都必须产生新指纹、新核对单与新台账条目。
- **台账哈希链与原子导出不变式**：`frac_cite_ledger` 每条记录通过 `prev_hash` 与规范 JSON SHA-256 绑定，篡改任意记录可在 `verify_chain()` 立即检出；文件导出使用同目录临时文件 `fsync` + `os.replace`。

## 5. 当前范围与运行边界
- 基于 Python 3.11 纯标准库离线自足运行，不依赖外网大模型 API、向量数据库或第三方检索框架。
- 工况向量与词项索引面向地热田规程条文与物理量特征构造，当前不包含测井曲线二进制 LAS/SEGY 波形解析或实时井下传感器流接入。
