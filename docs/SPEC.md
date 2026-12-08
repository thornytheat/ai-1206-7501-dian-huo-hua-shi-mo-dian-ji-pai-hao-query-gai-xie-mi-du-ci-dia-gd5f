# 契约与数学规格说明 (`graphite_elec_query`)

## 1. 数据结构与单位契约

### 1.1 查询词法与偏移对齐 (`edm_query_lexer`)
- 输入：`raw_query: str`（允许 UTF-8 BOM `\ufeff`、零宽字符 `\u200b..\u200d,\u2060,\u00ad`、非 BMP Emoji 与全角 ASCII）。
- 词元偏移 `QuerySpan`：
  - `char_start`, `char_end`：半开字符区间 `[char_start, char_end)`，满足 `raw_text[char_start:char_end] == token.raw_fragment`。
  - `byte_start`, `byte_end`：半开 UTF-8 字节区间 `[byte_start, byte_end)`，满足 `raw_text.encode("utf-8")[byte_start:byte_end].decode("utf-8") == token.raw_fragment`。

### 1.2 等静压石墨物理参数 (`grain_spec_norm`)
- **平均粒径 `grain_size_um`**：统一为微米 `µm`（`Decimal`，保留 3 位小数）；支持 `mm -> ×1000`、`mesh/目 -> 14832 / mesh`。
  - `ULTRAFINE`: `<= 4.0 µm`
  - `FINE`: `(4.0, 8.0] µm`
  - `MEDIUM`: `(8.0, 15.0] µm`
  - `COARSE`: `> 15.0 µm`
- **体积密度 `bulk_density_g_cm3`**：统一为 `g/cm³`（`Decimal`，保留 4 位小数）；支持 `kg/m³ -> ÷1000`。
- **电阻率 `resistivity_uohm_m`**：统一为 `µΩ·m`（`Decimal`，保留 3 位小数）；支持 `mΩ·cm -> ×10`、`Ω·cm -> ×10000`。
- **肖氏硬度 `shore_hsd`**：`HSD`（`Decimal`，保留 2 位小数），合法范围 `(0, 120]`。

## 2. 核心数学定义与容限

### 2.1 改写树长度归一化得分 (`graphite_alias_dag`)
- 原始别名链包含有向边权 $w_i \in (0, 1]$，路径累积对数得分：
  $$\text{raw\_log\_score}(p) = \sum_{i \in p} \ln(\max(w_i, 10^{-6}))$$
- 长度归一化得分（默认 $\alpha = 0.65$）：
  $$\text{length\_norm\_score}(p) = \frac{\text{raw\_log\_score}(p) + 1.0}{\max(1, |p|)^{\alpha}}$$
- 图预处理先执行 Tarjan SCC 折叠所有强连通分量与自环，确保束搜索仅在无环缩点图上运行。

### 2.2 平移稳定化、温度缩放与自由能 OOD (`electrode_logit_cal`)
- 给定原始 Logit 向量 $z \in \mathbb{R}^C$ 与温度 $T > 0$，令 $m = \max_c (z_c / T)$：
  $$\text{LogSumExp}_T(z) = m + \ln \sum_{c=1}^{C} \exp\left(\frac{z_c}{T} - m\right)$$
  $$\text{Softmax}_T(z)_c = \frac{\exp(z_c / T - m)}{\sum_{j=1}^{C} \exp(z_j / T - m)}$$
- 数值误差容限：在 $z_c \in [-500, +500]$ 区间内，相对 50 位精度 `Decimal` Oracle 最大绝对误差 `< 1e-6`。
- Helmholtz 自由能判定：
  $$E(z; T) = -T \cdot \text{LogSumExp}_T(z)$$
  当 $E(z; T) > \tau_{\text{ood}}$（默认 `-2.0`）时判定为分布外输入，输出 `is_ood = true`、`action = "REJECT_OOD"`。

### 2.3 离线排序指标与退化状态码 (`electrode_eval_probe`)
- `EMPTY_RELEVANT_SET`：该条查询无相关标准牌号，不计入有效宏平均分母。
- `EMPTY_PREDICTIONS`：该条查询预测候选为空，记为有效查询且各指标计 `0.0`。
- `ALL_NEGATIVE_BUCKET`：整批所有查询均无相关标准牌号，返回 `evaluated_queries = 0`、`degraded = true` 与 `None` 指标。

## 3. 版本、并发与持久化契约
- **半开有效窗**：每版词典声明 `[effective_start_utc, effective_end_utc)`，任意两窗口 $[a, b)$ 与 $[c, d)$ 重叠充要条件为 $a < d \land c < b$。
- **乐观锁状态迁移**：SQLite WAL 下 `BEGIN IMMEDIATE` 事务检查 `expected_version == active_edition_state.version_seq`；成功则 `version_seq += 1`，失败返回 `STALE_VERSION_CONFLICT`（HTTP 409）。
- **哈希链不变量**：首条记录 `prev_hash = "0" * 64`，第 $n$ 条记录满足 `prev_hash[n] == entry_hash[n-1]`。
- **只读路径降级**：若目标 SQLite 文件父路径不可写（例如父路径为普通文件），`WalVaultDB(..., fallback_to_memory=True)` 自动降级为 `:memory:` 模式并标注 `VAULT_STORAGE_UNWRITABLE`。

## 4. HTTP JSON 接口清单
- `GET /healthz`：健康状态、当前激活词典与存储模式。
- `GET /routes`：接口路由清单。
- `GET /api/editions`：查询已登记词典版本及灰度配置。
- `POST /api/editions/publish`：带 `expected_version` 发布新词典版本。
- `POST /api/editions/canary`：配置确定性 SHA-256 灰度比例。
- `POST /api/editions/rollback`：带 `expected_version` 回滚至指定版本。
- `POST /api/query/rewrite`：执行全链路查询改写、粗晶错代拦截、校准与台账落盘。
- `POST /api/compat/check`：单独执行工艺模式物理兼容性核验。
- `GET /api/ledger/receipts`：拉取哈希链台账与验真结果。
- `POST /api/eval/probe`：运行离线 MRR / NDCG@k / Recall@k 评测探针。
