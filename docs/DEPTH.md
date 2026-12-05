# 深度设计与模块登记（DEPTH）

- 项目名称：`feed_diversity_arbiter`（短视频信息流精排去偏打分、作者类目滑动窗打散与热点时效衰减重排器）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI + 标准库 HTTP JSON API，零第三方依赖）
- 主业务对象：短视频信息流精排候选与热点生命周期状态
- 主业务产出：满足滑动窗多样性配额与时效衰减约束的终排序列
- 持久化状态引擎：SQLite WAL（`viral_topics`、`author_impressions`、`creator_quota_ledger`、`feed_slates`、`slate_items`）

## 功能模块

| 模块编号 | 子包与职责 | 核心状态 / 算法特性 | 核心代码路径 | 专属测试路径 |
| --- | --- | --- | --- | --- |
| M1 | `ips_bias_corrector`：位置逆倾向去偏与异构互动排序融合 | 因果时间过滤（无未来点击泄漏）、SNIPS 裁剪权重、RRF 跨量纲排序融合 | `src/feed_diversity_arbiter/ips_bias_corrector/contracts.py`, `src/feed_diversity_arbiter/ips_bias_corrector/propensity_fuser.py`, `src/feed_diversity_arbiter/ips_bias_corrector/service.py` | `tests/test_ips_bias_corrector.py` |
| M2 | `ctr_watchtime_scorer`：多目标 CTR + 观看时长稳定打分器 | 平移 Sigmoid / Softplus / Log-Sum-Exp、掩码填充单批一致性 | `src/feed_diversity_arbiter/ctr_watchtime_scorer/contracts.py`, `src/feed_diversity_arbiter/ctr_watchtime_scorer/stabilized_logit_scorer.py`, `src/feed_diversity_arbiter/ctr_watchtime_scorer/service.py` | `tests/test_ctr_watchtime_scorer.py` |
| M3 | `viral_decay_clock`：热点话题半衰期与生命周期衰减时钟 | SQLite WAL 持久化热点状态、半开窗口 `[publish_ts, expire_ts)`、增速阻尼 | `src/feed_diversity_arbiter/viral_decay_clock/contracts.py`, `src/feed_diversity_arbiter/viral_decay_clock/halflife_clock.py`, `src/feed_diversity_arbiter/viral_decay_clock/service.py` | `tests/test_viral_decay_clock.py` |
| M4 | `author_window_cap`：作者与热点滚动时间窗频控与槽位间隔守卫 | SQLite WAL 历史曝光回溯、软疲劳衰减、硬频控拦截与槽位间隔审计 | `src/feed_diversity_arbiter/author_window_cap/contracts.py`, `src/feed_diversity_arbiter/author_window_cap/sliding_cap_guard.py`, `src/feed_diversity_arbiter/author_window_cap/service.py` | `tests/test_author_window_cap.py` |
| M5 | `category_mmr_rerank`：滑动窗类目 MMR 打散与重排指标计算 | 语义相似度惩罚、分级约束降级、空候选池与零正例安全指标 | `src/feed_diversity_arbiter/category_mmr_rerank/contracts.py`, `src/feed_diversity_arbiter/category_mmr_rerank/windowed_mmr_engine.py`, `src/feed_diversity_arbiter/category_mmr_rerank/service.py` | `tests/test_category_mmr_rerank.py` |
| M6 | `cold_creator_boost`：冷启动创作者保量槽位守恒分配器 | `Decimal` 最大余额法整数槽位守恒、SQLite WAL 台账轮转与插入位分配 | `src/feed_diversity_arbiter/cold_creator_boost/contracts.py`, `src/feed_diversity_arbiter/cold_creator_boost/quota_slot_allocator.py`, `src/feed_diversity_arbiter/cold_creator_boost/service.py` | `tests/test_cold_creator_boost.py` |
| M7 | `feed_slate_recorder`：端到端终排编排、状态传播与审计存储 | 经公开契约与服务编排 M1..M6、写回 M4/M6/M7 WAL 表及原子 JSON 快照 | `src/feed_diversity_arbiter/feed_slate_recorder/contracts.py`, `src/feed_diversity_arbiter/feed_slate_recorder/slate_orchestrator.py`, `src/feed_diversity_arbiter/feed_slate_recorder/service.py` | `tests/test_feed_slate_recorder.py` |
| M8 | `author_merge_registry`：作者号合并生命周期、时点归属裁定与幂等 | SQLite WAL 合并状态机（pending/confirmed/revoked）、生效时点只读折叠、频控/冷启单主体占用、确定性幂等 | `src/feed_diversity_arbiter/author_merge_registry/contracts.py`, `src/feed_diversity_arbiter/author_merge_registry/merge_resolver.py`, `src/feed_diversity_arbiter/author_merge_registry/service.py` | `tests/test_author_merge_registry.py`, `tests/test_author_merge_integration.py` |

