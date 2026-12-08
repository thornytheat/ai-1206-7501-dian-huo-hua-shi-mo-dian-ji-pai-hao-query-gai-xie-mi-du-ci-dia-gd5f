# 电火花石墨电极牌号查询改写与密度词典换版引擎 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向模具电火花加工场景，构建由词法偏移对齐、等静压物性归一化、Tarjan 消环改写树、粗晶放电错代拦截、数值稳定温度校准与自由能拒识、SQLite WAL 词典版本库、SHA-256 防篡改台账及空集安全评测探针构成的纯标准库后端引擎。
- 目标场景：模具电火花工艺员输入带厂牌俗称、混排单位、不可见控制字符或近似替料的检索词，系统在生效词典版本约束下返回规范牌号改写树、粗晶错代拦截单、校准置信度与可验真审计凭证。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `edm_query_lexer` | BOM/零宽/Emoji/全角清洗与字符+UTF-8字节偏移精确对齐 | `clean_and_align` / `EdmQueryLexerService.lex` | `src/graphite_elec_query/edm_query_lexer/service.py` | `tests/test_edm_query_lexer.py` |
| `grain_spec_norm` | 石墨粒度、密度、电阻率、肖氏硬度统一折算与档位划分 | `normalize_spec_text` / `GrainSpecNormService` | `src/graphite_elec_query/grain_spec_norm/service.py` | `tests/test_grain_spec_norm.py` |
| `graphite_alias_dag` | Tarjan SCC 消环缩点、长度归一化束搜索与 `config_hash` 缓存 | `GraphiteAliasDagService.build_rewrite_tree` | `src/graphite_elec_query/graphite_alias_dag/service.py` | `tests/test_graphite_alias_dag.py` |
| `discharge_compat_gate` | 镜面/精加工粗晶禁代拦截、UTC 半开 `[start, end)` 窗口与重叠检出 | `DischargeCompatGateService.gate_candidates` | `src/graphite_elec_query/discharge_compat_gate/service.py` | `tests/test_discharge_compat_gate.py` |
| `electrode_logit_cal` | 平移 LogSumExp/Softmax、温度缩放 ECE 校准与自由能 OOD 拒识 | `ElectrodeLogitCalService.calibrate` | `src/graphite_elec_query/electrode_logit_cal/service.py` | `tests/test_electrode_logit_cal.py` |
| `graphite_dict_vault` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁发版、灰度分桶、回滚与失效广播 | `POST /api/editions/publish` / `CLI edition` | `src/graphite_elec_query/graphite_dict_vault/service.py` | `tests/test_graphite_dict_vault.py` |
| `edm_rewrite_ledger` | SHA-256 哈希链凭证追加、全链篡改检测与临时文件原子 JSON 导出 | `GET /api/ledger/receipts` / `export_receipts_atomic` | `src/graphite_elec_query/edm_rewrite_ledger/service.py` | `tests/test_edm_rewrite_ledger.py` |
| `canary_release_arbiter` | 同批查询双版实际推荐比对、共享别名未测工序留旧、迟到标注回退、回滚不可重开与发布回执幂等 | `POST /api/canary/release` / `arbitrate` / `annotation` / `rollback` | `src/graphite_elec_query/canary_release_arbiter/service.py` | `tests/test_canary_release_arbiter.py`、`tests/test_canary_arbitration_e2e.py` |
| `electrode_eval_probe` | 离线 MRR、NDCG@k、Recall@k 与空相关集/空预测/全负分桶隔离 | `POST /api/eval/probe` / `CLI eval` | `src/graphite_elec_query/electrode_eval_probe/service.py` | `tests/test_electrode_eval_probe.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 别名图双向互引与自引用环 | 束搜索展开陷入死循环或递归栈溢出 | 先运行 Tarjan SCC 折叠成无环缩点图并记录折叠环，再做带重复 n-gram 阻断的束搜索 | `src/graphite_elec_query/graphite_alias_dag/service.py` | `tests/test_graphite_alias_dag.py::TestGraphiteAliasDag::test_tarjan_scc_folds_mutual_and_self_cycles` |
| 词典生效窗口跨时区重叠 | 多版词典在边界时刻歧义生效 | 统一折算 UTC 并按半开区间 `[start_utc, end_utc)` 校验重叠，检出 `OVERLAP_WINDOW_CONFLICT` | `src/graphite_elec_query/discharge_compat_gate/service.py` | `tests/test_discharge_compat_gate.py::TestDischargeCompatGate::test_half_open_window_boundary_and_overlap_detection` |
| 并发换版陈旧版本号提交 | 旧版本覆盖已激活新词典 | SQLite `BEGIN IMMEDIATE` 事务内校验 `expected_version == version_seq`，失配抛出 `STALE_VERSION_CONFLICT` | `src/graphite_elec_query/graphite_dict_vault/service.py` | `tests/test_graphite_dict_vault.py::TestGraphiteDictVault::test_stale_expected_version_rejected` |
| 极端候选 Logits 达 ±500 | 直接指数运算溢出为 `inf`/`nan` | 减去局部最大值 `max(x/T)` 后再求幂与对数和，并与 50 位 `Decimal` 参考结果逐项对齐 | `src/graphite_elec_query/electrode_logit_cal/service.py` | `tests/test_electrode_logit_cal.py::TestElectrodeLogitCal::test_extreme_logits_match_decimal_oracle` |
| 分布外检索词高置信误判 | 铜钨电极或无意义输入被 Softmax 强行归类 | 温度缩放校准降低 ECE，并以 Helmholtz 自由能 `-T * logsumexp(x/T)` 超过阈值触发 `OOD_REJECTED` | `src/graphite_elec_query/electrode_logit_cal/service.py` | `tests/test_electrode_logit_cal.py::TestElectrodeLogitCal::test_helmholtz_free_energy_rejects_ood` |
| 含 BOM/零宽/Emoji 的全角查询 | 归一后实体起止偏移错位 | 在逐字符簇归并阶段记录原文字符区间与 UTF-8 字节区间映射表，还原切片逐字节一致 | `src/graphite_elec_query/edm_query_lexer/service.py` | `tests/test_edm_query_lexer.py::TestEdmQueryLexer::test_bom_zero_width_emoji_utf8_byte_offsets` |
| 换版后下游命中旧配置缓存 | 改写树或拦截规则返回过期版本结论 | 下游缓存统一绑定 `config_hash` 键；发版/灰度/回滚后广播 `invalidate_cache` 清空旧键 | `src/graphite_elec_query/graphite_dict_vault/service.py` | `tests/test_graphite_dict_vault.py::TestGraphiteDictVault::test_publish_and_rollback_broadcast_cache_invalidation` |
| 评测集含空相关集或全负分桶 | 指标分母为零崩溃或虚高假分数 | 显式标注 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS`、`ALL_NEGATIVE_BUCKET` 并隔离无效分母 | `src/graphite_elec_query/electrode_eval_probe/service.py` | `tests/test_electrode_eval_probe.py::TestElectrodeEvalProbe::test_all_negative_and_empty_slices_safe` |
| 新版共享别名改动波及未测工序 | 灰度切换后未测工序静默换料，已测牌号被缺标注别名拖住无法上线 | 同批查询在两版各跑一次真实推荐链：`top_grade` 一致才 `ELIGIBLE`；别名边增删/改权且查询工序不在已测集合内则 `HELD_ON_STABLE` | `src/graphite_elec_query/canary_release_arbiter/service.py` | `tests/test_canary_release_arbiter.py::TestCanaryReleaseArbiter::test_shared_alias_change_on_untested_process_pins_query_to_stable` |
| 晚到标注样本推翻灰度原判 | 已放行查询在新标注下其实换错料 | 迟到 `FAIL` 把 `ELIGIBLE` 翻成 `REVOKED`，受影响查询经路由覆盖退回旧版；同一开放发布内后续 `PASS` 不能撤销吊销 | `src/graphite_elec_query/canary_release_arbiter/service.py` | `tests/test_canary_release_arbiter.py::TestCanaryReleaseArbiter::test_late_fail_annotation_overturns_eligible_and_falls_back_to_stable` |
| 复核通过与回滚同时提交 | 迟到的通过结论重开已撤版次 | 发布标记 `ROLLED_BACK` 后，迟到 `PASS` 保持 `REVOKED/ROLLBACK_PREVENTS_REOPEN`，路由仍强制旧版 | `src/graphite_elec_query/canary_release_arbiter/service.py` | `tests/test_canary_release_arbiter.py::TestCanaryReleaseArbiter::test_late_pass_after_rollback_cannot_reopen_withdrawn_edition` |
| 网络重试导致同一笔发布重复落账 | 台账出现重复回执、哈希链被多余记录污染 | 发布以 `release_id` 幂等：重试返回原 `receipt_id`，`canary_release_receipts` 不新增；查询台账 `append_receipt(idempotent=True)` 按 `query_id` 复用原回执 | `src/graphite_elec_query/canary_release_arbiter/service.py`、`src/graphite_elec_query/edm_rewrite_ledger/service.py` | `tests/test_canary_release_arbiter.py::TestCanaryReleaseArbiter::test_retry_same_release_reuses_original_receipt_and_does_not_duplicate` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`active_edition_state.version_seq` 严格单调递增；任何激活或回滚变更均更新 `config_hash` 并同步清理下游三个消费模块缓存，防止版本撕裂。
- **灰度判定单调与回滚优先**：查询级决策只在 `ELIGIBLE -> REVOKED` 方向被迟到标注收紧，不会因后续 `PASS` 重新放开；发布一旦 `ROLLED_BACK`，任何迟到通过结论都不能重开已撤版次，非 `ELIGIBLE` 查询统一由路由覆盖强制走旧版。
- **发布幂等**：`canary_release_scopes` 以 `release_id` 为主键，重试同一笔发布复用首条 `receipt_id`，`canary_release_receipts` 与查询台账均不重复记账。
- **有向无环依赖约束**：各子包之间保持严格无环调用方向，仅通过 `__init__.py`、`contracts.py` 与 `service.py` 暴露结构化契约；上层 `pipeline.py` 负责全链路编排。
- **确定性与可审计性**：灰度路由采用 `SHA-256` 稳定取模分桶；台账每条凭证通过 `prev_hash` 与前序记录绑定并支持全链重算验真；JSON 导出经同目录临时文件 `fsync` 后 `os.replace` 原子落盘。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线运行，零第三方包依赖，不访问外部模型权重或网络服务。
- 已知非目标范围：不包含图形化 Web 前端工作台，不包含外部分布式缓存或独立关系数据库服务，面向单机容器或嵌入式服务运行。
