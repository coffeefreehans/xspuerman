"""
话题热榜服务 (Topics Service)
---------------------------
抓取并聚合全网热门话题与爆款排行榜，提供分类检索、关键词搜索与本地持久化缓存。
参考架构：bluev.fun/topics
"""

import os
import time
import json
import logging
import threading
import requests
import config

logger = logging.getLogger("topics_service")

CACHE_FILE = os.path.join(config.BASE_DIR, "topics_cache.json")
CACHE_TTL = 600  # 缓存 10 分钟

_lock = threading.Lock()
_in_memory_cache = {
    "hot_topics": None,
    "stream_topics": None,
    "last_fetched_hot": 0,
    "last_fetched_stream": 0,
}


def _load_disk_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                _in_memory_cache["hot_topics"] = data.get("hot_topics")
                _in_memory_cache["stream_topics"] = data.get("stream_topics")
                _in_memory_cache["last_fetched_hot"] = data.get("last_fetched_hot", 0)
                _in_memory_cache["last_fetched_stream"] = data.get("last_fetched_stream", 0)
        except Exception as e:
            logger.warning(f"读取话题磁盘缓存失败: {e}")


def _save_disk_cache():
    try:
        data = {
            "hot_topics": _in_memory_cache["hot_topics"],
            "stream_topics": _in_memory_cache["stream_topics"],
            "last_fetched_hot": _in_memory_cache["last_fetched_hot"],
            "last_fetched_stream": _in_memory_cache["last_fetched_stream"],
            "saved_at": time.time(),
        }
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"保存话题磁盘缓存失败: {e}")


def fetch_hot_topics(force: bool = False) -> dict:
    """获取热门话题榜单（24小时榜、48小时榜、上升榜）"""
    global _in_memory_cache
    now = time.time()
    with _lock:
        if not _in_memory_cache["hot_topics"]:
            _load_disk_cache()

        if (
            not force
            and _in_memory_cache["hot_topics"]
            and (now - _in_memory_cache["last_fetched_hot"] < CACHE_TTL)
        ):
            return _in_memory_cache["hot_topics"]

    # 从远程拉取最新榜单
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }
    proxies = config.get_requests_proxies("https://bluev.fun")
    try:
        resp = requests.get(
            "https://bluev.fun/topics-hot.json",
            headers=headers,
            proxies=proxies,
            timeout=8,
        )
        if resp.status_code == 200:
            data = resp.json()
            with _lock:
                _in_memory_cache["hot_topics"] = data
                _in_memory_cache["last_fetched_hot"] = now
                _save_disk_cache()
            return data
    except Exception as e:
        logger.warning(f"拉取话题热榜失败: {e}")

    # 兜底返回缓存或空榜
    with _lock:
        if _in_memory_cache["hot_topics"]:
            return _in_memory_cache["hot_topics"]
        return {"updated": int(now), "lists": {"24": [], "48": [], "up": []}}


def fetch_stream_topics(category: str = "", keyword: str = "", force: bool = False) -> dict:
    """获取多平台实时聚合话题流"""
    global _in_memory_cache
    now = time.time()
    with _lock:
        if not _in_memory_cache["stream_topics"]:
            _load_disk_cache()

        cached_stream = _in_memory_cache["stream_topics"]
        is_fresh = cached_stream and (now - _in_memory_cache["last_fetched_stream"] < CACHE_TTL)

    raw_data = None
    if not force and is_fresh:
        raw_data = cached_stream
    else:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }
        proxies = config.get_requests_proxies("https://bluev.fun")
        try:
            resp = requests.get(
                "https://bluev.fun/api/topics",
                headers=headers,
                proxies=proxies,
                timeout=8,
            )
            if resp.status_code == 200:
                raw_data = resp.json()
                with _lock:
                    _in_memory_cache["stream_topics"] = raw_data
                    _in_memory_cache["last_fetched_stream"] = now
                    _save_disk_cache()
        except Exception as e:
            logger.warning(f"拉取全平台话题流失败: {e}")

    if not raw_data:
        with _lock:
            raw_data = _in_memory_cache["stream_topics"] or {
                "categories": ["全部", "热点", "科技", "AI", "产品", "开源", "开发", "财经", "社区", "娱乐", "报刊", "日报", "X情报"],
                "items": [],
                "updatedAt": "",
            }

    # 进行过滤
    items = raw_data.get("items", [])
    cat = (category or "").strip()
    if cat and cat != "全部":
        items = [
            it
            for it in items
            if cat in (it.get("categories") or [])
            or cat == it.get("category")
        ]

    kw = (keyword or "").strip().lower()
    if kw:
        items = [
            it
            for it in items
            if kw in (it.get("title") or "").lower()
            or any(kw in (s.get("name") or "").lower() for s in it.get("sources") or [])
        ]

    return {
        "categories": raw_data.get("categories") or ["全部", "热点", "科技", "AI", "产品", "开源", "开发", "财经", "社区", "娱乐", "报刊", "日报", "X情报"],
        "categoryCounts": raw_data.get("categoryCounts") or {},
        "items": items,
        "total": len(items),
        "raw_total": raw_data.get("total", len(items)),
        "updatedAt": raw_data.get("updatedAt", ""),
        "sources": raw_data.get("sources") or [],
    }
