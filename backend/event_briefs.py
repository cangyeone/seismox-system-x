"""Event commentary queue and consumer; model dependencies load only in the consumer."""

import asyncio
import hashlib
import json
import time
import httpx
from .config import settings
from .db import STORAGE_ERRORS, connect, now
from .deepseek import BROADCAST_MODEL, credential, is_broadcast_preset
from .presentation_keys import fingerprint
from .presentation_store import cached, save
from .task_queue import DurableQueue
from .runtime_settings import refresh


def model_profile():
    refresh()
    provider = settings.broadcast_llm_provider
    if provider == "cloud":
        model, endpoint = settings.cloud_llm_model, settings.cloud_llm_base_url
        if is_broadcast_preset(endpoint, model):
            provider = "deepseek"
            model = BROADCAST_MODEL
    else:
        model, endpoint = settings.llm_model, settings.llm_base_url
    return {
        "provider": provider,
        "model": model,
        "endpoint": endpoint,
        "search": "deepseek" if provider == "deepseek" or credential() else "public",
        "context": settings.llm_context_tokens,
        "output": settings.llm_output_tokens,
    }


def brief_key(event, profile):
    # Never expose endpoint configuration; different providers/models cannot share prose.
    stamp = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()[
        :16
    ]
    return "brief-v8:" + stamp + ":" + fingerprint(event)


class BriefService:
    def __init__(self):
        self.ai_queue = DurableQueue("briefs", maxsize=8)
        self.last_ai = 0.0

    async def brief(self, event, prepare=False):
        profile = model_profile()
        provider = profile["provider"]
        if provider == "local" and settings.broadcast_relay_url:
            # Optional compatible relay; each deployment owns its local queue.
            try:
                async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
                    result = await client.request(
                        "POST" if prepare else "GET",
                        settings.broadcast_relay_url.rstrip("/")
                        + "/api/broadcast/events/"
                        + event["id"]
                        + "/brief",
                    )
                    result.raise_for_status()
                    return result.json()
            except Exception:
                return {
                    "status": "unavailable",
                    "error": "模型转发服务暂不可达；保留目录事实",
                    "provider": provider,
                }
        key = brief_key(event, profile)
        result = cached(key)
        queued = {"status": "queued", "provider": provider}
        if self.ai_queue.pending(key):
            return result if result and result.get("status") == "building" else queued
        retry = not result or (
            result.get("status") == "unavailable"
            and result.get("retry_at", 0) < time.time()
        )
        if prepare and retry:
            try:
                self.ai_queue.put_nowait((key, dict(event), profile))
                return queued
            except asyncio.QueueFull:
                return {
                    "status": "deferred",
                    "error": "解读队列已满，稍后重试",
                    "provider": provider,
                }
        # Older deployments may have a building cache entry without a durable task.
        if prepare and result and result.get("status") == "building":
            with connect() as db:
                db.execute("DELETE FROM broadcast_cache WHERE cache_key=?", (key,))
            return await self.brief(event, True)
        return result or {"status": "idle", "provider": provider}

    async def ai_worker(self):
        from .broadcast_context import (
            research,
            messages_for,
            decode_brief,
            ground_science,
        )
        from .analysis import complete
        from .brief_search import geology_matches_region, research_deepseek
        from .event_literature import EventLiterature

        literature = EventLiterature()
        while True:
            try:
                key, event, profile = await self.ai_queue.get()
            except STORAGE_ERRORS:
                await asyncio.sleep(2)
                continue
            provider = profile["provider"]
            context = None
            try:
                if model_profile() != profile:
                    continue
                delay = max(
                    0,
                    max(30, settings.broadcast_ai_interval_seconds)
                    - (time.monotonic() - self.last_ai),
                )
                await asyncio.sleep(delay)
                if model_profile() != profile:
                    continue
                self.last_ai = time.monotonic()
                save(
                    key,
                    {"status": "building", "stage": "searching", "provider": provider},
                )
                research_event = (
                    research_deepseek if profile["search"] == "deepseek" else research
                )
                materials, references = await asyncio.gather(
                    research_event(event), literature.get(event)
                )
                papers = references["papers"][:2]
                materials["literature_evidence"] = [
                    {"title": paper["title"], "excerpt": paper["excerpt"][:200]}
                    for paper in papers
                ]
                materials["sources"].extend(
                    {
                        "title": paper["title"],
                        "url": paper["summary_url"],
                        "kind": "literature",
                        "retrieved_at": now(),
                    }
                    for paper in papers
                )
                context = {
                    k: v
                    for k, v in materials.items()
                    if k not in {"web_evidence", "literature_evidence"}
                }
                save(
                    key,
                    {
                        "status": "building",
                        "stage": "summarizing",
                        "context": context,
                        "provider": provider,
                    },
                )
                if model_profile() != profile:
                    continue
                messages, bound, output = messages_for(event, materials, provider)
                payload, model = await complete(messages, output, provider)
                prose = ground_science(
                    decode_brief(payload["choices"][0]["message"]["content"]), materials
                )
                if profile["search"] == "deepseek":
                    if (
                        not materials["web_evidence"].get("geology") and not papers
                    ) or not geology_matches_region(
                        prose["geology"], materials["geology_region"]
                    ):
                        prose["geology"] = ""
                save(
                    key,
                    {
                        "status": "ready",
                        "provider": provider,
                        "model": model,
                        **prose,
                        "context": context,
                        "input_token_upper_bound": bound,
                        "max_output_tokens": output,
                        "total_budget": bound + output,
                        "usage": payload.get("usage"),
                        "generated_at": now(),
                        "notice": "AI 辅助解读，请以目录事实与原始资料为准；不作地震预测。",
                    },
                )
            except asyncio.CancelledError:
                self.ai_queue.release()
                raise
            except Exception as exc:
                save(
                    key,
                    {
                        "status": "unavailable",
                        "provider": provider,
                        "context": context,
                        "error": (
                            "在线模型暂未生成有效解读"
                            if provider in {"deepseek", "cloud"}
                            else "本地模型暂未生成有效解读"
                        ),
                        "retry_at": time.time() + 300,
                        "generated_at": now(),
                    },
                )
                # Keep diagnostic classes, never endpoint credentials or response bodies.
                from .db import state

                state("broadcast:ai_error", {"type": type(exc).__name__, "at": now()})
            finally:
                self.ai_queue.task_done()
