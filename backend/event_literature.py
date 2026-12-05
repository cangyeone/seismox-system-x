"""Bounded public regional-paper lookup. Results stay outside the catalog database."""

import asyncio
from collections import Counter, OrderedDict
import re
import time
from urllib.parse import quote, urlsplit

import httpx

from .broadcast_context import clean
from .brief_search import event_area
from .config import settings

CACHE_SECONDS = 3600

CHINESE_REGION = re.compile(
    r"^(内蒙古|黑龙江|北京|天津|河北|山西|辽宁|吉林|上海|江苏|浙江|安徽|福建|江西|山东|"
    r"河南|湖北|湖南|广东|广西|海南|重庆|四川|贵州|云南|西藏|陕西|甘肃|青海|宁夏|新疆|台湾|香港|澳门)"
)
NON_ARTICLE_TITLE = re.compile(
    r"(?:致读者|编者按|卷首语|征稿启事|期刊目录|期刊目次|table of contents|editorial foreword)",
    re.I,
)


def _origin():
    value = settings.literature_base_url.rstrip("/")
    if not value:
        return ""
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.path
    ):
        raise ValueError("LiteratureKB must be configured as an HTTP(S) origin")
    return value


def _first_sentence(text):
    plain = clean(re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text), 260)
    plain = re.sub(r"^[#*\s]+", "", plain)
    sentences = re.split(r"(?<=[。！？])|(?<=[.!?])\s+", plain)
    first = next((s.strip() for s in sentences if len(s.strip()) >= 18), "")
    return first[:150] if len(first) <= 150 else first[:147].rstrip() + "…"


def _geographic_terms(area):
    terms = dict.fromkeys(
        part.strip().casefold() for part in area.split(",") if part.strip()
    )
    for term in list(terms):
        if re.search(r"[\u3400-\u9fff]", term):
            region = CHINESE_REGION.match(term)
            if region:
                terms.setdefault(region[0])
                term = term[region.end() :]
            for part in re.split(r"特别行政区|自治区|自治州|地区|省|市|县|区", term):
                if len(part) >= 2:
                    terms.setdefault(part)
    return list(terms)


def _paper(origin, item, terms):
    if not isinstance(item, dict):
        return None
    docid = item.get("document_id")
    title = clean(item.get("title") or "", 220)
    authors = clean(item.get("authors") or "", 160)
    if title == "题目未确认":
        filename = clean(item.get("filename") or "", 220)
        if not filename or re.search(r"(?:目录|目次|contents)\.[\w]+$", filename, re.I):
            return None
        title = filename
    title_names = re.split(r"[、,，;；\s]+", title)
    author_names = re.split(r"\s*[、,，;；]\s*", authors)
    compact_title = re.sub(r"[\W_]+", "", title.casefold())
    compact_authors = re.sub(r"[\W_]+", "", authors.casefold())
    if (
        not isinstance(docid, str)
        or not docid
        or not compact_title
        or compact_title == compact_authors
        or NON_ARTICLE_TITLE.search(title)
        or (
            len(title_names) == len(author_names) >= 2
            and all(re.fullmatch(r"[\u4e00-\u9fff]{2,4}", name) for name in title_names)
            and all(
                re.fullmatch(r"[A-Z]{2,} [A-Z][A-Za-z-]+", name)
                for name in author_names
            )
        )
    ):
        return None
    for match in item.get("matches") or []:
        if not isinstance(match, dict) or match.get("kind") != "text":
            continue
        snippet = clean(match.get("snippet_markdown") or "", 1100)
        snippet_folded = snippet.casefold()
        at = next(
            (snippet_folded.index(term) for term in terms if term in snippet_folded), -1
        )
        if not snippet or (
            at < 0 and not any(term in title.casefold() for term in terms)
        ):
            continue
        start = max(0, at - 180)
        snippet = ("…" if start else "") + snippet[start : start + 620]
        journal = clean(item.get("journal") or "", 110)
        year = clean(item.get("year") or "", 8)
        suffix = "?collection=archive" if item.get("collection") == "archive" else ""
        summary_url = (
            f"{origin}/api/v1/documents/{quote(docid, safe='')}/summary{suffix}"
        )
        return {
            "id": docid,
            "title": title,
            "authors": authors,
            "journal": journal,
            "year": year,
            "page": match.get("page"),
            "excerpt": snippet,
            "intro": _first_sentence(snippet) or f"该文讨论{title.rstrip('。')}。",
            "summary_url": summary_url,
        }
    return None


