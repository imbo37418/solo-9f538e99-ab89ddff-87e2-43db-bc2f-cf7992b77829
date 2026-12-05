# 虚拟网关换机断时长 · 单 VLAN 演练台

旧路由器退役前，用一个 **FastAPI + 本机 UDP 以太网帧隧道**的单 VLAN 演练，
测量虚拟网关从旧机切换到新机时业务中断多久。两台路由器共用同一个虚拟 MAC/IP；
交换机按**实收帧的源 MAC** 学习端口，未知单播泛洪；可在 `/docs` 设置探测/切换时刻、
MAC 表项老化时间与无偿 ARP（GARP）发包上限，并可模拟首份通告丢失（丢帧仍占额度）。
恢复时长只以**切换后发出的探测**为准，按主机收到的**首个匹配应答**计算；
全程无应答则明确报“尚未恢复”。

---

## 1. 实现概览

### 1.1 拓扑与身份

一次演练在 `127.0.0.1` 上建立 6 个临时 UDP 端点（端口由操作系统分配，演练结束即关闭），
UDP 数据报的载荷就是**完整的 Ethernet II 帧字节**（不是 JSON 包装的“帧描述”）：

```
探测主机 H   MAC 02:10:00:00:00:0a   IP 192.168.10.10
   │  UDP（原始 Ethernet 帧）
   ▼
交换机 S    三个端口各一个 UDP 端点
   ├─ P0 (p0_host)  ↔ 主机 H
   ├─ P1 (p1_old)   ↔ 旧路由器 R_old   （初始 active）
   └─ P2 (p2_new)   ↔ 新路由器 R_new   （切换后 active）

R_old / R_new 共用：虚拟 MAC 02:00:00:00:00:01，虚拟 IP 192.168.10.1
```

代码模块：

| 文件 | 职责 |
| --- | --- |
| `app/frames.py` | 标准库手工编解码 Ethernet II / IPv4 / ICMP Echo / ARP（含 RFC1071 校验和）、构造探测帧与无偿 ARP |
| `app/models.py` | `DrillConfig` 参数模型（带中文说明、范围与调度校验）与结果模型 |
| `app/engine.py` | UDP 端点、交换机 MAC 学习/老化/泛洪/精确转发、主机应答匹配、路由器应答、探测与 GARP 时间线、恢复度量与计数 |
| `app/main.py` | FastAPI 路由：`/docs`（本地托管 Swagger UI）、`/` 控制台、`/health`、`/api/drills*` |
| `app/dashboard.py` | 无外部依赖的内置控制台页面（参数表单 + 四个场景预设 + 实时事件/探测/MAC 表） |
| `app/static/swagger/` | 本地化的 Swagger UI 资源（离线 `/docs` 可用） |
| `scripts/selftest.py` | 验收自测：4 个场景、52 条断言，支持 HTTP 与 `--inprocess` 两种模式 |
| `scripts/selftest_cancel.py` | 取消/收尾专项自测：创建即取消、老化前取消重复查询、重复取消幂等、正常换机冻结（HTTP / `--inprocess`） |
| `scripts/run_selftest.sh` | Docker Compose 一键起服务并在容器内跑两套自测；无 Docker 时回退到 HTTP 自测 |
| `Dockerfile` / `docker-compose.yml` | 容器化启动（`python:3.12-slim` + 固定依赖版本） |

### 1.2 交换机行为（严格按题意）

1. **初始学习真实发生**：演练 t≈0 时旧机先发一份基线无偿 ARP，帧经 UDP 到达交换机 P1，
   交换机按其源 MAC 学到 `02:00:00:00:00:01 → P1`（事件 `mac_learned`），不是直接写死表项。
   该基线 GARP 同时被泛洪到主机，主机据此建立虚拟网关 ARP 缓存。
2. **源 MAC 学习**：交换机对每个实收帧都用 Ethernet 源 MAC 更新学习表；
   同端口重复帧刷新老化计时；MAC 出现在新端口时记录 `mac_moved`（含旧/新端口与迁移前年龄）。
