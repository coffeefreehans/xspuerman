import os
import re
import json
import time
import glob
import html
import random
import shutil
import hashlib
import subprocess
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

import requests
from PIL import Image, ImageEnhance
import yt_dlp

import config

_EXT_SOURCES_LOCK = threading.Lock()
_MEDIA_CACHE_LOCK = threading.Lock()

DEFAULT_EXTERNAL_SOURCES = [
    {
        "id": "ext_reddit_popular",
        "platform": "reddit",
        "source_type": "popular",
        "value": "r/popular",
        "name": "Reddit 全站受欢迎榜",
        "category": "全站热门 / 受欢迎榜",
        "min_score": 300,
        "items_count": 0,
        "added_at": "2026-11-15 00:00",
    },
    {
        "id": "ext_reddit_localllama",
        "platform": "reddit",
        "source_type": "subreddit",
        "value": "r/LocalLLaMA",
        "name": "r/LocalLLaMA",
        "category": "AI / 开源模型",
        "min_score": 100,
        "items_count": 0,
        "added_at": "2026-11-15 00:00",
    },
    {
        "id": "ext_reddit_interesting",
        "platform": "reddit",
        "source_type": "subreddit",
        "value": "r/Damnthatsinteresting",
        "name": "r/Damnthatsinteresting",
        "category": "奇趣 / 科技热图视频",
        "min_score": 500,
        "items_count": 0,
        "added_at": "2026-11-15 00:00",
    },
    {
        "id": "ext_youtube_shorts_trending",
        "platform": "youtube",
        "source_type": "trending",
        "value": "trending",
        "name": "YouTube Shorts 热门榜",
        "category": "全站热播 Shorts",
        "min_score": 0,
        "items_count": 0,
        "added_at": "2026-11-15 00:00",
    },
    {
        "id": "ext_youtube_shorts_veritasium",
        "platform": "youtube",
        "source_type": "channel",
        "value": "https://www.youtube.com/@Veritasium/shorts",
        "name": "@Veritasium (Shorts)",
        "category": "科普 / Shorts 短视频",
        "min_score": 0,
        "items_count": 0,
        "added_at": "2026-11-15 00:00",
    },
    {
        "id": "ext_youtube_shorts_ai",
        "platform": "youtube",
        "source_type": "search",
        "value": "AI tool demo",
        "name": "YT Shorts: AI Tool Demo",
        "category": "AI / Shorts 短视频",
        "min_score": 0,
        "items_count": 0,
        "added_at": "2026-11-15 00:00",
    },
    {
        "id": "ext_tiktok_explore",
        "platform": "tiktok",
        "source_type": "explore",
        "value": "explore",
        "name": "TikTok 热门发现榜",
        "category": "全球热门短视频",
        "min_score": 0,
        "items_count": 0,
        "added_at": "2026-11-15 00:00",
    },
]


def _ensure_media_dirs():
    os.makedirs(getattr(config, "MEDIA_CACHE_VIDEOS_DIR", "media_cache/videos"), exist_ok=True)
    os.makedirs(getattr(config, "MEDIA_CACHE_IMAGES_DIR", "media_cache/images"), exist_ok=True)


def _find_ffmpeg_path() -> Optional[str]:
    found = shutil.which("ffmpeg")
    if found and os.path.exists(found):
        return found
    # WinGet 安装路径兜底查找
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        pattern = os.path.join(local_app, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "**", "ffmpeg.exe")
        matches = glob.glob(pattern, recursive=True)
        if matches:
            return matches[0]
    return None


def _safe_slug(raw: str, max_len: int = 64) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "item")).strip("_")
    return (cleaned or "item")[:max_len]