class EventLiterature:
    def __init__(self):
        self.cache = OrderedDict()
        self.pending = {}

    async def get(self, event):
        return await self.for_area(event_area(event))

    async def for_area(self, area):
        try:
            origin = _origin()
        except ValueError:
            return {
                "status": "unavailable",
                "message": "知识库配置不可用",
                "papers": [],
            }
        if not origin:
            return {"status": "disabled", "message": "知识库尚未配置", "papers": []}
        if not any(char.isalpha() for char in area):
            return {
                "status": "empty",
                "message": "当前事件缺少可检索的地区名称",
                "papers": [],
            }
        key = (origin, area.casefold())
        entry = self.cache.get(key)
        if entry and time.monotonic() < entry[0]:
            self.cache.move_to_end(key)
            return entry[1]
        if key not in self.pending:
            if len(self.pending) >= 2:
                if entry:
                    return entry[1]
                return {
                    "status": "deferred",
                    "message": "文献检索繁忙，稍后重试",
                    "papers": [],
                }
            self.pending[key] = asyncio.create_task(self._search(key, origin, area))
        if entry and entry[1]["status"] == "ready":
            return entry[1]
        return await asyncio.shield(self.pending[key])

    async def close(self):
        tasks = tuple(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _search(self, key, origin, area):
        try:
            terms = _geographic_terms(area)
            chinese = bool(re.search(r"[\u3400-\u9fff]", area))
            query = " ".join(
                [
                    *terms[1:],
                    terms[0],
                    "地震 构造" if chinese else "earthquakes tectonics",
                ]
            )
            async with (
                asyncio.timeout(16),
                httpx.AsyncClient(timeout=12, trust_env=False) as client,
            ):
                response = await client.post(
                    origin + "/api/v1/search",
                    json={
                        "query": query,
                        "scope": "all",
                        "mode": "bm25",
                        "limit": 8,
                    },
                )
                response.raise_for_status()
                papers = [
                    paper
                    for hit in response.json()["data"]
                    if (paper := _paper(origin, hit, terms))
                ][:3]
                result = {
                    "status": "ready" if papers else "empty",
                    "area": area,
                    "papers": papers,
                    "message": "" if papers else "暂未找到明确涉及该区域的文献",
                }
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError):
            previous = self.cache.get(key)
            result = (
                previous[1]
                if previous and previous[1]["status"] == "ready"
                else {
                    "status": "unavailable",
                    "message": "知识库暂不可用",
                    "papers": [],
                }
            )
        finally:
            self.pending.pop(key, None)
        self.cache[key] = (time.monotonic() + CACHE_SECONDS, result)
        self.cache.move_to_end(key)
        if len(self.cache) > 128:
            self.cache.popitem(last=False)
        return result

    async def for_report(self, ranked_areas):
        """Look up at most two areas actually represented in the report window."""
        areas = [item["area"] for item in ranked_areas[:2]]
        if not areas:
            return {"status": "empty", "areas": [], "papers": []}
        results = await asyncio.gather(*(self.for_area(area) for area in areas))
        papers = []
        seen = set()
        for area, result in zip(areas, results):
            for paper in result["papers"][:2]:
                if paper["summary_url"] in seen:
                    continue
                seen.add(paper["summary_url"])
                papers.append({**paper, "area": area})
        statuses = {result["status"] for result in results}
        return {
            "status": "ready"
            if papers
            else next(
                (
                    state
                    for state in ("unavailable", "deferred", "disabled")
                    if state in statuses
                ),
                "empty",
            ),
            "areas": [
                {"name": area, "status": result["status"]}
                for area, result in zip(areas, results)
            ],
            "papers": papers,
        }


def ranked_areas(events):
    counts = Counter()
    for event in events:
        area = event_area(event)
        # USGS place names end in a regional name after the locality.
        name = area.rsplit(",", 1)[-1].strip()
        region = CHINESE_REGION.match(name)
        if region:
            name = region[0]
        if len(name) >= 2 and any(char.isalpha() for char in name):
            counts[name] += 1
    return [{"area": area, "count": count} for area, count in counts.most_common(5)]