3. **转发**：
   - 广播/组播（含 GARP、ARP 请求）→ 除入端口外所有端口泛洪（`switch_flood_broadcast`）；
   - 已知单播且未老化 → 只从学习端口精确转发（`switch_forward`，路径记为 `forward:p1_old` 等）；
   - 表项缺失或超过 `aging_s` → 删除表项并按**未知单播泛洪**（`switch_flood_unknown`，
     路径记为 `flood_unknown_unicast`），同时发送到 P1 与 P2。
4. **老化**：后台 reaper 每 `clamp(aging_s/20, 0.02, 0.2)s` 扫描一次；查表时也做懒老化；
   老化事件为 `mac_aged` / `mac_aged_on_lookup`。
5. **切换语义（关键建模选择）**：到达 `switch_at_s` 时旧机停止应答（UDP 端点仍在但处理函数直接返回），
   新机以同一 VMAC/VIP 接管。演练**不**模拟“端口 down 后交换机立即清 MAC 表/拓扑变更通知”，
   因此 `VMAC→P1` 这个陈旧表项会保留到被新机 GARP 迁移或自然老化——这正是题目第三个自测
   “额度用尽后的老化”成立的前提，也与“交换机按实收帧源 MAC 学习”的描述一致。

### 1.3 探测、GARP 时间线与度量口径

- 探测网格：`t_k = probe_start_s + k·probe_interval_s`，`t_k ≤ probe_stop_s`；
  每帧是标准 Ethernet/IPv4/ICMP Echo Request（ICMP 序号=演练探测序号，载荷 `GVPN+seq+mono`），
  目的为 VMAC/VIP；路由器收到后回 Echo Reply（源 MAC 恒为 VMAC）。
- GARP 调度：切换实际时刻后，按 `garp_start_offset_s` 与 `garp_interval_s` 发送最多 `garp_max` 份。
  `garp_sent` 在“新机调用发送”时立即 +1；若 `lose_first_garp=true` 且是第 1 份，
  则在链路层直接丢弃（不发往交换机），`garp_lost += 1` 并记录 `garp_lost_before_switch`，
  **丢帧照样占用额度**；到达交换机 P2 的 GARP 才计 `garp_delivered` 并触发学习/迁移。
- **恢复判定**：只有 `sent_mono ≥ 实际切换时刻` 的探测标记为 `post_switch`；
  主机收到与某条切换后探测序号匹配的首个 Echo Reply 时触发 `recovery_detected`：
  - `recovery_seconds_from_switch = 首个应答到达时刻 − 切换实际执行时刻`（主指标）；
  - 另给 `recovery_seconds_from_first_probe` 作参考；
  - `lost_probes_before_recovery` 在恢复瞬间快照：此前已发但仍无应答的切换后探测数；
  - 演练结束（`probe_stop_s + 1s` 收包宽限）时再统计 `probes_unanswered_after_switch`；
  - 始终无匹配应答：`recovered=false`、三个时间/序号字段为 `null`，`message="尚未恢复……"`。
- 所有时间戳都是相对演练启动 `t0` 的真实 monotonic 秒；调度用绝对目标时刻唤醒，避免漂移累积。
  本机 UDP 往返为亚毫秒级（事件中 RTT 约 0.3–0.7 ms），因此实测恢复时长主要由
  “GARP 间隔 / 探测网格 / 老化时间”这些配置节奏决定。

### 1.3.1 取消与收尾语义（本轮修复重点）

取消走**协作式事件**而不是直接 `task.cancel()`：`POST /api/drills/{id}/cancel` 仅置位一个
`asyncio.Event`，由引擎主循环在正常上下文里走统一的 `_finalize()` 收尾，因此无论取消落在
**建网期间、基线通告前、运行中还是收尾中**，都能进入确定终态，不会留下 `running` 或孤儿任务。

受理取消后，收尾顺序固定为：

1. **立即停止新的探测、切换、通告**：取消并回收 aging-reaper / switch-schedule / probe-schedule
   三个定时任务；所有时间线等待都可被取消事件提前唤醒，**无需等待原定的下次发包或老化时刻**；
2. **有限在途帧收包宽限** `CANCEL_DRAIN_GRACE_S=0.2s`：已在本机 UDP 管道中的在途帧可被处理后再定稿
   （数据面回调在 `_closing` 后也会直接返回，相当于可立即截止，二者都不再接受新动作）；