## 模块依赖 DAG 与隔离边界

- 无环有向依赖：`M1`、`M3`、`M4`、`M8` 零同级业务依赖；`M2 -> M1 (contracts)`；`M5 -> M4 (service)`；`M6 -> M4 (contracts)`；`M7 -> M1..M6, M8 (contracts, service)`。
- M4/M6 不直接导入 M8：它们仅接受 `SubjectResolver` 可调用对象（`author_window_cap.contracts.SubjectResolver`），由 M7 在编排期注入 M8 的时点解析结果，保证 M4/M6 可独立测试且 DAG 无环。
- 禁止穿透同级私有算法文件（如 `propensity_fuser.py`、`stabilized_logit_scorer.py`、`halflife_clock.py`、`sliding_cap_guard.py`、`windowed_mmr_engine.py`、`quota_slot_allocator.py`、`slate_orchestrator.py`、`merge_resolver.py`）。
- 端到端集成测试独立置于 `tests/test_e2e_arbiter.py` 与 `tests/test_author_merge_integration.py`，不计入任一单模块专属测试配额。

## 深度登记表（TRAP）

| 陷阱编号 | 类别 | 工程风险与防线机制 | 处理位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| TRAP-23 | 时间窗口边界 | 热点生命周期严格使用半开新鲜度区间 `[publish_ts, expire_ts)`，在 `query_ts == expire_ts` 处立即过期为 `1.0`，避免相邻热点波次在边界重叠或重复加权 | `src/feed_diversity_arbiter/viral_decay_clock/halflife_clock.py:35` | `tests/test_viral_decay_clock.py::TestViralDecayClock::test_trap23_half_open_window_includes_publish_excludes_expire` |
| TRAP-24 | 整数配额守恒 | 冷启动创作者槽位分配采用 `Decimal` 最大余额法（Hamilton 配额）及容量缺口再分配，严格保证各分层整数配额之和等于总冷启动预算，杜绝浮点舍入丢槽 | `src/feed_diversity_arbiter/cold_creator_boost/quota_slot_allocator.py:29` | `tests/test_cold_creator_boost.py::TestColdCreatorBoost::test_trap24_largest_remainder_exact_slot_conservation_three_equal_tiers` |
| TRAP-31 | 数值稳定性 | CTR 与观看时长多目标打分采用分段平移 Sigmoid、Softplus 与 Log-Sum-Exp，在极端 logit（±500、±1000）输入下避免 `exp()` 溢出与 `NaN` | `src/feed_diversity_arbiter/ctr_watchtime_scorer/stabilized_logit_scorer.py:32` | `tests/test_ctr_watchtime_scorer.py::TestCtrWatchtimeScorer::test_trap31_extreme_logits_plus_minus_500_stay_finite` |
| TRAP-42 | 因果时间防泄漏 | IPS 位置去偏前置因果事件过滤器，严格丢弃 `event_ts >= request_ts` 或标记 `is_post_impression=True` 的曝光后点击信号，防止未来标签倒灌精排得分 | `src/feed_diversity_arbiter/ips_bias_corrector/propensity_fuser.py:34` | `tests/test_ips_bias_corrector.py::TestIpsBiasCorrector::test_trap42_drops_future_and_post_impression_events` |
| TRAP-43 | 边界评测安全 | 终排质量指标 `NDCG@K`、`ILAD`、类目熵与基尼系数在空候选池及全零正例（`IDCG == 0`）场景下安全返回 `0.0` 与显式状态码，不触发除零异常或 `NaN` | `src/feed_diversity_arbiter/category_mmr_rerank/windowed_mmr_engine.py:73` | `tests/test_category_mmr_rerank.py::TestCategoryMmrRerank::test_trap43_zero_positive_labels_avoid_division_by_zero` |
| TRAP-50 | 异构多目标融合 | 完播率、点赞率、转发率与评论率量纲差异显著，采用分通道排序倒数融合（RRF + 排名百分位）替代原始值线性相加，对任意单通道正单调缩放保持严格不变 | `src/feed_diversity_arbiter/ips_bias_corrector/propensity_fuser.py:120` | `tests/test_ips_bias_corrector.py::TestIpsBiasCorrector::test_trap50_heterogeneous_rank_fusion_is_scale_invariant` |
| TRAP-53 | 批单推理一致性 | 批量多目标打分与 Softmax 归一化通过显式有效掩码完全隔离 `is_padding=True` 占位项，确保单条推理与带极端填充值批处理输出误差不超过 `1e-12` | `src/feed_diversity_arbiter/ctr_watchtime_scorer/stabilized_logit_scorer.py:112` | `tests/test_ctr_watchtime_scorer.py::TestCtrWatchtimeScorer::test_trap53_single_vs_padded_batch_invariance` |
| TRAP-61 | 历史不可变归属折叠 | 作者号合并绝不回写 `author_impressions`、`creator_quota_ledger`、`slate_items` 的历史账号；M8 仅在读取时按确认状态与 `effective_ts` 把次号解析到主号主体，原始计数保留于 `raw_author_counts`，过往推荐单维持原样 | `src/feed_diversity_arbiter/author_merge_registry/merge_resolver.py:48` | `tests/test_author_merge_integration.py::TestMergeWindowCapIntegration::test_confirmed_effective_merge_folds_window_counts_onto_one_subject` |
| TRAP-62 | 合并状态机与时点越权 | 仅 `pending → confirmed/revoked`、`confirmed → revoked` 合法；未确认两号分别占用，确认但未到 `effective_ts` 不折叠，撤销后恢复两号占用；非法流转抛 `IDENTITY_MERGE_ERROR`，杜绝越权共用 | `src/feed_diversity_arbiter/author_merge_registry/merge_resolver.py:38` | `tests/test_author_merge_registry.py::TestAuthorMergeRegistry::test_confirmed_merge_does_not_bind_before_effective_ts` |
| TRAP-63 | 写操作幂等防重复累计 | 合并登记/确认/撤销按确定性 `merge_id` 幂等返回既有记录且不追加重复事件；重排可携带 `idempotency_key`，重试直接复用缓存响应，不二次写曝光或冷启台账、不退回额度 | `src/feed_diversity_arbiter/feed_slate_recorder/service.py:75` | `tests/test_author_merge_integration.py::TestMergeSlateEndToEnd::test_idempotent_retry_returns_same_slate_without_double_accumulation` |
| TRAP-64 | 扶持额度单主体守恒 | 合并生效后 M6 按归属主体汇总历史冷启消耗并去重，已消耗主体不得借次号再占保量槽位；原始台账行与已发额度保持不变，无额度退回，槽位整数守恒仍由 TRAP-24 保证 | `src/feed_diversity_arbiter/cold_creator_boost/service.py:135` | `tests/test_author_merge_integration.py::TestMergeColdQuotaIntegration::test_confirmed_merge_dedupicates_cold_quota_per_subject_without_refund` |
