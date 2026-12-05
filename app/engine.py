"""单 VLAN 虚拟网关换机演练引擎。

拓扑（全部端点都在本机 127.0.0.1，UDP 载荷为完整以太网帧）::

    探测主机 H (02:10:00:00:00:0a, 192.168.10.10)
        │  UDP 隧道（原始 Ethernet 帧）
        ▼
    交换机 S  端口 P0(host) / P1(old) / P2(new)，各自一个临时 UDP 端口
        │            │                    │
        ▼            ▼                    ▼
      主机侧      旧路由器 R_old        新路由器 R_new
                 （初始active）         （切换后active）
                 二者共用虚拟 MAC 02:00:00:00:00:01 与 VIP 192.168.10.1

规则严格按题意：
* 交换机只按**实收帧**的源 MAC 学习端口；
* 已知单播按 MAC 表精确转发；未知单播（含老化删除后）向除入端口外所有端口泛洪；
* 广播/组播同样泛洪；
* MAC 表项按 ``aging_s`` 懒检查 + 周期扫描老化；
* 切换时刻旧机停止应答（静默），交换机不会因为旧机静默而主动清表；
* 新机在额度内发送无偿 ARP；首份可被模拟在到达交换机前丢弃，丢帧仍占额度；
* 恢复口径：只统计切换后发出的探测，以主机收到的**首个匹配应答**计时；
* 全程无应答则 ``recovered=False``，结论为“尚未恢复”。
"""

from __future__ import annotations

import asyncio
import socket
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import frames as F
from .models import DrillConfig, DrillResult, MacEntryOut, ProbeRecordOut, EventOut

# ---- 演练固定身份（单 VLAN、单虚拟网关） ----
VIRTUAL_MAC = "02:00:00:00:00:01"
VIRTUAL_IP = "192.168.10.1"
HOST_MAC = "02:10:00:00:00:0a"
HOST_IP = "192.168.10.10"

VMAC_BYTES = F.str_mac(VIRTUAL_MAC)

# 交换机三个端口 ID 与中文标签
P_HOST = "p0_host"
P_OLD = "p1_old"
P_NEW = "p2_new"
SWITCH_PORTS = (P_HOST, P_OLD, P_NEW)
PORT_LABEL = {
    P_HOST: "P0-主机侧",
    P_OLD: "P1-旧机侧",
    P_NEW: "P2-新机侧",
}


# --------------------------------------------------------------------------- #
# UDP 端点：一个端点 = 一个“网卡/端口”的 UDP 隧道收尾
# --------------------------------------------------------------------------- #
class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, endpoint: "UdpEndpoint") -> None:
        self._endpoint = endpoint

    def connection_made(self, transport: asyncio.BaseTransport) -> None:  # type: ignore[override]
        self._endpoint.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        # 所有处理都是同步、无阻塞的（拼帧/查表/立即 sendto），直接在事件循环中完成
        try:
            self._endpoint.on_data(data, addr)
        except Exception as exc:  # 单个帧处理异常不能拖垮整个演练
            self._endpoint.on_error(exc)

    def error_received(self, exc: Exception) -> None:  # pragma: no cover - 防御
        self._endpoint.on_error(exc)


class UdpEndpoint:
    """绑定 127.0.0.1 临时端口的 UDP 端点，收发的都是原始以太网帧字节。"""

    def __init__(self, name: str, on_data: Callable[[bytes, tuple[str, int]], None]) -> None:
        self.name = name
        self.on_data = on_data
        self.on_error: Callable[[Exception], None] = lambda exc: None
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.addr: Optional[tuple[str, int]] = None

    async def start(self, loop: asyncio.AbstractEventLoop) -> None:
        transport, _protocol = await loop.create_datagram_endpoint(
            lambda: _UdpProtocol(self),
            local_addr=("127.0.0.1", 0),
            family=socket.AF_INET,
        )
        self.transport = transport  # type: ignore[assignment]
        sock = transport.get_extra_info("socket")
        self.addr = sock.getsockname()  # type: ignore[return-value]

    def send(self, data: bytes, target: tuple[str, int]) -> None:
        if self.transport is None:
            return
        self.transport.sendto(data, target)

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None