3. **关闭本轮全部 6 个 UDP 端点**，数据面随之静默；
4. **定稿并冻结快照**：写 `cancelled`/`completed`/`failed` 终态与 `finished_at`，并生成
   `DrillResult` 快照缓存；此后 `GET` 直接返回同一对象。

冻结保证：终态后 **MAC 表年龄（`age_s` 锚定到截止时刻）、实收应答、事件流、各计数器**都固定在
本轮截止点，重复查询不再变化；终态后**不会再产生 `mac_aged` 等任何事件**。取消接口幂等：
首次受理返回 `accepted=true`，对已受理/已终态演练的重复取消返回 `accepted=false` 且不改定稿结果；
原 `drill_id` / `cancel_requested` / `status` 字段保留，`accepted` 为纯新增字段。

### 1.4 从 `/docs` 设置参数

启动后打开 <http://localhost:8000/docs>（Swagger UI 资源已本地化，离线可用），
对 `POST /api/drills` 点 **Try it out**，请求体即 `DrillConfig`：

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `probe_start_s` | `0.3` | 探测开始时刻（相对演练启动，秒） |
| `probe_interval_s` | `0.4` | 探测帧间隔（秒） |
| `probe_stop_s` | `12.0` | 停止发送探测的时刻（含该网格点） |
| `switch_at_s` | `4.0` | **换机切换时刻（秒）** |
| `aging_s` | `5.0` | **交换机 MAC 表项老化时间（秒）** |
| `garp_max` | `3` | **新机无偿 ARP 发包上限（份，含丢失）**，0=不发 |
| `garp_interval_s` | `0.5` | 相邻 GARP 间隔（秒） |
| `garp_start_offset_s` | `0.0` | 切换后首份 GARP 的额外延迟（秒） |
| `lose_first_garp` | `false` | **模拟首份 GARP 在到达交换机前丢失（仍占额度）** |

校验：时间/间隔范围、`probe_stop_s ≥ probe_start_s`，且切换时刻之后必须至少有一个探测网格点，
否则返回 `422` 与中文原因。也可用根页面 <http://localhost:8000/> 的表单和四个场景预设操作。

curl 示例（场景③：额度 1 + 首份丢失 + 老化 2s）：

```bash
curl -s -X POST http://localhost:8000/api/drills \
  -H 'Content-Type: application/json' \
  -d '{"probe_start_s":0.2,"probe_interval_s":0.3,"probe_stop_s":7.4,
       "switch_at_s":1.5,"aging_s":2.0,"garp_max":1,
       "garp_interval_s":0.5,"lose_first_garp":true}'
# -> {"drill_id":"11413d143cf3","status":"running","result_url":"/api/drills/11413d143cf3",...}

curl -s http://localhost:8000/api/drills/11413d143cf3 | python3 -m json.tool
```

---

## 2. 启动方式

### 2.1 Docker Compose（题目要求的首选方式）

```bash
cd /workspace
docker compose up --build        # 构建并后台启动；端口 8000，带 healthcheck
# 浏览器打开
#   http://localhost:8000/docs   （设参、发起演练）
#   http://localhost:8000/       （控制台）
docker compose logs -f app
docker compose down              # 停止
```

一键自测（构建/启动 → 等 `/health` → 容器内跑 52 条断言）：

```bash
./scripts/run_selftest.sh
# 或手动：
docker compose exec -T app python scripts/selftest.py
```

### 2.2 无 Docker 时本地运行（本仓库实测采用的方式）

```bash
python3 -m venv .venv && . .venv/bin/activate   # 或 pip install --user 配合 --break-system-packages
pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另一个终端：
python3 scripts/selftest.py                      # HTTP 全链路自测
python3 scripts/selftest.py --inprocess          # 不启服务，直接跑引擎（开发期快速核对）
python3 scripts/selftest.py --scenario aging     # 只跑场景③
```

> 说明：本交付环境的沙箱内**没有 Docker 守护进程/CLI、没有 root/sudo，且禁止 user namespace**
> （`unshare -Urn` → Operation not permitted，无 `newuidmap`），因此无法在该沙箱内真正执行
> `docker compose up`。第 3 节的实测是用与 `Dockerfile` 的 `CMD` **完全相同**的 uvicorn 命令、
> 以 `requirements.txt` 中固定的同一组依赖版本（宿主 Python 3.11.2）实跑取得的；
> Compose/YAML/Dockerfile 已做语法与配置核对。在任一装有 Docker Compose 的机器上按 2.1 即可复现。

