"""Durable, deduplicated activity reports; API clients only submit/read."""

import asyncio
import hashlib
import json
import time
import logging
from .analysis import ACTIVITY_MODEL, analyze
from .deepseek import credential
from .schemas import AnalysisInput
from .db import STORAGE_ERRORS, now
from .config import settings
from .runtime_settings import refresh
from .task_queue import DurableQueue
from .presentation_store import cached, save
from .event_literature import EventLiterature

REPORT_QUESTION = "分析当前目录的质量、震级分布与地震活动性变化。"
REPORT_DAYS = {1, 7, 30, 3650}
REPORT_SOURCES = {"all", "USGS", "CENC", "SeismicX", "manual"}


def report_provider():
    return "activity" if credential() else "local"


def report_key(days, source):
    refresh()
    provider = report_provider()
    profile = [
        days,
        source,
        provider,
        None if provider == "activity" else settings.llm_base_url,
        ACTIVITY_MODEL if provider == "activity" else settings.llm_model,
        settings.llm_context_tokens,
        settings.llm_output_tokens,
        settings.activity_llm_output_tokens,
        settings.literature_base_url,
    ]
    return "report-v7:" + hashlib.sha256(json.dumps(profile).encode()).hexdigest()


class CatalogReports:
    def __init__(self):
        self.queue = DurableQueue("reports", maxsize=3)
        self.last_start = -60.0
        self.worker = None
        self.literature = EventLiterature()

    def start(self):
        self.worker = asyncio.create_task(self.run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        await self.literature.close()

    async def persist(self, operation, *args):
        while True:
            try:
                return await asyncio.to_thread(operation, *args)
            except STORAGE_ERRORS:
                await asyncio.sleep(2)

    def get(self, days, source, prepare=False):
        if days not in REPORT_DAYS or source not in REPORT_SOURCES:
            raise ValueError("请选择有效的目录时间窗和来源")
        key = report_key(days, source)
        label = "DeepSeek" if report_provider() == "activity" else "本地模型"
        queued = {
            "status": "queued",
            "message": f"已排队，等待 {label} 生成智能解读报告",
        }
        entry = cached(key)
        if self.queue.pending(key):
            return entry if entry and entry.get("status") == "building" else queued
        if entry and entry.get("retry_at", 0) > time.time():
            return entry
        if not prepare:
            return {"status": "idle"}
        try:
            self.queue.put_nowait((key, days, source))
        except asyncio.QueueFull:
            return {"status": "deferred", "message": "报告任务较多，稍后重试"}
        return queued

    async def run(self):
        while True:
            try:
                key, days, source = await self.queue.get()
            except STORAGE_ERRORS:
                await asyncio.sleep(2)
                continue
            try:
                if await asyncio.to_thread(report_key, days, source) != key:
                    continue
                provider = report_provider()
                label = "DeepSeek" if provider == "activity" else "本地模型"
                await asyncio.sleep(max(0, 30 - (time.monotonic() - self.last_start)))
                await self.persist(
                    save,
                    key,
                    {
                        "status": "building",
                        "message": f"{label} 正在生成智能解读报告",
                    },
                )
                self.last_start = time.monotonic()
                report = await analyze(
                    AnalysisInput(
                        days=days,
                        source=source,
                        use_llm=True,
                        provider=provider,
                        question=REPORT_QUESTION,
                    ),
                    self.literature,
                    report=True,
                )
                await self.persist(
                    save,
                    key,
                    {
                        "status": "ready",
                        "generated_at": now(),
                        "report": report,
                        "retry_at": time.time() + 300,
                    },
                )
            except asyncio.CancelledError:
                await asyncio.to_thread(self.queue.release)
                raise
            except STORAGE_ERRORS:
                await self.persist(self.queue.release)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Catalog report generation failed: %s", type(exc).__name__
                )
                await self.persist(
                    save,
                    key,
                    {
                        "status": "failed",
                        "message": "报告暂时无法生成，请稍后重试。目录统计可继续查看。",
                        "retry_at": time.time() + 30,
                    },
                )
            finally:
                await self.persist(self.queue.task_done)
