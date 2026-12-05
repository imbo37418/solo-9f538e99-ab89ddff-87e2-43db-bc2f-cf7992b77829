#!/usr/bin/env python3
"""虚拟网关换机演练 —— 自测脚本（仅用 Python 标准库）。

覆盖题目要求的三类必测场景 + 一个“始终无应答”兜底场景：

1. normal  正常换机：首份无偿 ARP 即到达交换机，VMAC 立即迁到新机端口；
2. loss    首份通告丢失：首份 GARP 在到达交换机前被丢（占额度），第二份到达后恢复；
3. aging   额度用尽后的老化：garp_max=1 且首份丢失，额度耗尽；旧表项老化后
           未知单播泛洪到新机，由新机应答完成恢复；
4. never   始终无应答：garp_max=0 且老化时间很长，演练窗口内不恢复，
           结果必须明确报“尚未恢复”。

用法：
    python scripts/selftest.py                      # 对 http://127.0.0.1:8000 跑 HTTP 自测
    BASE_URL=http://host:8000 python scripts/selftest.py
    python scripts/selftest.py --inprocess         # 不依赖 HTTP，直接在进程内跑引擎
    python scripts/selftest.py --scenario aging     # 只跑某个场景
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
VIRTUAL_MAC = "02:00:00:00:00:01"

PASS = "PASS"
FAIL = "FAIL"


# --------------------------------------------------------------------------- #
# 场景定义：参数与断言
# --------------------------------------------------------------------------- #
def check_common(name: str, cfg: dict[str, Any], r: dict[str, Any]) -> list[tuple[bool, str, str]]:
    out: list[tuple[bool, str, str]] = []
    out.append((r.get("status") == "completed", "演练正常结束", f"status={r.get('status')}"))
    errs = [e for e in r.get("events", []) if e.get("event") == "engine_error"]
    out.append((not errs, "无引擎异常事件", json.dumps(errs[:1], ensure_ascii=False)))
    out.append((r.get("config", {}).get("switch_at_s") == cfg["switch_at_s"],
                "结果回显配置一致", f"switch_at_s={r.get('config', {}).get('switch_at_s')}"))
    return out


def find_events(r: dict[str, Any], event_name: str) -> list[dict[str, Any]]:
    return [e for e in r.get("events", []) if e.get("event") == event_name]


def vmac_events(r: dict[str, Any], event_name: str) -> list[dict[str, Any]]:
    return [
        e for e in find_events(r, event_name)
        if e.get("detail", {}).get("mac") == VIRTUAL_MAC
    ]


def probe(r: dict[str, Any], seq: int) -> dict[str, Any] | None:
    for p in r.get("probes", []):
        if p["seq"] == seq:
            return p
    return None


def checks_normal(cfg, r):
    c = check_common("normal", cfg, r)
    c += [
        (r["recovered"] is True, "正常换机后应恢复", f"recovered={r['recovered']}"),
        (r["recovery_probe_seq"] == 6, "恢复探测应为切换后首条探测 #6(t=2.3s)",
         f"seq={r['recovery_probe_seq']}"),
        (r["recovery_seconds_from_switch"] is not None
         and 0.15 <= r["recovery_seconds_from_switch"] <= 0.8,
         "恢复时长约 0.3s（首份 GARP 立即学习，下一个探测点到达）",
         f"recovery={r['recovery_seconds_from_switch']}s"),
        (abs((r["first_post_switch_probe_at_s"] or 0) - 2.3) < 0.15,
         "切换后首条探测时刻 ≈2.3s", f"t={r['first_post_switch_probe_at_s']}"),
        (r["garp_sent"] == 3 and r["garp_delivered"] == 3 and r["garp_lost"] == 0,
         "GARP 实发3/到达3/丢失0",
         f"sent={r['garp_sent']} delivered={r['garp_delivered']} lost={r['garp_lost']}"),
        (r["lost_probes_before_recovery"] == 0, "恢复前无丢失探测（#6 即首条切换后探测）",
         f"lost_before={r['lost_probes_before_recovery']}"),
        (r["probes_after_switch"] == 9, "切换后共 9 个探测点(2.3~5.5)",
         f"after={r['probes_after_switch']}"),
        (r["probes_unanswered_after_switch"] == 0, "演练结束时切换后探测全部有应答",
         f"unanswered={r['probes_unanswered_after_switch']}"),
    ]
    p6 = probe(r, 6)
    c.append((p6 is not None and p6["answered"] and p6["switch_path"] == "forward:p2_new",
              "#6 经交换机精确转发到新机 P2 并应答",
              f"path={p6['switch_path'] if p6 else None} answered={p6['answered'] if p6 else None}"))
    moved = [e for e in vmac_events(r, "mac_moved")
             if e["detail"].get("new_port_id") == "p2_new"]
    c.append((bool(moved), "事件流含 VMAC 从 P1 迁移到 P2 的 mac_moved",
              json.dumps(moved[-1]["detail"] if moved else {}, ensure_ascii=False)))
    c.append((bool(find_events(r, "recovery_detected")), "存在 recovery_detected 事件", ""))
    return c


def checks_loss(cfg, r):
    c = check_common("loss", cfg, r)
    c += [
        (r["recovered"] is True, "首份丢失、第二份到达后应恢复", f"recovered={r['recovered']}"),
        (r["recovery_probe_seq"] == 7, "恢复探测应为 #7(t=2.7s，第二份 GARP 于2.5s 到达)",
         f"seq={r['recovery_probe_seq']}"),
        (r["recovery_seconds_from_switch"] is not None
         and 0.5 <= r["recovery_seconds_from_switch"] <= 1.2,
         "恢复时长约 0.7s（等待第二份 GARP + 下一个探测点）",
         f"recovery={r['recovery_seconds_from_switch']}s"),
        (r["garp_sent"] == 2 and r["garp_lost"] == 1 and r["garp_delivered"] == 1,
         "GARP 实发2（含丢失1）/到达1，丢失占额度",
         f"sent={r['garp_sent']} lost={r['garp_lost']} delivered={r['garp_delivered']}"),
        (r["lost_probes_before_recovery"] == 1, "恢复前恰有 1 个丢失探测 #6(2.3s 仍走旧 P1)",
         f"lost_before={r['lost_probes_before_recovery']}"),
        (r["probes_unanswered_after_switch"] == 1, "结束时仅 #6 无应答",
         f"unanswered={r['probes_unanswered_after_switch']}"),
        (bool(find_events(r, "garp_lost_before_switch")),
         "事件流含首份 GARP 链路丢失事件",
         json.dumps(find_events(r, "garp_lost_before_switch")[:1], ensure_ascii=False)),
    ]
    p6, p7 = probe(r, 6), probe(r, 7)
    c.append((p6 is not None and not p6["answered"] and p6["switch_path"] == "forward:p1_old",
              "#6 仍按旧表项转发到已静默的 P1，无应答（丢失）",
              f"path={p6['switch_path'] if p6 else None} answered={p6['answered'] if p6 else None}"))
    c.append((p7 is not None and p7["answered"] and p7["switch_path"] == "forward:p2_new",
              "#7 经更新后的表项转发到 P2 新机并应答",
              f"path={p7['switch_path'] if p7 else None} answered={p7['answered'] if p7 else None}"))
    moved = [e for e in vmac_events(r, "mac_moved")
             if e["detail"].get("new_port_id") == "p2_new"]
    c.append((bool(moved), "第二份 GARP 触发 VMAC P1→P2 迁移",
              json.dumps(moved[-1]["detail"] if moved else {}, ensure_ascii=False)))
    return c


def checks_aging(cfg, r):
    c = check_common("aging", cfg, r)
    aged = vmac_events(r, "mac_aged") + vmac_events(r, "mac_aged_on_lookup")
    relearn_p2 = [e for e in vmac_events(r, "mac_learned")
                  if e["detail"].get("port_id") == "p2_new"]
    flood = [
        e for e in find_events(r, "switch_flood_unknown")
        if e.get("detail", {}).get("dst_mac") == VIRTUAL_MAC
    ]
    c += [
        (r["recovered"] is True, "额度用尽且无 GARP 成功时，老化+泛洪后仍应恢复",
         f"recovered={r['recovered']}"),
        (r["recovery_probe_seq"] == 12, "恢复探测应为 #12(t=3.5s，老化后首个网格探测)",
         f"seq={r['recovery_probe_seq']}"),
        (r["recovery_seconds_from_switch"] is not None
         and 1.7 <= r["recovery_seconds_from_switch"] <= 2.8,
         "恢复时长≈老化时间(2s)量级：切换1.5s + 旧表项约3.4s老化 + 探测网格",
         f"recovery={r['recovery_seconds_from_switch']}s"),
        (r["garp_sent"] == 1 and r["garp_lost"] == 1 and r["garp_delivered"] == 0,
         "唯一一份 GARP 丢失、额度(1)用尽、零到达",
         f"sent={r['garp_sent']} lost={r['garp_lost']} delivered={r['garp_delivered']} quota={r['garp_quota']}"),
        (r["lost_probes_before_recovery"] == 6,
         "恢复前 #6~#11 共 6 个探测被送往旧 P1 而丢失",
         f"lost_before={r['lost_probes_before_recovery']}"),
        (r["probes_unanswered_after_switch"] == 6, "结束时恰有这 6 个探测无应答",
         f"unanswered={r['probes_unanswered_after_switch']}"),
        (bool(aged), "事件流含 VMAC 表项老化事件（reaper 或查表老化）",
         json.dumps(aged[-1]["detail"] if aged else {}, ensure_ascii=False)),
        (bool(flood), "事件流含 VMAC 未知单播泛洪事件",
         json.dumps(flood[-1]["detail"] if flood else {}, ensure_ascii=False)),
        (bool(relearn_p2), "泛洪探测得到新机应答后，交换机在 P2 重新学到 VMAC",
         json.dumps(relearn_p2[-1]["detail"] if relearn_p2 else {}, ensure_ascii=False)),
    ]
    p11, p12 = probe(r, 11), probe(r, 12)
    c.append((p11 is not None and not p11["answered"] and p11["switch_path"] == "forward:p1_old",
              "#11(t=3.2s) 老化前仍转发旧 P1，丢失",
              f"path={p11['switch_path'] if p11 else None} answered={p11['answered'] if p11 else None}"))
    c.append((p12 is not None and p12["answered"]
              and p12["switch_path"] == "flood_unknown_unicast",
              "#12(t=3.5s) 表项已老化，走未知单播泛洪到达新机并拿到应答",
              f"path={p12['switch_path'] if p12 else None} answered={p12['answered'] if p12 else None}"))
    return c


def checks_never(cfg, r):
    c = check_common("never", cfg, r)
    post = [p for p in r.get("probes", []) if p["post_switch"]]
    c += [
        (r["recovered"] is False, "无通告且老化未到：必须判定未恢复", f"recovered={r['recovered']}"),
        (r["recovery_seconds_from_switch"] is None and r["recovery_probe_seq"] is None
         and r["first_reply_at_s"] is None,
         "恢复时长/序号/首个应答时刻均为 null",
         f"recovery={r['recovery_seconds_from_switch']} seq={r['recovery_probe_seq']}"),
        ("尚未恢复" in r.get("message", ""), "结论报文明确包含“尚未恢复”", r.get("message", "")),
        (r["garp_sent"] == 0, "garp_max=0 时不发任何通告", f"sent={r['garp_sent']}"),
        (r["probes_after_switch"] == 8 and len(post) == 8, "切换后共 8 个探测",
         f"after={r['probes_after_switch']} probes_len={len(post)}"),
        (r["probes_unanswered_after_switch"] == 8
         and r["lost_probes_before_recovery"] == 8,
         "8 个切换后探测全部丢失并计入丢失数",
         f"unanswered={r['probes_unanswered_after_switch']} lost={r['lost_probes_before_recovery']}"),
        (all((not p["answered"]) and p["switch_path"] == "forward:p1_old" for p in post),
         "所有切换后探测均被送往旧 P1 且无应答",
         "; ".join(f"#{p['seq']}:{p['switch_path']}" for p in post)),
        (not find_events(r, "recovery_detected"), "不应出现 recovery_detected 事件", ""),
    ]
    return c


SCENARIOS: list[dict[str, Any]] = [
    {
        "key": "normal",
        "title": "场景① 正常换机（首份 GARP 正常到达）",
        "cfg": {
            "probe_start_s": 0.3, "probe_interval_s": 0.4, "probe_stop_s": 5.6,
            "switch_at_s": 2.0, "aging_s": 6.0,
            "garp_max": 3, "garp_interval_s": 0.5, "garp_start_offset_s": 0.0,
            "lose_first_garp": False,
        },
        "check": checks_normal,
        "duration_hint_s": 6.6,
    },
    {
        "key": "loss",
        "title": "场景② 首份通告丢失（丢帧占额度，第二份成功）",
        "cfg": {
            "probe_start_s": 0.3, "probe_interval_s": 0.4, "probe_stop_s": 5.6,
            "switch_at_s": 2.0, "aging_s": 6.0,
            "garp_max": 2, "garp_interval_s": 0.5, "garp_start_offset_s": 0.0,
            "lose_first_garp": True,
        },
        "check": checks_loss,
        "duration_hint_s": 6.6,
    },
    {
        "key": "aging",
        "title": "场景③ 额度用尽后的老化（唯一 GARP 丢失，老化后泛洪恢复）",
        "cfg": {
            "probe_start_s": 0.2, "probe_interval_s": 0.3, "probe_stop_s": 7.4,
            "switch_at_s": 1.5, "aging_s": 2.0,
            "garp_max": 1, "garp_interval_s": 0.5, "garp_start_offset_s": 0.0,
            "lose_first_garp": True,
        },
        "check": checks_aging,
        "duration_hint_s": 8.4,
    },
    {
        "key": "never",
        "title": "场景④ 始终无应答（无 GARP、老化未到，报尚未恢复）",
        "cfg": {
            "probe_start_s": 0.2, "probe_interval_s": 0.25, "probe_stop_s": 3.0,
            "switch_at_s": 1.0, "aging_s": 60.0,
            "garp_max": 0, "garp_interval_s": 0.5, "garp_start_offset_s": 0.0,
            "lose_first_garp": False,
        },
        "check": checks_never,
        "duration_hint_s": 4.0,
    },
]


# --------------------------------------------------------------------------- #
# HTTP 执行器
# --------------------------------------------------------------------------- #
def http_json(method: str, url: str, payload: dict | None = None, timeout: float = 10.0):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
        return resp.status, (json.loads(body) if body else None)


def wait_http(base: str, drill_id: str, deadline_s: float = 120.0) -> dict[str, Any]:
    deadline = time.monotonic() + deadline_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            _, r = http_json("GET", f"{base}/api/drills/{drill_id}", timeout=5)
            last = r
            if r.get("status") in ("completed", "failed", "cancelled"):
                return r
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"    ...轮询异常重试: {exc}")
        time.sleep(0.25)
    raise TimeoutError(f"演练 {drill_id} 在 {deadline_s}s 内未结束，最后状态={last.get('status')}")


def run_http(base: str, only: str | None) -> list[tuple[str, bool, list[tuple[bool, str, str]]]]:
    # 先核对 /docs 与健康检查
    print("== 服务可达性 ==")
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
            health = json.loads(resp.read().decode())
            print(f"  GET /health -> {resp.status} {health}")
            assert health.get("status") == "ok"
        with urllib.request.urlopen(f"{base}/docs", timeout=5) as resp:
            docs_html = resp.read().decode("utf-8", errors="replace")
            print(f"  GET /docs  -> {resp.status} bytes={len(docs_html)} "
                  f"swagger_ui={'swagger-ui' in docs_html.lower()}")
            assert resp.status == 200 and "swagger" in docs_html.lower()
        _, spec = http_json("GET", f"{base}/openapi.json")
        paths = spec.get("paths", {})
        assert "/api/drills" in paths and "/api/drills/{drill_id}" in paths
        print("  GET /openapi.json 包含 /api/drills 与 /api/drills/{drill_id} ✓")
    except Exception as exc:
        print(f"[FATAL] 无法访问 {base}：{type(exc).__name__}: {exc}")
        print("        请先启动服务：docker compose up --build  或  "
              "uvicorn app.main:app --host 0.0.0.0 --port 8000")
        raise SystemExit(2)

    results = []
    for sc in SCENARIOS:
        if only and sc["key"] != only:
            continue
        print(f"\n== {sc['title']} ==")
        print(f"  配置: {json.dumps(sc['cfg'], ensure_ascii=False)}")
        t0 = time.monotonic()
        status, accepted = http_json("POST", f"{base}/api/drills", sc["cfg"], timeout=15)
        assert status == 201, f"POST 失败 status={status} body={accepted}"
        drill_id = accepted["drill_id"]
        print(f"  已创建 drill_id={drill_id}，等待演练结束（约 {sc['duration_hint_s']}s）...")
        r = wait_http(base, drill_id)
        wall = time.monotonic() - t0
        print(f"  结束 status={r['status']} 墙钟={wall:.1f}s "
              f"恢复={r['recovered']} 恢复耗时={r['recovery_seconds_from_switch']}s")
        checks = sc["check"](sc["cfg"], r)
        results.append((sc["key"], True, checks))
        for ok, desc, detail in checks:
            print(f"  [{PASS if ok else FAIL}] {desc}" + (f"  | {detail}" if (detail and not ok) else ""))
    return results


# --------------------------------------------------------------------------- #
# 进程内执行器（无需 HTTP/容器，便于开发期快速核对）
# --------------------------------------------------------------------------- #
def run_inprocess(only: str | None) -> list[tuple[str, bool, list[tuple[bool, str, str]]]]:
    sys.path.insert(0, str(REPO_ROOT))
    # 以 -I 风格隔离? 这里是用户主动运行的自测脚本，需要正常导入 app
    from app.engine import DrillEngine  # noqa: E402
    from app.models import DrillConfig  # noqa: E402

    results = []
    for sc in SCENARIOS:
        if only and sc["key"] != only:
            continue
        print(f"\n== {sc['title']} ==")
        print(f"  配置: {json.dumps(sc['cfg'], ensure_ascii=False)}")

        async def _one() -> dict[str, Any]:
            engine = DrillEngine(DrillConfig(**sc["cfg"]))
            await engine.run()
            return engine.to_result().model_dump()

        t0 = time.monotonic()
        r = asyncio.run(_one())
        print(f"  结束 status={r['status']} 墙钟={time.monotonic() - t0:.1f}s "
              f"恢复={r['recovered']} 恢复耗时={r['recovery_seconds_from_switch']}s")
        checks = sc["check"](sc["cfg"], r)
        results.append((sc["key"], True, checks))
        for ok, desc, detail in checks:
            print(f"  [{PASS if ok else FAIL}] {desc}" + (f"  | {detail}" if (detail and not ok) else ""))
    return results


# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="虚拟网关换机演练自测")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--inprocess", action="store_true", help="直接在进程内运行引擎，不走 HTTP")
    parser.add_argument("--scenario", choices=[s["key"] for s in SCENARIOS], help="只运行指定场景")
    args = parser.parse_args()

    print("=" * 78)
    print("虚拟网关换机断时长演练 · 自测")
    print(f"模式: {'inprocess' if args.inprocess else 'HTTP ' + args.base_url}")
    print("=" * 78)

    if args.inprocess:
        results = run_inprocess(args.scenario)
    else:
        results = run_http(args.base_url.rstrip("/"), args.scenario)

    total = sum(len(chks) for _, _, chks in results)
    failed = [(key, desc, detail) for key, _, chks in results for ok, desc, detail in chks if not ok]
    print("\n" + "=" * 78)
    print(f"汇总: 场景 {len(results)} 个，断言 {total} 条，通过 {total - len(failed)} 条，失败 {len(failed)} 条")
    if failed:
        for key, desc, detail in failed:
            print(f"  [FAIL][{key}] {desc} | {detail}")
        print("自测结果: ❌ 未通过")
        return 1
    print("自测结果: ✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