---

## 3. 实测结果

验收脚本 `scripts/selftest.py` 对运行中的 FastAPI 服务做 HTTP 自测：先核对 `/health`、
`/docs`（200 且含 Swagger UI）、`/openapi.json` 路径，再顺序执行 4 个场景并逐条断言。
完整原始输出见 [`docs/selftest-http-output.txt`](docs/selftest-http-output.txt)；
场景③的完整结构化样本见 [`docs/sample-aging-result.json`](docs/sample-aging-result.json)。

**最终一次结果：4 场景 / 52 条断言，通过 52，失败 0，退出码 0。**

取消/收尾专项 `scripts/selftest_cancel.py`（原始输出见
[`docs/selftest-cancel-output.txt`](docs/selftest-cancel-output.txt)）**24 条断言全部通过**，覆盖：

- **创建后立即取消**（10 轮，含建网窗口）：全部进入 `cancelled`，无一轮卡在 `running`，
  取消接口在数毫秒内即返回终态；进程内 20 轮额外核对“无残留 UDP 端点 / 定时任务”；
- **老化前取消后重复查询**：事件总数、MAC 年龄（`age_s`）、实收应答全部冻结在截止点，
  即使跨过原定 `aging_s` 也不再产生 `mac_aged` 事件；
- **终态后重复取消**：首次 `accepted=true`，其后 `accepted=false` 且定稿结果字节级不变（幂等）；
- **正常换机不取消**：照常 `completed` 并恢复，完成后 `age_s` 不随查询增长、事件流冻结；
- 另经 `/proc/net/udp` 实测：运行中恰有 6 个演练 UDP socket，取消定稿与正常完成后均回到基线 0，
  无 socket 泄漏；服务日志无 traceback/error。

| 场景 | 关键配置 | 实测恢复时长 | 恢复探测 | GARP 实发/到达/丢失 | 恢复前丢失探测 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| ① 正常换机 | switch=2.0s，aging=6s，cap=3，间隔0.5s，不丢首份 | **0.301 s** | `#6`（2.30s，切换后首个探测点） | 3 / 3 / 0 | 0 | ✅ 首份 GARP@2.0s 即把 VMAC 迁到 P2，`#6` 经 `forward:p2_new` 应答 |
| ② 首份通告丢失 | 同上网格，cap=2，`lose_first_garp=true` | **0.7003 s** | `#7`（2.70s） | 2 / 1 / **1** | **1**（`#6`@2.3s 仍走 `forward:p1_old`） | ✅ 首份@2.0s 链路丢失且占额；第二份@2.5s 到达触发 `mac_moved P1→P2`；`#7` 恢复 |
| ③ 额度用尽后老化 | switch=1.5s，aging=2.0s，cap=1，`lose_first_garp=true` | **1.9999 s** | `#12`（3.50s，路径 `flood_unknown_unicast`） | 1 / 0 / **1** | **6**（`#6`–`#11`，1.7–3.2s 均 `forward:p1_old` 无应答） | ✅ 唯一 GARP 丢失、额度耗尽；VMAC 表项@3.427s 老化；`#12`@3.5008s 泛洪到 P1+P2，新机应答并在 P2 重新学到 VMAC，@3.5009s 恢复 |
| ④ 始终无应答 | switch=1.0s，aging=60s，cap=0 | **null（尚未恢复）** | `null` | 0 / 0 / 0 | 8（切换后 8 个探测全部走 `forward:p1_old`） | ✅ `recovered=false`，报文“尚未恢复……”，无 `recovery_detected` 事件 |

场景③的真实事件时间线（摘自 `docs/sample-aging-result.json`，drill `11413d143cf3`）：

