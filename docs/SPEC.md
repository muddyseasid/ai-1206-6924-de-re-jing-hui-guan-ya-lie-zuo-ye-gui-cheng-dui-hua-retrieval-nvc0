# `geothermal_well_rag` 工程规格与数据契约

## 1. 物理量与单位归一化规范

| 物理维度 | 支持输入单位 | 标准基准单位 | 换算公式 | 数值容限 |
|---|---|---|---|---|
| 井口/破裂压力 | `MPa`, `kPa`, `bar`, `psi` | `MPa` | `1 kPa = 0.001 MPa`; `1 bar = 0.1 MPa`; `1 psi = 0.00689476 MPa` | `atol = 1e-4 MPa` |
| 地层/注入温度 | `℃`, `°C`, `C`, `℉`, `°F`, `K` | `degC` | `degC = (degF - 32) * 5 / 9`; `degC = K - 273.15` | `atol = 1e-3 degC` |
| 回灌/压裂排量 | `m³/h`, `m3/h`, `L/s`, `L/min`, `bpm` | `m3/h` | `1 L/s = 3.6 m3/h`; `1 L/min = 0.06 m3/h`; `1 bpm = 9.5392 m3/h` | `atol = 1e-3 m3/h` |

## 2. 多轮词法偏移契约

- 输入文本支持全角 ASCII、零宽控制符（`\ufeff`, `\u200b`, `\u200c`, `\u200d`, `\u2060`）、Unicode 组合音标及多字节 Emoji。
- 每个输出 `LexerToken` 与 `NormalizedQuantity` 必须携带半开区间 `[char_start, char_end)` 与 `[byte_start, byte_end)`，并满足恒等切片约束：
  `raw[char_start:char_end] == raw.encode("utf-8")[byte_start:byte_end].decode("utf-8")`。

## 3. 井区 ACL 与 UTC 半开有效期契约

- 操作员凭证 `OperatorPrincipal` 包含：`operator_id`, `allowed_zones`, `clearance_level` (`1..4`), `certified_ops`。
- 规程条文生效窗口严格遵循 UTC 半开区间 `[effective_start_utc, effective_end_utc)`：
  - 若 `query_utc < effective_start_utc`：判定 `WINDOW_NOT_YET_EFFECTIVE`。
  - 若 `query_utc >= effective_end_utc`：判定 `WINDOW_EXPIRED_BOUNDARY`。
- 同一 `(sop_family, well_zone, clause_slot)` 若存在重叠半开区间，必须显式上报 `IntervalOverlapConflict`。

## 4. 修订链 DAG 与作废阻断契约

- 修订图允许任意边序输入，先执行 Tarjan SCC 识别全部强连通分量。
- 存在环路时，严格模式直接返回环路径（如 `CL-A -> CL-B -> CL-A`）；缩点模式将环路折叠为单一确定性规范节点并输出拓扑排序。
- 凡状态为 `REVOKED`、`DEPRECATED` 或被活动新版 `supersedes` 覆盖为 `SUPERSEDED` 的条文，必须进入阻断名单并从下游检索候选集中彻底剔除。

## 5. RRF 融合、自由能拒答与数值校准容限

- RRF 融合公式：
  $$S_{\text{RRF}}(d) = \frac{w_{\text{bm25}}}{k_{\text{rrf}} + \text{rank}_{\text{bm25}}(d)} + \frac{w_{\text{vec}}}{k_{\text{rrf}} + \text{rank}_{\text{vec}}(d)}$$
  保证任意正倍数缩放单路原始分值不改变 RRF 排序。
