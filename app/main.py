"""FastAPI 应用：虚拟网关换机断时长演练台。

启动（容器内）::

    uvicorn app.main:app --host 0.0.0.0 --port 8000

启动后：

* http://localhost:8000/docs  —— Swagger，可直接设置探测/切换时刻、老化时间、
  无偿 ARP 上限、首份丢失开关并发起演练；
* http://localhost:8000/     —— 内置控制台（同构表单 + 实时事件/计数）；
* http://localhost:8000/api/drills/{id} —— 轮询完整结果与事件流。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .dashboard import INDEX_HTML
from .engine import DrillEngine
from .models import DrillAccepted, DrillConfig, DrillResult

STATIC_DIR = Path(__file__).resolve().parent / "static"

API_DESCRIPTION = """
## 单 VLAN 虚拟网关换机断时长演练

本机用 **UDP 数据报承载完整样例以太网帧**，模拟：

* 探测主机 → 交换机 P0；旧/新两台路由器分别接交换机 P1/P2；
* 旧机与新机**共用虚拟 MAC** `02:00:00:00:00:01` 与虚拟 IP `192.168.10.1`；
* 演练开始时旧机已在线，交换机通过旧机基线无偿 ARP **真实学到 `VMAC → P1`**；
* 到达 `switch_at_s` 时旧机停止转发、新机接管；
* 交换机只按**实收帧源 MAC** 学习；未知单播（表项缺失/老化）向其余端口**泛洪**；
* 新机在 `garp_max` 额度内补发无偿 ARP；`lose_first_garp=true` 时首份通告
  在到达交换机前被丢弃，**丢失也占额度**；
* 恢复时长只以**切换后发出的探测**为准，按主机收到的**首个匹配应答**计算
  （`recovery_seconds_from_switch = 首个应答时刻 - 实际切换时刻`）；
* 演练结束仍无应答则 `recovered=false`，结论为“**尚未恢复**”。

### 使用方式

1. 在 `/docs` 打开 `POST /api/drills`，填写参数（或用默认值）后 **Execute**；
2. 复制返回的 `drill_id`，轮询 `GET /api/drills/{drill_id}`（或打开根页面看实时面板）；
3. 结果中包含恢复耗时、恢复探测序号、恢复前丢失探测数、GARP 实发/到达/丢失数，
   以及完整事件流与每条探测的交换机路径，可逐项核对。

自测脚本：`scripts/selftest.py`（覆盖正常换机、首份通告丢失、额度用尽后老化、始终无应答）。
"""

app = FastAPI(
    title="虚拟网关换机断时长演练台",
    version=__version__,
    description=API_DESCRIPTION,
    terms_of_service="本地演练工具，仅使用 127.0.0.1 UDP 与合成以太网帧，不接触真实网络设备。",
    # /docs 改为本地托管 Swagger UI 资源（app/static/swagger），离线环境也可打开
    docs_url=None,
    redoc_url=None,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# 内存注册表：演练实例随进程存活；单次演练结束后 UDP 端点即关闭
DRILLS: dict[str, DrillEngine] = {}


@app.get("/docs", include_in_schema=False)
def custom_swagger_ui() -> HTMLResponse:
    return get_swagger_ui_html(
        openapi_url="/openapi.json",
        title="虚拟网关换机断时长演练台 · /docs",
        swagger_js_url="/static/swagger/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger/swagger-ui.css",
        swagger_favicon_url="/static/swagger/favicon-32x32.png",
    )


@app.get("/health", tags=["meta"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "vgw-switch-drill", "version": __version__}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def console_page() -> HTMLResponse:
    return HTMLResponse(INDEX_HTML)


@app.get(
    "/api/config/defaults",
    response_model=DrillConfig,
    tags=["config"],
    summary="获取默认演练参数（与 /docs 表单默认值一致）",
)
def default_config() -> DrillConfig:
    return DrillConfig()


@app.post(
    "/api/drills",
    response_model=DrillAccepted,
    tags=["drill"],
    summary="发起一次换机演练（参数在请求体中设置）",
    status_code=201,
)
async def create_drill(cfg: DrillConfig) -> DrillAccepted:
    """创建并后台运行一次演练；立即返回 drill_id，用 GET 轮询结果。"""
    engine = DrillEngine(cfg)
    DRILLS[engine.drill_id] = engine
    engine.run_task = asyncio.create_task(engine.run())
    return DrillAccepted(
        drill_id=engine.drill_id,
        status=engine.status,
        result_url=f"/api/drills/{engine.drill_id}",
    )


@app.get(
    "/api/drills",
    tags=["drill"],
    summary="列出本进程内的演练实例",
)
def list_drills() -> list[dict[str, object]]:
    return [
        {
            "drill_id": engine.drill_id,
            "status": engine.status,
            "recovered": engine.recovered,
            "message": engine._build_message(),
            "created_at": engine.created_at,
            "switch_at_s": engine.cfg.switch_at_s,
            "aging_s": engine.cfg.aging_s,
            "garp_max": engine.cfg.garp_max,
            "lose_first_garp": engine.cfg.lose_first_garp,
        }
        for engine in sorted(DRILLS.values(), key=lambda e: e.created_at, reverse=True)
    ]


@app.get(
    "/api/drills/{drill_id}",
    response_model=DrillResult,
    tags=["drill"],
    summary="查询演练结果、计数与完整事件流",
)
def get_drill(drill_id: str) -> DrillResult:
    engine = DRILLS.get(drill_id)
    if engine is None:
        raise HTTPException(status_code=404, detail=f"未知演练 ID: {drill_id}")
    return engine.to_result()


@app.post(
    "/api/drills/{drill_id}/cancel",
    tags=["drill"],
    summary="取消正在运行的演练",
)
async def cancel_drill(drill_id: str) -> dict[str, object]:
    engine = DRILLS.get(drill_id)
    if engine is None:
        raise HTTPException(status_code=404, detail=f"未知演练 ID: {drill_id}")
    # 幂等：首次受理返回 accepted=true；已取消/已终态的重复取消返回 false，且不改动定稿结果
    accepted = engine.request_cancel()
    # 给收尾一个很短的等待，使“创建后立即取消”也能尽快在响应/下次查询呈现终态
    if engine.run_task is not None and not engine.run_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(engine.run_task), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        except Exception:
            # 引擎内部已记录 engine_error；这里只负责返回当前状态
            pass
    return {
        "drill_id": drill_id,
        "cancel_requested": True,
        "accepted": accepted,
        "status": engine.status,
    }
