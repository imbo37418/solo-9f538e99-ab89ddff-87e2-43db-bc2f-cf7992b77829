"""FastAPI 请求/响应数据模型。

``DrillConfig`` 的字段就是 Swagger（/docs）中 "Try it out" 可设置的演练参数。
四个题目点名的参数为：

* ``probe_start_s`` / ``probe_interval_s`` / ``probe_stop_s`` —— 探测时刻；
* ``switch_at_s`` —— 虚拟网关换机（旧机→新机）时刻；
* ``aging_s`` —— 交换机 MAC 表项老化时间；
* ``garp_max`` —— 新机无偿 ARP 通告发包上限（丢失也占额度）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field, model_validator


class DrillConfig(BaseModel):
    # ---- 探测节奏（相对演练启动 t=0 的秒数，真实墙钟驱动） ----
    probe_start_s: float = Field(
        default=0.3, gt=0, le=300,
        title="探测开始时刻(秒)",
        description="探测客户端开始发送 ICMP 样例帧的时刻，相对演练启动 t=0。",
        json_schema_extra={"example": 0.3},
    )
    probe_interval_s: float = Field(
        default=0.4, gt=0, le=60,
        title="探测间隔(秒)",
        description="相邻两次探测帧的发送间隔。",
        json_schema_extra={"example": 0.4},
    )
    probe_stop_s: float = Field(
        default=12.0, gt=0, le=600,
        title="探测停止时刻(秒)",
        description="在该时刻（含）之前按固定网格发送探测；演练在其后再留 1 秒收包宽限。",
        json_schema_extra={"example": 12.0},
    )

    # ---- 换机时刻 ----
    switch_at_s: float = Field(
        default=4.0, ge=0, le=600,
        title="切换时刻(秒)",
        description="旧路由器停止转发、新路由器接管虚拟 MAC/IP 的时刻。"
                    "恢复时长以该时刻（实际执行时刻）为起点计量；"
                    "只有该时刻之后发出的探测计入恢复判定。",
        json_schema_extra={"example": 4.0},
    )

    # ---- 交换机老化 ----
    aging_s: float = Field(
        default=5.0, gt=0, le=300,
        title="MAC表项老化时间(秒)",
        description="交换机 MAC 学习表项在多少秒内未被源 MAC 帧刷新即老化删除。"
                    "表项存在但指向已静默旧机端口时，单播仍只会送往旧端口；"
                    "老化后未知单播才会泛洪到新机。",
        json_schema_extra={"example": 5.0},
    )

    # ---- 无偿 ARP 额度与丢失模拟 ----
    garp_max: int = Field(
        default=3, ge=0, le=20,
        title="无偿ARP发包上限(份)",
        description="新机在切换后最多实际发出的无偿 ARP 通告份数（额度）。"
                    "被模拟链路丢弃的通告同样计入实发数并占用额度。0 表示不发通告。",
        json_schema_extra={"example": 3},
    )
    garp_interval_s: float = Field(
        default=0.5, gt=0, le=30,
        title="无偿ARP间隔(秒)",
        description="相邻两份无偿 ARP 通告之间的间隔。",
        json_schema_extra={"example": 0.5},
    )
    garp_start_offset_s: float = Field(
        default=0.0, ge=0, le=30,
        title="首份通告延迟(秒)",
        description="切换时刻之后延迟多久发出第一份无偿 ARP，默认 0（切换即发）。",
        json_schema_extra={"example": 0.0},
    )
    lose_first_garp: bool = Field(
        default=False,
        title="模拟首份通告丢失",
        description="为 true 时，新机发出的第一份无偿 ARP 在到达交换机之前被丢弃；"
                    "该份仍计入 garp_sent 实发数与 garp_lost 丢失数，并消耗一个额度。",
        json_schema_extra={"example": False},
    )

    @model_validator(mode="after")
    def _validate_schedule(self) -> "DrillConfig":
        if self.probe_stop_s < self.probe_start_s:
            raise ValueError("probe_stop_s 必须不早于 probe_start_s")
        # 计算探测网格，保证切换之后至少有一个探测点（否则无法按题意测量）
        t = self.probe_start_s
        has_post_switch_probe = False
        while t <= self.probe_stop_s + 1e-9:
            if t >= self.switch_at_s - 1e-9:
                has_post_switch_probe = True
            t += self.probe_interval_s
        if not has_post_switch_probe:
            raise ValueError(
                "切换时刻之后必须至少安排一个探测点：请增大 probe_stop_s、"
                "减小 switch_at_s 或减小 probe_interval_s"
            )
        return self


class DrillAccepted(BaseModel):
    drill_id: str = Field(description="演练实例 ID，用于轮询结果")
    status: str = Field(description="初始状态，通常为 running")
    result_url: str = Field(description="结果与事件日志的查询路径")
    docs_url: str = "/docs"


class ProbeRecordOut(BaseModel):
    seq: int
    sent_at_s: float = Field(description="发送时刻（相对演练启动，秒）")
    post_switch: bool = Field(description="是否为切换后发出的探测（恢复判定口径）")
    switch_path: Optional[str] = Field(
        default=None,
        description="交换机转发决策，如 forward:p1_old / flood_unknown_unicast / flood_broadcast",
    )
    reply_at_s: Optional[float] = Field(default=None, description="主机收到匹配应答的时刻（秒）")
    answered: bool


class EventOut(BaseModel):
    t_s: float
    level: str
    event: str
    detail: dict[str, Any] = Field(default_factory=dict)


class MacEntryOut(BaseModel):
    mac: str
    port_id: str
    port_label: str
    age_s: float
    learn_count: int


class DrillResult(BaseModel):
    drill_id: str
    status: str = Field(description="running / completed / failed / cancelled")
    config: DrillConfig
    created_at: str
    finished_at: Optional[str] = None
    elapsed_s: Optional[float] = None

    # ---- 恢复度量（核心结论） ----
    recovered: bool = Field(description="切换后是否收到首个实收应答")
    message: str
    switch_actual_at_s: Optional[float] = Field(default=None, description="切换实际执行时刻")
    first_post_switch_probe_at_s: Optional[float]
    first_reply_at_s: Optional[float] = Field(description="首个实收应答到达主机的时刻")
    recovery_probe_seq: Optional[int]
    recovery_seconds_from_switch: Optional[float] = Field(
        default=None,
        description="恢复时长 = 首个实收应答时刻 - 切换实际时刻；始终无应答为 null（尚未恢复）",
    )
    recovery_seconds_from_first_probe: Optional[float] = Field(
        default=None, description="参考口径：首个应答时刻 - 切换后首条探测发送时刻"
    )

    # ---- 丢失/实发计数 ----
    probes_total: int
    probes_after_switch: int
    probes_answered_after_switch: int
    lost_probes_before_recovery: int = Field(
        description="恢复瞬间之前，切换后已发但未收到应答的探测数；未恢复时等于全部未应答探测数"
    )
    probes_unanswered_after_switch: int = Field(
        description="演练结束时切换后仍无匹配应答的探测总数"
    )
    garp_quota: int
    garp_sent: int = Field(description="新机无偿 ARP 实际发出份数（含在链路中丢失的）")
    garp_delivered: int = Field(description="实际到达交换机并被学习处理的份数")
    garp_lost: int = Field(description="模拟在到达交换机前丢失的份数")

    # ---- 可核对明细 ----
    mac_table: list[MacEntryOut] = Field(default_factory=list)
    events: list[EventOut] = Field(default_factory=list)
    probes: list[ProbeRecordOut] = Field(default_factory=list)