# --------------------------------------------------------------------------- #
# 内部记录
# --------------------------------------------------------------------------- #
@dataclass
class MacEntry:
    port: str
    last_seen_mono: float
    learn_count: int = 1


@dataclass
class ProbeRecord:
    seq: int
    sent_mono: float
    sent_t: float
    post_switch: bool
    path: Optional[str] = None
    reply_mono: Optional[float] = None
    reply_t: Optional[float] = None


class DrillEngine:
    """一次演练实例的完整状态与时间线。"""

    def __init__(self, cfg: DrillConfig, drill_id: Optional[str] = None) -> None:
        self.cfg = cfg
        self.drill_id = drill_id or uuid.uuid4().hex[:12]

        # 时间基准：所有对外时间戳都是相对 t0 的秒数（真实 monotonic 墙钟）
        self.t0_mono = time.monotonic()
        self.created_at = datetime.now(timezone.utc).isoformat()

        self.status = "running"
        self.finished_at: Optional[str] = None
        self.finish_mono: Optional[float] = None
        self.run_task: Optional[asyncio.Task] = None

        # 事件流水（供 GET 结果与控制台展示）
        self.events: list[dict[str, Any]] = []

        # 交换机 MAC 学习表：MAC 字节 -> 表项
        self.mac_table: dict[bytes, MacEntry] = {}

        # 探测记录
        self.probes: dict[int, ProbeRecord] = {}
        self._next_seq = 0

        # 无偿 ARP 计数：sent=新机实发（含丢失），delivered=到达交换机，lost=链路丢弃
        self.garp_sent = 0
        self.garp_delivered = 0
        self.garp_lost = 0
        self._first_garp_drop_used = False

        # 角色状态
        self.old_active = True
        self.new_active = False
        self._host_arp_mac: Optional[str] = None

        # 切换/恢复锚点（相对 t0 秒）
        self.switch_mono: Optional[float] = None
        self.switch_t: Optional[float] = None
        self.first_post_probe_mono: Optional[float] = None
        self.first_post_probe_t: Optional[float] = None

        self.recovered = False
        self.recovery_mono: Optional[float] = None
        self.recovery_t: Optional[float] = None
        self.recovery_seq: Optional[int] = None
        self.lost_before_recovery = 0

        # 任务/端点生命周期
        self._closing = False
        self._tasks: list[asyncio.Task] = []
        self._endpoints: list[UdpEndpoint] = []
        self.host_ep: Optional[UdpEndpoint] = None
        self.old_ep: Optional[UdpEndpoint] = None
        self.new_ep: Optional[UdpEndpoint] = None
        self.sw_ports: dict[str, UdpEndpoint] = {}

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def rel_t(self, mono: Optional[float] = None) -> float:
        return (mono if mono is not None else time.monotonic()) - self.t0_mono

    def log(self, event: str, level: str = "info", **detail: Any) -> dict[str, Any]:
        entry = {"t_s": round(self.rel_t(), 4), "level": level, "event": event, "detail": detail}
        self.events.append(entry)
        if len(self.events) > 3000:  # 保护内存
            del self.events[: len(self.events) - 3000]
        return entry

    async def sleep_until_rel(self, target_t: float) -> None:
        """睡到 t0 之后 target_t 秒的绝对时刻（避免任务调度漂移累积）。"""
        delay = self.t0_mono + target_t - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        try:
            await self._setup_network()
            self._emit_started()

            # t≈0：旧机先发一份基线无偿 ARP，让交换机通过“实收源 MAC”
            # 真实地学到 VMAC -> P1（而不是直接写死表项）。
            await asyncio.sleep(0.02)
            self._emit_baseline_garp()

            self._tasks = [
                asyncio.create_task(self._aging_reaper(), name="aging-reaper"),
                asyncio.create_task(self._switch_schedule(), name="switch-schedule"),
                asyncio.create_task(self._probe_schedule(), name="probe-schedule"),
            ]

            # 演练窗口 = 探测停止时刻 + 1 秒收包宽限
            end_s = self.cfg.probe_stop_s + 1.0
            await self.sleep_until_rel(end_s)
            await self._finish()
        except asyncio.CancelledError:
            await self._cleanup()
            self.status = "cancelled"
            self.finished_at = datetime.now(timezone.utc).isoformat()
            self.finish_mono = time.monotonic()
            self.log("drill_cancelled", level="warning")
            raise
        except Exception as exc:  # 引擎异常要在结果里可见，而不是让任务静默死掉
            self.status = "failed"
            self.finished_at = datetime.now(timezone.utc).isoformat()
            self.finish_mono = time.monotonic()
            self.log("engine_error", level="error", error_type=type(exc).__name__, error=str(exc))
            await self._cleanup()

    async def _setup_network(self) -> None:
        loop = asyncio.get_running_loop()

        self.host_ep = UdpEndpoint("host", self._on_host_datagram)
        self.old_ep = UdpEndpoint("old", self._on_old_datagram)
        self.new_ep = UdpEndpoint("new", self._on_new_datagram)
        self.sw_ports = {
            p: UdpEndpoint(f"switch-{p}", lambda data, addr, port=p: self._on_switch_datagram(port, data))
            for p in SWITCH_PORTS
        }

        for ep in [self.host_ep, self.old_ep, self.new_ep, *self.sw_ports.values()]:
            await ep.start(loop)
            ep.on_error = lambda exc, name=ep.name: self.log(
                "udp_endpoint_error", level="warning", endpoint=name, error=str(exc)
            )
            self._endpoints.append(ep)

    def _emit_started(self) -> None:
        self.log(
            "drill_started",
            config=self.cfg.model_dump(),
            identities={
                "virtual_mac": VIRTUAL_MAC,
                "virtual_ip": VIRTUAL_IP,
                "host_mac": HOST_MAC,
                "host_ip": HOST_IP,
            },
            udp_endpoints={
                "host": f"127.0.0.1:{self.host_ep.addr[1]}",  # type: ignore[union-attr]
                "old": f"127.0.0.1:{self.old_ep.addr[1]}",  # type: ignore[union-attr]
                "new": f"127.0.0.1:{self.new_ep.addr[1]}",  # type: ignore[union-attr]
                **{p: f"127.0.0.1:{self.sw_ports[p].addr[1]}" for p in SWITCH_PORTS},  # type: ignore[index]
            },
            transport="本机 UDP 数据报承载完整 Ethernet II 帧字节；每个端口为独立临时 UDP 端点",
        )

    async def _finish(self) -> None:
        if self.status != "running":
            return
        self._closing = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._cleanup()

        self.status = "completed"
        self.finished_at = datetime.now(timezone.utc).isoformat()
        self.finish_mono = time.monotonic()
        summary = self._counters()
        self.log(
            "drill_completed",
            recovered=self.recovered,
            recovery_seconds_from_switch=self._recovery_seconds(),
            **summary,
            message=self._build_message(),
        )

    async def _cleanup(self) -> None:
        self._closing = True
        for ep in self._endpoints:
            ep.close()
        self._endpoints.clear()

    def request_cancel(self) -> None:
        """供 API 取消：取消主 run 任务，run 内捕获 CancelledError 并清理。"""
        if self.run_task is not None and not self.run_task.done():
            self.run_task.cancel()

    # ------------------------------------------------------------------ #
    # 发送路径
    # ------------------------------------------------------------------ #
    def _sw_addr(self, port: str) -> tuple[str, int]:
        return self.sw_ports[port].addr  # type: ignore[return-value]

    def _peer_addr(self, port: str) -> tuple[str, int]:
        if port == P_HOST:
            return self.host_ep.addr  # type: ignore[return-value]
        if port == P_OLD:
            return self.old_ep.addr  # type: ignore[return-value]
        return self.new_ep.addr  # type: ignore[return-value]

    def _emit_baseline_garp(self) -> None:
        """旧机在 t≈0 发出的基线无偿 ARP（不属于新机额度）。"""
        frame = F.build_garp_frame(VIRTUAL_MAC, VIRTUAL_IP)
        self.old_ep.send(frame, self._sw_addr(P_OLD))  # type: ignore[union-attr]
        self.log(
            "baseline_garp_sent",
            by="old",
            frame_len=len(frame),
            note="旧机初始在线，先发一份无偿 ARP 让交换机学到 VMAC->P1",
        )

    def _send_new_garp(self, index: int) -> None:
        """新机发出第 index 份无偿 ARP。

        实发计数在“调用发送”时立即 +1 —— 即使随后被模拟链路丢弃，
        也按题意计入实发数并占用额度。
        """
        self.garp_sent += 1
        frame = F.build_garp_frame(VIRTUAL_MAC, VIRTUAL_IP)
        self.log(
            "garp_emitted",
            index=index,
            sent_total=self.garp_sent,
            quota=self.cfg.garp_max,
            frame_len=len(frame),
            by="new",
        )

        # 首份通告丢失模拟：在“到达交换机之前”丢弃（不调用对交换机的 UDP 发送）
        if self.cfg.lose_first_garp and index == 1 and not self._first_garp_drop_used:
            self._first_garp_drop_used = True
            self.garp_lost += 1
            self.log(
                "garp_lost_before_switch",
                level="warning",
                index=index,
                lost_total=self.garp_lost,
                sent_total=self.garp_sent,
                quota=self.cfg.garp_max,
                reason="模拟首份通告在到达交换机前丢失；丢帧同样计入实发数并占用额度",
            )
            return

        self.new_ep.send(frame, self._sw_addr(P_NEW))  # type: ignore[union-attr]

    # ------------------------------------------------------------------ #
    # 时间线任务
    # ------------------------------------------------------------------ #
    async def _probe_schedule(self) -> None:
        k = 0
        while not self._closing:
            send_t = self.cfg.probe_start_s + k * self.cfg.probe_interval_s
            if send_t > self.cfg.probe_stop_s + 1e-9:
                break
            await self.sleep_until_rel(send_t)
            if self._closing:
                return

            self._next_seq += 1
            seq = self._next_seq
            now_mono = time.monotonic()
            post_switch = (
                self.switch_mono is not None and now_mono >= self.switch_mono - 1e-9
            )
            rec = ProbeRecord(
                seq=seq,
                sent_mono=now_mono,
                sent_t=self.rel_t(now_mono),
                post_switch=post_switch,
            )
            self.probes[seq] = rec
            if post_switch and self.first_post_probe_mono is None:
                self.first_post_probe_mono = now_mono
                self.first_post_probe_t = rec.sent_t

            frame = F.build_probe_frame(
                HOST_MAC, VIRTUAL_MAC, HOST_IP, VIRTUAL_IP, seq, now_mono
            )
            self.host_ep.send(frame, self._sw_addr(P_HOST))  # type: ignore[union-attr]
            self.log(
                "probe_sent",
                seq=seq,
                at_s=round(rec.sent_t, 4),
                post_switch=post_switch,
                frame_len=len(frame),
                dst_mac=VIRTUAL_MAC,
                dst_ip=VIRTUAL_IP,
            )
            k += 1

    async def _switch_schedule(self) -> None:
        await self.sleep_until_rel(self.cfg.switch_at_s)
        if self._closing:
            return

        # ---- 切换动作：旧机静默、新机接管；记录实际切换时刻 ----
        self.old_active = False
        self.new_active = True
        self.switch_mono = time.monotonic()
        self.switch_t = self.rel_t(self.switch_mono)
        self.log(
            "switchover",
            level="warning",
            configured_at_s=self.cfg.switch_at_s,
            actual_at_s=round(self.switch_t, 4),
            old_role="旧路由器停止转发（对收到的帧不再应答）",
            new_role="新路由器以同一虚拟 MAC/IP 接管",
            note="交换机不会因旧机静默而清表：VMAC 仍指向 P1，直到新机 GARP 重新学习或表项老化",
        )

        # ---- 新机在额度内补发无偿 ARP：offset 之后按 interval 排列 ----
        for index in range(1, self.cfg.garp_max + 1):
            if self._closing:
                return
            if index == 1:
                if self.cfg.garp_start_offset_s > 0:
                    await asyncio.sleep(self.cfg.garp_start_offset_s)
            else:
                await asyncio.sleep(self.cfg.garp_interval_s)
            if self._closing:
                return
            self._send_new_garp(index)

    async def _aging_reaper(self) -> None:
        # 扫描粒度取老化时间的 1/20，并限制在 20ms~200ms，保证秒级配置下事件及时
        interval = max(0.02, min(0.2, self.cfg.aging_s / 20.0))
        while not self._closing:
            await asyncio.sleep(interval)
            now_mono = time.monotonic()
            for mac, entry in list(self.mac_table.items()):
                age = now_mono - entry.last_seen_mono
                if age > self.cfg.aging_s:
                    self.mac_table.pop(mac, None)
                    self.log(
                        "mac_aged",
                        mac=F.mac_str(mac),
                        port_id=entry.port,
                        port_label=PORT_LABEL[entry.port],
                        age_s=round(age, 4),
                        aging_s=self.cfg.aging_s,
                        is_virtual_mac=mac == VMAC_BYTES,
                        effect="表项已删除；后续发往该 MAC 的单播将按未知单播泛洪",
                    )

    # ------------------------------------------------------------------ #
    # 交换机收帧处理（核心学习/转发逻辑）
    # ------------------------------------------------------------------ #
    def _on_switch_datagram(self, ingress: str, data: bytes) -> None:
        try:
            frame = F.parse_ethernet(data)
        except ValueError as exc:
            self.log("switch_bad_frame", level="warning", ingress=ingress, error=str(exc))
            return

        src_mac = frame.src_mac
        dst_mac = frame.dst_mac
        src_text = F.mac_str(src_mac)

        # 1) 按实收帧源 MAC 学习端口（任何 ethertype 都学）
        self._learn_source(ingress, src_mac, src_text, frame.ethertype)

        # 2) 统计从 P2 到达的新机无偿 ARP（基线旧 GARP 不计入新机额度结果）
        arp_info = None
        if frame.ethertype == F.ETH_P_ARP:
            arp_info = F.parse_arp(frame.payload)
            if (
                arp_info is not None
                and arp_info.opcode == F.ARP_OP_REQUEST
                and arp_info.sender_ip == F.str_ip(VIRTUAL_IP)
                and arp_info.target_ip == F.str_ip(VIRTUAL_IP)
            ):
                if ingress == P_NEW:
                    self.garp_delivered += 1
                    self.log(
                        "garp_delivered_to_switch",
                        delivered_total=self.garp_delivered,
                        ingress=ingress,
                        src_mac=src_text,
                        note="交换机已按源 MAC 处理该通告（学习/迁移见 mac_learned/mac_moved）",
                    )
                elif ingress == P_OLD:
                    self.log("baseline_garp_received_on_switch", ingress=ingress, src_mac=src_text)

        # 3) 转发决策
        path = self._forward(ingress, frame, dst_mac)

        # 4) 把交换机决策回注到对应探测记录，便于结果核对路径
        if frame.ethertype == F.ETH_P_IP:
            ip_info = F.parse_ipv4(frame.payload)
            if (
                ip_info is not None
                and ip_info.proto == 1
                and ip_info.icmp is not None
                and ip_info.icmp.icmp_type == F.ICMP_ECHO_REQUEST
                and ip_info.dst == F.str_ip(VIRTUAL_IP)
            ):
                rec = self.probes.get(ip_info.icmp.seq)
                if rec is not None:
                    rec.path = path

    def _learn_source(self, ingress: str, src_mac: bytes, src_text: str, ethertype: int) -> None:
        now_mono = time.monotonic()
        entry = self.mac_table.get(src_mac)
        if entry is None:
            self.mac_table[src_mac] = MacEntry(port=ingress, last_seen_mono=now_mono)
            self.log(
                "mac_learned",
                mac=src_text,
                port_id=ingress,
                port_label=PORT_LABEL[ingress],
                ethertype=f"0x{ethertype:04x}",
                is_virtual_mac=src_mac == VMAC_BYTES,
            )
            return

        if entry.port != ingress:
            old_port = entry.port
            age = now_mono - entry.last_seen_mono
            entry.port = ingress
            entry.last_seen_mono = now_mono
            entry.learn_count += 1
            self.log(
                "mac_moved",
                level="warning" if src_mac == VMAC_BYTES else "info",
                mac=src_text,
                old_port_id=old_port,
                old_port_label=PORT_LABEL[old_port],
                new_port_id=ingress,
                new_port_label=PORT_LABEL[ingress],
                age_before_move_s=round(age, 4),
                learn_count=entry.learn_count,
                is_virtual_mac=src_mac == VMAC_BYTES,
            )
        else:
            # 同端口重复源帧：刷新老化计时器（不逐条打日志，避免噪声）
            entry.last_seen_mono = now_mono
            entry.learn_count += 1

    def _forward(self, ingress: str, frame: F.EthernetFrame, dst_mac: bytes) -> str:
        """返回本次转发路径的可读描述，同时实际发出 UDP 帧。"""
        dst_text = F.mac_str(dst_mac)

        # 广播/组播：泛洪到除入端口外的所有端口
        if frame.is_broadcast:
            egress = [p for p in SWITCH_PORTS if p != ingress]
            raw = self._frame_bytes(frame)
            for port in egress:
                self.sw_ports[port].send(raw, self._peer_addr(port))
            self.log(
                "switch_flood_broadcast",
                dst_mac=dst_text,
                ingress=ingress,
                egress_ports=egress,
            )
            return "flood_broadcast"

        # 已知单播查找（附带老化判定）
        entry = self.mac_table.get(dst_mac)
        if entry is not None and time.monotonic() - entry.last_seen_mono > self.cfg.aging_s:
            self.mac_table.pop(dst_mac, None)
            self.log(
                "mac_aged_on_lookup",
                mac=dst_text,
                port_id=entry.port,
                age_s=round(time.monotonic() - entry.last_seen_mono, 4),
                aging_s=self.cfg.aging_s,
                is_virtual_mac=dst_mac == VMAC_BYTES,
            )
            entry = None

        if entry is None:
            # 未知单播：泛洪（除入端口）
            egress = [p for p in SWITCH_PORTS if p != ingress]
            raw = self._frame_bytes(frame)
            for port in egress:
                self.sw_ports[port].send(raw, self._peer_addr(port))
            self.log(
                "switch_flood_unknown",
                level="warning" if dst_mac == VMAC_BYTES else "info",
                dst_mac=dst_text,
                ingress=ingress,
                egress_ports=egress,
                reason="MAC 表无表项或表项已老化，未知单播泛洪",
                reaches_new=P_NEW in egress,
            )
            return "flood_unknown_unicast"

        # 已知单播：仅从学习端口转发
        out_port = entry.port
        if out_port == ingress:
            self.log(
                "switch_forward_skip_ingress",
                dst_mac=dst_text, ingress=ingress,
            )
            return f"drop_same_ingress:{out_port}"

        raw = self._frame_bytes(frame)
        self.sw_ports[out_port].send(raw, self._peer_addr(out_port))
        self.log(
            "switch_forward",
            dst_mac=dst_text,
            ingress=ingress,
            egress_port=out_port,
            egress_label=PORT_LABEL[out_port],
            mac_age_s=round(time.monotonic() - entry.last_seen_mono, 4),
        )
        return f"forward:{out_port}"

    @staticmethod
    def _frame_bytes(frame: F.EthernetFrame) -> bytes:
        """把解析后的帧重新序列化（与收到的字节等价；首部字段均原样保留）。"""
        return F.build_ethernet(frame.dst_mac, frame.src_mac, frame.ethertype, frame.payload)

    # ------------------------------------------------------------------ #
    # 主机收帧：应答匹配与恢复判定
    # ------------------------------------------------------------------ #
    def _on_host_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            frame = F.parse_ethernet(data)
        except ValueError:
            return

        if frame.ethertype == F.ETH_P_ARP:
            arp = F.parse_arp(frame.payload)
            if arp is not None and arp.sender_ip == F.str_ip(VIRTUAL_IP):
                mac_text = F.mac_str(arp.sender_mac)
                if self._host_arp_mac != mac_text:
                    self._host_arp_mac = mac_text
                    self.log(
                        "host_arp_learned",
                        ip=VIRTUAL_IP,
                        mac=mac_text,
                        opcode=arp.opcode,
                        note="主机从（无偿）ARP 获知虚拟网关 MAC；两机共用同一 VMAC",
                    )
            return

        if frame.ethertype != F.ETH_P_IP:
            return
        ip_info = F.parse_ipv4(frame.payload)
        if (
            ip_info is None
            or ip_info.proto != 1
            or ip_info.icmp is None
            or ip_info.icmp.icmp_type != F.ICMP_ECHO_REPLY
            or ip_info.src != F.str_ip(VIRTUAL_IP)
        ):
            return

        seq = ip_info.icmp.seq
        rec = self.probes.get(seq)
        if rec is None or rec.reply_mono is not None:
            return  # 非本演练探测或重复应答

        now_mono = time.monotonic()
        rec.reply_mono = now_mono
        rec.reply_t = self.rel_t(now_mono)
        rtt_ms = (now_mono - rec.sent_mono) * 1000.0
        self.log(
            "probe_reply_received",
            seq=seq,
            reply_at_s=round(rec.reply_t, 4),
            rtt_ms=round(rtt_ms, 3),
            post_switch=rec.post_switch,
            switch_path=rec.path,
        )

        # 恢复判定：只认切换后发出的探测，按首个实收应答计时
        if rec.post_switch and not self.recovered:
            self.recovered = True
            self.recovery_mono = now_mono
            self.recovery_t = rec.reply_t
            self.recovery_seq = seq
            # 恢复瞬间快照：此前已发、但此刻仍无应答的切换后探测 = “此前丢失的探测”
            self.lost_before_recovery = sum(
                1
                for r in self.probes.values()
                if r.post_switch and r.sent_mono < now_mono and r.reply_mono is None
            )
            self.log(
                "recovery_detected",
                level="success",
                recovery_seq=seq,
                first_reply_at_s=round(self.recovery_t, 4),
                switch_actual_at_s=round(self.switch_t or 0.0, 4),
                recovery_seconds_from_switch=round(self._recovery_seconds() or 0.0, 4),
                recovery_seconds_from_first_probe=round(
                    (self.recovery_t - self.first_post_probe_t)
                    if self.first_post_probe_t is not None else 0.0, 4
                ),
                lost_probes_before_recovery=self.lost_before_recovery,
                switch_path=rec.path,
                message="收到切换后首个匹配应答，虚拟网关业务恢复",
            )

    # ------------------------------------------------------------------ #
    # 路由器收帧：只有 active 角色才转发/应答
    # ------------------------------------------------------------------ #
    def _on_old_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self.old_active:
            # 切换后旧机已退出：UDP 端点仍在（模拟链路/设备仍在），但不再转发任何帧
            return
        self._router_handle("old", self.old_ep, P_OLD, data)  # type: ignore[arg-type]

    def _on_new_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self.new_active:
            # 切换前新机为备用，保持静默（不占虚拟 MAC 转发）
            return
        self._router_handle("new", self.new_ep, P_NEW, data)  # type: ignore[arg-type]

    def _router_handle(self, role: str, ep: UdpEndpoint, sw_port: str, data: bytes) -> None:
        try:
            frame = F.parse_ethernet(data)
        except ValueError:
            return

        # ARP：应答对 VIP 的 ARP 请求
        if frame.ethertype == F.ETH_P_ARP:
            arp = F.parse_arp(frame.payload)
            if (
                arp is not None
                and arp.opcode == F.ARP_OP_REQUEST
                and arp.target_ip == F.str_ip(VIRTUAL_IP)
            ):
                reply = F.build_arp_reply_frame(
                    VIRTUAL_MAC, VIRTUAL_IP, frame.src_mac, arp.sender_ip
                )
                ep.send(reply, self._sw_addr(sw_port))
                self.log(
                    "router_arp_reply", by=role,
                    from_mac=VIRTUAL_MAC, to_mac=F.mac_str(frame.src_mac),
                )
            return

        if frame.ethertype != F.ETH_P_IP:
            return
        ip_info = F.parse_ipv4(frame.payload)
        if (
            ip_info is None
            or ip_info.proto != 1
            or ip_info.icmp is None
            or ip_info.icmp.icmp_type != F.ICMP_ECHO_REQUEST
            or ip_info.dst != F.str_ip(VIRTUAL_IP)
        ):
            return

        icmp = ip_info.icmp
        reply_icmp = F.build_icmp_echo(
            F.ICMP_ECHO_REPLY, icmp.ident, icmp.seq, icmp.data
        )
        reply_ip = F.build_ipv4(
            ip_info.dst, ip_info.src, 1, reply_icmp, ident=icmp.ident
        )
        # 应答帧：目的 MAC = 探测方（主机）源 MAC；源 MAC = 共用虚拟 MAC
        reply_frame = F.build_ethernet(frame.src_mac, VMAC_BYTES, F.ETH_P_IP, reply_ip)
        ep.send(reply_frame, self._sw_addr(sw_port))
        self.log("router_echo_reply", by=role, seq=icmp.seq, frame_len=len(reply_frame))

    # ------------------------------------------------------------------ #
    # 统计与结果
    # ------------------------------------------------------------------ #
    def _counters(self) -> dict[str, int]:
        post = [r for r in self.probes.values() if r.post_switch]
        answered = sum(1 for r in post if r.reply_mono is not None)
        return {
            "probes_total": len(self.probes),
            "probes_after_switch": len(post),
            "probes_answered_after_switch": answered,
            "probes_unanswered_after_switch": len(post) - answered,
        }

    def _recovery_seconds(self) -> Optional[float]:
        if self.recovered and self.recovery_t is not None and self.switch_t is not None:
            return round(self.recovery_t - self.switch_t, 4)
        return None

    def _recovery_from_first_probe(self) -> Optional[float]:
        if (
            self.recovered
            and self.recovery_t is not None
            and self.first_post_probe_t is not None
        ):
            return round(self.recovery_t - self.first_post_probe_t, 4)
        return None

    def _build_message(self) -> str:
        if self.status == "failed":
            return "演练引擎异常终止，详见 events 中的 engine_error。"
        if self.status == "cancelled":
            return "演练已被手动取消。"
        if self.recovered:
            return (
                f"已恢复：切换后第 {self.recovery_seq} 号探测收到首个实收应答，"
                f"距切换 {self._recovery_seconds():.3f} 秒"
            )
        return "尚未恢复：演练窗口结束前，未收到任何切换后探测的匹配应答。"

    def to_result(self) -> DrillResult:
        counters = self._counters()
        if self.recovered:
            lost_before = self.lost_before_recovery
        else:
            # 未恢复时，切换后所有未应答探测都属于“此前丢失”的口径
            lost_before = counters["probes_unanswered_after_switch"]

        mac_out = [
            MacEntryOut(
                mac=F.mac_str(mac),
                port_id=entry.port,
                port_label=PORT_LABEL[entry.port],
                age_s=round(time.monotonic() - entry.last_seen_mono, 4),
                learn_count=entry.learn_count,
            )
            for mac, entry in sorted(
                self.mac_table.items(),
                key=lambda kv: (kv[0] != VMAC_BYTES, F.mac_str(kv[0])),
            )
        ]
        probe_out = [
            ProbeRecordOut(
                seq=r.seq,
                sent_at_s=round(r.sent_t, 4),
                post_switch=r.post_switch,
                switch_path=r.path,
                reply_at_s=round(r.reply_t, 4) if r.reply_t is not None else None,
                answered=r.reply_mono is not None,
            )
            for r in (self.probes[s] for s in sorted(self.probes))
        ]
        event_out = [EventOut(**e) for e in self.events]

        elapsed = None
        if self.finish_mono is not None:
            elapsed = round(self.finish_mono - self.t0_mono, 4)

        return DrillResult(
            drill_id=self.drill_id,
            status=self.status,
            config=self.cfg,
            created_at=self.created_at,
            finished_at=self.finished_at,
            elapsed_s=elapsed,
            recovered=self.recovered,
            message=self._build_message(),
            switch_actual_at_s=round(self.switch_t, 4) if self.switch_t is not None else None,
            first_post_switch_probe_at_s=(
                round(self.first_post_probe_t, 4)
                if self.first_post_probe_t is not None else None
            ),
            first_reply_at_s=round(self.recovery_t, 4) if self.recovery_t is not None else None,
            recovery_probe_seq=self.recovery_seq,
            recovery_seconds_from_switch=self._recovery_seconds(),
            recovery_seconds_from_first_probe=self._recovery_from_first_probe(),
            lost_probes_before_recovery=lost_before,
            garp_quota=self.cfg.garp_max,
            garp_sent=self.garp_sent,
            garp_delivered=self.garp_delivered,
            garp_lost=self.garp_lost,
            mac_table=mac_out,
            events=event_out,
            probes=probe_out,
            **counters,
        )