```
 0.023  mac_learned                 VMAC -> P1-旧机侧   （旧机基线 GARP 实收学习）
 1.501  switchover                 旧机静默 / 新机接管（实际切换时刻 1.501s）
 1.501  garp_emitted               第 1 份，sent_total=1 / quota=1
 1.501  garp_lost_before_switch    首份在到达交换机前丢失（仍占额度）
 3.427  mac_aged                    VMAC->P1 表项年龄超过 aging_s=2.0s，reaper 删除
 3.5008 switch_flood_unknown        dst=VMAC，egress=[p1_old, p2_new]
 3.5009 mac_learned                 VMAC -> P2-新机侧   （泛洪探测的新机应答源 MAC 重新学习）
 3.5009 recovery_detected           seq=#12，recovery_seconds_from_switch=1.9999
 8.3994 drill_completed             演练窗口结束
```

其他核对（均为本次实际执行）：

- `python3 -m py_compile app/*.py scripts/selftest.py` → OK；
- 内置控制台 JS 与 vendored Swagger bundle 经 `node --check` 语法通过；
- `docker-compose.yml` 经 PyYAML 解析，服务/端口/构建段正确；`scripts/run_selftest.sh` 经 `bash -n`；
- `GET /docs` → 200，页面引用 `/static/swagger/swagger-ui-bundle.js`（本地资源 `200`，1,806,268 字节）
  与 `swagger-ui.css`（200，205,828 字节）；`GET /` 控制台 → 200（15,244 字节）；
- 参数非法（切换后无探测点）→ `422` 中文校验错误；未知 drill → `404`；
  `POST /api/drills/{id}/cancel` → 状态转为 `cancelled` 并写 `drill_cancelled`；
- 服务日志（`/tmp/uvicorn2.log`）无 traceback；
- 自测过程中服务端顺序承载了多轮演练（HTTP + 进程内各 4 场景 + 取消演练），
  每个演练的 6 个 UDP 端点在结束/取消后均关闭，端口为临时分配，无固定端口冲突。

---

## 4. 目录与接口一览

```
/workspace
├── Dockerfile                 # python:3.12-slim，pip 装 requirements，CMD uvicorn
├── docker-compose.yml         # app 服务，8000:8000，healthcheck
├── requirements.txt           # fastapi==0.115.6 / uvicorn[standard]==0.34.0 / pydantic==2.10.4
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                # FastAPI 路由 + 本地 /docs + 静态挂载
│   ├── models.py              # DrillConfig / DrillResult 等
│   ├── engine.py              # 仿真引擎（UDP 隧道、交换机、时间线、度量）
│   ├── frames.py              # Ethernet/IPv4/ICMP/ARP 编解码
│   ├── dashboard.py           # 根路径控制台 HTML/JS
│   └── static/swagger/        # 本地化 Swagger UI 资源
├── scripts/
│   ├── selftest.py            # 4 场景 52 断言（HTTP / --inprocess）
│   ├── selftest_cancel.py     # 取消/收尾专项 24 断言（HTTP / --inprocess）
│   └── run_selftest.sh        # Compose 一键自测（依次跑两套自测）
└── docs/
    ├── selftest-http-output.txt     # 最终一次 HTTP 自测完整原始输出（52/52）
    ├── selftest-cancel-output.txt   # 取消/收尾专项 HTTP 自测原始输出（24/24）
    └── sample-aging-result.json     # 场景③完整结构化结果样本
```

主要接口：

- `GET /health` — 健康检查；
- `GET /docs` — Swagger UI（设参入口）；`GET /openapi.json` — OpenAPI 3.1 描述；
- `GET /` — 可视化控制台；
- `GET /api/config/defaults` — 默认参数；
- `POST /api/drills` — 创建并后台运行演练（201，返回 `drill_id`）；
- `GET /api/drills` — 实例列表；
- `GET /api/drills/{id}` — 完整 `DrillResult`：恢复指标、计数、`mac_table`、`events`、`probes`；
- `POST /api/drills/{id}/cancel` — 取消演练（幂等）。返回保留 `drill_id`/`cancel_requested`/`status`，
  新增 `accepted`：首次受理为 `true`，对已受理或已终态（completed/cancelled/failed）演练的重复
  取消为 `false` 且不改动定稿结果；未知 ID 仍返回 `404`。

`DrillResult` 关键字段：`recovered`、`message`、`recovery_seconds_from_switch`、
`recovery_seconds_from_first_probe`、`recovery_probe_seq`、`first_reply_at_s`、
`switch_actual_at_s`、`lost_probes_before_recovery`、`probes_unanswered_after_switch`、
`probes_after_switch`、`garp_sent`/`garp_delivered`/`garp_lost`/`garp_quota`，
以及每条探测的 `switch_path` 与每条事件的时间戳/级别/详情，可逐条审计。

