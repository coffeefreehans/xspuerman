"""
话题热榜服务 (Topics Service)
---------------------------
抓取并多源聚合全网实时热门话题与爆款排行榜，提供分类检索、关键词搜索、触底无限加载与本地持久化缓存。
涵盖数据源：IT之家、百度热搜、B站热门、Solidot、V2EX、澎湃新闻、GitHub Trending、Hacker News、X爆款榜等。
"""

import os
import time
import json
import logging
import threading
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import config

logger = logging.getLogger("topics_service")

CACHE_FILE = os.path.join(config.BASE_DIR, "topics_cache.json")
CACHE_TTL = 600  # 缓存 10 分钟

CATEGORIES = ["全部", "热点", "科技", "AI", "产品", "开源", "开发", "财经", "社区", "娱乐", "报刊", "X情报"]

_lock = threading.Lock()
_in_memory_cache = {
    "hot_topics": None,
    "stream_pool": None,
    "category_counts": {},
    "last_fetched_hot": 0,
    "last_fetched_stream": 0,
    "updated_at_str": "",
}


def _load_disk_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                _in_memory_cache["hot_topics"] = data.get("hot_topics")
                _in_memory_cache["stream_pool"] = data.get("stream_pool")
                _in_memory_cache["category_counts"] = data.get("category_counts", {})
                _in_memory_cache["last_fetched_hot"] = data.get("last_fetched_hot", 0)
                _in_memory_cache["last_fetched_stream"] = data.get("last_fetched_stream", 0)
                _in_memory_cache["updated_at_str"] = data.get("updated_at_str", "")
        except Exception as e:
            logger.warning(f"读取话题磁盘缓存失败: {e}")


def _save_disk_cache():
    try:
        data = {
            "hot_topics": _in_memory_cache["hot_topics"],
            "stream_pool": _in_memory_cache["stream_pool"],
            "category_counts": _in_memory_cache["category_counts"],
            "last_fetched_hot": _in_memory_cache["last_fetched_hot"],
            "last_fetched_stream": _in_memory_cache["last_fetched_stream"],
            "updated_at_str": _in_memory_cache["updated_at_str"],
            "saved_at": time.time(),
        }
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"保存话题磁盘缓存失败: {e}")


