# 观测时间精度升级与数据迁移演练

把物种观测的「观测时间」从单一日期值（`"2026-09-15"`）升级为**保留原日期粒度、
并能表达明确观测时段/具体时刻**的结构化数据，数据库（SQLite）落地，
与既有内存资源接口**并行过渡**。

本文对应题述场景：同一条 **2026-09-15 川金丝猴观测**（种子数据 `observation` id=1）
有两个版本——记录员只填日期的原始版本 v1，以及 14:00 补登（核准前为待核准）的新版本 v2。

## 1. 核心语义

### 1.1 时间值三档精度（`app/temporal/time_model.py`）

| 精度 | 含义 | 示例 | 对「上午 06:00–12:00」 | 对「当天全天」 |
| --- | --- | --- | --- | --- |
| `day` | 只有日期，原粒度原样保留 | `2026-09-15` | `PRECISION_INSUFFICIENT`（精度不足，不能证明） | `MATCH` |
| `period` | 明确时段（标准时段或显式起止） | 上午 `06:00–12:00` | 重叠则 `MATCH`，否则 `OUT_OF_WINDOW` | `MATCH` |
| `minute` | 具体时刻 | `14:00` | `OUT_OF_WINDOW`（14:00 属下午，结论明确为否） | `MATCH` |

覆盖判定把「精度不足」与「时段不符」严格区分：

- 旧日期值：**无法判断**日内到达（`supported=false, sufficient=false`）；
- 14:00 补录：精度足够，但时刻落在下午 `12:00–18:00`，**明确不覆盖上午**
  （`supported=false, sufficient=true, reason=OUT_OF_WINDOW`）。

因此同一条记录的两个版本都不能证明「上午曾到过样点」。

### 1.2 版本与实体

- 一个稳定实体键 `legacy:observation:1` 对应一条当前观测；
- `observation_versions` 追加多个版本：v1 为 `is_original=1` 的迁移原始日期版本
  （状态 `已迁移`），补录生成 v2（`待核准 → 已核准/已驳回`）；
- 补录**只追加新版本**，永不更新 v1；数据库触发器
  `trg_versions_time_immutable` 阻止任何对版本时间字段的 `UPDATE`。
- 同一天两个版本在对账中只算 **1 个观测实体**，旧关联（路线/栖息地/样本）
  快照在 `legacy_associations`，不随新版本重复登记。

### 1.3 迁移凭据（`app/temporal/credential.py`）

保护站每批迁移签发一张 `MIGCRED-<站码>-<时间戳>-<随机>` 凭据，记录：

- 来源系统、迁移观测数、`day_only` / `timed` 分类计数、旧关联数；
- 被迁移旧行的规范化 SHA-256 指纹 `source_fingerprint`；
- 对凭据载荷的 HMAC-SHA256 `credential_hash`（本地演练固定开发 pepper，
  生产应换 KMS/环境密钥）。

栖息地评估创建时必须引用有效凭据；确认时把凭据编号、哈希、指纹连同证据版本
一起冻结进 `evidence_snapshot_json`，评估可随时回查「当时采用的证据精度」。

### 1.4 签认冻结与幂等回执

- 评估确认（`habitat_assessments.status → 已确认`）时冻结证据快照：
  证据版本 id、精度（`day`）、时间投影、凭据哈希、核验结论、确认人/时间。
  触发器 `trg_assessment_evidence_immutable` 在已确认状态下阻止修改
  `evidence_snapshot_json / evidence_version_id / evidence_precision`，
  从数据库层保证「补录时段不能改写原签认或静默给它增加时间」。
- 补录回执以客户端 `receipt_no` 为幂等键：`supplement_receipts.receipt_no`
  与 `observation_versions.receipt_no` 均有唯一约束；服务在 `BEGIN IMMEDIATE`
  事务内先查重，并发竞争时捕获 `IntegrityError` 回读。**同一回执重复提交只记一次**，
  重复命中数累计在 `duplicate_hits`。
- 确认动作与全天排程也有幂等键 `recheck:<assessment_id>:full_day`，
  重复确认不产生第二条排程。

### 1.5 排程决策

- 全天（日粒度）评估确认后立即生成正式排程：
  `RC-FULL-*`，`mode=full_day`，`2026-09-16 08:00–18:00`（下一班全天班），
  状态 `已排程`，规划版本指向 v1 —— **不必等 14:00 核准**。
- 14:00 补录核准后，可按实际时段生成优化排程：
  `RC-PER-*`，`mode=period`，窗口 `12:00–18:00`（下午时段），
  状态 `备选建议`，规划版本指向 v2；它不替换正式全天排程，
  体现「若等时段核准，也能按实际时段排人，避免占用整班」。

## 2. 代码结构

