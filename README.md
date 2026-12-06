# 机房网关断源对时告警演练

网关对时源中断后，告警仍要发出，值班员还要知道这条告警的时间**有多准**。
本项目用 FastAPI + 虚拟时钟做本地演练：录入告警的网关本地时刻，补报带本地时刻和
UTC 范围的对时样本，按漂移上限把样本窗口推到告警时刻取交集；等待上限一到必须
发布，没有可用交集则标 **待核** 且保留原本地时间标注。

告警发布后，值班员还要把故障前后的机房日志**留证**。项目同时提供旁路日志录入与
取证单 API：采集器按 UTC 分钟提交日志段（空段也算收到），最近 60 段供新单取用，
凭已发布告警开单，按虚拟时钟补报并到期封存（见下文“日志取证”）。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 演示
```

本地不用 Docker：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

自动化测试与演练脚本：

```bash
pip install -r requirements-dev.txt
python -m pytest -q
python scripts/demo.py             # 对时告警演练，需要服务已启动
python scripts/demo_forensics.py   # 日志录入/取证演练，需要服务已启动
```

## 时间语义

| 概念 | 含义 |
| --- | --- |
| `local_ts` | 网关本地墙钟读数（告警和样本都用它做锚点）。可带偏移，或给 `local_offset_minutes`（默认 480，即 +08:00）。 |
| `utc_low` / `utc_high` | 对时样本那个本地读数对应的**真实 UTC 区间**，缺省按 UTC 解析。 |
| `drift_ppm` | 本地钟相对 UTC 的最大速率误差（百万分率），默认 75。 |
| `wait_cap_minutes` | **收件后**必须发布的最长等待，默认 15 分钟。 |
| `report_lag_minutes` | 告警记录本身在采集端积压了多久；只作说明，不推迟等待上限。 |

投影公式（`app/timeline.py: project_sample_to_alarm`）：

```
D      = L_alarm - L_sample                     （本地读数差）
r      = drift_ppm * 1e-6
slack  = |D| * r / (1 - r)                      （自洽的速率误差上界）
window = [utc_low + D - slack, utc_high + D + slack]
```

所有样本投影后取交集；交集为空即“没有可用范围”。`slack` 取 `r|D|/(1-r)` 而不是
`r|D|`：投影误差满足 `|E| <= r|D| + r|E|`，后者会略微低估上界。

## 发布规则

- 告警入队后状态 `待发布`；等待期内可继续收补报样本，窗口会缩小或失效。
- 收到满 `wait_cap_minutes`：
  - 交集非空 → `已发布`，附 UTC 窗口与 `utc_accuracy_seconds`（半宽）；
  - 交集为空 / 无可用样本 → `待核`，不给数值时间声明，原本地时间原样保留。
- 已发布告警的 `utc_window` **冻结**（`window_final: true`）。之后的样本只记录在
  `ignored_after_publish` 与 `review_utc_window`（仅供复核，不参与发布标注）。
- 可选 `target_accuracy_seconds`：窗口半宽达标即可提前发布（默认不启用，必须等满上限）。

## 接口（`/docs` 可交互）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/demo/reset` | 重置演练，可改 `clock_utc`/`drift_ppm`/`wait_cap_minutes`/`target_accuracy_seconds`；同时清空日志缓存与取证单 |
| POST | `/api/samples` | 录入对时样本（本地时刻 + UTC 区间），可迟报 |
| POST | `/api/alarms` | 录入告警本地时刻，开始计算等待上限 |
| POST | `/api/clock/advance` | 推进虚拟时钟，返回本次到点发布的告警与封存的取证单 |
| GET | `/api/alarms/{id}` | 单条告警：本地时刻、UTC 窗口、准确度、原因、样本明细 |
| POST | `/api/log-segments` | 录入一个 UTC 分钟的机房日志段（`payload=""` 空段也算收到） |
| POST | `/api/forensic-orders` | 凭已发布告警开取证单，纳入当前缓存中范围内的段 |
| GET | `/api/forensic-orders/{id}` | 封存状态、按 UTC 排序的日志段、缺失分钟与截止拒收明细 |
| GET | `/api/state` | 时钟、配置、全部告警/样本、日志缓存、取证单与审计尾 |
| GET | `/healthz` | 健康检查 |

时钟推进只前进不后退（`advance` 要求 `minutes > 0`）；演练时钟与真实时间无关。

## 日志取证

### 录入与缓存

- 旁路采集器按 **UTC 分钟**提交日志段（`POST /api/log-segments`），秒数截断到整分；
  `payload` 为空字符串表示**空段**——该分钟仍算“已收到”，不会出现在缺失分钟里。
- 缓存只保留**最近到达的 60 个未被取证单引用的段**（`LOG_CACHE_CAPACITY`）。
  已入单的段被取证单钉住，不占 60 个名额，缓存淘汰也不删除；单子自身持有段副本，
  即使将来从缓存消失，取证内容不变。
- 重复 `segment_id` 返回 409。

### 开单（`POST /api/forensic-orders`）

- 只能凭**已发布**告警开单；`待发布`/`待核` 告警返回 409，未知告警返回 404。
- 取证范围取告警发布 UTC 窗口**向外取整到整分钟**，再前后各加一分钟，得到半开区间
  `[low, high)`，覆盖其中每个整分桶（逻辑见 `app/forensics.py: evidence_utc_range`）。
- 取证范围超过 **120 分钟**直接退回（422），提示先核对告警时间
  （`EVIDENCE_SPAN_LIMIT_MINUTES`）。
