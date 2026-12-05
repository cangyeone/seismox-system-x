"""DeepSeek evidence for the event, regional geology and education cards."""

import asyncio
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx

from .broadcast_context import clean, science_for
from .db import now
from .deepseek import DEEPSEEK_API, credential

CHINA = timezone(timedelta(hours=8))
SCIENCE_HOSTS = {"usgs.gov", "www.usgs.gov", "earthquake.usgs.gov", "pubs.usgs.gov"}
TECTONIC_TERMS = re.compile(
    r"tectonic|subduct|seismicity|plate boundary|fault|collision|构造|俯冲|断层|断裂|板块|碰撞|褶皱",
    re.I,
)


def event_area(event):
    area = clean(event.get("place") or "", 96)
    area = re.sub(r"^\d+\s*km\s+[^,]*?\s+of\s+", "", area, flags=re.I)
    return re.sub(r"[^\w\s,.-]", " ", area).strip()


def _normalized(text):
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", text))


def geology_matches_region(text, region):
    return bool(region and _normalized(text).startswith(_normalized(region)))


def _region_search_text(value):
    if re.search(r"[\u3400-\u9fff]", value):
        value = re.sub(r"(?<=[\u3400-\u9fff])(?:自治州|自治区|省|市|县)", "", value)
    return _normalized(value)


def _geology_passage(item, region):
    anchor = _region_search_text(region)
    if not anchor:
        return ""
    for field in ("snippet", "summary"):
        text = clean(item.get(field) or "", 1500)
        for line in re.split(r"(?<=[。；！？])\s*|(?<=[.;!?])\s+", text):
            excerpt = line.strip()[:300]
            if anchor in _region_search_text(excerpt) and TECTONIC_TERMS.search(
                excerpt
            ):
                return excerpt
    return ""


def _queries(event, topic, region):
    area = event_area(event)
    if not area:
        area = f"{event['latitude']:.2f} {event['longitude']:.2f}"
    day = event["origin_time"][:10]
    code = event["id"].partition(":")[2]
    source = event["source"]
    if source == "USGS" and re.fullmatch(r"[a-z0-9_-]{4,40}", code, re.I):
        event_query = f"site:earthquake.usgs.gov {code} {day} {area[:48]}"
    elif source == "CENC":
        china = datetime.fromisoformat(event["origin_time"].replace("Z", "+00:00"))
        china = china.astimezone(CHINA)
        event_query = f"中国地震台网 {china:%Y-%m-%d %H:%M} {area[:65]}"
    else:
        event_query = f"{day} {area[:60]} earthquake earthquake catalog"
    return (
        ("event", "本次事件", event_query),
        ("geology", "区域地质", geology_query(region or area)),
        ("science", "地震科普", f"site:usgs.gov {topic} earthquake seismology"),
    )


def geology_query(area):
    geology_area = area[:66]
    if re.search(r"[\u3400-\u9fff]", geology_area):
        aliases = re.sub(r"省|市|县", " ", geology_area).strip()
        return f"{aliases} 地震 地质构造 区域断裂"
    return f'"{geology_area}" tectonic setting plate boundary geology'


def _event_match(event, host, path, evidence):
    source = event["source"]
    code = event["id"].partition(":")[2]
    if source == "USGS":
        return (
            host in {"earthquake.usgs.gov", "www.usgs.gov"}
            and bool(code)
            and code.casefold() in path.casefold().split("/")
        )
    if source == "CENC":
        if not (
            host.endswith(".ceic.ac.cn")
            or host in {"ceic.ac.cn", "www.cea.gov.cn", "cea.gov.cn"}
        ):
            return False
        origin = datetime.fromisoformat(event["origin_time"].replace("Z", "+00:00"))
        local = origin.astimezone(CHINA)
        days = (
            f"{local:%Y-%m-%d}",
            f"{local.year}年{local.month}月{local.day}日",
            f"{local:%Y年%m月%d日}",
        )
        area = clean(event["place"], 48)
        return bool(
            area
            and area in evidence
            and f"{local:%H:%M}" in evidence
            and any(day in evidence for day in days)
        )
    return False


async def _lookup(client, event, kind, query, region):
    response = await client.post(
        DEEPSEEK_API + "/v1/tools/search",
        json={"query": query[:128], "count": 5, "need_content": False},
    )
    response.raise_for_status()
    references = []
    seen = set()
    for item in response.json()["results"]:
        url = item.get("url") or ""
        if url in seen or len(url) > 1200:
            continue
        try:
            link = urlsplit(url)
            host = link.hostname
        except ValueError:
            continue
        if link.scheme != "https" or not host or link.username or link.password:
            continue
        title = clean(item.get("title") or host, 100)
        text = clean(item.get("snippet") or item.get("summary") or "", 260)
        if not text:
            continue
        if kind == "event" and not _event_match(
            event, host, link.path, title + " " + text
        ):
            continue
        if kind == "science" and host not in SCIENCE_HOSTS:
            continue
        if kind == "risk" and host not in SCIENCE_HOSTS:
            continue
        if kind == "response" and host not in {"www.ready.gov", "ready.gov"}:
            continue
        if kind == "geology":
            if (item.get("rerank_score") or 0) < 1.5:
                continue
            text = _geology_passage(item, region)
            if not text:
                continue
        seen.add(url)
        references.append(
            {
                "title": title,
                "url": url,
                "kind": kind,
                "retrieved_at": now(),
                "text": text,
            }
        )
        if len(references) == 2:
            break
    return references


async def research_deepseek(event):
    topic, science, official_url = await asyncio.to_thread(science_for, event)
    stamp = now()
    key = credential()
    evidence = {}
    sources = []
    errors = []
    region = event_area(event).rsplit(",", 1)[-1].strip()
    if key:
        queries = _queries(event, topic, region)
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + key}, timeout=12, trust_env=False
        ) as client:
            results = await asyncio.gather(
                *(
                    _lookup(client, event, kind, query, region)
                    for kind, _, query in queries
                ),
                return_exceptions=True,
            )
        for (kind, label, _), found in zip(queries, results):
            if isinstance(found, Exception):
                errors.append(f"{label}的 DeepSeek 搜索暂不可用")
            elif found:
                evidence[kind] = [f"{x['title']}：{x['text']}" for x in found]
                sources.extend(
                    {k: v for k, v in x.items() if k != "text"} for x in found
                )
            else:
                errors.append(f"{label}暂未找到可核对的检索资料")
    else:
        errors.append("DeepSeek 搜索尚未配置服务端密钥")
    event_code = event["id"].partition(":")[2]
    if (
        "event" not in evidence
        and event["source"] == "USGS"
        and re.fullmatch(r"[a-z0-9_-]{4,40}", event_code, re.I)
    ):
        sources.append(
            {
                "title": "USGS · 原始目录",
                "url": f"https://earthquake.usgs.gov/earthquakes/eventpage/{event_code}",
                "kind": "event",
                "retrieved_at": stamp,
            }
        )
    if not any(s["url"] == official_url and s["kind"] == "science" for s in sources):
        sources.append(
            {
                "title": "USGS · " + topic,
                "url": official_url,
                "kind": "science",
                "retrieved_at": stamp,
            }
        )
    return {
        "search_provider": "deepseek",
        "web_evidence": evidence,
        "geology_region": region,
        "geology": "",
        "local_context": "",
        "science_title": topic,
        "science": science,
        "sources": sources,
        "errors": errors,
        "retrieved_at": stamp,
    }