```text
backend/app/temporal/
├── time_model.py      # Precision / ObservationTime / TimeWindow / 覆盖判定 / 解析
├── credential.py      # 迁移凭据、规范化指纹、HMAC 签发与校验
├── db.py              # SQLite schema、索引、不可变触发器、连接/事务
├── repository.py      # 数据访问、幂等写入、对账计数、审计
├── migration.py       # 内存 app.store → SQLite 迁移 + 旧关联快照 + 签发凭据
├── assessment.py      # TemporalService：补录/核准/评估/冻结/排程全部用例
├── drill.py           # 题述场景演练编排（线程屏障并发 + 28 项断言 + 报告）
├── runtime.py         # 路由用服务单例（测试可重定向到 tmp 库）
├── schemas.py         # /api/temporal 请求模型
└── (路由在 app/routers/temporal.py，已在 routers/__init__.py 中先于 resource 注册)

backend/scripts/drill_migration.py   # 演练 CLI（退出码 0/1，输出 JSON 报告）
backend/tests/test_temporal_*.py     # 49 个新增测试
```

数据库默认路径 `backend/var/temporal.db`（HTTP 服务）；演练默认
`backend/var/drill_migration.db`，可用 `TEMPORAL_DB_PATH` / `TEMPORAL_DRILL_DB`
或命令行 `--db` 覆盖。`backend/var/` 已加入 `.gitignore`。

## 3. 运行演练

```bash
cd /workspace
make drill            # 或：cd backend && python3 scripts/drill_migration.py
```

常用参数：

```bash
python3 scripts/drill_migration.py --db /tmp/drill.db --report /tmp/report.json
python3 scripts/drill_migration.py --keep          # 复用已有库
```

演练使用固定场景时钟（2026-09-15 09:00 迁移 → 10:30 建两份评估 →
16:00 确认与补录屏障并发 → 16:05 重复回执 → 16:20 核准 → 16:26 时段排期），
每次默认重置数据库，结果可重复。最近一次运行：**28/28 断言通过，退出码 0**，
机器可读报告在 `backend/var/drill_report.json`。

也可以在启动后端后通过接口触发同一演练：

```bash
cd backend && ./run.sh
curl -X POST 'http://127.0.0.1:8000/api/temporal/drill/run'
```

## 4. 并行接口

新接口前缀 `/api/temporal`；旧通用接口 `/api/{module}` 与内存仓库**原样保留**，
`GET /api/observation/1` 仍返回 `"观测时间": "2026-09-15"`。

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/temporal/migrate` | 内存旧观测迁入 SQLite，返回凭据与分类计数 |
| GET | `/api/temporal/credentials/{id}` | 凭据验签与批次计数回查 |
| GET | `/api/temporal/observations?date=YYYY-MM-DD` | 观测实体列表（含版本摘要） |
| GET | `/api/temporal/observations/{obs_key}` | 实体 + 全部版本 + 旧行快照 |
| GET | `/api/temporal/observations/{obs_key}/legacy` | 旧日期兼容投影（`观测时间` 原字符串） |
| POST | `/api/temporal/observations/{obs_key}/supplements` | 提交补录回执（`receipt_no` 幂等） |
| POST | `/api/temporal/supplements/{receipt_no}/approve` | 核准补录（版本生效、提升当前指针） |
| POST | `/api/temporal/supplements/{receipt_no}/reject` | 驳回补录 |
| POST | `/api/temporal/assessments` | 建立核验（`day_existence` / `all_day_verification` / `morning_arrival`） |
| GET | `/api/temporal/assessments/{id}` | 评估详情（含冻结快照与结论） |
| POST | `/api/temporal/assessments/{id}/confirm` | 确认并冻结证据精度，生成全天复查排程 |
| POST | `/api/temporal/assessments/{id}/reevaluate` | 用指定版本重新做时段覆盖判定 |
| POST | `/api/temporal/observations/{obs_key}/period-recheck` | 按已核准时段生成半日备选排期 |
| GET | `/api/temporal/rechecks?plan_date=` | 排程列表 |
| GET | `/api/temporal/reconciliation` | 实体/版本/回执/关联/排程对账计数 |
| GET | `/api/temporal/audit?limit=` | 只追加审计事件 |
| POST | `/api/temporal/drill/run` | 运行完整演练并返回报告 |

`obs_key` 形如 `legacy:observation:1`（冒号在路径中合法，无需转义）。

## 5. 自动化验证

```bash
cd backend && .venv/bin/python -m pytest tests/ -q
# 90 passed（原 41 + 时间迁移子系统 49）
```

覆盖：时间模型与覆盖判定、迁移分类与凭据防篡改、触发器防改写、
12 线程同一回执 exactly-once、确认/补录并发到达、两种到达顺序等价、
演练全场景 28 项断言、HTTP 全流程与旧接口日期兼容。

## 6. 演练给出的三个结论

1. **全天生境记录可以按原日粒度完成评估并排入下一班现场复查**：确认事务在
   14:00 补录仍待核准时即完成，证据精度冻结为 `day`，正式排程为
   2026-09-16 全天班 08:00–18:00；不需要等待具体时段核准。
2. **同一条记录不能证明上午曾到过样点**：旧日期值 → 精度不足；
   14:00 → 时段不符（下午）。只有后续出现真正的上午时段证据才可能改变结论，
   且会以新版本形式追加，不影响已签评估。
3. **签认版本、实际复查安排、旧接口日期三者一致**：已签评估永久指向 v1/日粒度
   （快照 + 触发器）；实际复查是已排程的全天班（下午时段仅为备选）；
   旧接口与内存仓库日期始终是 `2026-09-15`；重复回执只记一次，
   旧关联与当前实体不重复计入（实体 4 / 版本 5 / 回执 1 / 关联 11）。
