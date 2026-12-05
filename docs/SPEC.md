# 技术规范与数据契约（SPEC）

## 1. 系统边界与数据流

`feed_diversity_arbiter` 接收短视频召回/精排候选集合及请求时间戳 `request_ts`，依次执行以下 8 个模块：

1. **M1 `ips_bias_corrector`**：按 `event_ts < request_ts` 且 `is_post_impression == False` 过滤历史交互事件，基于展示位计算裁剪后的逆倾向权重（IPS / SNIPS），再用 RRF + 排名百分位融合完播、点赞、转发、评论四通道得分。
2. **M2 `ctr_watchtime_scorer`**：使用平移 Sigmoid / Softplus / Log-Sum-Exp 计算稳定的点击率、期望观看时长与复合多目标得分，并基于有效掩码屏蔽 `is_padding=True` 样本。
3. **M3 `viral_decay_clock`**：从 SQLite WAL `viral_topics` 读取话题生命周期，在半开区间 `[publish_ts, expire_ts)` 内按半衰期与增速阻尼计算热度乘子；区间外一律返回 `1.0`。
4. **M4 `author_window_cap`**：查询 SQLite WAL `author_impressions` 中 `[request_ts - lookback_sec, request_ts)` 的历史曝光次数，执行作者/话题硬拦截、软疲劳衰减以及列表内最小槽位间隔校验。M8 生效时按归属主体聚合计数，原始账号计数仍保留在 `raw_author_counts`。
5. **M5 `category_mmr_rerank`**：结合语义相似度（类目 `0.55` + 话题 `0.20` + 标签 Jaccard `0.25`）与滑动窗类目上限执行贪心 MMR 重排，并输出 `NDCG@K`、`ILAD`、类目熵与基尼系数。作者间隔/配额检查在 M8 生效时按归属主体执行。
6. **M6 `cold_creator_boost`**：基于 `Decimal` 最大余额法分配冷启动创作者整数槽位，按 SQLite WAL `creator_quota_ledger` 优先轮转低消耗创作者并插入保量槽位。M8 生效时按归属主体去重历史消耗与在单内发放，已消耗主体不得再占用另一账号的冷启额度（不退回额度、不改写台账）。
7. **M7 `feed_slate_recorder`**：将终排曝光写回 `author_impressions`、将冷启动发放写回 `creator_quota_ledger`、将终排摘要与明细写入 `feed_slates` / `slate_items`，并在指定路径时原子写入 JSON 审计快照。
8. **M8 `author_merge_registry`**：在 SQLite WAL 维护两个作者号合并的生命周期（`pending` → `confirmed` → `revoked`）与生效时点 `effective_ts`，按“确认状态 + 生效时点”对作者频控与冷启扶持做只读归属裁定；历史推荐单与台账行永不改写，仅在读取时折叠归属。

## 2. 配置文件契约（`configs/feed_rerank.json`）

| 字段段 | 关键参数 | 说明 |
| --- | --- | --- |
| `slate_size` | 整数默认 `10` | 默认终排返回槽位数 |
| `ips_debias` | `position_decay_alpha`, `min_propensity`, `max_ips_weight`, `rrf_k`, `signal_weights` | 位置倾向衰减与四通道权重 |
| `ctr_watchtime` | `ctr_weight`, `watchtime_weight`, `debias_weight`, `temperature`, `max_watchtime_sec` | 多目标融合权重与时长上限 |
| `viral_decay` | `default_half_life_sec`, `max_boost_multiplier`, `min_boost_multiplier`, `velocity_damp_coef` | 热点半衰期与增速阻尼边界 |
| `author_window_cap` | `lookback_sec`, `max_author_impressions_in_window`, `max_topic_impressions_in_window`, `min_author_slot_gap`, `min_topic_slot_gap`, `soft_fatigue_penalty` | 滚动窗频控与单页间隔阈值 |
| `category_mmr` | `lambda_relevance`, `sliding_window_size`, `max_same_category_in_window`, `max_consecutive_same_category` | 相关性/多样性折中与滑窗上限 |
| `cold_creator_boost` | `cold_slot_ratio`, `min_cold_slots`, `max_cold_slots`, `earliest_slot_index`, `tier_weights` | 冷启动保量比例与分层权重 |

