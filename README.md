> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 电火花石墨电极牌号查询改写与密度词典换版引擎 (`graphite_elec_query`)

面向模具电火花（EDM）工艺员的等静压石墨电极检索词改写、物理参数归一化、粗晶错代拦截与词典版本治理引擎。项目全程仅使用 Python 3.11 标准库，无需安装任何第三方依赖，可在纯 CPU 与容器环境下快速启动并执行全链路测试。

## 核心能力

- **多字节字符与 UTF-8 字节偏移词法对齐 (`edm_query_lexer`)**：清洗 UTF-8 BOM、零宽字符、Emoji 及全角数字字母，同时保留每个规范化词元在原始查询串中的字符区间 `[char_start, char_end)` 与 UTF-8 字节区间 `[byte_start, byte_end)`。
- **等静压石墨物性规格归一化 (`grain_spec_norm`)**：将 `µm / mm / 目` 粒度、`g/cm³ / kg/m³` 体积密度、`µΩ·m / mΩ·cm / Ω·cm` 电阻率及肖氏硬度 `HSD` 统一折算为标准单位，并按 `ULTRAFINE / FINE / MEDIUM / COARSE` 四档分级。
- **同义牌号循环消解与改写树 (`graphite_alias_dag`)**：通过 Tarjan 强连通分量（SCC）折叠别名环与自引用，生成无环缩点图并执行长度归一化束搜索（Beam Search），基于当前词典 `config_hash` 缓存改写树。
- **粗晶放电错代拦截与半开时效窗 (`discharge_compat_gate`)**：拦截镜面放电（`MIRROR_EDM`）与精加工（`FINE_FINISHING`）场景中误代入的粗晶/中晶石墨牌号，校验 UTC 半开有效窗 `[start_utc, end_utc)` 与窗口重叠冲突，并输出拦截单。
- **极端对数概率平移稳定化与 OOD 拒识 (`electrode_logit_cal`)**：采用极值平移 LogSumExp 与 Softmax 处理 `±500` 极端 Logits（对比 50 位 `Decimal` 基线验证），结合温度缩放校准降低 ECE，并以 Helmholtz 自由能阈值拒绝分布外噪声检索词。
- **SQLite WAL 乐观锁词典库与级联失效 (`graphite_dict_vault`)**：基于 `BEGIN IMMEDIATE` 事务与单调 `version_seq` 乐观锁实现词典发布、灰度路由（SHA-256 确定性分桶）与回滚，版本切换时向 `graphite_alias_dag`、`discharge_compat_gate`、`edm_rewrite_ledger` 广播 `config_hash` 缓存失效通知。
- **防篡改哈希链台账与原子导出 (`edm_rewrite_ledger`)**：以 `prev_hash -> entry_hash` SHA-256 哈希链持久化每次改写凭证，支持全链验真与临时文件 + `fsync` + `os.replace` 原子 JSON 导出；`idempotent=True` 时按 `query_id` 复用原回执，重试不重复记账。
- **灰度发布仲裁与晚到标注回退 (`canary_release_arbiter`)**：同批查询分别在旧版与新版各跑一次真实推荐链，按 `top_grade` 是否一致逐查询判定 `ELIGIBLE`（可切新版）或 `HELD_ON_STABLE`（沿用旧版）；共享别名边增删/改权命中未测工序时强制留旧。晚到 `FAIL` 标注把已放行查询吊销为 `REVOKED` 并路由回旧版；发布回滚后迟到的 `PASS` 不能重开已撤版次；发布按 `release_id` 幂等，重试沿用原回执、台账不重复。
- **空集安全离线评测探针 (`electrode_eval_probe`)**：计算 `MRR`、`NDCG@k`、`Recall@k`、`Precision@k`，安全隔离 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS` 与 `ALL_NEGATIVE_BUCKET` 退化分桶。

## 快速运行

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 子命令

```bash
# 正常与粗晶错代拦截演示
PYTHONPATH=src python3 -m graphite_elec_query.cli demo

# 脏输入、±500 Logits、OOD 拒识、空集评测、陈旧锁拒绝与只读路径降级演示
PYTHONPATH=src python3 -m graphite_elec_query.cli degraded

# 单条查询改写
PYTHONPATH=src python3 -m graphite_elec_query.cli rewrite --query "波科3号 3um 1.81g/cm3" --mode MIRROR_EDM

# 词典版本查看与离线评测
PYTHONPATH=src python3 -m graphite_elec_query.cli edition list
PYTHONPATH=src python3 -m graphite_elec_query.cli eval --input sample_data/electrode_eval_bench.json --k 5
```

### 3. 启动 HTTP JSON 服务（默认映射宿主机 20001 -> 容器 8000）

```bash
PYTHONPATH=src python3 -m graphite_elec_query.server --host 0.0.0.0 --port 8000
```

或使用 Docker Compose：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:20001/healthz
curl -s http://127.0.0.1:20001/routes
```
