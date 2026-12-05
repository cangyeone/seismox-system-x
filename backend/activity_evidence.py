"""Bounded regional searches and verified references for activity reports."""

import asyncio
import httpx

from .brief_search import _lookup, geology_query
from .deepseek import credential


RISK = {
    "kind": "risk",
    "title": "USGS · 余震预报的适用范围",
    "url": "https://earthquake.usgs.gov/data/oaf/overview.php",
    "text": "官方余震预报针对显著地震及其限定地区和时段，解读时需查看实际发布的区域预报。",
}
RESPONSE = {
    "kind": "response",
    "title": "应急管理部 · 地震避险自救互救常识",
    "url": "https://www.mem.gov.cn/kp/zrzh/201902/t20190226_366163.shtml",
    "text": "有震感时保护头颈并避开坠落物，震动停止后听从现场人员指挥，有序撤离危险区域。",
}
SOURCES = {
    "USGS": ("USGS 地震目录", "https://earthquake.usgs.gov/earthquakes/search/"),
    "CENC": ("中国地震台网速报", "https://news.ceic.ac.cn/"),
}


async def search_activity(regions):
    key = credential()
    sources = []
    if key:
        queries = [
            ("geology", geology_query(item["area"]), item["area"])
            for item in regions[:2]
        ]
        queries.extend(
            [
                (
                    "risk",
                    "site:usgs.gov earthquake aftershock forecast scope probability data",
                    "",
                ),
                (
                    "response",
                    "site:ready.gov earthquake after earthquake safe damaged buildings aftershocks",
                    "",
                ),
            ]
        )
        async with httpx.AsyncClient(
            headers={"Authorization": "Bearer " + key}, timeout=10, trust_env=False
        ) as client:
            results = await asyncio.gather(
                *(
                    _lookup(client, {}, kind, query, area)
                    for kind, query, area in queries
                ),
                return_exceptions=True,
            )
        for result in results:
            if isinstance(result, list):
                sources.extend(result)
    unique = {item["url"]: item for item in (RISK, RESPONSE, *sources)}
    return [
        {**item, "ref": f"网页{index}"} for index, item in enumerate(unique.values(), 1)
    ]