## 3. SQLite WAL 持久化表结构

数据库启用 `PRAGMA journal_mode=WAL`、`PRAGMA foreign_keys=ON`、`PRAGMA busy_timeout=5000`：

- `viral_topics (topic_id PK, label, publish_ts, expire_ts, half_life_sec, peak_boost, heat_velocity, updated_ts)`：强制约束 `expire_ts > publish_ts` 与 `half_life_sec > 0`。
- `author_impressions (id PK, user_id, author_id, topic_id, item_id, slot_index, served_ts)`：按 `(user_id, served_ts)` 与 `(user_id, author_id, served_ts)` 建立索引。
- `creator_quota_ledger (creator_id, tier, user_segment, allocated_slots, consumed_slots, last_grant_ts, PK(creator_id, user_segment))`：记录冷启动创作者分群发放台账。
- `feed_slates (slate_id PK, user_id, user_segment, request_ts, slot_count, gini_category, ilad_score, ndcg_at_k, metric_status, cold_slots_granted, payload_json, created_ts)`：终排审计摘要表。
- `slate_items (slate_id, rank_pos, item_id, author_id, primary_category, topic_id, debiased_score, multi_obj_score, decay_multiplier, final_score, is_cold_creator, PK(slate_id, rank_pos))`：终排逐位明细表，外键级联关联 `feed_slates`。
- `author_identity_merges (merge_id PK, primary_author_id, secondary_author_id, status CHECK in pending/confirmed/revoked, requested_ts, effective_ts, confirmed_ts, revoked_ts, updated_ts)`：作者号合并生命周期，强制 `primary_author_id <> secondary_author_id`；`effective_ts` 为归属折叠的生效时点，历史行不被改写。
- `author_merge_events (event_id PK, merge_id, action CHECK in register/confirm/revoke, actor_author_id, target_author_id, status_before, status_after, event_ts)`：合并生命周期只追加审计事件流。
- `idempotent_requests (request_key PK, request_kind, response_json, created_ts)`：重排等写操作的幂等键与原始响应，相同输入重试直接复用，杜绝重复累计与额度退回。

### 3.1 M8 归属裁定规则（确认状态 + 生效时点）

| 合并状态 / 时点 | 作者频控（M4）与冷启扶持（M6）归属 | 依据 `basis` |
| --- | --- | --- |
| 未注册 | 各账号按自身 `author_id` 分别占用 | `no_registered_merge_identity_unchanged` |
| `pending`（未确认） | 两个作者号仍分别占用，不越权共用 | `merge_pending_accounts_occupy_separately` |
| `confirmed` 但 `request_ts < effective_ts` | 生效时点前仍分别占用 | `confirmed_before_effective_ts_stays_separate` |
| `confirmed` 且 `request_ts >= effective_ts` | 次号折叠到主号，下一次推荐单仅按一个主体占用作者频控与冷启额度 | `confirmed_effective_secondary_attributed_to_primary` |
| `revoked`（撤销） | 撤销时点之后的推荐单恢复两号分别占用；撤销前已写历史不回滚、不退额度 | `merge_revoked_two_accounts_occupy_separately` |

- 历史推荐单（`feed_slates` / `slate_items`）与历史台账（`author_impressions` / `creator_quota_ledger`）的原始 `author_id` / `creator_id` 永不改写；归属只在读取时通过 M8 解析器折叠，并在终排报告 `merge_attribution` 中说明依据。
- 合并确认生效后，窗口内两个账号的历史曝光在 M4 快照 `author_counts` 中折叠到主号（原始计数保留于 `raw_author_counts`）；M6 按主号汇总冷启消耗并去重，已消耗主体不再占用次号额度。
- 生命周期仅允许 `pending → confirmed/revoked`、`confirmed → revoked`；`revoked` 为终态。重复注册/确认/撤销为幂等操作，返回既有记录且不产生重复事件、不移动状态。
- 同一作者号已处于非撤销合并中时，再次登记活动合并返回 `422 IDENTITY_MERGE_ERROR`，避免一个账号同时挂在多个活动合并上。

