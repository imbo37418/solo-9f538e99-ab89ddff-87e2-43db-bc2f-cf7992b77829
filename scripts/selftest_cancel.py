#!/usr/bin/env python3
"""虚拟网关换机演练 —— 取消/收尾专项自测（仅用 Python 标准库）。

覆盖“演练收尾”相关缺陷的回归场景：

1. early      刚创建就取消（含建网窗口）：必须进入 cancelled，不残留 running、
              不残留定时任务与 UDP 端点；
2. pre_aging  老化前取消后重复查询：MAC 年龄、事件、实收应答均冻结在截止点，
              取消后不得再新增 mac_aged 等事件；
3. repeat     终态后重复取消：幂等（accepted=false），不改动已定稿结果；
4. normal     正常换机演练照常完成，且完成后 age_s 不随查询增长（保留原接口字段）。

用法：
    python scripts/selftest_cancel.py                      # 对 http://127.0.0.1:8000 跑 HTTP
    BASE_URL=http://host:8000 python scripts/selftest_cancel.py
    python scripts/selftest_cancel.py --inprocess         # 进程内直接跑引擎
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
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

PASS = "PASS"
FAIL = "FAIL"

# 取消受理后允许的在途帧收包宽限（与 engine.CANCEL_DRAIN_GRACE_S 保持一致，留足调度余量）
CANCEL_SETTLE_S = 1.5

# 一个完整但较短的标准演练配置（含切换点与老化时间）
BASE_CFG = {
    "probe_start_s": 0.3, "probe_interval_s": 0.4, "probe_stop_s": 12.0,
    "switch_at_s": 4.0, "aging_s": 5.0,
    "garp_max": 3, "garp_interval_s": 0.5, "garp_start_offset_s": 0.0,
    "lose_first_garp": False,
}


# --------------------------------------------------------------------------- #
# 断言工具
# --------------------------------------------------------------------------- #
def check(cond: bool, desc: str, detail: str = "") -> tuple[bool, str, str]:
    return (bool(cond), desc, detail if not cond else "")


def mac_ages(r: dict[str, Any]) -> list[tuple[str, float]]:
    return [(m["mac"], round(m["age_s"], 4)) for m in r.get("mac_table", [])]


def event_names(r: dict[str, Any]) -> list[str]:
    return [e["event"] for e in r.get("events", [])]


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


def wait_terminal(base: str, drill_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        _, last = http_json("GET", f"{base}/api/drills/{drill_id}")
        if last.get("status") in ("completed", "failed", "cancelled"):
            return last
        time.sleep(0.03)
    return last


def run_http(base: str) -> list[tuple[bool, str, str]]:
    results: list[tuple[bool, str, str]] = []

    # 0) 服务可达
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=5) as resp:
            assert resp.status == 200
    except Exception as exc:  # noqa: BLE001
        return [check(False, "服务可达 /health", f"{type(exc).__name__}: {exc}")]
    results.append(check(True, "服务可达 /health"))

    # 1) 刚创建就取消（多轮覆盖建网窗口）
    print("\n== 场景① 刚创建就取消（10 轮，覆盖建网窗口）==")
    stuck = 0
    for i in range(10):
        _, acc = http_json("POST", f"{base}/api/drills", BASE_CFG)
        did = acc["drill_id"]
        time.sleep(0.001 * (i % 4))
        _, cresp = http_json("POST", f"{base}/api/drills/{did}/cancel")
        r = wait_terminal(base, did)
        if r["status"] != "cancelled":
            stuck += 1
        results.append(check(
            r["status"] == "cancelled",
            f"轮{i} 立即取消后进入 cancelled（响应 status={cresp.get('status')}）",
            f"实际 status={r['status']}",
        ))
    results.append(check(stuck == 0, "无任何一轮卡在 running", f"卡住 {stuck}/10"))

    # 2) 老化前取消，重复查询须冻结
    print("== 场景② 老化前取消后重复查询，结果冻结 ==")
    _, acc = http_json("POST", f"{base}/api/drills", BASE_CFG)
    did = acc["drill_id"]
    time.sleep(1.0)  # 已建网、基线 GARP 已学习，远未到 5s 老化
    _, cresp = http_json("POST", f"{base}/api/drills/{did}/cancel")
    r1 = wait_terminal(base, did)
    n1, ages1, names1 = len(r1["events"]), mac_ages(r1), event_names(r1)
    results.append(check(r1["status"] == "cancelled", "取消后进入 cancelled",
                         r1["status"]))
    results.append(check(cresp.get("accepted") is True, "首次取消 accepted=true",
                         json.dumps(cresp, ensure_ascii=False)))
    # 跨过原定老化时刻（aging_s=5）也不应再变化
    time.sleep(max(CANCEL_SETTLE_S, 2.0))
    _, r2 = http_json("GET", f"{base}/api/drills/{did}")
    results.append(check(len(r2["events"]) == n1, "取消后事件总数不再增长",
                         f"{n1} -> {len(r2['events'])}"))
    results.append(check(mac_ages(r2) == ages1, "MAC 年龄冻结在截止点（不随查询增长）",
                         f"{ages1} -> {mac_ages(r2)}"))
    # 终态后不应出现任何新的老化事件：直接比较事件名序列
    results.append(check(event_names(r2) == names1,
                         "取消后无新增 mac_aged / 其它事件",
                         f"新增: {event_names(r2)[len(names1):]}"))

    # 3) 重复取消幂等
    print("== 场景③ 终态后重复取消，幂等且不改结果 ==")
    _, c2 = http_json("POST", f"{base}/api/drills/{did}/cancel")
    _, r3 = http_json("GET", f"{base}/api/drills/{did}")
    results.append(check(c2.get("accepted") is False, "重复取消 accepted=false",
                         json.dumps(c2, ensure_ascii=False)))
    results.append(check(c2.get("cancel_requested") is True and c2.get("status") == "cancelled",
                         "保留 cancel_requested/status 原字段", json.dumps(c2, ensure_ascii=False)))
    results.append(check(r3["status"] == r2["status"] and len(r3["events"]) == len(r2["events"])
                         and mac_ages(r3) == mac_ages(r2),
                         "重复取消不改动已定稿结果", ""))

    # 4) 正常换机照常完成，完成后 age_s 不随查询增长
    print("== 场景④ 正常换机演练照常完成且结果冻结 ==")
    normal_cfg = dict(BASE_CFG, probe_start_s=0.2, probe_interval_s=0.25,
                      probe_stop_s=2.0, switch_at_s=1.0, aging_s=60.0, garp_max=0)
    _, acc = http_json("POST", f"{base}/api/drills", normal_cfg)
    r1 = wait_terminal(base, acc["drill_id"], timeout=8.0)
    ages1 = mac_ages(r1)
    results.append(check(r1["status"] == "completed", "正常演练完成 status=completed",
                         r1["status"]))
    # 原接口字段都还在
    required = ["drill_id", "status", "recovered", "message", "mac_table", "events",
                "probes", "garp_sent", "garp_delivered", "garp_lost", "garp_quota",
                "probes_total", "probes_after_switch", "probes_unanswered_after_switch"]
    missing = [k for k in required if k not in r1]
    results.append(check(not missing, "原接口字段全部保留", f"缺失: {missing}"))
    time.sleep(1.0)
    _, r2 = http_json("GET", f"{base}/api/drills/{acc['drill_id']}")
    results.append(check(mac_ages(r2) == ages1, "完成后 age_s 不随查询增长",
                         f"{ages1} -> {mac_ages(r2)}"))
    results.append(check(len(r2["events"]) == len(r1["events"]),
                         "完成后事件流冻结",
                         f"{len(r1['events'])} -> {len(r2['events'])}"))

    return results


# --------------------------------------------------------------------------- #
# 进程内执行器
# --------------------------------------------------------------------------- #
def run_inprocess() -> list[tuple[bool, str, str]]:
    sys.path.insert(0, str(REPO_ROOT))
    from app.engine import DrillEngine  # noqa: E402
    from app.models import DrillConfig  # noqa: E402

    out: list[tuple[bool, str, str]] = []

    async def cancel_early():
        bad_status = 0
        orphan = 0
        for i in range(20):
            eng = DrillEngine(DrillConfig(**BASE_CFG))
            eng.run_task = asyncio.create_task(eng.run())
            await asyncio.sleep((i % 5) * 0.001)
            accepted = eng.request_cancel()
            if i == 0:
                out.append(check(accepted is True, "进程内首次取消返回 accepted=True", ""))
            try:
                await asyncio.wait_for(eng.run_task, timeout=5)
            except asyncio.CancelledError:
                pass
            if eng.status != "cancelled":
                bad_status += 1
            if eng._endpoints or any(not t.done() for t in eng._tasks):
                orphan += 1
        out.append(check(bad_status == 0, "20 轮立即取消全部进入 cancelled",
                         f"异常 {bad_status} 轮"))
        out.append(check(orphan == 0, "取消后无残留 UDP 端点/定时任务",
                         f"残留 {orphan} 轮"))

    async def cancel_freeze():
        eng = DrillEngine(DrillConfig(**BASE_CFG))
        eng.run_task = asyncio.create_task(eng.run())
        await asyncio.sleep(1.0)
        accepted = eng.request_cancel()
        try:
            await asyncio.wait_for(eng.run_task, timeout=5)
        except asyncio.CancelledError:
            pass
        r1 = eng.to_result().model_dump()
        n1, ages1, names1 = len(r1["events"]), mac_ages(r1), event_names(r1)
        out.append(check(eng.status == "cancelled", "老化前取消进入 cancelled", eng.status))
        out.append(check(accepted is True, "首次取消 accepted=True", ""))
        await asyncio.sleep(2.0)  # 跨过老化点
        r2 = eng.to_result().model_dump()
        out.append(check(len(r2["events"]) == n1, "取消后事件数冻结",
                         f"{n1} -> {len(r2['events'])}"))
        out.append(check(mac_ages(r2) == ages1, "MAC 年龄冻结",
                         f"{ages1} -> {mac_ages(r2)}"))
        out.append(check(event_names(r2) == names1, "取消后无新增事件",
                         f"新增 {event_names(r2)[len(names1):]}"))
        again = eng.request_cancel()
        r3 = eng.to_result().model_dump()
        out.append(check(again is False, "重复取消返回 accepted=False（幂等）", ""))
        out.append(check(len(r3["events"]) == n1 and mac_ages(r3) == ages1,
                         "重复取消不改动定稿结果", ""))

    async def normal_freeze():
        cfg = dict(BASE_CFG, probe_start_s=0.2, probe_interval_s=0.25,
                   probe_stop_s=2.0, switch_at_s=1.0, aging_s=60.0, garp_max=0)
        eng = DrillEngine(DrillConfig(**cfg))
        eng.run_task = asyncio.create_task(eng.run())
        await asyncio.wait_for(eng.run_task, timeout=8)
        r1 = eng.to_result().model_dump()
        ages1 = mac_ages(r1)
        out.append(check(r1["status"] == "completed", "正常演练完成", r1["status"]))
        await asyncio.sleep(1.0)
        r2 = eng.to_result().model_dump()
        out.append(check(mac_ages(r2) == ages1, "完成后 age_s 不随查询增长",
                         f"{ages1} -> {mac_ages(r2)}"))

    async def _all():
        await cancel_early()
        await cancel_freeze()
        await normal_freeze()

    asyncio.run(_all())
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="取消/收尾专项自测")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--inprocess", action="store_true", help="进程内直接跑引擎")
    args = parser.parse_args()

    print("=" * 78)
    print("虚拟网关换机断时长演练 · 取消/收尾专项自测")
    print("模式:", "inprocess" if args.inprocess else "HTTP " + args.base_url)
    print("=" * 78)

    checks = run_inprocess() if args.inprocess else run_http(args.base_url.rstrip("/"))
    failed = 0
    for ok, desc, detail in checks:
        if not ok:
            failed += 1
        print(f"  [{PASS if ok else FAIL}] {desc}" + (f"  | {detail}" if (detail and not ok) else ""))

    print("\n" + "=" * 78)
    print(f"汇总: 断言 {len(checks)} 条，通过 {len(checks) - failed} 条，失败 {failed} 条")
    if failed:
        print("自测结果: ❌ 未通过")
        return 1
    print("自测结果: ✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
