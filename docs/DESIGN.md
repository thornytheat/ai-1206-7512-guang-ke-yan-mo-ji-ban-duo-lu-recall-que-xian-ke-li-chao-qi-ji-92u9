# 光刻掩模基板多路召回与缺陷颗粒超期禁发联动引擎 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向半导体制版厂的纯标准库离线搜索与准入决策引擎，将石英掩模基板三路异构召回、针孔颗粒与涂胶超期禁发仲裁、IPS 曝光去偏重排、SMIF/FOUP 片盒整数配额与 SQLite WAL 版本化台账串联为可独立校验与回滚的多子包架构。
- 目标场景：制版调度员与掩模工艺工程师输入包含英制/公制别名或微米/纳米混排的基板申领单，系统输出经校准排序的直供掩模基板池、片盒整数配额单以及带原因码的涂胶超期/颗粒超标禁发拦截清单。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `mask_intent_lexer` | 请求规整、基板/吸收层别名映射与偏移保留 | `MaskIntentLexerService.normalize` / `CLI recall` | `src/photomask_blank_recall/mask_intent_lexer/service.py` | `tests/test_mask_intent_lexer.py` |
| `blank_multi_hit` | 平坦度稠密、抗蚀剂 BM25 与写版良率三路 RRF+分位数融合 | `BlankMultiHitService.recall` | `src/photomask_blank_recall/blank_multi_hit/service.py` | `tests/test_blank_multi_hit.py` |
| `pinhole_shelf_gate` | 针孔/颗粒/涂胶超期规则全序仲裁与 `config_hash` 缓存 | `POST /api/v1/quarantine/arbitrate` | `src/photomask_blank_recall/pinhole_shelf_gate/service.py` | `tests/test_pinhole_shelf_gate.py` |
| `resist_ips_ranker` | IPS 去偏、±500 平移 Softmax/LogSumExp 与批不变重排 | `POST /api/v1/rank/debias` | `src/photomask_blank_recall/resist_ips_ranker/service.py` | `tests/test_resist_ips_ranker.py` |
| `cassette_quota_divider` | 水位线约束下 SMIF/FOUP 片盒 Hamilton 最大余额配额 | `POST /api/v1/cassettes/allocate` | `src/photomask_blank_recall/cassette_quota_divider/service.py` | `tests/test_cassette_quota_divider.py` |
| `blank_ban_registry` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁发版/回滚与失效广播 | `POST /api/v1/rules/publish` / `CLI rules` | `src/photomask_blank_recall/blank_ban_registry/service.py` | `tests/test_blank_ban_registry.py` |
| `mask_dispatch_log` | SHA-256 哈希链发料/禁发台账与 `fsync`+`os.replace` 导出 | `GET /api/v1/dispatch/journal` / `POST /api/v1/dispatch/export` | `src/photomask_blank_recall/mask_dispatch_log/service.py` | `tests/test_mask_dispatch_log.py` |
| `shipping_manifest` | 规格桶保护选片、平坦度复测读次闸门、保留感知定向秩刷新与发运确认幂等 | `CLI shipping` / `scripts/shipping_recheck_demo.py` / `POST /api/v1/shipping/manifest\|recheck\|confirm\|run-scenario` | `src/photomask_blank_recall/shipping_manifest/service.py` | `tests/test_shipping_manifest.py` |
| `blank_eval_probe` | 离线 `Recall@k`/`NDCG@k`/`MRR` 与空集/全负分桶隔离 | `POST /api/v1/eval/probe` / `CLI eval` | `src/photomask_blank_recall/blank_eval_probe/service.py` | `tests/test_blank_eval_probe.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 针孔/超期/有条件放行规则乱序输入 | 按列表先命中或后覆盖导致放行结论翻转 | 按 `(-ACTION_SEVERITY, -priority, -severity_weight, effective_from_utc, rule_id)` 全序排序仲裁 | `src/photomask_blank_recall/pinhole_shelf_gate/service.py` | `tests/test_pinhole_shelf_gate.py::TestPinholeShelfGate::test_rule_arbitration_order_independent` |
| 奇数或质数总量跨多个 SMIF/FOUP 片盒分配 | 独立取整产生舍入尾差或突破单盒上限 | 水位线饱和溢出 + Decimal 精确比例与 Hamilton 最大余额法 | `src/photomask_blank_recall/cassette_quota_divider/service.py` | `tests/test_cassette_quota_divider.py::TestCassetteQuotaDivider::test_hamilton_conservation_prime_totals` |
| 并发提交过期 `expected_revision` 修改禁发规则 | 陈旧版本静默覆盖新激活的禁发规则 | SQLite WAL `BEGIN IMMEDIATE` 内校验版本号并抛出 `STALE_REVISION_CONFLICT` | `src/photomask_blank_recall/blank_wal_store.py` | `tests/test_blank_ban_registry.py::TestBlankBanRegistry::test_stale_revision_rejected_with_conflict` |
| 极端候选 Logits 达到 `±500` 量级 | `math.exp` 上溢或下溢导致 `NaN` | 减去局部最大值 `max(z/T)` 后计算平移 LogSumExp 与 Softmax，对账 60 位 `Decimal` 基线 | `src/photomask_blank_recall/resist_ips_ranker/service.py` | `tests/test_resist_ips_ranker.py::TestResistIpsRanker::test_extreme_logits_match_decimal_oracle` |
| 离线评测含空相关集、空预测或全负命中分桶 | 除零报错或污染宏平均分母 | 显式划分 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS` 与 `ALL_NEGATIVE_BUCKET` 状态码 | `src/photomask_blank_recall/blank_eval_probe/service.py` | `tests/test_blank_eval_probe.py::TestBlankEvalProbe::test_degenerate_slices_isolated_safely` |
| 单通道原始得分放大 100 倍 | 线性相加导致单通道独占融合排序 | 采用 RRF 倒排秩加权与中位数秩经验分位数校准 | `src/photomask_blank_recall/blank_multi_hit/service.py` | `tests/test_blank_multi_hit.py::TestBlankMultiHit::test_hundredx_channel_scaling_invariant` |
| 动态填充批推理与单条推理混跑 | 跨样本统计或填充位泄露改变有效样本得分 | 逐请求隔离计算 Logits/Softmax 并严格屏蔽 `is_pad=True` 槽位 | `src/photomask_blank_recall/resist_ips_ranker/service.py` | `tests/test_resist_ips_ranker.py::TestResistIpsRanker::test_batch_invariance_padded_eight_vs_single` |
| 规则发版或回滚后下游命中旧版本缓存 | 下游继续返回失效前规则或旧配置缓存 | 发版与回滚更新 `config_hash` 后立即清理 `pinhole_shelf_gate`、`resist_ips_ranker` 与 `mask_dispatch_log` 缓存 | `src/photomask_blank_recall/blank_ban_registry/service.py` | `tests/test_blank_ban_registry.py::TestBlankBanRegistry::test_publish_and_rollback_invalidate_caches` |
| 跨材质（吸收层）或光刻节点的高分召回候选挤占同规格候选 | 全局融合名次把跨规格片选入发运清单，同规格候选被挤出 | 以 `(substrate_code, absorber_family, litho_node)` 为规格桶分层：合格同规格候选按融合名次先占满 `quantity`，跨规格仅在同规格不足时填补残余槽位并打 `SELECTED_CROSS_SPEC_FALLBACK`；默认不自动跨规格，缺口显式报 `shortfall` | `src/photomask_blank_recall/shipping_manifest/service.py::ShippingManifestService.build_manifest` | `tests/test_shipping_manifest.py::TestSpecGroupProtection` |
| 临近备料截止时平坦度复测推翻首读：整单重算赶不上、只换片又沿用被污染名次 | 旧核验并发放行复测不合格片；替换片沿用旧融合秩（分数量化与 RRF 秩是池相对量） | 读次单调注册表 + 核验令牌绑定 `reading_revision`，放行时比对最新读次与判定，陈旧令牌抛 `STALE_FLATNESS_VERIFICATION`（409）；复测后以新 TIR 覆盖池做 `TARGETED_RANK_REFRESH` 重算并逐片输出资格保留/撤销/提拔，未受影响行资格保留 | `src/photomask_blank_recall/shipping_manifest/service.py::FlatnessRecheckRegistry` | `tests/test_shipping_manifest.py::TestFlatnessRecheckGate`、`TestScenarioBeforeAfterLedger` |
| 同一发运单超时重试导致台账重复记料 | 重试确认追加第二条发料哈希链记录 | `shipping_order_confirmations` 表以 `idempotency_key` 为主键并对 `(order_id, manifest_revision)` 加唯一约束；`BEGIN IMMEDIATE` 内先查重放再原子追加哈希链条目，重试返回原 `entry_id` 且不新增 seq | `src/photomask_blank_recall/blank_wal_store.py::append_shipping_confirmation_atomic` | `tests/test_shipping_manifest.py::TestScenarioBeforeAfterLedger::test_confirmation_retry_is_idempotent` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：`policy_head.active_revision` 严格单调递增；即使执行回滚也会生成新递增版本号并刷新 `config_hash`，随后同步清空下游三处配置哈希缓存。
- **配额守恒与哈希链完整性**：任意合规片盒配置下满足 `sum(allocated_lots) == min(max(requested_lots, sum_min_reserve), sum_max_capacity)`；台账记录满足 `prev_hash[0] == "0"*64` 且 `prev_hash[i] == entry_hash[i-1]`。
- **不可写路径优雅退化**：当 SQLite WAL 目标路径父目录为常规文件或不可写时，存储层自动切换至内存 SQLite 实例并标记 `degraded_storage=True`。
- **发运清单规格保护与幂等确认**：任意清单满足 `selected = exact_spec_qualified[:quantity]`，且仅在显式允许时以跨规格候选补足残余槽（逐行 `cross_spec_fallback=True`）；每个选中行引用的平坦度读次必须是注册表最新读次且 TIR 在信封内；同一 `(shipping_order_id, manifest_revision)` 的确认在台账中至多产生一条 `dispatch_journal` 记录，重试恒返回原 `entry_id`。

## 5. 当前范围与运行边界
- 全栈基于 Python 3.11 标准库实现，离线可运行，不依赖第三方 PyPI 包或外部数据库集群。
- 当前单机 SQLite WAL 与内存缓存仅面向单进程并发控制，跨机多实例分布式一致性需由外部协调服务承担。
