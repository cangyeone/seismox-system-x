"""Durable, deduplicated local-model reports; API clients only submit/read."""

import asyncio
import hashlib
import json
import time
import logging
from .analysis import analyze
from .schemas import AnalysisInput
from .db import now
from .config import settings
from .runtime_settings import refresh
from .task_queue import DurableQueue
from .presentation_store import cached, save

REPORT_QUESTION = "分析当前目录的质量、震级分布与地震活动性变化。"
REPORT_DAYS = {1, 7, 30, 3650}
REPORT_SOURCES = {"all", "USGS", "CENC", "SeismicX", "manual"}


def report_key(days, source):
    refresh()
    profile = [
        days,
        source,
        settings.llm_base_url,
        settings.llm_model,
        settings.llm_context_tokens,
        settings.llm_output_tokens,
    ]
    return "report-v1:" + hashlib.sha256(json.dumps(profile).encode()).hexdigest()


class CatalogReports:
    def __init__(self):
        self.queue = DurableQueue("reports", maxsize=3)
        self.last_start = -60.0
        self.worker = None

    def start(self):
        self.worker = asyncio.create_task(self.run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    def get(self, days, source, prepare=False):
        if days not in REPORT_DAYS or source not in REPORT_SOURCES:
            raise ValueError("请选择有效的目录时间窗和来源")
        key = report_key(days, source)
        entry = cached(key)
        if self.queue.pending(key):
            return (
                entry
                if entry and entry.get("status") == "building"
                else {"status": "queued", "message": "已排队，等待本地模型生成目录报告"}
            )
        if entry and entry.get("retry_at", 0) > time.time():
            return entry
        if not prepare:
            return {"status": "idle"}
        try:
            self.queue.put_nowait((key, days, source))
        except asyncio.QueueFull:
            return {"status": "deferred", "message": "本地模型任务较多，稍后重试"}
        return {"status": "queued", "message": "已排队，等待本地模型生成目录报告"}

    async def run(self):
        while True:
            key, days, source = await self.queue.get()
            try:
                if report_key(days, source) != key:
                    continue
                await asyncio.sleep(max(0, 30 - (time.monotonic() - self.last_start)))
                save(
                    key,
                    {
                        "status": "building",
                        "message": "本地小模型分析中，与震相检测协调计算资源",
                    },
                )
                self.last_start = time.monotonic()
                report = await analyze(
                    AnalysisInput(
                        days=days,
                        source=source,
                        use_llm=True,
                        provider="local",
                        question=REPORT_QUESTION,
                    )
                )
                save(
                    key,
                    {
                        "status": "ready",
                        "generated_at": now(),
                        "report": report,
                        "retry_at": time.time() + 300,
                    },
                )
            except asyncio.CancelledError:
                self.queue.release()
                raise
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Local catalog report failed: %s", type(exc).__name__
                )
                save(
                    key,
                    {
                        "status": "failed",
                        "message": "本地模型暂不可用，请稍后重试；目录统计仍可查看",
                        "retry_at": time.time() + 30,
                    },
                )
            finally:
                self.queue.task_done()