---

## 5. 待补项与已知边界

1. **Docker Compose 未在本沙箱实跑**：环境无 Docker、无 root、user namespace 被禁。
   已用与 `Dockerfile` 的 `CMD` 完全相同的 uvicorn 命令、相同固定依赖版本完成等价实跑验证
   （含 52 条原断言 + 24 条取消专项断言 + UDP socket 泄漏核对）；`docker-compose.yml` 与
   `Dockerfile` 已做 YAML/指令语法核对，新自测脚本位于会被 COPY 进镜像的 `scripts/` 下。
   待有 Docker 的环境执行 `docker compose up --build` 与 `./scripts/run_selftest.sh` 做最终容器内验收。
2. **模型是逻辑仿真而非真实网络**：帧经本机 UDP 隧道传递，无真实网卡/线缆、无链路时延抖动、
   无重复/乱序/随机丢包；目前只确定性模拟“首份 GARP 丢失”一种丢包。RTT 亚毫秒不代表现网。
   可扩展 `frame_delay_ms`、随机丢包/乱序与多链路拓扑。
3. **切换不触发端口 down 清表/TCN**：本演练刻意让旧表项保留至 GARP 迁移或老化，以观测老化恢复；
   真实交换机在端口 down 或收到拓扑变更通知时可能立即刷除 MAC 表，实测现网时需把这一行为纳入假设。
4. **协议为合成帧**：探测使用手工构造的标准 Ethernet/IPv4/ICMP 字节与自定义 `GVPN` 载荷，
   不是系统 `ping`；ARP 仅实现 GARP 与网关 ARP 应答，未实现完整 ARP 队列/重试。
5. **运维面较简**：结果存于单进程内存（重启丢失）、无鉴权/多用户、无 WebSocket 实时推送
   （控制台用 0.4s 轮询）、未提供 pcap 导出；多演练并发因临时 UDP 端口互不冲突，
   但注册表与任务仍在同一事件循环内。
6. **浏览器渲染未人工点击验证**：Swagger UI 资源已本地化且 JS 通过语法解析、资源路由返回 200，
   但未在真实浏览器中执行渲染；建议首次在目标环境打开 `/docs` 与 `/` 做一次人工确认。
7. **测试资产**：当前验收以 `scripts/selftest.py`（52 条）与 `scripts/selftest_cancel.py`
   （24 条）两套可重复端到端回归脚本为准，均支持 HTTP 与 `--inprocess`；尚未补充 `pytest`
   单元测试与 CI 工作流。后续可把 `--inprocess` 接入 CI，并增加帧校验和、老化边界、
   取消时序竞争等纯单元用例（取消的时序竞争目前由脚本里的多轮/并行压力覆盖）。

---

## 6. 复现实验的最短路径

```bash
# 有 Docker：
docker compose up --build -d
./scripts/run_selftest.sh          # 期望：52/52 原断言 + 24/24 取消专项，全部 ✅

# 无 Docker（本仓库已验证）：
pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
python3 scripts/selftest.py                 # 期望：4 场景 52/52 PASS
python3 scripts/selftest_cancel.py          # 期望：取消专项 24/24 PASS
# 也可不启服务，进程内直接跑引擎：
python3 scripts/selftest_cancel.py --inprocess
```

取消流程的 `/docs` 手工核对：先 `POST /api/drills` 复制返回的 `drill_id`，再
`POST /api/drills/{id}/cancel`，随后多次 `GET /api/drills/{id}` 比对 `mac_table[].age_s`、
`events` 与各计数器——终态后每次结果应完全一致；对同一 ID 再调一次 cancel，应得 `accepted=false`。

人工演示建议顺序：根页面预设 ① → 观察 `mac_moved` 与 0.3s 恢复；预设 ② → 观察
`garp_lost_before_switch`、#6 丢失与 0.7s 恢复；预设 ③ → 观察 `mac_aged → flood_unknown →
mac_learned(p2) → recovery` 的约 2s 老化恢复；预设 ④ → 观察“尚未恢复”。
