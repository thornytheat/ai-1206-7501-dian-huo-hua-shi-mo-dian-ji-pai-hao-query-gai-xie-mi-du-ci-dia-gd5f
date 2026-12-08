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

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`active_edition_state.version_seq` 严格单调递增；任何激活或回滚变更均更新 `config_hash` 并同步清理下游三个消费模块缓存，防止版本撕裂。
- **有向无环依赖约束**：八个子包之间保持严格无环调用方向，仅通过 `__init__.py`、`contracts.py` 与 `service.py` 暴露结构化契约；上层 `pipeline.py` 负责全链路编排。
- **确定性与可审计性**：灰度路由采用 `SHA-256` 稳定取模分桶；台账每条凭证通过 `prev_hash` 与前序记录绑定并支持全链重算验真；JSON 导出经同目录临时文件 `fsync` 后 `os.replace` 原子落盘。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线运行，零第三方包依赖，不访问外部模型权重或网络服务。
- 已知非目标范围：不包含图形化 Web 前端工作台，不包含外部分布式缓存或独立关系数据库服务，面向单机容器或嵌入式服务运行。