- 开单瞬间从缓存快照取段：范围内每分钟只留**最早收到**的可用段（同一虚拟时刻到达
  时按全局到达序号破平），其余分钟列入 `missing_minutes`。

### 补报与封存

- 单子打开后仍可补缺段：新到段若落在范围内且早于封存时刻，按“每分钟最早收到”规则
  纳入；单子输出的 `segments` 始终按 UTC 分钟升序。
- 封存时刻 = `max(开单时刻, 取证范围结束时刻) + 5 个虚拟分钟`
  （`SEAL_GRACE_MINUTES`，随 `POST /api/clock/advance` 到点封存，查询时也会懒封存）。
- **封存时刻及以后**送达的段一律不入单，登记在 `rejected_after_deadline`；
  封存后单子冻结，后续送达不再改变其日志与缺失分钟。
- `GET /api/forensic-orders/{id}` 可查封存状态（`待封存`/`已封存`）、UTC 排序日志、
  缺失分钟；`POST /api/demo/reset` 同时清空日志缓存和全部取证单。

## 演练脚本覆盖的场景

`scripts/demo.py`（仅标准库，直接打 HTTP）：

1. 断源：10:12 告警只带本地时间 → `待发布`，无 UTC 声明。
2. 迟报：09:50 的样本在 10:00 才到（`late_by_seconds = 600`），锚点仍是 09:50。
3. 等待上限 15 分钟到点 → `已发布`，窗口 `02:12:08.9Z ~ 02:12:11.1Z`，半宽
   1.099 s（源区间 ±1 s 加 12 分钟 ×75 ppm 的漂移余量）。
4. 发布后再来更准样本 → 窗口不变，该样本进 `ignored_after_publish`。
5. 重置后无任何样本的告警 → 10:30 本地时刻保留，状态 `待核`，`utc_window = null`。

## 取证演练覆盖的场景（`scripts/demo_forensics.py`）

1. 已发布告警才能开单：`待发布` 告警开单 409、未知告警 404。
2. 空段（`payload=""`）覆盖对应分钟，不再计入缺失分钟。
3. 取证范围 = 发布窗口向外取整到分钟再 ±1 分钟；封存时刻 =
   `max(开单, 范围结束) + 5` 虚拟分钟。
4. 开单后补报缺失分钟，段按 UTC 分钟升序返回，缺失分钟随之减少。
5. **缓存淘汰实测**：再灌入 60 个新段，未被引用的旧段被淘汰，已入单的两个段
   （含空段）被钉住保留；新单只能快照缓存中仍存在的段。
6. **截止补报实测**：时钟走到封存时刻当刻送达的段不入 CASE-1，记入
   `rejected_after_deadline`；同一时刻仍打开的 CASE-2 照常接收该补报，
   再走 2 分钟到自己的封存时刻封存。
7. 重置后日志缓存与取证单全部清空。

## 实测结果（2026-12-06，本机 Python 3.11.2）

- `python -m pytest -q` → **69 passed**（原 30 条对时演练 + 新增 39 条取证：
  纯时间/选取规则、缓存淘汰与钉住、开单守卫、补报与封存、HTTP 状态码 404/409/422）。
- `scripts/demo.py` 对真实 uvicorn 进程 → 16 项断言全 PASS，`/docs` 返回 200。
- `scripts/demo_forensics.py` 对真实 uvicorn 进程 → 27 项断言全 PASS
  （含缓存淘汰与封存当刻补报两条指定实测）。
- 500 次随机录入/开单的性质检查：未钉住缓存段恒 ≤ 60、钉住段恒在缓存、
  单子每分钟取最早段、UTC 有序、缺失分钟集合与段集合互补，**0 次违例**。
- 漂移上界的随机性质检查（`r` 取 ±800 ppm 边界，本地差最长 10 h，各 4 万次）：
  **0 次越界**，说明投影窗口在声明漂移内不会漏掉真实时刻。
- 空 `local_offset_minutes` + 显式偏移、UTC 本地读数、错序 `utc_low/high`、
  >60 分钟“对时样本”、重复 id、负向时钟均已实测得到预期响应。
- 按镜像内文件布局（仅 `app/` + `requirements.txt`）在干净 venv 安装锁定版本并
  起服务 → 健康检查 200，两个 demo 全 PASS。

## 余项

- **未在 Docker 中实跑**：当前环境没有 docker/podman，也没有 `/var/run/docker.sock`。
  `compose.yaml`/`Dockerfile` 已写好并用 YAML 解析 + 等价文件布局验证，但
  `docker compose up --build` 本身未执行，需在有 Docker 的机器上补跑一次。
- 120 分钟取证跨度守卫无法通过正常 HTTP 流程触发（漂移投影出的窗口天然很窄），
  该路径由存储层单测用手工加宽的发布窗口覆盖。
- 时间样本的 UTC 范围被当作硬上界；真实 NTP 的误差是统计量，这里不做置信区间。
- 只模拟单向单调本地钟 + 固定速率上限，不建模跳变、回拨、闰秒或温度曲线。
- 状态存在进程内存：多 worker 会各持一份状态，重启即清空；演练用途，未接持久化。
- 并发靠单进程内的 `RLock`，未做多实例/分布式一致性。
- 虚拟时钟按 UTC 推进，网关时区固定 `+08:00`（`gateway_offset_minutes`），未做夏令时。
- 日志段 `payload` 仅按字符串原样存取，未做大小上限、脱敏或内容校验。