- IPS 去偏重排：RRF 得分与当前最优得分相对差距不超过 `ips_relevance_epsilon_rel` 的候选视为相关性接近，带宽内按 IPS 纠偏分 `S_{\text{RRF}} \cdot (0.85 + 0.15 \cdot w_{\text{IPS}})` 出队，使低曝光条款能进入原本排不进的引用名单；`ips_relevance_epsilon_rel = 0` 时退化为纯 RRF 排序。
- 温度缩放与 Helmholtz 自由能（局部极值 $m = \max_i z_i / T$ 平移防溢出）：
  $$\text{LSE}(z/T) = m + \ln \sum_i \exp\left(\frac{z_i}{T} - m\right), \quad E(z) = -T \cdot \text{LSE}(z/T)$$
  相对 `decimal.Decimal` 高精度参考实现绝对误差 `< 1e-6`；当 $E(z) > \tau_{\text{ood}}$ 或最高校准概率低于最小支撑门限时触发域外拒答 `ABSTAIN_OOD`。

## 6. SQLite WAL 乐观锁与离线评测契约

- `geo_edition_vault` 所有写事务采用 `BEGIN IMMEDIATE` 锁，校验 `expected_version == active_version` 后递增 `version_num` 并刷新 `config_hash`。
- `well_rag_eval` 对空相关集返回 `EMPTY_RELEVANT_SET`（不计入 Recall@K 除数）、空预测返回 `EMPTY_PREDICTIONS`、全负桶返回 `ALL_NEGATIVE_BUCKET`，杜绝 `0/0` 异常。

## 7. 核对单引文、协同工序名额仲裁与越权区分契约

- **可引用条款**：每条核验通过的核对单句必须携带 `ClauseCitation`，引文格式为 `sop_id§clause_slot/clause_id@edition_id`，并附 `sop_family`、`well_zone`、生效窗口 `[effective_start_utc, effective_end_utc)`。
- **推断只影响排序**：词法器推断的井区与工序不得作为 ACL 过滤条件，仅作为融合排序与目标一致性判定的信号；授权池由操作员权限（白名单、密级、资质）与 UTC 窗口唯一决定。
- **目标一致性地板**：授权池中无任何条款同时匹配推断工序（非空时）与推断井区（非空时）的目标，核对单必须拒答，不得以弱相关条款凑数。
- **协同工序名额仲裁**：主井区保留 `main_zone_min_slots` 个保底引用名额；每个被提及却缺依据的协同工序可补引一条覆盖条款（至多 `collab_max_slots` 条）。名额已满时，仅当该工序登记于协同图 `graph[primary_op]` 中，系统才让主井区超出保底部分的末位引用让位，并在 `slot_arbitration.yielded_clause_ids` 中记账；否则记入 `slot_denied_ops`。
- **越权与没查到区分**：核对单 `scope_notice` 三态——`AUTHORIZED_MATCH`（授权范围内签发）、`RESTRICTED_MATCH_EXISTS`（存在目标一致但越权的有效条款，仅报告计数 `restricted_match_count`）、`NO_MATCH_IN_AUTHORIZED_SCOPE`（授权范围内没查到）。每个推断工序在 `op_basis` 中标注 `CITED` / `POOL_ONLY` / `RESTRICTED` / `NOT_FOUND_IN_AUTHORIZED_SCOPE`。
- **受限条款不暴露**：问答响应任何字段（`acl_prune`、`revision_dag`、`fusion`、`grounding`、`slot_arbitration`、台账回执）不得出现因权限被拒且仍为 `ACTIVE` 的条款标识与内容；ACL 拒绝明细在问答响应中只以 `denied_summary` 原因计数呈现（逐条款诊断仅限 `/api/acl/check` 专用接口）。

## 8. 请求指纹幂等与台账去重契约

- 请求指纹 `request_fingerprint = SHA-256(操作员权限全量 + 对话原文 + query_utc + config_hash)`。
- 指纹命中既有台账记录时，问答必须原样返回首次签发的核对单与原台账回执（`idempotent_replay = true`），且不得在台账中新增条目；`append_receipt` 在 `BEGIN IMMEDIATE` 事务内对重复指纹兜底去重，保证并发重试也不重复记账。
- 操作员权限任一字段变化或规程版本推进（`config_hash` 变化）都产生新指纹，必须重新生成核对单并记账。