def _format_duration(seconds: Any) -> str:
    try:
        sec = int(float(seconds or 0))
    except Exception:
        return ""
    if sec <= 0:
        return ""
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _format_upload_date(upload_date: Optional[str], timestamp: Any = None) -> str:
    if timestamp:
        try:
            dt = datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z")
        except Exception:
            pass
    if upload_date and re.match(r"^\d{8}$", str(upload_date)):
        try:
            dt = datetime.strptime(str(upload_date), "%Y%m%d").replace(tzinfo=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z")
        except Exception:
            pass
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# -------------------------------------------------------------
# 1. 多平台外部语料源配置 (external_sources.json) CRUD
# -------------------------------------------------------------
def get_external_sources(platform: str = "") -> List[dict]:
    ext_file = getattr(config, "EXTERNAL_SOURCES_FILE", "external_sources.json")
    with _EXT_SOURCES_LOCK:
        items = []
        if os.path.exists(ext_file):
            try:
                with open(ext_file, "r", encoding="utf-8") as f:
                    items = json.load(f)
            except Exception:
                items = []
        else:
            items = [dict(x) for x in DEFAULT_EXTERNAL_SOURCES]
            try:
                with open(ext_file, "w", encoding="utf-8") as f:
                    json.dump(items, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

    plat = (platform or "").strip().lower()
    if plat and plat != "all":
        return [s for s in items if (s.get("platform") or "").lower() == plat]
    return items


def _normalize_external_source_input(platform: str, value: str, source_type: str = "") -> tuple[str, str, str]:
    """返回 (normalized_source_type, normalized_value, display_name)"""
    plat = (platform or "").strip().lower()
    val = (value or "").strip()
    st = (source_type or "").strip().lower()

    if plat == "reddit":
        val_low = val.lower().lstrip("/")
        if st in ("popular", "trending", "hot") or val_low in ("popular", "r/popular", "all", "r/all", "hot", "trending", "热榜", "热门", "受欢迎榜"):
            if val_low in ("all", "r/all"):
                return "popular", "r/all", "Reddit 全站热榜 (r/all)"
            return "popular", "r/popular", "Reddit 受欢迎榜 (r/popular)"
        m = re.search(r"reddit\.com/r/([A-Za-z0-9_]+)", val, re.I)
        if m:
            sub = m.group(1)
            if sub.lower() in ("popular", "all"):
                return "popular", f"r/{sub.lower()}", f"Reddit 热榜 (r/{sub.lower()})"
            return "subreddit", f"r/{sub}", f"r/{sub}"
        if val.lower().startswith("r/") or (not st or st == "subreddit") and re.match(r"^[A-Za-z0-9_]{2,40}$", val.lstrip("r/")):
            sub = val.lstrip("/").replace("r/", "", 1) if val.lower().startswith("r/") else val
            return "subreddit", f"r/{sub}", f"r/{sub}"
        return "search", val, f"Reddit: {val}"

    if plat == "youtube":
        val_low = val.lower().strip()
        if st in ("trending", "popular", "hot") or val_low in ("trending", "popular", "hot", "discover", "热榜", "热门", "受欢迎榜", "#shorts", "#trending"):
            if val_low in ("", "trending", "popular", "hot", "discover", "热榜", "热门", "受欢迎榜", "#trending"):
                return "trending", "trending", "YouTube Shorts 热门榜"
            tag = val.lstrip("#").strip()
            disp = "全球热播 Shorts (#shorts)" if tag.lower() == "shorts" else f"Shorts 热门 #{tag}"
            return "trending", tag, disp
        ht_m = re.search(r"youtube\.com/hashtag/([A-Za-z0-9_.-]+)", val, re.I)
        if ht_m:
            tag = ht_m.group(1)
            return "trending", tag, f"Shorts 热门 #{tag}"
        if val.startswith("http://") or val.startswith("https://"):
            if "/shorts/" in val:
                return "url", val, val.split("youtube.com/")[-1][:36]
            if "/shorts" in val or "/videos" in val or "/@" in val or "/channel/" in val or "/c/" in val:
                handle_m = re.search(r"youtube\.com/(@[A-Za-z0-9_.-]+)", val)
                disp = f"{handle_m.group(1)} (Shorts)" if handle_m else val.split("youtube.com/")[-1][:30]
                norm_u = re.sub(r"/(videos|streams|playlists)/?$", "", val.rstrip("/"))
                if not norm_u.endswith("/shorts"):
                    norm_u = f"{norm_u}/shorts"
                return "channel", norm_u, disp
            return "url", val, val[:36]
        if val.startswith("@"):
            return "channel", f"https://www.youtube.com/{val}/shorts", f"{val} (Shorts)"
        return "search", val, f"Shorts: {val}"

    if plat == "tiktok":
        val_low = val.lower().strip()
        if st in ("explore", "trending", "popular", "hot") or val_low in ("explore", "hot", "trending", "popular", "discover", "热门", "发现", "热榜", "受欢迎榜"):
            if val_low in ("trending", "popular", "热榜", "受欢迎榜") or st in ("trending", "popular"):
                return "explore", "trending", "TikTok 受欢迎热榜 (按互动)"
            return "explore", "explore", "TikTok 热门发现榜"
        if val.startswith("http://") or val.startswith("https://"):
            if "/explore" in val:
                return "explore", "explore", "TikTok 热门发现榜"
            handle_m = re.search(r"tiktok\.com/(@[A-Za-z0-9_.-]+)", val)
            disp = handle_m.group(1) if handle_m else val[:36]
            return "channel" if "/video/" not in val else "url", val, disp
        if val.startswith("@"):
            return "channel", f"https://www.tiktok.com/{val}", val
        return "search", val.lstrip("#"), f"TikTok: {val}"

    return st or "search", val, val


def add_external_source(
    platform: str,
    value: str,
    source_type: str = "",
    name: str = "",
    category: str = "",
    min_score: int = 0,
) -> dict:
    plat = (platform or "").strip().lower()
    if plat not in ("reddit", "youtube", "tiktok"):
        raise ValueError(f"不支持的外部平台: {platform}")
    raw_val = (value or "").strip()
    if not raw_val:
        raise ValueError("采集源地址或关键词不能为空")

    norm_type, norm_val, default_name = _normalize_external_source_input(plat, raw_val, source_type)
    disp_name = (name or "").strip() or default_name
    cat = (category or "").strip() or {
        "reddit": "Reddit 精选",
        "youtube": "YouTube 视频",
        "tiktok": "TikTok 热门",
    }[plat]

    ext_file = getattr(config, "EXTERNAL_SOURCES_FILE", "external_sources.json")
    items = get_external_sources()
    src_id = f"ext_{plat}_{_safe_slug(norm_val, 36).lower()}"

    with _EXT_SOURCES_LOCK:
        updated = None
        for item in items:
            if item.get("id") == src_id or (
                item.get("platform") == plat and (item.get("value") or "").lower() == norm_val.lower()
            ):
                item["source_type"] = norm_type
                item["value"] = norm_val
                item["name"] = disp_name
                item["category"] = cat
                item["min_score"] = int(min_score or 0)
                updated = item
                break
        if updated is None:
            updated = {
                "id": src_id,
                "platform": plat,
                "source_type": norm_type,
                "value": norm_val,
                "name": disp_name,
                "category": cat,
                "min_score": int(min_score or 0),
                "items_count": 0,
                "added_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
            items.insert(0, updated)

        with open(ext_file, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
    return updated


def delete_external_source(source_id: str) -> bool:
    ext_file = getattr(config, "EXTERNAL_SOURCES_FILE", "external_sources.json")
    items = get_external_sources()
    clean_id = (source_id or "").strip()
    new_items = [s for s in items if s.get("id") != clean_id]
    if len(new_items) == len(items):
        return False
    with _EXT_SOURCES_LOCK:
        with open(ext_file, "w", encoding="utf-8") as f:
            json.dump(new_items, f, ensure_ascii=False, indent=2)
    return True


def update_external_source_count(source_id: str, count: int):
    ext_file = getattr(config, "EXTERNAL_SOURCES_FILE", "external_sources.json")
    items = get_external_sources()
    changed = False
    for s in items:
        if s.get("id") == source_id:
            s["items_count"] = int(count)
            changed = True
            break
    if changed:
        with _EXT_SOURCES_LOCK:
            with open(ext_file, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=2)


# -------------------------------------------------------------
# 2. URL 平台自动识别
# -------------------------------------------------------------
def detect_url_platform(url: str) -> str:
    u = (url or "").strip().lower()
    if "reddit.com" in u or "redd.it" in u:
        return "reddit"
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "tiktok.com" in u:
        return "tiktok"
    if "x.com/" in u or "twitter.com/" in u or re.match(r"^\d{10,25}$", u):
        return "x"
    return "x"


# -------------------------------------------------------------
# 3. Reddit 语料采集器 (官方公开 JSON API，无登录墙)
# -------------------------------------------------------------
def _reddit_headers() -> dict:
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }


def _parse_reddit_post(post: dict, channel_hint: str = "") -> Optional[dict]:
    if not isinstance(post, dict):
        return None
    if post.get("stickied") and int(post.get("score") or 0) < 50:
        return None

    pid = str(post.get("id") or "").strip()
    if not pid:
        return None

    subreddit = str(post.get("subreddit") or "").strip() or channel_hint.lstrip("r/")
    author = str(post.get("author") or "[deleted]").strip()
    title = html.unescape(str(post.get("title") or "").strip())
    selftext = html.unescape(str(post.get("selftext") or "").strip())
    permalink = str(post.get("permalink") or f"/r/{subreddit}/comments/{pid}/")
    post_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink

    text_parts = [title] if title else []
    if selftext and selftext not in ("[removed]", "[deleted]"):
        text_parts.append(selftext[:1600])
    full_text = "\n\n".join(text_parts).strip()

    images: List[str] = []
    videos: List[dict] = []

    # 1) 提取视频 (兼容 crosspost)
    media_holders = [post]
    if isinstance(post.get("crosspost_parent_list"), list):
        media_holders.extend(post["crosspost_parent_list"])

    poster_url = ""
    for holder in media_holders:
        if not isinstance(holder, dict):
            continue
        preview = holder.get("preview") or {}
        p_imgs = preview.get("images") or []
        if p_imgs and isinstance(p_imgs[0], dict):
            src_info = (p_imgs[0].get("source") or {})
            if src_info.get("url"):
                poster_url = html.unescape(src_info["url"])

        for media_key in ("secure_media", "media"):
            m_obj = holder.get(media_key)
            if isinstance(m_obj, dict) and isinstance(m_obj.get("reddit_video"), dict):
                rv = m_obj["reddit_video"]
                v_src = rv.get("fallback_url") or rv.get("hls_url") or ""
                if v_src:
                    videos.append({
                        "src": html.unescape(v_src),
                        "poster": poster_url,
                        "duration": int(rv.get("duration") or 0),
                        "platform": "reddit",
                        "download_url": post_url,
                    })
                    break
        if videos:
            break

    # 2) 提取图片 (Gallery 或直链图或 Preview)
    if post.get("is_gallery") and isinstance(post.get("media_metadata"), dict):
        gallery_order = [g.get("media_id") for g in ((post.get("gallery_data") or {}).get("items") or []) if isinstance(g, dict)]
        keys = gallery_order or list(post["media_metadata"].keys())
        for mk in keys:
            meta = post["media_metadata"].get(mk)
            if isinstance(meta, dict) and meta.get("status") == "valid":
                s_obj = meta.get("s") or {}
                u = s_obj.get("u") or s_obj.get("gif")
                if u:
                    images.append(html.unescape(u))
    else:
        ext_url = str(post.get("url_overridden_by_dest") or post.get("url") or "").strip()
        if any(ext_url.lower().split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif")):
            images.append(ext_url)
        elif not videos and poster_url and post.get("post_hint") in ("image", "link", "rich:video"):
            images.append(poster_url)

    score = int(post.get("score") or 0)
    num_comments = int(post.get("num_comments") or 0)
    upvote_ratio = float(post.get("upvote_ratio") or 0.0)
    created_utc = float(post.get("created_utc") or time.time())
    raw_time = datetime.fromtimestamp(created_utc, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    sr_detail = post.get("sr_detail") if isinstance(post.get("sr_detail"), dict) else {}
    raw_avatar = html.unescape(str(
        post.get("snoovatar_img")
        or post.get("icon_img")
        or sr_detail.get("community_icon")
        or sr_detail.get("icon_img")
        or ""
    ).strip())
    avatar_url = raw_avatar if raw_avatar.startswith("http") else ""

    return {
        "id": f"reddit_{pid}",
        "source": "reddit",
        "source_platform": "reddit",
        "source_channel": f"r/{subreddit}",
        "source_url": post_url,
        "author": author,
        "author_name": f"r/{subreddit} · u/{author}",
        "author_url": f"https://www.reddit.com/user/{author}",
        "author_avatar": avatar_url,
        "title": title,
        "tweet_url": post_url,
        "tweet_text": full_text,
        "likes": score,
        "replies": num_comments,
        "retweets": 0,
        "shares": 0,
        "quotes": 0,
        "bookmarks": 0,
        "views": max(score * 35, num_comments * 250),
        "video_views": max(score * 35, num_comments * 250) if videos else 0,
        "platform_metrics": {
            "upvotes": score,
            "comments": num_comments,
            "upvote_ratio": round(upvote_ratio * 100),
            "subreddit": f"r/{subreddit}",
            "domain": str(post.get("domain") or ""),
        },
        "images": images[:4],
        "videos": videos[:1],
        "created_at": datetime.fromtimestamp(created_utc).strftime("%m-%d %H:%M"),
        "raw_time": raw_time,
        "target_username": f"r/{subreddit}",
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def _reddit_get_json(url: str) -> dict:
    proxies = config.get_requests_proxies(url)
    last_err = None
    for candidate in (url, url.replace("https://www.reddit.com", "https://old.reddit.com")):
        try:
            resp = requests.get(candidate, headers=_reddit_headers(), proxies=proxies, timeout=(10, 20))
            if resp.status_code == 200:
                return resp.json()
            last_err = f"HTTP {resp.status_code}"
        except Exception as e:
            last_err = str(e)
    raise RuntimeError(f"Reddit 请求失败: {last_err}")


def _parse_reddit_dom_posts(raw_posts: list, channel_hint: str = "", min_score: int = 0, max_count: int = 12) -> List[dict]:
    items: List[dict] = []
    seen = set()
    for p in (raw_posts or []):
        if not isinstance(p, dict):
            continue
        raw_id = str(p.get("id") or "").strip()
        pid = raw_id.replace("t3_", "", 1)
        if not pid or pid in seen:
            continue

        title = html.unescape(str(p.get("title") or "").strip())
        if not title:
            continue
        seen.add(pid)

        subreddit = str(p.get("subreddit") or "").strip().lstrip("r/") or channel_hint.lstrip("r/") or "popular"
        author = str(p.get("author") or "redditor").strip().lstrip("u/")
        permalink = str(p.get("permalink") or f"/r/{subreddit}/comments/{pid}/")
        post_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink

        try:
            score = int(float(str(p.get("score") or "0").replace(",", "")))
        except Exception:
            score = 0
        try:
            num_comments = int(float(str(p.get("comments") or "0").replace(",", "")))
        except Exception:
            num_comments = 0

        if min_score and score < int(min_score):
            continue

        body_text = html.unescape(str(p.get("body") or "").strip())
        full_text = f"{title}\n\n{body_text[:1600]}".strip() if body_text else title

        images: List[str] = []
        for u in (p.get("imgs") or []):
            if isinstance(u, str) and u.startswith("http") and u not in images:
                images.append(html.unescape(u))
        c_href = str(p.get("contentHref") or "").strip()
        if c_href.startswith("http") and ("i.redd.it/" in c_href or any(c_href.lower().split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"))):
            if c_href not in images:
                images.insert(0, html.unescape(c_href))

        videos: List[dict] = []
        mp4_best = ""
        vid_dur = 0
        pack_raw = str(p.get("packJson") or "").strip()
        if pack_raw:
            try:
                pack = json.loads(pack_raw)
                pb = pack.get("playbackMp4s") or {}
                vid_dur = int(pb.get("duration") or 0)
                perms = pb.get("permutations") or []
                if isinstance(perms, list):
                    for perm in reversed(perms):
                        u = ((perm or {}).get("source") or {}).get("url") or ""
                        if isinstance(u, str) and u.startswith("http"):
                            mp4_best = html.unescape(u)
                            break
            except Exception:
                pass

        vid_src = mp4_best or str(p.get("vidSrc") or "").strip()
        poster = str(p.get("poster") or "").strip() or (images[0] if images else "")
        if vid_src:
            videos.append({
                "src": html.unescape(vid_src),
                "hls_url": html.unescape(str(p.get("vidSrc") or "").strip()),
                "mp4_url": mp4_best,
                "poster": html.unescape(poster),
                "duration": vid_dur,
                "platform": "reddit",
                "download_url": mp4_best or html.unescape(str(p.get("vidSrc") or post_url)),
            })

        created_iso = str(p.get("created") or "").strip()
        if created_iso:
            try:
                dt = datetime.fromisoformat(created_iso.replace("Z", "+00:00"))
                raw_time = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                created_disp = dt.astimezone().strftime("%m-%d %H:%M")
            except Exception:
                raw_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                created_disp = "Reddit"
        else:
            raw_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            created_disp = "Reddit"

        raw_avatar = html.unescape(str(p.get("avatar") or "").strip())
        avatar_url = raw_avatar if raw_avatar.startswith("http") else ""

        items.append({
            "id": f"reddit_{pid}",
            "source": "reddit",
            "source_platform": "reddit",
            "source_channel": f"r/{subreddit}",
            "source_url": post_url,
            "author": author,
            "author_name": f"r/{subreddit} · u/{author}",
            "author_url": f"https://www.reddit.com/user/{author}",
            "author_avatar": avatar_url,
            "title": title,
            "tweet_url": post_url,
            "tweet_text": full_text,
            "likes": score,
            "replies": num_comments,
            "retweets": 0,
            "shares": 0,
            "quotes": 0,
            "bookmarks": 0,
            "views": max(score * 35, num_comments * 250),
            "video_views": max(score * 35, num_comments * 250) if videos else 0,
            "platform_metrics": {
                "upvotes": score,
                "comments": num_comments,
                "upvote_ratio": 95,
                "subreddit": f"r/{subreddit}",
                "domain": str(p.get("postType") or ""),
            },
            "images": images[:4],
            "videos": videos[:1],
            "created_at": created_disp,
            "raw_time": raw_time,
            "target_username": f"r/{subreddit}",
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
        if len(items) >= max_count:
            break
    return items


def _fetch_reddit_via_playwright(target_url: str, channel_hint: str = "", min_score: int = 0, max_count: int = 12) -> List[dict]:
    """当 Reddit .json 接口返回 403 时，通过 Playwright 无头浏览器读取 shreddit-post DOM 与视频流"""
    raw_posts: list = []
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = config.launch_browser_with_fallback(
                p,
                headless=True,
                args=["--headless=new", "--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1366, "height": 900},
                locale="en-US",
            )
            page = context.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            page.goto(target_url, wait_until="domcontentloaded", timeout=28000)
            page.wait_for_timeout(3200)
            scroll_rounds = max(4, min(35, int(max_count or 12) // 3 + 5))
            extract_js = """() => {
                return Array.from(document.querySelectorAll('shreddit-post')).map(el => {
                    const imgs = Array.from(el.querySelectorAll('img')).map(i => i.src || i.getAttribute('src') || '')
                        .filter(s => s && !s.includes('avatar') && !s.includes('icon') && !s.includes('emoji') && (s.includes('redd.it') || s.includes('redditmedia')));
                    const player = el.querySelector('shreddit-player, shreddit-player-2, video');
                    const vidSrc = player ? (player.getAttribute('src') || (player.querySelector('source') && player.querySelector('source').src) || '') : '';
                    const poster = player ? (player.getAttribute('poster') || '') : '';
                    const packJson = player ? (player.getAttribute('packaged-media-json') || '') : '';
                    const bodyEl = el.querySelector('[slot="text-body"], [data-post-click-location="text-body"]');
                    const avatarEl = el.querySelector('img[alt*="icon"], img[alt*="avatar"], faceplate-img[src*="styles.redditmedia.com"], shreddit-subreddit-icon img');
                    const avatarUrl = el.getAttribute('icon') || (avatarEl ? (avatarEl.src || avatarEl.getAttribute('src') || '') : '');
                    return {
                        id: el.getAttribute('id') || '',
                        title: el.getAttribute('post-title') || '',
                        author: el.getAttribute('author') || '',
                        subreddit: el.getAttribute('subreddit-name') || '',
                        score: el.getAttribute('score') || '0',
                        comments: el.getAttribute('comment-count') || '0',
                        permalink: el.getAttribute('permalink') || '',
                        postType: el.getAttribute('post-type') || '',
                        contentHref: el.getAttribute('content-href') || '',
                        created: el.getAttribute('created-timestamp') || '',
                        body: bodyEl ? (bodyEl.innerText || '') : '',
                        avatar: avatarUrl,
                        imgs: imgs.slice(0, 4),
                        vidSrc: vidSrc,
                        poster: poster,
                        packJson: packJson,
                    };
                });
            }"""
            collected_map = {}
            no_growth = 0
            for step in range(scroll_rounds + 1):
                try:
                    batch = page.evaluate(extract_js)
                    prev_len = len(collected_map)
                    for p_item in (batch or []):
                        pid = str(p_item.get("id") or p_item.get("permalink") or "").strip()
                        if pid and pid not in collected_map:
                            collected_map[pid] = p_item
                    if len(collected_map) >= max_count + 15:
                        break
                    if step > 0 and len(collected_map) == prev_len:
                        no_growth += 1
                        if no_growth >= 3:
                            break
                    else:
                        no_growth = 0
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1600)
                except Exception:
                    break
            raw_posts = list(collected_map.values())
            browser.close()
    except Exception:
        return []
    return _parse_reddit_dom_posts(raw_posts, channel_hint=channel_hint, min_score=min_score, max_count=max_count)


def _fetch_reddit_via_rss(rss_url: str, channel_hint: str = "", max_count: int = 12) -> List[dict]:
    """Reddit .rss XML 兜底（当无浏览器或页面挑战失败时仍可提取公开热帖）"""
    import xml.etree.ElementTree as ET
    try:
        resp = requests.get(
            rss_url,
            headers={"User-Agent": "script:xspuerman:v1.8"},
            proxies=config.get_requests_proxies(rss_url),
            timeout=(10, 15),
        )
        if resp.status_code != 200 or "<entry>" not in resp.text:
            return []
        root = ET.fromstring(resp.text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        items: List[dict] = []
        for entry in root.findall("a:entry", ns)[:max_count]:
            eid = (entry.findtext("a:id", "", ns) or "").replace("t3_", "").strip()
            title = html.unescape((entry.findtext("a:title", "", ns) or "").strip())
            if not eid or not title:
                continue
            link_el = entry.find("a:link", ns)
            post_url = (link_el.attrib.get("href") if link_el is not None else "") or ""
            author_name = (entry.findtext("a:author/a:name", "", ns) or "/u/redditor").replace("/u/", "").strip()
            cat_el = entry.find("a:category", ns)
            sub = ((cat_el.attrib.get("term") if cat_el is not None else "") or channel_hint).lstrip("r/") or "popular"
            updated = (entry.findtext("a:updated", "", ns) or "").strip()
            content_html = entry.findtext("a:content", "", ns) or ""
            imgs = re.findall(r'https://(?:i\.redd\.it|preview\.redd\.it|external-preview\.redd\.it)/[^\s"\'<>]+', html.unescape(content_html))
            clean_imgs = []
            for iu in imgs:
                if iu not in clean_imgs and not any(b in iu for b in ("avatar", "emoji", "icon")):
                    clean_imgs.append(iu)
            plain_body = html.unescape(re.sub(r"<[^>]+>", " ", content_html))
            plain_body = re.sub(r"\s*submitted by\s+/u/.*$", "", plain_body, flags=re.I).strip()
            full_text = f"{title}\n\n{plain_body[:1200]}".strip() if plain_body else title
            items.append({
                "id": f"reddit_{eid}",
                "source": "reddit",
                "source_platform": "reddit",
                "source_channel": f"r/{sub}",
                "source_url": post_url,
                "author": author_name,
                "author_name": f"r/{sub} · u/{author_name}",
                "author_url": f"https://www.reddit.com/user/{author_name}",
                "author_avatar": "",
                "title": title,
                "tweet_url": post_url,
                "tweet_text": full_text,
                "likes": 0,
                "replies": 0,
                "retweets": 0,
                "shares": 0,
                "quotes": 0,
                "bookmarks": 0,
                "views": 0,
                "video_views": 0,
                "platform_metrics": {"upvotes": 0, "comments": 0, "upvote_ratio": 0, "subreddit": f"r/{sub}", "domain": "rss"},
                "images": clean_imgs[:4],
                "videos": [],
                "created_at": "Reddit",
                "raw_time": updated or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "target_username": f"r/{sub}",
                "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            })
        return items
    except Exception:
        return []


def fetch_reddit_source(
    value: str,
    source_type: str = "subreddit",
    time_range: str = "7d",
    min_score: int = 0,
    max_count: int = 12,
) -> dict:
    t_map = {"24h": "day", "7d": "week", "30d": "month", "all": "all"}
    t_param = t_map.get((time_range or "7d").lower(), "all")
    limit = min(max(int(max_count or 12) * 2, 25), 100)

    clean_val = (value or "").strip()
    val_low = clean_val.lower().lstrip("/")
    is_popular_feed = source_type in ("popular", "trending", "hot") or val_low in ("popular", "r/popular", "all", "r/all", "hot", "trending", "热榜", "热门", "受欢迎榜")
    is_sub = is_popular_feed or source_type == "subreddit" or clean_val.lower().startswith("r/")
    if is_sub:
        if is_popular_feed:
            sub = "all" if val_low in ("all", "r/all") else "popular"
            channel_hint = "Reddit 全站热榜" if sub == "all" else "Reddit 受欢迎榜"
        else:
            sub = clean_val.lstrip("/").replace("r/", "", 1).split("/")[0]
            channel_hint = f"r/{sub}"
        json_url = f"https://www.reddit.com/r/{urllib.parse.quote(sub)}/top.json?t={t_param}&limit={limit}&raw_json=1&sr_detail=1"
        web_url = f"https://www.reddit.com/r/{urllib.parse.quote(sub)}/top/?t={t_param}"
        rss_url = f"https://www.reddit.com/r/{urllib.parse.quote(sub)}/top.rss?t={t_param}&limit={limit}"
    else:
        q = urllib.parse.quote(clean_val)
        json_url = f"https://www.reddit.com/search.json?q={q}&sort=top&t={t_param}&limit={limit}&raw_json=1&sr_detail=1"
        web_url = f"https://www.reddit.com/search/?q={q}&type=posts&sort=top&t={t_param}"
        rss_url = f"https://www.reddit.com/search.rss?q={q}&sort=top&t={t_param}&limit={limit}"
        channel_hint = clean_val

    fixed_group = ""
    if not is_sub:
        fixed_group = f"搜索: {clean_val}"
    elif is_popular_feed:
        fixed_group = channel_hint

    def _finalize_reddit(res_items: List[dict]) -> dict:
        if fixed_group:
            for it in res_items:
                it["source_channel"] = fixed_group
                it["target_username"] = fixed_group
        return {"items": res_items, "error": ""}

    # 1. 先试官方 JSON API（带多页自动翻页，确保满足用户的单源采集数量）
    try:
        items = []
        seen_ids = set()
        after = None
        max_pages = max(2, min(8, int(max_count or 30) // 20 + 2))
        for _ in range(max_pages):
            page_url = json_url + (f"&after={after}" if after else "")
            data = _reddit_get_json(page_url)
            d_obj = data.get("data") if isinstance(data, dict) else {}
            children = (d_obj.get("children") or []) if isinstance(d_obj, dict) else []
            if not children:
                break
            for ch in children:
                post_data = ch.get("data") if isinstance(ch, dict) else None
                parsed = _parse_reddit_post(post_data, channel_hint=channel_hint)
                if not parsed:
                    continue
                pid = parsed.get("id") or parsed.get("tweet_url")
                if pid and pid in seen_ids:
                    continue
                if min_score and parsed["likes"] < int(min_score):
                    continue
                if pid:
                    seen_ids.add(pid)
                items.append(parsed)
                if len(items) >= max_count:
                    break
            if len(items) >= max_count:
                break
            after = d_obj.get("after")
            if not after:
                break
        if items:
            return _finalize_reddit(items[:max_count])
    except Exception:
        pass

    # 2. .json 被 403 拦截时，自动切换 Playwright 无头渲染读取 shreddit-post（含评分/图片/视频MP4）
    pw_items = _fetch_reddit_via_playwright(web_url, channel_hint=channel_hint, min_score=min_score, max_count=max_count)
    if not pw_items and min_score > 0:
        pw_items = _fetch_reddit_via_playwright(web_url, channel_hint=channel_hint, min_score=0, max_count=max_count)
    if not pw_items and not is_sub:
        # Reddit 对未登录 /search/ 页面存在风控拦截，自动降级从 r/all 热门榜中按关键词匹配提取
        all_url = f"https://www.reddit.com/r/all/top/?t={t_param}"
        pool = _fetch_reddit_via_playwright(all_url, channel_hint="r/all", min_score=0, max_count=max(24, max_count * 3))
        if pool:
            kws = [k.lower() for k in re.split(r"\s+", clean_val) if len(k) >= 2]
            matched = [
                it for it in pool
                if any(k in (it.get("title", "") + " " + it.get("tweet_text", "") + " " + it.get("source_channel", "")).lower() for k in kws)
            ]
            pw_items = (matched or pool)[:max_count]
    if pw_items:
        if len(pw_items) < max_count:
            seen_ids = {it.get("id") for it in pw_items if it.get("id")}
            for r_it in _fetch_reddit_via_rss(rss_url, channel_hint=channel_hint, max_count=min(max_count * 2, 100)):
                if r_it.get("id") and r_it["id"] not in seen_ids:
                    seen_ids.add(r_it["id"])
                    pw_items.append(r_it)
                if len(pw_items) >= max_count:
                    break
        return _finalize_reddit(pw_items)

    # 3. 最后尝试官方公开 RSS XML 兜底
    rss_items = _fetch_reddit_via_rss(rss_url, channel_hint=channel_hint, max_count=max_count)
    if rss_items:
        return _finalize_reddit(rss_items)

    return {"items": [], "error": f"未能从 Reddit ({channel_hint}) 获取帖子，请检查代理是否可访问 reddit.com"}


def fetch_reddit_single_url(url: str) -> Optional[dict]:
    clean = (url or "").strip().split("?")[0].rstrip("/")
    try:
        json_url = f"{clean}.json?raw_json=1"
        data = _reddit_get_json(json_url)
        if isinstance(data, list) and data:
            children = ((data[0].get("data") or {}).get("children") or [])
            if children and isinstance(children[0], dict):
                parsed = _parse_reddit_post(children[0].get("data"))
                if parsed:
                    return parsed
    except Exception:
        pass
    pw_items = _fetch_reddit_via_playwright(clean, max_count=1)
    return pw_items[0] if pw_items else None


# -------------------------------------------------------------
# 4. YouTube 语料采集器 (yt-dlp Python API)
# -------------------------------------------------------------
def _build_ytdlp_base_opts(quiet: bool = True) -> dict:
    opts = {
        "quiet": quiet,
        "no_warnings": True,
        "ignoreerrors": True,
        "socket_timeout": 20,
        "retries": 2,
    }
    proxy_url = config.get_proxy_url()
    if proxy_url:
        opts["proxy"] = proxy_url
    ffmpeg_path = _find_ffmpeg_path()
    if ffmpeg_path:
        opts["ffmpeg_location"] = os.path.dirname(ffmpeg_path)
    return opts


def _parse_youtube_entry(entry: dict, channel_hint: str = "") -> Optional[dict]:
    if not isinstance(entry, dict):
        return None
    vid = str(entry.get("id") or "").strip()
    if not vid:
        return None
    webpage_url = str(entry.get("webpage_url") or entry.get("url") or f"https://www.youtube.com/watch?v={vid}")
    if not webpage_url.startswith("http"):
        webpage_url = f"https://www.youtube.com/watch?v={vid}"

    title = str(entry.get("title") or "").strip()
    desc = str(entry.get("description") or "").strip()
    text_parts = [title] if title else []
    if desc:
        clean_desc = re.sub(r"\n{3,}", "\n\n", desc)[:900].strip()
        if clean_desc:
            text_parts.append(clean_desc)

    uploader = str(entry.get("channel") or entry.get("uploader") or channel_hint or "YouTube Creator").strip()
    uploader_id = str(entry.get("uploader_id") or entry.get("channel_id") or uploader).strip()
    channel_url = str(entry.get("channel_url") or entry.get("uploader_url") or "")
    duration = int(entry.get("duration") or 0)
    is_short = "/shorts/" in webpage_url or (0 < duration <= 62)

    thumb = str(entry.get("thumbnail") or "").strip()
    if not thumb and isinstance(entry.get("thumbnails"), list) and entry["thumbnails"]:
        thumb = str((entry["thumbnails"][-1] or {}).get("url") or "")
    if not thumb:
        thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

    views = int(entry.get("view_count") or 0)
    likes = int(entry.get("like_count") or 0)
    comments = int(entry.get("comment_count") or 0)
    raw_time = _format_upload_date(entry.get("upload_date"), entry.get("timestamp"))
    dur_str = _format_duration(duration)
    channel_badge = uploader_id if uploader_id.startswith("@") else uploader

    yt_avatar = str(entry.get("channel_thumbnail") or entry.get("uploader_avatar") or "").strip()

    return {
        "id": f"youtube_{vid}",
        "source": "youtube",
        "source_platform": "youtube",
        "source_channel": channel_badge or channel_hint,
        "source_url": webpage_url,
        "author": uploader_id.lstrip("@") or uploader,
        "author_name": uploader,
        "author_url": channel_url or webpage_url,
        "author_avatar": yt_avatar if yt_avatar.startswith("http") else "",
        "title": title,
        "tweet_url": webpage_url,
        "tweet_text": "\n\n".join(text_parts).strip(),
        "likes": likes,
        "replies": comments,
        "retweets": 0,
        "shares": 0,
        "quotes": 0,
        "bookmarks": 0,
        "views": views,
        "video_views": views,
        "platform_metrics": {
            "views": views,
            "likes": likes,
            "comments": comments,
            "duration": duration,
            "duration_str": dur_str,
            "is_short": is_short,
        },
        "images": [thumb] if thumb else [],
        "videos": [{
            "src": webpage_url,
            "poster": thumb,
            "duration": duration,
            "duration_str": dur_str,
            "platform": "youtube",
            "download_url": webpage_url,
        }],
        "created_at": dur_str or "YouTube",
        "raw_time": raw_time,
        "target_username": channel_badge or channel_hint,
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def fetch_youtube_source(
    value: str,
    source_type: str = "search",
    time_range: str = "7d",
    max_count: int = 8,
) -> dict:
    """采集 YouTube Shorts（支持热门/受欢迎榜、频道 /shorts 标签页或 Shorts 搜索，支持并发提速与时间窗筛选）"""
    clean_val = (value or "").strip()
    val_low = clean_val.lower()
    tr_low = (time_range or "all").lower()
    cutoff_map = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
    cutoff_sec = cutoff_map.get(tr_low, 0)
    now_ts = time.time()

    is_search = False
    is_trending = source_type in ("trending", "popular", "hot") or val_low in ("trending", "popular", "hot", "discover", "热榜", "热门", "受欢迎榜", "#trending")
    pool_targets: List[str] = []

    if is_trending:
        tag = clean_val.lstrip("#").strip()
        # 按时间窗补充 YouTube 时效 Shorts 检索池，解决纯 hashtag 榜大量老视频在“最近30天/7天”被过滤的问题
        tr_sp_map = {"24h": "EgYIAhABGAE%3D", "7d": "EgYIAxABGAE%3D", "30d": "EgYIBBABGAE%3D"}
        tr_sp = tr_sp_map.get(tr_low, "")
        if not tag or tag.lower() in ("trending", "popular", "hot", "discover", "热榜", "热门", "受欢迎榜"):
            channel_hint = "YouTube Shorts 热门榜"
            if tr_sp:
                pool_targets.extend([
                    f"https://www.youtube.com/results?search_query=%23shorts&sp={tr_sp}",
                    f"https://www.youtube.com/results?search_query=viral+shorts&sp={tr_sp}",
                    "https://www.youtube.com/hashtag/trending/shorts",
                    "https://www.youtube.com/hashtag/shorts/shorts",
                ])
            else:
                pool_targets.extend([
                    "https://www.youtube.com/hashtag/trending/shorts",
                    "https://www.youtube.com/hashtag/shorts/shorts",
                    "https://www.youtube.com/hashtag/viral/shorts",
                ])
            target = pool_targets[0]
            fallback_target = "https://www.youtube.com/hashtag/shorts/shorts"
        else:
            target = f"https://www.youtube.com/hashtag/{urllib.parse.quote(tag)}/shorts"
            pool_targets.append(target)
            if tr_sp:
                pool_targets.append(f"https://www.youtube.com/results?search_query=%23{urllib.parse.quote(tag)}+%23shorts&sp={tr_sp}")
            pool_targets.append("https://www.youtube.com/hashtag/shorts/shorts")
            fallback_target = "https://www.youtube.com/hashtag/shorts/shorts"
            channel_hint = "全球热播 Shorts (#shorts)" if tag.lower() == "shorts" else f"Shorts 热门 #{tag}"
    elif source_type == "search" and not clean_val.startswith("http"):
        is_search = True
        tr_sp_map = {"24h": "EgYIAhABGAE%3D", "7d": "EgYIAxABGAE%3D", "30d": "EgYIBBABGAE%3D"}
        sp_val = tr_sp_map.get(tr_low, "EgQQARgB")
        q_enc = urllib.parse.quote(f"{clean_val} #shorts")
        target = f"https://www.youtube.com/results?search_query={q_enc}&sp={sp_val}"
        pool_targets.append(target)
        if sp_val != "EgQQARgB":
            pool_targets.append(f"https://www.youtube.com/results?search_query={q_enc}&sp=EgQQARgB")
        fallback_target = f"ytsearch{min(max(max_count * 3, 20), 60)}:{clean_val} #shorts"
        channel_hint = clean_val
    elif clean_val.startswith("@"):
        target = f"https://www.youtube.com/{clean_val}/shorts"
        pool_targets.append(target)
        fallback_target = ""
        channel_hint = clean_val
    else:
        norm_u = clean_val.rstrip("/")
        if ("/@" in norm_u or "/channel/" in norm_u or "/c/" in norm_u) and "/shorts" not in norm_u and "/watch" not in norm_u:
            norm_u = re.sub(r"/(videos|streams|playlists)$", "", norm_u) + "/shorts"
        target = norm_u
        pool_targets.append(target)
        fallback_target = ""
        channel_hint = clean_val

    # 先用 extract_flat 快速拉取更大候选池并去重
    flat_opts = _build_ytdlp_base_opts()
    flat_opts["extract_flat"] = "in_playlist"
    flat_opts["playlistend"] = min(max(int(max_count or 30) * 4, 100), 500)

    entries: List[dict] = []
    seen_flat_ids = set()
    need_flat_pool = max(max_count * 3 + 25, 100) if (is_trending or cutoff_sec > 0) else max(max_count * 2 + 10, 50)
    for t_url in pool_targets:
        try:
            with yt_dlp.YoutubeDL(flat_opts) as ydl:
                info = ydl.extract_info(t_url, download=False)
            cur_list = info.get("entries") if isinstance(info, dict) and "entries" in info else ([info] if isinstance(info, dict) else [])
            for e in (cur_list or []):
                if not isinstance(e, dict):
                    continue
                eid = str(e.get("id") or e.get("url") or "").strip()
                if eid and eid in seen_flat_ids:
                    continue
                if eid:
                    seen_flat_ids.add(eid)
                entries.append(e)
            if len(entries) >= need_flat_pool:
                break
        except Exception:
            continue

    if not entries and fallback_target:
        try:
            with yt_dlp.YoutubeDL(flat_opts) as ydl:
                info = ydl.extract_info(fallback_target, download=False)
            cur_list = info.get("entries") if isinstance(info, dict) and "entries" in info else ([info] if isinstance(info, dict) else [])
            entries = [e for e in (cur_list or []) if isinstance(e, dict)]
        except Exception:
            entries = []

    if not entries:
        return {"items": [], "error": "YouTube Shorts 未返回内容，请检查代理或频道地址"}

    # 并发提取详情（likes / upload_date / views / duration），将候选池元信息快速拉取入库
    cand_limit = min(len(entries), max(max_count * 4, 100) if (is_trending or cutoff_sec > 0) else (max_count * 2 + 20))
    candidates: List[tuple[dict, str, str]] = []
    for e in entries[:cand_limit]:
        vid_url = str(e.get("webpage_url") or e.get("url") or "").strip()
        vid_id = str(e.get("id") or "").strip()
        if vid_url and not vid_url.startswith("http"):
            vid_url = f"https://www.youtube.com/shorts/{vid_url}"
        elif "/shorts/" not in vid_url and vid_id and not is_search:
            vid_url = f"https://www.youtube.com/shorts/{vid_id}"
        flat_dur = int(e.get("duration") or 0)
        if (is_search or is_trending) and flat_dur > 95 and "/shorts/" not in vid_url:
            continue
        candidates.append((e, vid_url, vid_id))

    def _fetch_detail(entry_tuple: tuple[dict, str, str]) -> Optional[dict]:
        e, vid_url, vid_id = entry_tuple
        full_entry = e
        if vid_url and not e.get("upload_date"):
            try:
                with yt_dlp.YoutubeDL(_build_ytdlp_base_opts()) as d_ydl:
                    fetched = d_ydl.extract_info(vid_url, download=False)
                if isinstance(fetched, dict):
                    full_entry = fetched
            except Exception:
                pass

        parsed = _parse_youtube_entry(full_entry, channel_hint=channel_hint)
        if not parsed:
            return None

        dur_val = int((parsed.get("platform_metrics") or {}).get("duration") or 0)
        actual_vid = str(full_entry.get("id") or vid_id or "").strip()
        is_short_entry = "/shorts/" in (parsed.get("source_url") or "") or (0 < dur_val <= 95)
        if (is_search or is_trending) and not is_short_entry:
            return None
        if actual_vid and ("/shorts/" in target or is_short_entry) and "/shorts/" not in parsed["source_url"]:
            parsed["source_url"] = f"https://www.youtube.com/shorts/{actual_vid}"
            parsed["tweet_url"] = parsed["source_url"]
            if parsed.get("videos"):
                parsed["videos"][0]["src"] = parsed["source_url"]
                parsed["videos"][0]["download_url"] = parsed["source_url"]

        parsed["platform_metrics"]["is_short"] = True
        if is_trending:
            parsed["source_channel"] = channel_hint
            parsed["target_username"] = channel_hint
        elif is_search:
            parsed["source_channel"] = f"搜索: {clean_val}"
            parsed["target_username"] = parsed["source_channel"]
        elif channel_hint.startswith("@"):
            parsed["source_channel"] = channel_hint
            parsed["target_username"] = channel_hint
        return parsed

    all_parsed: List[dict] = []
    seen_parsed_ids = set()
    worker_cnt = min(16, max(1, len(candidates)))
    with ThreadPoolExecutor(max_workers=worker_cnt) as pool:
        futures = [pool.submit(_fetch_detail, c) for c in candidates]
        for fut in as_completed(futures):
            try:
                parsed = fut.result()
                if parsed and parsed["id"] not in seen_parsed_ids:
                    seen_parsed_ids.add(parsed["id"])
                    all_parsed.append(parsed)
            except Exception:
                pass

    items: List[dict] = all_parsed
    if cutoff_sec > 0 and all_parsed:
        recent_only = []
        for parsed in all_parsed:
            try:
                ts = datetime.fromisoformat(parsed["raw_time"].replace("Z", "+00:00")).timestamp()
                if now_ts - ts <= cutoff_sec:
                    recent_only.append(parsed)
            except Exception:
                pass
        if recent_only:
            items = recent_only

    if is_trending and items:
        items.sort(key=lambda x: (int(x.get("views") or 0), int(x.get("likes") or 0)), reverse=True)
    elif items:
        items.sort(key=lambda x: x.get("raw_time") or "", reverse=True)

    items = items[:max_count]

    if not items:
        return {"items": [], "error": f"未在 YouTube Shorts ({channel_hint}) 找到符合条件的短视频"}
    return {"items": items, "error": ""}


def fetch_youtube_single_url(url: str) -> Optional[dict]:
    opts = _build_ytdlp_base_opts()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if isinstance(info, dict):
        if "entries" in info and info["entries"]:
            info = info["entries"][0]
        return _parse_youtube_entry(info)
    return None


# -------------------------------------------------------------
# 5. TikTok 语料采集器 (yt-dlp + Playwright Hydration 兜底)
# -------------------------------------------------------------
def _parse_tiktok_entry(entry: dict, channel_hint: str = "") -> Optional[dict]:
    if not isinstance(entry, dict):
        return None
    vid = str(entry.get("id") or "").strip()
    if not vid:
        return None
    author = str(entry.get("uploader_id") or entry.get("creator") or entry.get("uploader") or channel_hint or "tiktok_user").strip().lstrip("@")
    author_name = str(entry.get("uploader") or f"@{author}").strip()
    webpage_url = str(entry.get("webpage_url") or entry.get("url") or f"https://www.tiktok.com/@{author}/video/{vid}")
    desc = str(entry.get("description") or entry.get("title") or "").strip()
    thumb = str(entry.get("thumbnail") or "").strip()
    if not thumb and isinstance(entry.get("thumbnails"), list) and entry["thumbnails"]:
        thumb = str((entry["thumbnails"][-1] or {}).get("url") or "")
    duration = int(entry.get("duration") or 0)
    dur_str = _format_duration(duration)
    views = int(entry.get("view_count") or 0)
    likes = int(entry.get("like_count") or 0)
    comments = int(entry.get("comment_count") or 0)
    shares = int(entry.get("repost_count") or 0)
    raw_time = _format_upload_date(entry.get("upload_date"), entry.get("timestamp"))

    return {
        "id": f"tiktok_{vid}",
        "source": "tiktok",
        "source_platform": "tiktok",
        "source_channel": f"@{author}" if author != "tiktok_user" else (channel_hint or "TikTok"),
        "source_url": webpage_url,
        "author": author,
        "author_name": author_name,
        "author_url": f"https://www.tiktok.com/@{author}",
        "author_avatar": "",
        "title": desc[:120],
        "tweet_url": webpage_url,
        "tweet_text": desc,
        "likes": likes,
        "replies": comments,
        "retweets": shares,
        "shares": shares,
        "quotes": 0,
        "bookmarks": 0,
        "views": views,
        "video_views": views,
        "platform_metrics": {
            "views": views,
            "likes": likes,
            "comments": comments,
            "shares": shares,
            "duration": duration,
            "duration_str": dur_str,
        },
        "images": [thumb] if thumb else [],
        "videos": [{
            "src": webpage_url,
            "poster": thumb,
            "duration": duration,
            "duration_str": dur_str,
            "platform": "tiktok",
            "download_url": webpage_url,
        }],
        "created_at": dur_str or "TikTok",
        "raw_time": raw_time,
        "target_username": f"@{author}",
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }


def _extract_tiktok_play_addr(vid_obj: dict) -> str:
    if not isinstance(vid_obj, dict):
        return ""
    pa = vid_obj.get("playAddr") or vid_obj.get("downloadAddr") or ""
    if isinstance(pa, str) and pa.startswith("http"):
        return pa
    for br in (vid_obj.get("bitrateInfo") or []):
        urls = ((br or {}).get("PlayAddr") or {}).get("UrlList") or []
        for u in urls:
            if isinstance(u, str) and u.startswith("http"):
                return u
    return ""


def _fetch_tiktok_via_playwright(
    target_url: str,
    channel_hint: str = "",
    max_count: int = 8,
    keyword_filter: str = "",
    sort_by_popularity: bool = False,
) -> List[dict]:
    """使用 --headless=new Playwright 捕获 TikTok /api/explore/item_list/、/api/post/item_list/ 与内嵌数据"""
    results: List[dict] = []
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = config.launch_browser_with_fallback(
                p,
                headless=True,
                args=["--headless=new", "--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                viewport={"width": 1366, "height": 900},
                locale="en-US",
            )
            page = context.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            captured_items: List[dict] = []

            def on_resp(resp):
                try:
                    u = resp.url
                    if "tiktok.com/api/" in u and any(
                        k in u for k in ("item_list", "explore", "search", "challenge", "recommend")
                    ):
                        body_bytes = resp.body()
                        payload = json.loads(body_bytes.decode("utf-8", "ignore"))
                        if isinstance(payload, dict):
                            item_list = payload.get("itemList") or payload.get("item_list") or []
                            if isinstance(item_list, list):
                                captured_items.extend(item_list)
                            data_arr = payload.get("data") or []
                            if isinstance(data_arr, list):
                                for d in data_arr:
                                    if isinstance(d, dict) and isinstance(d.get("item"), dict):
                                        captured_items.append(d["item"])
                except Exception:
                    pass

            page.on("response", on_resp)
            page.goto(target_url, wait_until="domcontentloaded", timeout=28000)
            page.wait_for_timeout(4200)
            scroll_rounds = max(4, min(30, int(max_count or 12) // 4 + 4))
            for _ in range(scroll_rounds):
                try:
                    if len(captured_items) >= max_count * 2 + 15:
                        break
                    page.mouse.wheel(0, 1200)
                    page.wait_for_timeout(1600)
                except Exception:
                    break

            # 同步检查页面内嵌 __UNIVERSAL_DATA_FOR_REHYDRATION__（单条视频页或SSR列表）
            try:
                uni_items = page.evaluate("""() => {
                    const out = [];
                    const el = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
                    if (!el) return out;
                    try {
                        const root = JSON.parse(el.textContent || '{}')['__DEFAULT_SCOPE__'] || {};
                        for (const k of Object.keys(root)) {
                            const block = root[k];
                            if (!block || typeof block !== 'object') continue;
                            if (Array.isArray(block.itemList)) out.push(...block.itemList);
                            if (block.itemInfo && block.itemInfo.itemStruct) out.push(block.itemInfo.itemStruct);
                        }
                    } catch (e) {}
                    return out;
                }""")
                if isinstance(uni_items, list):
                    captured_items.extend(uni_items)
            except Exception:
                pass

            dom_links = []
            if not captured_items:
                try:
                    dom_links = page.evaluate("""() => {
                        const anchors = Array.from(document.querySelectorAll('a[href*="/video/"]'));
                        return anchors.slice(0, max(20, int(max_count or 20) * 2)).map(a => {
                            const img = a.querySelector('img');
                            return {
                                href: a.href || '',
                                alt: (img && img.alt) ? img.alt : (a.innerText || ''),
                                poster: (img && img.src) ? img.src : ''
                            };
                        });
                    }""")
                except Exception:
                    dom_links = []

            browser.close()

        seen_ids = set()
        parsed_pool: List[dict] = []
        for raw in captured_items:
            if not isinstance(raw, dict):
                continue
            vid_id = str(raw.get("id") or "").strip()
            if not vid_id or vid_id in seen_ids:
                continue
            seen_ids.add(vid_id)
            author_obj = raw.get("author") or {}
            stats = raw.get("stats") or {}
            vid_obj = raw.get("video") or {}
            handle = str(author_obj.get("uniqueId") or channel_hint or "tiktok_user").lstrip("@")
            nickname = str(author_obj.get("nickname") or f"@{handle}")
            avatar = str(author_obj.get("avatarThumb") or "")
            cover = str(vid_obj.get("originCover") or vid_obj.get("cover") or "")
            play_addr = _extract_tiktok_play_addr(vid_obj)
            duration = int(vid_obj.get("duration") or 0)
            dur_str = _format_duration(duration)
            page_url = f"https://www.tiktok.com/@{handle}/video/{vid_id}"
            ct = raw.get("createTime")
            raw_time = _format_upload_date(None, ct)
            views = int(stats.get("playCount") or 0)
            likes = int(stats.get("diggCount") or 0)
            comments = int(stats.get("commentCount") or 0)
            shares = int(stats.get("shareCount") or 0)
            desc = str(raw.get("desc") or "").strip()

            ch_label = (channel_hint or "TikTok 热门发现") if ("/explore" in target_url or "/tag/" in target_url) else f"@{handle}"
            parsed_pool.append({
                "id": f"tiktok_{vid_id}",
                "source": "tiktok",
                "source_platform": "tiktok",
                "source_channel": ch_label,
                "source_url": page_url,
                "author": handle,
                "author_name": nickname,
                "author_url": f"https://www.tiktok.com/@{handle}",
                "author_avatar": avatar,
                "title": desc[:120],
                "tweet_url": page_url,
                "tweet_text": desc or f"TikTok video by @{handle}",
                "likes": likes,
                "replies": comments,
                "retweets": shares,
                "shares": shares,
                "quotes": 0,
                "bookmarks": 0,
                "views": views,
                "video_views": views,
                "platform_metrics": {
                    "views": views,
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "duration": duration,
                    "duration_str": dur_str,
                },
                "images": [cover] if cover else [],
                "videos": [{
                    "src": page_url,
                    "direct_mp4_url": play_addr,
                    "poster": cover,
                    "duration": duration,
                    "duration_str": dur_str,
                    "platform": "tiktok",
                    "download_url": page_url,
                }],
                "created_at": dur_str or "TikTok",
                "raw_time": raw_time,
                "target_username": ch_label,
                "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            })

        if sort_by_popularity and parsed_pool:
            parsed_pool.sort(key=lambda it: (int(it.get("likes") or 0) * 10 + int(it.get("views") or 0)), reverse=True)

        if keyword_filter and parsed_pool:
            kw_tokens = [k.lower() for k in re.split(r"\s+", keyword_filter.strip()) if len(k) >= 2]
            matched = [
                it for it in parsed_pool
                if any(tok in (it.get("tweet_text") or "").lower() for tok in kw_tokens)
            ]
            if matched:
                parsed_pool = matched + [it for it in parsed_pool if it not in matched]

        results = parsed_pool[:max_count]
        if results:
            return results

        if not results and isinstance(dom_links, list):
            for dl in dom_links:
                href = str(dl.get("href") or "")
                m = re.search(r"tiktok\.com/@([^/]+)/video/(\d+)", href)
                if not m:
                    continue
                handle, vid_id = m.group(1), m.group(2)
                if vid_id in seen_ids:
                    continue
                seen_ids.add(vid_id)
                desc = str(dl.get("alt") or "").strip()
                poster = str(dl.get("poster") or "")
                dom_ch = (channel_hint or f"@{handle}") if ("/explore" in target_url or "/tag/" in target_url) else f"@{handle}"
                results.append({
                    "id": f"tiktok_{vid_id}",
                    "source": "tiktok",
                    "source_platform": "tiktok",
                    "source_channel": dom_ch,
                    "source_url": href,
                    "author": handle,
                    "author_name": f"@{handle}",
                    "author_url": f"https://www.tiktok.com/@{handle}",
                    "author_avatar": "",
                    "title": desc[:120],
                    "tweet_url": href,
                    "tweet_text": desc or f"TikTok video by @{handle}",
                    "likes": 0,
                    "replies": 0,
                    "retweets": 0,
                    "shares": 0,
                    "quotes": 0,
                    "bookmarks": 0,
                    "views": 0,
                    "video_views": 0,
                    "platform_metrics": {"views": 0, "likes": 0, "comments": 0, "shares": 0, "duration": 0},
                    "images": [poster] if poster else [],
                    "videos": [{
                        "src": href,
                        "poster": poster,
                        "duration": 0,
                        "platform": "tiktok",
                        "download_url": href,
                    }],
                    "created_at": "TikTok",
                    "raw_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "target_username": f"@{handle}",
                    "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                })
                if len(results) >= max_count:
                    break
    except Exception:
        pass
    return results


def fetch_tiktok_source(value: str, source_type: str = "explore", max_count: int = 8) -> dict:
    clean_val = (value or "").strip()
    val_low = clean_val.lower()
    is_popular_rank = source_type in ("trending", "popular") or val_low in ("trending", "popular", "热榜", "受欢迎榜")
    is_explore = (source_type in ("explore", "trending", "popular", "hot")) or val_low in ("explore", "hot", "trending", "popular", "discover", "热门", "发现", "热榜", "受欢迎榜")

    if is_explore:
        hint = "TikTok 受欢迎热榜" if is_popular_rank else "TikTok 热门发现"
        items = _fetch_tiktok_via_playwright(
            "https://www.tiktok.com/explore",
            channel_hint=hint,
            max_count=max_count,
            sort_by_popularity=is_popular_rank,
        )
        if items:
            return {"items": items, "error": ""}
        return {"items": [], "error": "暂未能从 TikTok 发现页获取视频，请检查代理是否可访问 tiktok.com"}

    if clean_val.startswith("http"):
        target_url = clean_val
        channel_hint = clean_val
        kw_hint = ""
    elif source_type == "channel" or clean_val.startswith("@"):
        handle = clean_val.lstrip("@")
        target_url = f"https://www.tiktok.com/@{handle}"
        channel_hint = f"@{handle}"
        kw_hint = ""
    else:
        kw = clean_val.lstrip("#")
        target_url = f"https://www.tiktok.com/tag/{urllib.parse.quote(kw)}"
        channel_hint = f"搜索: #{kw}"
        kw_hint = kw

    # 1. 对目标主页/标签使用 --headless=new Playwright 捕获 API 数据
    items = _fetch_tiktok_via_playwright(target_url, channel_hint=channel_hint, max_count=max_count, keyword_filter=kw_hint)

    # 2. 尝试 yt-dlp 单链或兼容主页（主要针对直链视频 URL）
    if not items and target_url.startswith("http") and "/video/" in target_url:
        try:
            opts = _build_ytdlp_base_opts()
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
            if isinstance(info, dict):
                entries = info.get("entries") if "entries" in info else [info]
                for e in (entries or []):
                    parsed = _parse_tiktok_entry(e, channel_hint=channel_hint)
                    if parsed:
                        items.append(parsed)
                    if len(items) >= max_count:
                        break
        except Exception:
            pass

    # 3. 关键词/标签搜索在未登录状态下常被 TikTok 限制返回空列表，自动回退热门发现榜并按关键词加权排序
    if not items and (source_type == "search" or kw_hint):
        items = _fetch_tiktok_via_playwright(
            "https://www.tiktok.com/explore",
            channel_hint=channel_hint or "TikTok 热门发现",
            max_count=max_count,
            keyword_filter=kw_hint,
        )

    if not items:
        return {"items": [], "error": f"暂未能从 TikTok ({channel_hint}) 提取到公开视频，可改用「热门发现榜 (explore)」或粘贴单条视频链接"}
    return {"items": items, "error": ""}


def fetch_tiktok_single_url(url: str) -> Optional[dict]:
    pw_items = _fetch_tiktok_via_playwright(url, max_count=1)
    if pw_items:
        return pw_items[0]
    try:
        opts = _build_ytdlp_base_opts()
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if isinstance(info, dict):
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            parsed = _parse_tiktok_entry(info)
            if parsed:
                return parsed
    except Exception:
        pass
    return None


# -------------------------------------------------------------
# 6. 本地媒体缓存器（下载原视频 MP4 + 原图片 JPG 供播放与带媒体发推）
# -------------------------------------------------------------
def _write_x_cookies_file_if_needed(temp_cookie_path: str) -> Optional[str]:
    auth_token = (getattr(config, "TWITTER_AUTH_TOKEN", "") or "").strip()
    ct0 = (getattr(config, "TWITTER_CT0", "") or "").strip()
    if not auth_token:
        return None
    exp = int(time.time()) + 86400 * 30
    lines = ["# Netscape HTTP Cookie File"]
    for dom in (".x.com", ".twitter.com"):
        lines.append(f"{dom}\tTRUE\t/\tTRUE\t{exp}\tauth_token\t{auth_token}")
        if ct0:
            lines.append(f"{dom}\tTRUE\t/\tTRUE\t{exp}\tct0\t{ct0}")
    with open(temp_cookie_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return temp_cookie_path


def _file_md5(path: str) -> str:
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()[:12]
    except Exception:
        return ""


def _build_cleaned_image_info(src_img: Image.Image, target_path: str) -> dict:
    """去除图片 EXIF/ICC 元数据并通过轻微裁边+色彩微调+重新压缩改变文件 MD5 与感知特征码"""
    if src_img.mode in ("RGBA", "LA") or (src_img.mode == "P" and "transparency" in src_img.info):
        rgba = src_img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        rgb = bg
    else:
        rgb = src_img.convert("RGB")

    # 重建纯净像素画布以彻底剥离 exif / icc_profile / comments
    clean = Image.new("RGB", rgb.size)
    clean.paste(rgb)

    w, h = clean.size
    resample_lanczos = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    if w >= 64 and h >= 64:
        left = max(1, int(w * random.uniform(0.005, 0.014)))
        top = max(1, int(h * random.uniform(0.005, 0.014)))
        right = w - max(1, int(w * random.uniform(0.005, 0.014)))
        bottom = h - max(1, int(h * random.uniform(0.005, 0.014)))
        if right - left >= 32 and bottom - top >= 32:
            clean = clean.crop((left, top, right, bottom))
            new_w = max(32, ((w + (random.choice([-2, 0, 2]) if w >= 128 else 0)) // 2) * 2)
            new_h = max(32, ((h + (random.choice([-2, 0, 2]) if h >= 128 else 0)) // 2) * 2)
            clean = clean.resize((new_w, new_h), resample=resample_lanczos)

    b_factor = 1.0 + random.choice([-1, 1]) * random.uniform(0.006, 0.015)
    c_factor = 1.0 + random.choice([-1, 1]) * random.uniform(0.006, 0.015)
    s_factor = 1.0 + random.choice([-1, 1]) * random.uniform(0.006, 0.015)
    sh_factor = random.uniform(1.02, 1.06)

    clean = ImageEnhance.Brightness(clean).enhance(b_factor)
    clean = ImageEnhance.Contrast(clean).enhance(c_factor)
    clean = ImageEnhance.Color(clean).enhance(s_factor)
    clean = ImageEnhance.Sharpness(clean).enhance(sh_factor)

    quality = random.randint(88, 93)
    tmp_path = f"{target_path}.tmp.jpg"
    clean.save(tmp_path, format="JPEG", quality=quality, optimize=True)
    os.replace(tmp_path, target_path)
    return {
        "fingerprint_cleaned": True,
        "md5": _file_md5(target_path),
    }


def _clean_video_with_ffmpeg(src_file: str, target_mp4: str, ffmpeg_path: str) -> bool:
    """使用 ffmpeg 强制重编码 + 清除全量元数据/章节 + 微裁边缩放 + 微调亮度/对比度/速率以改变视觉与音频特征码"""
    if not ffmpeg_path or not os.path.exists(src_file):
        return False

    crop_ratio = random.uniform(0.982, 0.990)
    brightness = random.choice([-1, 1]) * random.uniform(0.008, 0.015)
    contrast = 1.0 + random.choice([-1, 1]) * random.uniform(0.008, 0.015)
    saturation = 1.0 + random.choice([-1, 1]) * random.uniform(0.008, 0.015)
    tempo = random.choice([0.99, 1.01])
    pts = 1.0 / tempo
    crf = random.choice([19, 20, 21])
    audio_rate = random.choice(["44100", "48000"])

    vf = (
        f"crop=trunc(iw*{crop_ratio:.4f}/2)*2:trunc(ih*{crop_ratio:.4f}/2)*2,"
        f"scale=trunc(iw/{crop_ratio:.4f}/2)*2:trunc(ih/{crop_ratio:.4f}/2)*2:flags=lanczos,"
        f"eq=brightness={brightness:.4f}:contrast={contrast:.4f}:saturation={saturation:.4f},"
        f"setpts={pts:.5f}*PTS,format=yuv420p"
    )

    tmp_out = f"{target_mp4}.cleaning.mp4"
    base_cmd = [
        ffmpeg_path, "-y", "-i", src_file,
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-fflags", "+bitexact",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
    ]
    tail_flags = ["-movflags", "+faststart", tmp_out]

    # 1. 先尝试含音轨处理（轻微变速 + 重采样）
    cmd_audio = base_cmd + ["-af", f"atempo={tempo:.3f}", "-c:a", "aac", "-b:a", "128k", "-ar", audio_rate] + tail_flags
    try:
        res = subprocess.run(cmd_audio, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
        if res.returncode == 0 and os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 10240:
            os.replace(tmp_out, target_mp4)
            return True
    except Exception:
        pass

    # 2. 若源视频无音轨，则降级纯视频流重编码
    cmd_no_audio = base_cmd + ["-an"] + tail_flags
    try:
        res = subprocess.run(cmd_no_audio, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
        if res.returncode == 0 and os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 10240:
            os.replace(tmp_out, target_mp4)
            return True
    except Exception:
        pass

    try:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
    except Exception:
        pass
    return False


def download_video_for_item(item: dict, clean_fingerprint: bool = True, force: bool = False) -> dict:
    """将语料中的视频下载并转为 X 兼容的标准 H.264/AAC MP4（默认强制去特征码），返回 {path, url, filename, size_mb, fingerprint_cleaned, md5} 或 {error}"""
    _ensure_media_dirs()
    videos_dir = config.MEDIA_CACHE_VIDEOS_DIR
    item_id = _safe_slug(item.get("id") or f"vid_{int(time.time())}")
    suffix = "_clean" if clean_fingerprint else ""
    target_mp4 = os.path.join(videos_dir, f"{item_id}{suffix}.mp4")
    raw_cached_mp4 = os.path.join(videos_dir, f"{item_id}.mp4")
    ffmpeg_path = _find_ffmpeg_path()

    def _build_vid_result(path: str, cleaned: bool) -> dict:
        return {
            "filename": os.path.basename(path),
            "path": path,
            "url": f"/api/media/local/videos/{os.path.basename(path)}",
            "size_mb": round(os.path.getsize(path) / (1024 * 1024), 2),
            "fingerprint_cleaned": bool(cleaned),
            "md5": _file_md5(path),
        }

    if not force and os.path.exists(target_mp4) and os.path.getsize(target_mp4) > 10240:
        return _build_vid_result(target_mp4, clean_fingerprint)

    # 若需去特征码且本地已有原始缓存，直接用 ffmpeg 本地重编码洗指纹（免重复外网下载）
    if clean_fingerprint and ffmpeg_path and os.path.exists(raw_cached_mp4) and os.path.getsize(raw_cached_mp4) > 10240:
        with _MEDIA_CACHE_LOCK:
            if _clean_video_with_ffmpeg(raw_cached_mp4, target_mp4, ffmpeg_path):
                return _build_vid_result(target_mp4, True)

    # 确定最佳抓取 URL：
    # - Reddit: packaged-media.redd.it MP4 / HLSPlaylist.m3u8 优先（避免 reddit.com 403）
    # - TikTok: 先用 yt-dlp 或缓存的 direct_mp4_url，失败再用 Playwright 抓新鲜 playAddr+Cookie 下载
    # - X / YouTube Shorts: 优先页面 permalink 给 yt-dlp（合并音视频并避开 blob:）
    vid_list = item.get("videos") or []
    first_vid = vid_list[0] if (vid_list and isinstance(vid_list[0], dict)) else {}
    plat = (item.get("source_platform") or first_vid.get("platform") or "").strip().lower()
    tweet_url = str(item.get("source_url") or item.get("tweet_url") or "").strip()
    mp4_url = str(first_vid.get("mp4_url") or "").strip()
    hls_url = str(first_vid.get("hls_url") or "").strip()
    direct_tiktok = str(first_vid.get("direct_mp4_url") or "").strip()
    raw_src = str(first_vid.get("download_url") or first_vid.get("src") or "").strip()

    candidates: List[str] = []
    if plat == "reddit":
        for u in (mp4_url, hls_url, raw_src, tweet_url):
            if u.startswith("http") and u not in candidates:
                candidates.append(u)
    else:
        if tweet_url.startswith("http") and ("youtube.com" in tweet_url or "youtu.be" in tweet_url or "tiktok.com" in tweet_url or "/status/" in tweet_url):
            candidates.append(tweet_url)
        for u in (mp4_url, raw_src):
            if u.startswith("http") and u not in candidates:
                candidates.append(u)

    if not candidates and not direct_tiktok:
        return {"error": "该条语料没有可用的视频地址"}

    tmp_prefix = os.path.join(videos_dir, f"{item_id}_dl")
    cookie_file = os.path.join(videos_dir, f".cookies_{item_id}.txt")
    cookie_used = None
    last_err = ""

    def _finalize_downloaded_file(src_path: str) -> Optional[dict]:
        if clean_fingerprint and ffmpeg_path:
            if _clean_video_with_ffmpeg(src_path, target_mp4, ffmpeg_path):
                try:
                    if os.path.exists(src_path) and os.path.abspath(src_path) != os.path.abspath(target_mp4):
                        os.remove(src_path)
                except Exception:
                    pass
                return _build_vid_result(target_mp4, True)
            return None

        if src_path.lower().endswith(".mp4"):
            shutil.move(src_path, target_mp4)
            return _build_vid_result(target_mp4, False)
        if ffmpeg_path:
            subprocess.run(
                [ffmpeg_path, "-y", "-i", src_path, "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", "-map_metadata", "-1", target_mp4],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
            try:
                os.remove(src_path)
            except Exception:
                pass
            if os.path.exists(target_mp4) and os.path.getsize(target_mp4) > 10240:
                return _build_vid_result(target_mp4, False)
        return None

    with _MEDIA_CACHE_LOCK:
        if not force and os.path.exists(target_mp4) and os.path.getsize(target_mp4) > 10240:
            return _build_vid_result(target_mp4, clean_fingerprint)

        # TikTok 优先尝试：先用 Playwright 打开视频页取带 Cookie 的实时 playAddr 直下（比 yt-dlp 更稳）
        if plat == "tiktok" and (tweet_url.startswith("http") or direct_tiktok.startswith("http")):
            raw_tt = f"{tmp_prefix}_tt.mp4"
            try:
                if direct_tiktok.startswith("http"):
                    r_dir = requests.get(
                        direct_tiktok,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Referer": "https://www.tiktok.com/"},
                        proxies=config.get_requests_proxies(direct_tiktok),
                        stream=True,
                        timeout=(10, 30),
                    )
                    if r_dir.status_code < 400 and "video" in (r_dir.headers.get("content-type") or "").lower():
                        with open(raw_tt, "wb") as f:
                            for chunk in r_dir.iter_content(chunk_size=65536):
                                if chunk:
                                    f.write(chunk)
                if (not os.path.exists(raw_tt) or os.path.getsize(raw_tt) <= 10240) and tweet_url.startswith("http"):
                    from playwright.sync_api import sync_playwright
                    with sync_playwright() as p:
                        browser = config.launch_browser_with_fallback(
                            p,
                            headless=True,
                            args=["--headless=new", "--disable-blink-features=AutomationControlled", "--no-sandbox"],
                        )
                        ctx = browser.new_context(
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                            locale="en-US",
                        )
                        pg = ctx.new_page()
                        pg.goto(tweet_url, wait_until="domcontentloaded", timeout=25000)
                        pg.wait_for_timeout(3000)
                        fresh_addr = pg.evaluate("""() => {
                            try {
                                const el = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
                                const root = JSON.parse(el.textContent)['__DEFAULT_SCOPE__'];
                                const vd = root['webapp.video-detail']['itemInfo']['itemStruct']['video'];
                                return vd.playAddr || vd.downloadAddr || '';
                            } catch (e) { return ''; }
                        }""") or direct_tiktok
                        cooks = {c["name"]: c["value"] for c in ctx.cookies()}
                        browser.close()
                    if fresh_addr and fresh_addr.startswith("http"):
                        r_pw = requests.get(
                            fresh_addr,
                            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Referer": "https://www.tiktok.com/"},
                            cookies=cooks,
                            proxies=config.get_requests_proxies(fresh_addr),
                            stream=True,
                            timeout=(10, 45),
                        )
                        if r_pw.status_code < 400:
                            with open(raw_tt, "wb") as f:
                                for chunk in r_pw.iter_content(chunk_size=65536):
                                    if chunk:
                                        f.write(chunk)
                if os.path.exists(raw_tt) and os.path.getsize(raw_tt) > 10240:
                    done = _finalize_downloaded_file(raw_tt)
                    if done:
                        return done
            except Exception as e:
                last_err = str(e)
            finally:
                if os.path.exists(raw_tt):
                    try:
                        os.remove(raw_tt)
                    except Exception:
                        pass

        # Reddit packaged-media / 直链 MP4 优先直下再过 ffmpeg 去特征码
        direct_mp4_cand = mp4_url or (raw_src if (".mp4" in raw_src.lower() or "twimg.com" in raw_src.lower() or "packaged-media.redd.it" in raw_src.lower()) else "")
        if direct_mp4_cand.startswith("http"):
            raw_tmp = f"{tmp_prefix}_direct.mp4"
            try:
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Referer": "https://www.reddit.com/" if plat == "reddit" else "https://x.com/",
                }
                resp = requests.get(direct_mp4_cand, headers=hdrs, proxies=config.get_requests_proxies(direct_mp4_cand), stream=True, timeout=(10, 45))
                if resp.status_code < 400:
                    with open(raw_tmp, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)
                    if os.path.exists(raw_tmp) and os.path.getsize(raw_tmp) > 10240:
                        done = _finalize_downloaded_file(raw_tmp)
                        if done:
                            return done
            except Exception as e:
                last_err = str(e)
            finally:
                if os.path.exists(raw_tmp):
                    try:
                        os.remove(raw_tmp)
                    except Exception:
                        pass

        for cand_url in candidates:
            try:
                opts = _build_ytdlp_base_opts()
                opts.update({
                    "outtmpl": f"{tmp_prefix}.%(ext)s",
                    "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]/best",
                    "merge_output_format": "mp4",
                    "noplaylist": True,
                    "overwrites": True,
                    "postprocessor_args": {"ffmpeg": ["-movflags", "+faststart", "-map_metadata", "-1"]},
                })
                if ffmpeg_path:
                    opts["ffmpeg_location"] = os.path.dirname(ffmpeg_path)
                if "x.com/" in cand_url or "twitter.com/" in cand_url:
                    cookie_used = _write_x_cookies_file_if_needed(cookie_file)
                    if cookie_used:
                        opts["cookiefile"] = cookie_used

                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([cand_url])

                produced = [
                    p for p in glob.glob(f"{tmp_prefix}.*")
                    if not p.endswith(".part") and not p.endswith(".ytdl")
                ]
                if produced:
                    done = _finalize_downloaded_file(produced[0])
                    if done:
                        return done
            except Exception as e:
                last_err = str(e)

        # 直链 MP4 requests 兜底（如 video.twimg.com/...mp4），同样经过 _finalize_downloaded_file 去特征码
        if raw_src.startswith("http") and (".mp4" in raw_src.lower() or "twimg.com" in raw_src.lower()):
            raw_tmp = f"{tmp_prefix}_direct.mp4"
            try:
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Referer": "https://x.com/",
                }
                resp = requests.get(raw_src, headers=hdrs, proxies=config.get_requests_proxies(raw_src), stream=True, timeout=(10, 45))
                if resp.status_code < 400:
                    with open(raw_tmp, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)
                    if os.path.exists(raw_tmp) and os.path.getsize(raw_tmp) > 10240:
                        done = _finalize_downloaded_file(raw_tmp)
                        if done:
                            return done
            except Exception as e:
                last_err = str(e)
            finally:
                if os.path.exists(raw_tmp):
                    try:
                        os.remove(raw_tmp)
                    except Exception:
                        pass
        if cookie_used and os.path.exists(cookie_file):
            try:
                os.remove(cookie_file)
            except Exception:
                pass

    return {"error": f"视频下载失败: {last_err or '未找到可下载的视频流'}"}


def download_images_for_item(item: dict, clean_fingerprint: bool = True, force: bool = False) -> List[dict]:
    """将语料原图下载并转为干净 RGB JPG（clean_fingerprint=True 时额外做微裁边与色彩扰动去除视觉特征码）"""
    _ensure_media_dirs()
    images_dir = config.MEDIA_CACHE_IMAGES_DIR
    item_id = _safe_slug(item.get("id") or f"img_{int(time.time())}")
    urls = [u for u in (item.get("images") or []) if isinstance(u, str) and u.startswith("http")]
    suffix = "_clean" if clean_fingerprint else ""
    results: List[dict] = []

    for idx, img_url in enumerate(urls[:4]):
        filename = f"{item_id}_{idx}{suffix}.jpg"
        target_path = os.path.join(images_dir, filename)
        if not force and os.path.exists(target_path) and os.path.getsize(target_path) > 1024:
            results.append({
                "filename": filename,
                "path": target_path,
                "url": f"/api/media/local/images/{filename}",
                "source_url": img_url,
                "fingerprint_cleaned": bool(clean_fingerprint),
                "md5": _file_md5(target_path),
            })
            continue
        try:
            parsed = urllib.parse.urlparse(img_url)
            host = (parsed.hostname or "").lower()
            referer = "https://x.com/" if "twimg.com" in host else f"{parsed.scheme}://{parsed.netloc}/"
            resp = requests.get(
                img_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Referer": referer},
                proxies=config.get_requests_proxies(img_url),
                timeout=(8, 20),
            )
            if resp.status_code >= 400:
                continue
            img = Image.open(BytesIO(resp.content))
            if clean_fingerprint:
                meta = _build_cleaned_image_info(img, target_path)
            else:
                if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[3])
                    rgb = bg
                else:
                    rgb = img.convert("RGB")
                rgb.save(target_path, format="JPEG", quality=92)
                meta = {"fingerprint_cleaned": False, "md5": _file_md5(target_path)}
            results.append({
                "filename": filename,
                "path": target_path,
                "url": f"/api/media/local/images/{filename}",
                "source_url": img_url,
                "fingerprint_cleaned": meta["fingerprint_cleaned"],
                "md5": meta["md5"],
            })
        except Exception:
            continue

    return results


def ensure_item_media_cached(item: dict, clean_fingerprint: bool = True, force: bool = False) -> dict:
    """按语料类型（视频优先或图片）下载到本地缓存（默认自动去除特征码）并返回更新信息"""
    local_videos = []
    local_images = []
    error = ""

    if item.get("videos"):
        vres = download_video_for_item(item, clean_fingerprint=clean_fingerprint, force=force)
        if vres.get("path"):
            local_videos.append(vres)
        elif vres.get("error"):
            error = vres["error"]

    if item.get("images"):
        local_images = download_images_for_item(item, clean_fingerprint=clean_fingerprint, force=force)

    return {
        "local_videos": local_videos,
        "local_images": local_images,
        "error": error,
    }
