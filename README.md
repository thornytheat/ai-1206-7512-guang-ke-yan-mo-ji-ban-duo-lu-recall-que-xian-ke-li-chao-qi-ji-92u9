> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 光刻掩模基板多路召回与缺陷颗粒超期禁发联动引擎 (`photomask_blank_recall`)

基于 Python 3.11 纯标准库实现的半导体制版厂石英掩模基板检索、针孔颗粒分级与涂胶保质禁发联动系统。系统面向制版调度员与掩模质量工程师，完成从脏请求归一化、三路异构召回校准融合、针孔/超期禁发仲裁、曝光去偏重排与片盒整数配额分配到防篡改审计台账与离线评测的全链路计算。

## 核心能力

- **请求归一化与规格解析 (`mask_intent_lexer`)**：支持全半角数字转换、英制/公制基板别名（`6025` / `6x6x0.25in` / `152.4mm`、`5009`、`9025`）、吸收层（`Cr` / `MoSi` / `OMOG` / `TaBN`）与光刻节点映射、微米/纳米缺陷尺度换算、多时区时间戳归整以及原文字符偏移追踪。
- **三路异构召回与校准融合 (`blank_multi_hit`)**：并行计算平坦度/双折射稠密近邻、EUV/DUV 抗蚀剂与吸收层稀疏 BM25、历史写版良率三路得分，通过经验分位数校准与 RRF 倒排秩融合消除单一通道量纲放大垄断。
- **针孔与涂胶保质禁发仲裁 (`pinhole_shelf_gate`)**：对针孔数量/孔径、颗粒面密度、抗蚀剂涂胶保质半开窗（`[0, shelf_hours)`）与规则生效区间执行显式全序优先级仲裁，屏蔽规则数组输入顺序干扰，并按 `config_hash` 缓存裁决结果。
- **IPS 去偏与批不变精排 (`resist_ips_ranker`)**：实现截断 IPS 曝光位置纠偏、±500 极端 Logits 平移 LogSumExp/Softmax 温度缩放校准、Helmholtz 自由能分布外（OOD）拒识，并保证 `batch=1` 与填充至 `batch=8` 的批处理推理得分严格一致。
- **SMIF/FOUP 片盒最大余额配额 (`cassette_quota_divider`)**：在最小预留与最大槽位上限约束下，通过水位线迭代与 Hamilton 最大余额法完成整数配额分配并确保分配总量严格守恒。
- **WAL 乐观锁规则中心与缓存失效 (`blank_ban_registry`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 事务与单调版本号实现规则发布/回滚，拒绝陈旧版本号覆盖并在发版后联动失效下游三个子系统缓存；当存储路径不可写时自动降级至内存表并显式报告降级状态。
- **哈希链台账与原子导出 (`mask_dispatch_log`)**：维护 SHA-256 哈希链发料与禁发拦截台账，支持全链篡改核验及临时文件 + `fsync` + `os.replace` 原子 JSON 导出。
- **规格保护发运清单与平坦度复测联动 (`shipping_manifest`)**：从 `blank_multi_hit` 现有三路召回入口生成发运清单，按 `(基板尺寸, 吸收层材质, 光刻节点)` 规格桶分层选片——同规格合格候选优先占满配额，跨材质/跨节点候选只能占据残余槽位并带 `SELECTED_CROSS_SPEC_FALLBACK` 显式标记，绝不挤掉同规格候选；单调的平坦度读次注册表与读次绑定核验令牌，使复测判定不合格的基板无法被并发中的旧 PASS 核验放行（`STALE_FLATNESS_VERIFICATION` / `FLATNESS_RECHECK_FAILED`，HTTP 409）；复测推翻首读后执行 `TARGETED_RANK_REFRESH` 定向秩刷新（以新读数重算融合名次并输出逐片 `RETAIN_QUALIFICATION` / `REVOKE_QUALIFICATION` / `PROMOTE_TO_LIST` 裁决），未受影响发运资格全部保留；发运确认按 `(发运单, 清单修订, 指纹)` 幂等落账，同一发运单重试只重放原哈希链条目、不重复记料。
- **空集安全离线评测 (`blank_eval_probe`)**：计算 `Recall@k`、`NDCG@k` 与 `MRR`，显式分离 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS` 与 `ALL_NEGATIVE_BUCKET` 切片，避免分母为零异常。

## 快速运行

### 运行单元测试（零第三方依赖）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 子命令

```bash
# 基线多请求召回与哈希链台账演示
PYTHONPATH=src python3 -m photomask_blank_recall.cli demo

# 退化场景：OOD 拒识、乱序规则冲突仲裁与空集安全评测
PYTHONPATH=src python3 -m photomask_blank_recall.cli degraded

# 单次掩模基板检索与片盒配额分配
PYTHONPATH=src python3 -m photomask_blank_recall.cli recall --query "6025 硅化钼 ArFi 缺陷<=0.035um" --lots 9

# 查看或发布禁发规则版本
PYTHONPATH=src python3 -m photomask_blank_recall.cli rules --action show

# 离线评测基准运行
PYTHONPATH=src python3 -m photomask_blank_recall.cli eval --k 3

# 近公差订单平坦度复测前后的发运清单与台账核对（17 项不变式自检）
PYTHONPATH=src python3 -m photomask_blank_recall.cli shipping \
  --report-out data/shipping_recheck_report.json \
  --export-journal data/shipping_recheck_journal.json

# 或直接运行带中文核对表的演示脚本（默认内存库，可重复；产物写入 data/）
python3 scripts/shipping_recheck_demo.py
```

### 启动 HTTP API 服务与容器

```bash
# 本地直接启动
PYTHONPATH=src python3 -m photomask_blank_recall.server --host 0.0.0.0 --port 8000

# 或使用 Docker Compose（宿主映射端口 20012）
docker compose up --build -d
curl -s http://127.0.0.1:20012/healthz
curl -s http://127.0.0.1:20012/routes
```
