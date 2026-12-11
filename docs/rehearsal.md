# 排练场次灰度：场号粘滞版次与名额裁决

题目中的晚班排练场景在既有“报告 → 索引代际 → 灰度路由 → 撤回防回显”能力之上，
增加一层**按场次（场号）登记与粘滞路由**。业务代码在 `domain/rehearsal.py`，
表结构在 `domain/migrations/06_rehearsal.sql`，回归测试在 `tests/test_rehearsal.py`，
完整故事自检用 `python3 -m app rehearsal-demo`，耗时核验用
`PYTHONPATH=. python3 tools/bench_rehearsal.py`。

## 故事裁决：四场排练的第二个试用名额

| 场次 | 场馆 | 曲目 | 处理 |
|---|---|---|---|
| `east-farewell-1` | 东馆 | 《送别》（第一场） | **已答应，固定试用新版** |
| `east-jasmine` | 东馆 | 《茉莉花》 | 候选：只新增 1 种曲目（馆仍为 1，曲变为 2） |
| `west-farewell` | 西馆 | 《送别》 | **推荐：新增 1 个馆（馆变为 2，曲仍为 1）** |
| `east-farewell-2` | 东馆 | 《送别》（另一场） | 不新增馆也不新增曲目，浪费名额，不选 |

名额给满为 2，答应过的东馆《送别》第一场照旧。裁决规则按题目叙述的优先级
（馆长先问“多少个馆好用”，领奏后问“多少种曲目用得上”）做字典序覆盖最大化
`(馆数, 曲目数)`：

- 选 `west-farewell`（西馆《送别》）：覆盖 **2 个馆（东馆、西馆）、1 种曲目（送别）**；
- 选 `east-jasmine`（东馆《茉莉花》）是另一个帕累托选项：**1 个馆、2 种曲目**，
  若值班员把曲目广度置于馆覆盖之前，可用 `plan-trial-allocation` 的
  `"priority": "pieces"` 或直接用 `allocate-trial` 的显式 `selections` 落实；
- `east-farewell-2` 与承诺场同馆同曲，边际覆盖为 0，被“别浪费名额”规则排除。

`plan-trial-allocation` 同时返回每个候选的 `adds_hall/adds_piece/admissible`
与 `pareto` 前沿，决策过程可复核；`allocate-trial` 才把决定写入排练单。

## 端到端工作流

```sh
# 1. 开晚班控制行：一晚 120 场、一半（60）试用名额、每场 4 台琴谱架
python3 -m app call open-rehearsal-night --role admin --body '{
  "night":"2026-12-11-evening","total":120,"quota":60,"stands":4,
  "live_generation":"base","gray_generation":"next"}'

# 2. 登记当晚排练单（场号、场馆、曲目）；可逐条或用 register-rehearsals 批量
python3 -m app call register-rehearsal --role operator --body '{
  "night":"2026-12-11-evening","session":"east-farewell-1",
  "centre":"东馆","piece":"送别","ordinal":1,"promised":true}'

# 3. 裁决四场名额（可只对四个候选过滤），返回推荐与覆盖数
python3 -m app call plan-trial-allocation --role viewer --body '{
  "night":"2026-12-11-evening","quota":2,"priority":"halls",
  "candidate_sessions":["east-farewell-1","east-jasmine","west-farewell","east-farewell-2"]}'

# 4. 落实名额（apply_plan=true 复用同一裁决；也可用 selections 显式指定）
python3 -m app call allocate-trial --role admin --body '{
  "night":"2026-12-11-evening","plan":true,
  "candidate_sessions":["east-farewell-1","east-jasmine","west-farewell","east-farewell-2"]}'

# 5. 开排冻结版次（已分配的钉在新版；未分配的开排时钉原版）
python3 -m app call start-rehearsal --role operator --body '{
  "night":"2026-12-11-evening","session":"east-farewell-1"}'

# 6. 任一台琴谱架凭原场号查同样两个词；visitor/stand 仅标识琴谱架，不参与路由
python3 -m app call search-reports --role viewer --body '{
  "query":"quiet cello","session":"east-farewell-1","visitor":"stand-3"}'

# 7. 排练中途停发试用名额
python3 -m app call stop-trial-issuance --role admin --body '{"night":"2026-12-11-evening"}'
```