def _get_headers() -> dict:
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Accept": "application/json, text/xml, application/xml, text/html, */*",
    }


def _normalize_title_key(title: str) -> str:
    """提取归一化标题特征用于跨平台去重与合并"""
    t = re.sub(r"[^\w\u4e00-\u9fff]+", "", title or "").lower()
    return t[:35]


# =====================================================================
# 🌐 多源独立抓取器定义
# =====================================================================

def _fetch_bluev_topics() -> list:
    """抓取 bluev.fun 实时话题"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://bluev.fun")
    try:
        r = requests.get("https://bluev.fun/api/topics", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            return r.json().get("items", [])
    except Exception as e:
        logger.debug(f"拉取 bluev topics 失败: {e}")
    return []


def _fetch_bluev_hot() -> list:
    """抓取 bluev.fun 热门推文爆款榜并转化为话题卡片"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://bluev.fun")
    try:
        r = requests.get("https://bluev.fun/topics-hot.json", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            data = r.json().get("lists", {})
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for dim, lst in data.items():
                for idx, it in enumerate(lst):
                    tw_list = it.get("tw") or []
                    first_tw = tw_list[0] if tw_list else {}
                    u = first_tw.get("u") or "https://x.com"
                    items.append({
                        "title": it.get("title", ""),
                        "url": u,
                        "summary": it.get("sum", ""),
                        "category": "X情报",
                        "categories": ["X情报", "热点", "科技", "AI"],
                        "sources": [{"name": "X热搜", "rank": idx + 1, "board": f"{dim}h榜"}],
                        "hot": f"{it.get('v', 0):,} 浏览 · {it.get('nt', 0)} 推",
                        "firstSeen": now_iso,
                    })
            return items
    except Exception as e:
        logger.debug(f"拉取 bluev hot 失败: {e}")
    return []


def _fetch_ithome_rss() -> list:
    """抓取 IT之家 实时科技热点 RSS (60条权威一手科技数码资讯)"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://www.ithome.com")
    try:
        r = requests.get("https://www.ithome.com/rss/", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            channel = root.find("channel")
            if channel is not None:
                for idx, el in enumerate(channel.findall("item")):
                    title = (el.find("title").text or "").strip()
                    link = (el.find("link").text or "").strip()
                    raw_desc = el.find("description").text or ""
                    desc = re.sub(r"<[^>]+>", "", raw_desc).strip()
                    cats = ["科技"]
                    text = f"{title} {desc}"
                    if any(w in text for w in ["AI", "大模型", "GPT", "算力", "智能", "模型", "智驾", "DeepSeek", "OpenAI", "机器人", "算法", "英伟达"]):
                        cats.append("AI")
                    if any(w in text for w in ["手机", "处理器", "显卡", "主板", "发布", "售价", "主机", "充电器", "芯片", "屏幕", "配置", "相机"]):
                        cats.append("产品")
                    if any(w in text for w in ["开源", "Linux", "代码", "开发者", "GitHub", "Windows", "系统", "鸿蒙"]):
                        cats.append("开发")
                    if any(w in text for w in ["营收", "利润", "市值", "股价", "亏损", "财报", "收购", "投资", "央行", "破产", "裁员"]):
                        cats.append("财经")
                    items.append({
                        "title": title,
                        "url": link,
                        "summary": desc[:140],
                        "category": cats[0],
                        "categories": cats,
                        "sources": [{"name": "IT之家", "rank": idx + 1, "board": "最新快讯"}],
                        "firstSeen": now_iso,
                    })
            return items
    except Exception as e:
        logger.debug(f"拉取 IT之家 失败: {e}")
    return []


def _fetch_baidu_hot() -> list:
    """抓取百度全网实时热搜榜单 (50+条全网头条热点)"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://top.baidu.com")
    try:
        r = requests.get("https://top.baidu.com/api/board?platform=wise&tab=realtime", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            cards = r.json().get("data", {}).get("cards", [])
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if cards and cards[0].get("content") and cards[0]["content"][0].get("content"):
                content = cards[0]["content"][0]["content"]
                for idx, it in enumerate(content):
                    word = it.get("word") or ""
                    if not word:
                        continue
                    desc = it.get("desc") or ""
                    cats = ["热点"]
                    text = f"{word} {desc}"
                    if any(w in text for w in ["科技", "手机", "AI", "航天", "卫星", "火箭", "芯片", "空间站"]):
                        cats.append("科技")
                    if any(w in text for w in ["剧", "电影", "明星", "歌手", "演唱会", "综艺", "恋情", "票房", "塌房"]):
                        cats.append("娱乐")
                    if any(w in text for w in ["股市", "A股", "金价", "油价", "房价", "银行", "降息", "汇率"]):
                        cats.append("财经")
                    items.append({
                        "title": word,
                        "url": it.get("url") or f"https://www.baidu.com/s?wd={word}",
                        "summary": desc,
                        "category": "热点",
                        "categories": cats,
                        "sources": [{"name": "百度热搜", "rank": idx + 1, "board": "实时热榜"}],
                        "hot": str(it.get("hotScore") or ""),
                        "firstSeen": now_iso,
                    })
            return items
    except Exception as e:
        logger.debug(f"拉取百度热搜失败: {e}")
    return []


def _fetch_bilibili_hot() -> list:
    """抓取 B站全站热门视频榜单 (50条二次元、科技与娱乐热梗)"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://api.bilibili.com")
    try:
        r = requests.get("https://api.bilibili.com/x/web-interface/ranking/v2", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            raw_list = r.json().get("data", {}).get("list", [])
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for idx, it in enumerate(raw_list[:50]):
                title = it.get("title") or ""
                stat = it.get("stat", {})
                view_count = stat.get("view", 0)
                cats = ["娱乐", "社区"]
                t_lower = title.lower()
                if any(w in t_lower for w in ["科技", "手机", "电脑", "ai", "测评", "显卡", "芯片", "数码", "极客"]):
                    cats.append("科技")
                if any(w in t_lower for w in ["开源", "编程", "代码", "程序", "算法", "教程"]):
                    cats.append("开发")
                items.append({
                    "title": title,
                    "url": it.get("short_link_v2") or f"https://www.bilibili.com/video/{it.get('bvid')}",
                    "summary": it.get("desc") or "",
                    "category": "娱乐",
                    "categories": cats,
                    "sources": [{"name": "B站热门", "rank": idx + 1, "board": "全站榜"}],
                    "hot": f"{view_count:,} 播放" if view_count else "",
                    "firstSeen": now_iso,
                })
            return items
    except Exception as e:
        logger.debug(f"拉取B站热门失败: {e}")
    return []


def _fetch_solidot_rss() -> list:
    """抓取 Solidot 奇客的资讯 RSS (深度开源、黑客文化与硬核科技)"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://www.solidot.org")
    try:
        r = requests.get("https://www.solidot.org/index.rss", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            titles = re.findall(r"<title>(.*?)</title>", r.text)
            links = re.findall(r"<link>(.*?)</link>", r.text)
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for idx, (t, l) in enumerate(zip(titles[1:], links[1:])):
                t_clean = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", t).strip()
                l_clean = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", l).strip()
                cats = ["开源", "开发", "科技"]
                if any(w in t_clean for w in ["AI", "模型", "人工智能", "GPT", "Anthropic", "大模型"]):
                    cats.append("AI")
                items.append({
                    "title": t_clean,
                    "url": l_clean,
                    "category": "开源",
                    "categories": cats,
                    "sources": [{"name": "Solidot", "rank": idx + 1, "board": "极客资讯"}],
                    "firstSeen": now_iso,
                })
            return items
    except Exception as e:
        logger.debug(f"拉取 Solidot 失败: {e}")
    return []


def _fetch_v2ex_hot() -> list:
    """抓取 V2EX 开发者热门讨论主题"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://www.v2ex.com")
    try:
        r = requests.get("https://www.v2ex.com/api/topics/hot.json", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for idx, it in enumerate(r.json()):
                title = it.get("title") or ""
                node_title = it.get("node", {}).get("title", "热门")
                items.append({
                    "title": title,
                    "url": it.get("url") or "",
                    "summary": (it.get("content") or "")[:120],
                    "category": "开发",
                    "categories": ["开发", "社区", "科技"],
                    "sources": [{"name": "V2EX", "rank": idx + 1, "board": node_title}],
                    "hot": f"{it.get('replies', 0)} 回复",
                    "firstSeen": now_iso,
                })
            return items
    except Exception as e:
        logger.debug(f"拉取 V2EX 失败: {e}")
    return []


def _fetch_thepaper_rss() -> list:
    """抓取澎湃新闻头条 RSS"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://feedx.net")
    try:
        r = requests.get("https://feedx.net/rss/thepaper.xml", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            channel = root.find("channel")
            if channel is not None:
                for idx, el in enumerate(channel.findall("item")):
                    title = (el.find("title").text or "").strip()
                    link = (el.find("link").text or "").strip()
                    items.append({
                        "title": title,
                        "url": link,
                        "category": "热点",
                        "categories": ["热点", "报刊"],
                        "sources": [{"name": "澎湃新闻", "rank": idx + 1, "board": "时事头条"}],
                        "firstSeen": now_iso,
                    })
            return items
    except Exception as e:
        logger.debug(f"拉取澎湃新闻失败: {e}")
    return []


def _fetch_github_trending() -> list:
    """抓取 GitHub 全球热门开源项目"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://api.github.com")
    try:
        r = requests.get(
            "https://api.github.com/search/repositories?q=stars:>500+pushed:>2026-11-01&sort=updated&order=desc&per_page=30",
            headers=headers,
            proxies=proxies,
            timeout=6,
        )
        if r.status_code == 200:
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            for idx, repo in enumerate(r.json().get("items", [])):
                name = repo.get("full_name") or ""
                desc = repo.get("description") or ""
                stars = repo.get("stargazers_count", 0)
                cats = ["开源", "开发"]
                if any(w in (name + " " + desc).lower() for w in ["ai", "llm", "model", "gpt", "neural", "agent", "rag"]):
                    cats.append("AI")
                    cats.append("科技")
                items.append({
                    "title": f"{name}: {desc[:80]}" if desc else name,
                    "url": repo.get("html_url") or f"https://github.com/{name}",
                    "summary": desc,
                    "category": "开源",
                    "categories": cats,
                    "sources": [{"name": "GitHub", "rank": idx + 1, "board": "Trending"}],
                    "hot": f"★ {stars:,}",
                    "firstSeen": now_iso,
                })
            return items
    except Exception as e:
        logger.debug(f"拉取 GitHub 失败: {e}")
    return []


def _fetch_hackernews_top() -> list:
    """抓取 Hacker News 全球科技头条"""
    headers = _get_headers()
    proxies = config.get_requests_proxies("https://hacker-news.firebaseio.com")
    try:
        r = requests.get("https://hacker-news.firebaseio.com/v0/topstories.json", headers=headers, proxies=proxies, timeout=6)
        if r.status_code == 200:
            ids = r.json()[:20]
            items = []
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            def _get_item(story_id, rank):
                try:
                    sr = requests.get(
                        f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json",
                        headers=headers,
                        proxies=proxies,
                        timeout=4,
                    )
                    if sr.status_code == 200:
                        s_data = sr.json()
                        title = s_data.get("title") or ""
                        url = s_data.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
                        score = s_data.get("score", 0)
                        cats = ["科技", "开发"]
                        t_low = title.lower()
                        if any(w in t_low for w in ["ai", "llm", "gpt", "model", "claude", "agent"]):
                            cats.append("AI")
                        if any(w in t_low for w in ["open source", "github", "mit license", "foss"]):
                            cats.append("开源")
                        return {
                            "title": title,
                            "url": url,
                            "category": "科技",
                            "categories": cats,
                            "sources": [{"name": "HackerNews", "rank": rank, "board": "Top"}],
                            "hot": f"{score} 分",
                            "firstSeen": now_iso,
                        }
                except Exception:
                    pass
                return None

            with ThreadPoolExecutor(max_workers=8) as ex:
                futures = [ex.submit(_get_item, sid, i + 1) for i, sid in enumerate(ids)]
                for f in as_completed(futures):
                    res = f.result()
                    if res:
                        items.append(res)
            return items
    except Exception as e:
        logger.debug(f"拉取 Hacker News 失败: {e}")
    return []


# =====================================================================
# 🚀 聚合处理与对外核心接口
# =====================================================================

def _aggregate_all_sources() -> list:
    """高并发聚合全网 10 大数据源，完成标准化、智能分类与去重合并"""
    fetchers = [
        _fetch_bluev_topics,
        _fetch_bluev_hot,
        _fetch_ithome_rss,
        _fetch_baidu_hot,
        _fetch_bilibili_hot,
        _fetch_solidot_rss,
        _fetch_v2ex_hot,
        _fetch_thepaper_rss,
        _fetch_github_trending,
        _fetch_hackernews_top,
    ]
    raw_list = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = [ex.submit(fn) for fn in fetchers]
        for f in as_completed(futures):
            try:
                res = f.result()
                if res and isinstance(res, list):
                    raw_list.extend(res)
            except Exception as e:
                logger.debug(f"聚合子任务异常: {e}")

    # 跨平台去重与属性深度合并
    merged_map = {}
    ordered_items = []
    for it in raw_list:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        key = _normalize_title_key(title)
        if key in merged_map:
            exist = merged_map[key]
            # 合并不同平台的来源标识
            exist_srcs = {s.get("name") for s in exist.get("sources", [])}
            for s in it.get("sources", []):
                if s.get("name") not in exist_srcs:
                    exist.setdefault("sources", []).append(s)
                    exist_srcs.add(s.get("name"))
            # 合并分类标签
            exist_cats = set(exist.get("categories", []))
            for c in it.get("categories", []):
                if c not in exist_cats:
                    exist["categories"].append(c)
                    exist_cats.add(c)
            # 丰富摘要和热度
            if not exist.get("summary") and it.get("summary"):
                exist["summary"] = it.get("summary")
            if not exist.get("hot") and it.get("hot"):
                exist["hot"] = it.get("hot")
        else:
            merged_map[key] = it
            ordered_items.append(it)

    return ordered_items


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
    headers = _get_headers()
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


def fetch_stream_topics(
    category: str = "",
    keyword: str = "",
    page: int = 1,
    page_size: int = 20,
    force: bool = False,
) -> dict:
    """获取多平台实时聚合话题流（支持多源聚合、分类检索、关键词搜索与触底分页）"""
    global _in_memory_cache
    now = time.time()
    with _lock:
        if not _in_memory_cache["stream_pool"]:
            _load_disk_cache()

        cached_pool = _in_memory_cache["stream_pool"]
        is_fresh = cached_pool and (now - _in_memory_cache["last_fetched_stream"] < CACHE_TTL)

    pool = None
    if not force and is_fresh:
        pool = cached_pool
    else:
        logger.info("开始并发多源聚合最新全网话题...")
        new_pool = _aggregate_all_sources()
        if new_pool:
            now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
            # 统计各分类真实数量
            cat_counts = {c: 0 for c in CATEGORIES if c != "全部"}
            cat_counts["全部"] = len(new_pool)
            for it in new_pool:
                for c in it.get("categories", []):
                    if c in cat_counts:
                        cat_counts[c] += 1

            with _lock:
                _in_memory_cache["stream_pool"] = new_pool
                _in_memory_cache["category_counts"] = cat_counts
                _in_memory_cache["last_fetched_stream"] = now
                _in_memory_cache["updated_at_str"] = now_str
                _save_disk_cache()
            pool = new_pool
        else:
            pool = cached_pool or []

    if pool is None:
        pool = []

    # 进行分类过滤
    items = pool
    cat = (category or "").strip()
    if cat and cat != "全部":
        items = [
            it
            for it in items
            if cat in (it.get("categories") or [])
            or cat == it.get("category")
        ]

    # 进行关键词检索过滤
    kw = (keyword or "").strip().lower()
    if kw:
        items = [
            it
            for it in items
            if kw in (it.get("title") or "").lower()
            or kw in (it.get("summary") or "").lower()
            or any(kw in (s.get("name") or "").lower() for s in it.get("sources") or [])
        ]

    total = len(items)

    # 分页切片计算
    if page_size > 0:
        p = max(1, page)
        start = (p - 1) * page_size
        end = start + page_size
        paged_items = items[start:end]
        has_more = end < total
    else:
        p = 1
        paged_items = items
        has_more = False

    with _lock:
        counts = dict(_in_memory_cache.get("category_counts") or {})
        updated_at = _in_memory_cache.get("updated_at_str") or ""

    return {
        "categories": CATEGORIES,
        "categoryCounts": counts,
        "items": paged_items,
        "page": p,
        "pageSize": page_size,
        "total": total,
        "hasMore": has_more,
        "updatedAt": updated_at,
    }
