"""Statistical and model analysis HTTP contracts."""
import asyncio

from ..db import STORAGE_ERRORS
from fastapi import APIRouter, HTTPException, Request
from ..config import settings
from ..schemas import AnalysisInput, ModelRelayInput

router = APIRouter()


@router.post("/api/analysis")
async def analysis(data: AnalysisInput, request: Request):
    if data.use_llm and not request.state.admin:
        raise HTTPException(401, "自定义模型分析需要后台登录；地图自动解读可公开查看")
    from ..analysis import analyze
    from ..runtime_settings import refresh

    await asyncio.to_thread(refresh)

    try:
        return await analyze(data)
    except ValueError:
        raise
    except STORAGE_ERRORS:
        raise
    except Exception as exc:
        raise HTTPException(502, "模型服务不可用；统计分析仍可使用。") from exc


@router.get("/api/analysis/report")
@router.post("/api/analysis/report")
def catalog_report(request: Request, days: int = 7, source: str = "all"):
    from ..catalog_reports import REPORT_DAYS, REPORT_SOURCES

    if days not in REPORT_DAYS or source not in REPORT_SOURCES:
        raise HTTPException(422, "请选择有效的目录时间窗和来源")
    return request.app.state.catalog_reports.get(days, source, request.method == "POST")


@router.post("/api/internal/llm")
async def relay_model(data: ModelRelayInput, request: Request):
    from ..analysis import complete

    if not settings.edge_enabled:
        raise HTTPException(503, "当前服务不是边缘模型处理端")
    if request.app.state.model_relay_busy >= 2:
        raise HTTPException(429, "模型转发任务已满")
    messages = [m.model_dump() for m in data.messages]
    bound = sum(len(m["content"].encode("utf-8")) + 32 for m in messages)
    output = min(data.output, settings.llm_output_tokens, 1400)
    if bound + output >= min(7900, settings.llm_context_tokens):
        raise HTTPException(422, "模型请求超过处理端预算")
    request.app.state.model_relay_busy += 1
    try:
        payload, model = await complete(messages, output, "local", allow_relay=False)
        return {"payload": payload, "model": model, "output_limit": output}
    except STORAGE_ERRORS:
        raise
    except Exception as exc:
        raise HTTPException(502, "本地模型暂不可用") from exc
    finally:
        request.app.state.model_relay_busy -= 1