## 4. HTTP JSON API 规范

| 方法 | 路径 | 请求体 / 查询参数 | 响应状态与语义 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 无 | `200` 返回服务存活状态与 `journal_mode`（`wal`） |
| `GET` | `/routes` | 无 | `200` 返回全部已注册路由清单 |
| `POST` | `/api/rerank` | JSON `{user_id, request_ts, candidates, user_segment?, slate_size?, persist_state?, idempotency_key?}` | `200` 返回终排序列、指标、频控拦截、M8 归属裁定与跨模块写回计数；带 `idempotency_key` 的相同请求重试返回同一响应且不重复累计；参数非法返回 `400` / `422` |
| `POST` | `/api/trends/update` | JSON `{topics: [...], updated_ts?}` | `200` 返回更新热点数量与 `topic_ids`；窗口非法返回 `422` |
| `GET` | `/api/slates` | `?user_id=...&limit=20` | `200` 返回按请求时间倒序排列的历史终排摘要 |
| `GET` | `/api/slates/{slate_id}` | 路径参数 `slate_id` | `200` 返回单次终排完整明细与审计载荷；未找到返回 `404` |
| `POST` | `/api/author-merges/register` | JSON `{primary_author_id, secondary_author_id, requested_ts, merge_id?}` | `200` 登记 `pending` 合并（确定性 `merge_id`，重试幂等）；同号已在活动合并中返回 `422` |
| `POST` | `/api/author-merges/confirm` | JSON `{merge_id, confirmed_ts, effective_ts?}` | `200` 确认合并并写入生效时点（默认等于确认时间）；非法流转返回 `422` |
| `POST` | `/api/author-merges/revoke` | JSON `{merge_id, revoked_ts}` | `200` 撤销合并，后续推荐单恢复两号占用；终态再流转返回 `422` |
| `GET` | `/api/author-merges` | `?author_id=...` | `200` 返回合并记录清单（可按作者号过滤） |
| `GET` | `/api/author-merges/{merge_id}` | 路径参数 `merge_id` | `200` 返回合并记录与只追加事件流；未找到返回 `404` |
| `POST` | `/api/author-merges/adjudicate` | JSON `{request_ts, author_ids: [...]}` | `200` 按时点只读裁定各作者归属主体与依据，不改写任何历史行 |

## 5. CLI 子命令规范

入口：`python3 -m feed_diversity_arbiter.cli [--db-path PATH] [--config-path PATH] <subcommand>`

- `demo`：使用 `sample_data/short_video_candidates.json` 执行热点写入与两次连续重排，输出完整 JSON。
- `degraded`：使用 `sample_data/degraded_feed_cases.json` 验证极端 logit、padding 一致性、单作者刷屏、零正例与空候选池。
- `rerank --input FILE [--snapshot FILE]`：执行单次重排并落盘可选原子 JSON 快照；请求体可带 `idempotency_key`。
- `decay-update --input FILE`：批量写入或刷新热点半衰期窗口。
- `history [--user-id UID] [--limit N]`：查询持久化终排历史。
- `merge-register --primary-author A --secondary-author B --requested-ts T [--merge-id ID]`：登记待确认作者号合并。
- `merge-confirm MERGE_ID --confirmed-ts T [--effective-ts T]`：确认合并并设定生效时点。
- `merge-revoke MERGE_ID --revoked-ts T`：撤销合并，后续推荐单恢复两号占用。
- `merge-list [--author-id A]`：列出合并生命周期记录。
- `merge-adjudicate --input FILE`：按 `{request_ts, author_ids}` 只读裁定归属主体与依据。