一键装载题目样例（四场指定排练 + 116 个填充场次 = 120 场，并自动完成裁决与分配）：

```sh
python3 -m app call load-rehearsal-story --role operator
python3 -m app rehearsal-demo     # 临时库上的 32 项自检，含撤回与 480 查询耗时
```

## 一致性与故障分支

- **跨琴谱架版次一致**：`search-reports` 收到 `session`（场号；也接受
  `session_id/show/rehearsal_id/场号` 等别名）时，直接读 `rehearsals.generation`
  粘滞指针路由，不再走 `routes` 的 `sha256(salt:visitor)%100` 灰度桶。
  同一场四个 `visitor/stand` 返回相同 `generation` 与相同文档集合；响应带
  `"routed_by":"session_pin"`。不传 `session` 时保持原灰度桶行为不变。
- **断线重试不换版**：`start-rehearsal` 对已 `running` 的场次幂等返回；
  开排后再改钉版由 `pin-rehearsal-version` 以 `409 version_pinned` 拒绝；
  承诺场改派由 `409 promised_locked` 拒绝。每次查询都重新打开已提交状态，
  因此重连/重试拿到的版次不变。
- **停发后的新场**：`stop-trial-issuance` 把晚班置为 `stopped`（幂等）。
  此后任何新的试用授予返回 `409 trial_stopped`；尚未钉版的场次调用
  `start-rehearsal` 时钉到 `live_generation`（原版）。配额用尽返回
  `409 quota_exhausted`。
- **晚到撤回不回显、版次照旧**：场号只钉“读哪个代际”，检索仍经
  `domain/search.py` 的实时资格重验——报告已撤回、修订不一致、房间封闭或
  读数超限都会被过滤。撤回记录（`withdraw-report` + `append-change` remove）
  在停发后送达，原琴谱架用原场号再查：`generation` 与停发前相同，
  但 `reason` 变为 `no_current_report`、`documents` 为空。旧代际与回滚指针
  都不会让撤回报告重新出现。
- **性能**：检索 SQL 利用 `postings` 主键 `(generation,term,report)` 与
  `rehearsals(night,session)` 索引，单次查询为少量索引扫描加聚合。
  `rehearsal-latency` 命令执行 120×4=480 次查询并返回
  `p50_ms/p95_ms/max_ms/within_limit`（阈值 8ms）；`tools/bench_rehearsal.py`
  分层测量，查询路径 p95 远低于 8ms。`runtime/storage.py` 对同一路径的
  schema 初始化做进程内缓存，并在 WAL 下使用 `synchronous=NORMAL`，
  降低每命令连接与提交开销；既有每命令审计事件与事务语义不变。

## 命令清单（新增）

读操作（viewer/operator/admin）：`night-record`、`night-status`、`trial-status`、
`rehearsal-rollout`、`rehearsal-record`、`rehearsal-list`（及 `rehearsals/
session-list/sessions/rehearsal-inventory/evening-program` 别名）、
`plan-trial-allocation`（及 `trial-plan/choose-trial-sessions/...`）、
`trial-coverage`（及 `rehearsal-coverage/coverage-summary`）、
`rehearsal-search`（及 `session-search/stand-search`）、`rehearsal-latency`。

写操作（operator/admin）：`open-rehearsal-night`、`register-rehearsal`
（及 `register-session/add-rehearsal` 等）、`register-rehearsals`
（及 `load-rehearsal-list/import-rehearsals`）、`allocate-trial`
（及 `assign-trial/apply-trial-plan`）、`pin-rehearsal-version`、
`start-rehearsal`、`finish-rehearsal`、`stop-trial-issuance`
（及 `stop-trials/freeze-trial/freeze-rollout` 等）、`load-rehearsal-story`。

所有新命令同样经过 `runtime/dispatch.py` 的角色校验、JSON 规范化、
审计事件与（可选）幂等键；HTTP 路径为 `POST /commands/<命令名>`。
