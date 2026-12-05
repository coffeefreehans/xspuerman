"""
Twitter AI 运营控制台后端服务 (FastAPI)
--------------------------------------
提供 RESTful API 与实时日志 SSE 推流服务，驱动前端可视化 Dashboard。
"""

import os
import sys
import json
import time
import re
import queue
import asyncio
import threading
import socket
import subprocess
import urllib.parse
import requests
from datetime import datetime
from typing import Dict, Any, Optional, Union, List

from fastapi import FastAPI, HTTPException, Request, Body
from fastapi.responses import HTMLResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config
import llm_client
import article_extractor
import corpus_sources
import updater
from bot_service import bot_service

app = FastAPI(title="Twitter AI Operator Dashboard")

# 优先使用打包解压的最新资源 (RESOURCE_DIR = _MEIPASS)，杜绝 exe 旁边遗留的陈旧 static 目录干扰
STATIC_DIR = os.path.join(getattr(config, "RESOURCE_DIR", config.BASE_DIR), "static")
if not os.path.exists(STATIC_DIR):
    STATIC_DIR = os.path.join(config.BASE_DIR, "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# 数据模型定义
class TargetModel(BaseModel):
    username: str
    name: str = ""
    category: str = "泛流量"
    priority: str = "medium"
    type: str = "user"
    url: str = ""
    tweet_id: str = ""
    action_type: str = "both"  # "both" (发评+仿写) | "comment" (仅发评) | "imitate" (仅仿写)

class TestGenerateRequest(BaseModel):
    tweet_text: str
    style: str = "" 

class CookieLoginRequest(BaseModel):
    cookie_str: str

class TestLLMRequest(BaseModel):
    llm_provider: str = "openai_compatible"
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_model: str = ""

class KeywordRequest(BaseModel):
    keyword: str

class RestPeriodRequest(BaseModel):
    id: Optional[str] = ""
    name: Optional[str] = "休息时段"
    start: str
    end: str
    enabled: Optional[bool] = True

class ConfigUpdateRequest(BaseModel):
    llm_provider: str
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    daily_limit: int
    min_delay: int
    max_delay: int
    comment_mode: str = "mixed"
    use_cdp: bool = False
    cdp_url: str = "http://127.0.0.1:9222"
    browser_channel: str = "chrome"
    local_proxy_port: str = ""
    headless: bool = False
    close_to_tray: bool = True
    max_comment_length: int = 25
    enable_fresh_filter: bool = False
    viral_preset: str = "early"
    viral_early_window_mins: int = 30
    viral_early_min_likes: int = 2
    max_tweet_age_minutes: int = 240
    enable_hot_post_filter: bool = True
    min_hot_likes: int = 15
    min_hot_replies: int = 3
    min_hot_views: int = 2000
    only_verified_users: bool = False
    enable_second_reply: bool = True
    max_second_replies_per_tweet: int = 1
    daily_second_reply_limit: int = 20
    enable_health_check: bool = True
    auto_like_on_reply: bool = False
    target_language: Union[str, List[str]] = "all"
    reply_language: str = "zh"
    filter_cosmetics: bool = True
    comment_style: str = "human_spicy"
    comment_style_prompt: str = ""
    account_persona: str = "中文互联网资深冲浪活人博主，接地气、有网梗、幽默辛辣、反内卷，聚焦科技、数码、商业、职场现实与生活趣闻。严禁参与女性美妆护肤、化妆品推销及异国外语广告。" 

def parse_twitter_cookies(text: str) -> dict:
    text = text.strip()
    if not text:
        return {}
    if ";" not in text and "=" not in text and len(text) >= 20:
        return {"auth_token": text}
    res = {}
    for item in text.split(";"):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            k_clean = k.strip()
            if k_clean in ["auth_token", "ct0"]:
                res[k_clean] = v.strip()
    return res

def update_env_variable(key: str, value: str):
    config.persist_env_vars({key: value})


@app.get("/api/status")
def get_status():
    history = bot_service.get_history()
    targets = []
    if os.path.exists(config.TARGETS_FILE):
        with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
            targets = json.load(f)

    today = datetime.now().strftime("%Y-%m-%d")
    today_count = history.get("daily_stats", {}).get(today, 0)
    total_count = len(history.get("replied_ids", {}))

    has_token = bool(config.TWITTER_AUTH_TOKEN)
    token_preview = (config.TWITTER_AUTH_TOKEN[:6] + "..." + config.TWITTER_AUTH_TOKEN[-4:]) if has_token else ""
    has_profile = bot_service.has_browser_profile()
    use_cdp = bool(getattr(config, "USE_CDP", False))
    account_handle = getattr(config, "TWITTER_ACCOUNT_HANDLE", "")

    return {
        "is_running": bot_service.is_running,
        "current_action": bot_service.current_action,
        "today_count": today_count,
        "daily_limit": config.DAILY_LIMIT,
        "total_history": total_count,
        "targets_count": len(targets),
        "min_delay": config.MIN_DELAY_SECONDS,
        "max_delay": config.MAX_DELAY_SECONDS,
        "comment_mode": getattr(config, "COMMENT_MODE", "mixed"),
        "has_auth_token": has_token,
        "token_preview": token_preview,
        "has_browser_profile": has_profile,
        "is_logged_in": bool(has_token or use_cdp or has_profile or account_handle),
        "use_cdp": use_cdp,
        "active_rest_period": bot_service.get_active_rest_period(),
        "is_resting": bool(bot_service.get_active_rest_period()),
        "app_version": getattr(config, "APP_VERSION", "1.7.13"),
        "local_proxy_port": getattr(config, "LOCAL_PROXY_PORT", ""),
        "is_premium": bool(getattr(config, "TWITTER_IS_PREMIUM", False)),
        "account_handle": account_handle,
    }

@app.post("/api/twitter/cookie")
def save_twitter_cookie(req: CookieLoginRequest):
    cookies = parse_twitter_cookies(req.cookie_str)
    if "auth_token" not in cookies:
        raise HTTPException(status_code=400, detail="未解析到有效 auth_token！请直接粘贴 auth_token 字符串或包含 auth_token 的整串 Cookie")
    
    config.TWITTER_AUTH_TOKEN = cookies["auth_token"]
    env_updates = {"TWITTER_AUTH_TOKEN": config.TWITTER_AUTH_TOKEN}
    
    if "ct0" in cookies:
        config.TWITTER_CT0 = cookies["ct0"]
        env_updates["TWITTER_CT0"] = config.TWITTER_CT0
    config.persist_env_vars(env_updates)

    # 切换或更新凭证后，重置旧缓存并自动检测是否为 X Premium 会员
    bot_service._my_handle_cache = ""
    bot_service._membership_checked_at = 0.0
    config.TWITTER_IS_PREMIUM = False
    config.TWITTER_ACCOUNT_HANDLE = ""

    mem_res = bot_service.detect_account_membership(use_browser_fallback=False, force=True)
    if not mem_res.get("success"):
        import threading
        threading.Thread(
            target=lambda: bot_service.detect_account_membership(use_browser_fallback=True, force=True),
            daemon=True,
        ).start()

    bot_service.log("Twitter auth_token 凭证已成功保存生效！无需新建或弹窗任何浏览器。", "success")
    return {
        "status": "success",
        "preview": config.TWITTER_AUTH_TOKEN[:6] + "..." + config.TWITTER_AUTH_TOKEN[-4:],
        "has_ct0": "ct0" in cookies,
        "is_premium": bool(getattr(config, "TWITTER_IS_PREMIUM", False)),
        "account_handle": getattr(config, "TWITTER_ACCOUNT_HANDLE", ""),
    }

@app.post("/api/twitter/check-membership")
def check_twitter_membership():
    """手动/自动触发检测当前绑定 Twitter(X) 账号是否为 X Premium 会员（决定是否受 280 字符限制）"""
    return bot_service.detect_account_membership(use_browser_fallback=True, force=True)

@app.post("/api/twitter/logout")
def logout_twitter():
    """退出当前 Twitter (X) 账号登录：停止运行中的任务、清除 Cookie/CDP 配置与本地浏览器登录态"""
    return bot_service.logout_twitter(clear_browser_profile=True)

@app.post("/api/bot/start")
def start_bot():
    if bot_service.is_running:
        return {"status": "already_running"}
    success = bot_service.start()
    return {"status": "started" if success else "failed"}

@app.post("/api/bot/stop")
def stop_bot():
    if not bot_service.is_running:
        return {"status": "not_running"}
    bot_service.stop()
    return {"status": "stopping"}

@app.post("/api/twitter/login")
def trigger_login():
    """在后台独立进程中启动登录辅助工具，弹开 Chrome"""
    # 如果 bot 正在运行，先停止以释放 profile 锁
    if bot_service.is_running:
        bot_service.stop()
        import time
        time.sleep(2)

    try:
        if getattr(sys, 'frozen', False):
            args = [sys.executable, "--login"]
        else:
            args = [sys.executable, os.path.join(config.BASE_DIR, "run_gui.py"), "--login"]

        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        subprocess.Popen(args, creationflags=creationflags)
        bot_service.log("已弹出 Chrome 浏览器登录窗口，登录推特后直接关闭该网页即可", "info")
        return {"status": "launched"}
    except Exception as e:
        bot_service.log(f"启动登录窗口失败: {e}", "error")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/targets")
def get_targets():
    if os.path.exists(config.TARGETS_FILE):
        with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []

def parse_target_input(raw: str):
    raw = (raw or "").strip()
    if not raw:
        return None

    # 1. 匹配单条推文链接 (例如 https://x.com/elonmusk/status/1234567890)
    tweet_pattern = r'(?:https?:\/\/)?(?:www\.|mobile\.)?(?:twitter\.com|x\.com)\/([a-zA-Z0-9_]{1,50})\/status\/(\d+)'
    m_tweet = re.search(tweet_pattern, raw, re.IGNORECASE)
    if m_tweet:
        username = m_tweet.group(1)
        tweet_id = m_tweet.group(2)
        canonical_url = f"https://x.com/{username}/status/{tweet_id}"
        return {
            "type": "tweet",
            "username": username,
            "tweet_id": tweet_id,
            "tweet_url": canonical_url,
            "url": canonical_url,
            "id": f"tweet_{tweet_id}"
        }

    # 2. 匹配博主主页链接 (例如 https://x.com/elonmusk 或 x.com/@elonmusk)
    user_url_pattern = r'(?:https?:\/\/)?(?:www\.|mobile\.)?(?:twitter\.com|x\.com)\/@?([a-zA-Z0-9_]{1,50})'
    m_user = re.search(user_url_pattern, raw, re.IGNORECASE)
    if m_user:
        username = m_user.group(1)
        if username.lower() not in ['home', 'explore', 'notifications', 'messages', 'settings', 'i', 'search']:
            canonical_url = f"https://x.com/{username}"
            return {
                "type": "user",
                "username": username,
                "url": canonical_url,
                "id": username.lower()
            }

    # 3. 普通用户名输入 (支持带@或不带@，支持前后空格)
    clean_username = raw.lstrip("@").strip().split("/")[0].split("?")[0].strip()
    if clean_username:
        canonical_url = f"https://x.com/{clean_username}"
        return {
            "type": "user",
            "username": clean_username,
            "url": canonical_url,
            "id": clean_username.lower()
        }

    return None

@app.post("/api/targets")
def add_target(target: TargetModel):
    targets = []
    if os.path.exists(config.TARGETS_FILE):
        try:
            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                targets = json.load(f)
        except Exception:
            targets = []

    parsed = parse_target_input(target.username)
    if not parsed:
        raise HTTPException(status_code=400, detail="无效的推特账号或链接地址，请重新输入")

    target_type = parsed["type"]
    clean_username = parsed["username"]
    tweet_id = parsed.get("tweet_id", "")
    target_url = parsed["url"]
    target_id = parsed["id"]

    # 查重逻辑
    for t in targets:
        if target_type == "tweet" and tweet_id:
            if t.get("tweet_id") == tweet_id or t.get("tweet_url") == target_url or t.get("url") == target_url:
                raise HTTPException(status_code=400, detail="该推文链接已在监听列表中")
        elif target_type == "user" and t.get("type", "user") == "user":
            if t.get("username", "").lower() == clean_username.lower():
                raise HTTPException(status_code=400, detail=f"博主 @{clean_username} 已在监控列表中")

    display_name = (target.name or "").strip()
    if not display_name:
        display_name = f"@{clean_username} 专属推文" if target_type == "tweet" else f"@{clean_username}"

    action_type = getattr(target, "action_type", None) or "both"
    new_entry = {
        "id": target_id,
        "type": target_type,
        "username": clean_username,
        "name": display_name,
        "url": target_url,
        "category": target.category or ("精细截流" if target_type == "tweet" else "泛流量"),
        "priority": target.priority or "medium",
        "action_type": action_type
    }
    if target_type == "tweet":
        new_entry["tweet_id"] = tweet_id
        new_entry["tweet_url"] = target_url

    targets.append(new_entry)

    with open(config.TARGETS_FILE, "w", encoding="utf-8") as f:
        json.dump(targets, f, ensure_ascii=False, indent=2)

    if target_type == "tweet":
        bot_service.log(f"已将推文监听地址添加到监控清单: @{clean_username} (ID: {tweet_id})", "success")
    else:
        bot_service.log(f"已将 @{clean_username} 添加到监控清单", "success")

    # 若新添加的目标包含仿写用途，立即启动异步抓取推文素材入库
    if action_type in ["both", "imitate"]:
        def _bg_fetch_new_target():
            try:
                time.sleep(1)
                if target_type == "tweet" and tweet_id:
                    bot_service.fetch_imitation_single_tweet(target_url)
                else:
                    bot_service.fetch_imitation_tweets_from_user(clean_username, max_count=6)
            except Exception as e:
                bot_service.log(f"自动抓取新录入目标推文异常: {e}", "warning")

        threading.Thread(target=_bg_fetch_new_target, daemon=True).start()

    return {"status": "success", "targets": targets}


class UpdateTargetActionTypeRequest(BaseModel):
    action_type: str  # "both" | "comment" | "imitate"

@app.put("/api/targets/{identifier:path}/action-type")
def update_target_action_type(identifier: str, req: UpdateTargetActionTypeRequest):
    targets = []
    if os.path.exists(config.TARGETS_FILE):
        try:
            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                targets = json.load(f)
        except Exception:
            targets = []

    clean_id = identifier.strip().lower().lstrip("@")
    found_target = None
    for t in targets:
        t_id = str(t.get("id", "")).lower()
        t_user = str(t.get("username", "")).lower().lstrip("@")
        t_tid = str(t.get("tweet_id", "")).lower()
        if clean_id in (t_id, t_user, t_tid):
            t["action_type"] = req.action_type
            found_target = t
            break

    if not found_target:
        raise HTTPException(status_code=404, detail="未找到该监听目标")

    with open(config.TARGETS_FILE, "w", encoding="utf-8") as f:
        json.dump(targets, f, ensure_ascii=False, indent=2)

    type_desc = {
        "both": "🌟 评论 + 复刻 (双重监听)",
        "comment": "💬 仅自动评论",
        "imitate": "🎨 仅复刻对标"
    }.get(req.action_type, req.action_type)

    bot_service.log(f"已将目标 @{found_target.get('username')} 监听用途调整为【{type_desc}】", "success")

    # 若调整为仿写用途，自动后台补充抓取该目标推文素材入库
    if req.action_type in ["both", "imitate"]:
        def _bg_fetch_target():
            try:
                time.sleep(1)
                t_user = found_target.get("username", "").strip().lstrip("@")
                t_type = found_target.get("type", "user")
                t_url = found_target.get("url", "")
                if t_type == "tweet" and t_url:
                    bot_service.fetch_imitation_single_tweet(t_url)
                elif t_user:
                    bot_service.fetch_imitation_tweets_from_user(t_user, max_count=6)
            except Exception as e:
                bot_service.log(f"自动抓取复刻推文素材异常: {e}", "warning")
        threading.Thread(target=_bg_fetch_target, daemon=True).start()

    return {"status": "success", "targets": targets, "target": found_target}

@app.delete("/api/targets/{identifier:path}")
def delete_target(identifier: str):
    targets = []
    if os.path.exists(config.TARGETS_FILE):
        try:
            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                targets = json.load(f)
        except Exception:
            targets = []

    clean_id = identifier.lstrip("@").strip().lower()
    filtered = []
    for t in targets:
        t_id = str(t.get("id", "")).lower()
        t_user = str(t.get("username", "")).lower()
        t_tid = str(t.get("tweet_id", "")).lower()
        if clean_id in (t_id, t_user, t_tid):
            continue
        filtered.append(t)

    with open(config.TARGETS_FILE, "w", encoding="utf-8") as f:
        json.dump(filtered, f, ensure_ascii=False, indent=2)

    bot_service.log(f"已将目标 [{identifier}] 移出监控清单", "info")
    return {"status": "success", "targets": filtered}

@app.get("/api/blocked-keywords")
def get_blocked_keywords():
    if os.path.exists(config.BLOCKED_KEYWORDS_FILE):
        try:
            with open(config.BLOCKED_KEYWORDS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return getattr(config, "DEFAULT_BLOCKED_KEYWORDS", [])

@app.post("/api/blocked-keywords")
def add_blocked_keywords(req: KeywordRequest):
    current = get_blocked_keywords()
    raw = req.keyword.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="关键词不能为空")
    split_words = [w.strip() for w in re.split(r"[,，、\s\n]+", raw) if w.strip()]
    added_count = 0
    for w in split_words:
        if w not in current:
            current.append(w)
            added_count += 1
    
    with open(config.BLOCKED_KEYWORDS_FILE, "w", encoding="utf-8") as f:
        json.dump(current, f, ensure_ascii=False, indent=2)

    bot_service.log(f"已添加 {added_count} 个屏蔽词到过滤库", "success")
    return {"status": "success", "keywords": current}

@app.delete("/api/blocked-keywords/{keyword}")
def delete_blocked_keyword(keyword: str):
    current = get_blocked_keywords()
    keyword = keyword.strip()
    filtered = [w for w in current if w != keyword]
    with open(config.BLOCKED_KEYWORDS_FILE, "w", encoding="utf-8") as f:
        json.dump(filtered, f, ensure_ascii=False, indent=2)

    bot_service.log(f"已移出屏蔽词: {keyword}", "info")
    return {"status": "success", "keywords": filtered}

@app.post("/api/blocked-keywords/reset")
def reset_blocked_keywords():
    defaults = getattr(config, "DEFAULT_BLOCKED_KEYWORDS", [])
    with open(config.BLOCKED_KEYWORDS_FILE, "w", encoding="utf-8") as f:
        json.dump(defaults, f, ensure_ascii=False, indent=2)
    bot_service.log("已恢复系统推荐的默认屏蔽过滤词库", "info")
    return {"status": "success", "keywords": defaults}

@app.get("/api/rest-periods")
def get_rest_periods():
    return bot_service.get_rest_periods()

@app.post("/api/rest-periods")
def save_rest_period(req: RestPeriodRequest):
    try:
        periods = bot_service.get_rest_periods()
        start = (req.start or "").strip()
        end = (req.end or "").strip()
        if not start or not end:
            raise HTTPException(status_code=400, detail="开始时间和结束时间均不能为空")

        req_id = (req.id or "").strip()
        period_id = req_id if req_id else f"period_{int(time.time()*1000)}"
        name = (req.name or "").strip() or "休息时段"
        is_enabled = True if req.enabled is None else bool(req.enabled)

        found = False
        new_periods = []
        for p in periods:
            if p.get("id") == period_id:
                new_periods.append({
                    "id": period_id,
                    "name": name,
                    "start": start,
                    "end": end,
                    "enabled": is_enabled
                })
                found = True
            else:
                new_periods.append(p)
        if not found:
            new_periods.append({
                "id": period_id,
                "name": name,
                "start": start,
                "end": end,
                "enabled": is_enabled
            })

        with open(config.REST_PERIODS_FILE, "w", encoding="utf-8") as f:
            json.dump(new_periods, f, ensure_ascii=False, indent=2)

        bot_service.log(f"已保存休息时间段【{name} ({start} ~ {end})】", "success")
        return {"status": "success", "periods": new_periods}
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"保存休息时段失败: {str(e)}")

@app.put("/api/rest-periods/{period_id}/toggle")
def toggle_rest_period(period_id: str):
    periods = bot_service.get_rest_periods()
    toggled_name = ""
    new_state = False
    for p in periods:
        if p.get("id") == period_id:
            p["enabled"] = not p.get("enabled", True)
            toggled_name = p.get("name", "休息时段")
            new_state = p["enabled"]
            break

    with open(config.REST_PERIODS_FILE, "w", encoding="utf-8") as f:
        json.dump(periods, f, ensure_ascii=False, indent=2)

    state_desc = "已开启" if new_state else "已停用"
    bot_service.log(f"休息时段【{toggled_name}】{state_desc}", "info")
    return {"status": "success", "periods": periods}

@app.delete("/api/rest-periods/{period_id}")
def delete_rest_period(period_id: str):
    periods = bot_service.get_rest_periods()
    del_name = ""
    filtered = []
    for p in periods:
        if p.get("id") == period_id:
            del_name = p.get("name", "休息时段")
        else:
            filtered.append(p)

    with open(config.REST_PERIODS_FILE, "w", encoding="utf-8") as f:
        json.dump(filtered, f, ensure_ascii=False, indent=2)

    bot_service.log(f"已删除休息时段【{del_name}】", "info")
    return {"status": "success", "periods": filtered}

@app.post("/api/rest-periods/reset")
def reset_rest_periods():
    defaults = getattr(config, "DEFAULT_REST_PERIODS", [])
    with open(config.REST_PERIODS_FILE, "w", encoding="utf-8") as f:
        json.dump(defaults, f, ensure_ascii=False, indent=2)
    bot_service.log("已恢复系统默认推荐的休息作息时段", "info")
    return {"status": "success", "periods": defaults}

@app.get("/api/history")
def get_history():
    history = bot_service.get_history()
    replied_ids = history.get("replied_ids", {})
    # 转换为数组，倒序返回全部已发布记录
    items = []
    for tweet_id, data in replied_ids.items():
        items.append({
            "tweet_id": tweet_id,
            "author": data.get("author", "未知"),
            "tweet_text": data.get("tweet_text", ""),
            "reply_text": data.get("reply_text", ""),
            "tweet_url": data.get("tweet_url", ""),
            "reply_url": data.get("reply_url", ""),
            "likes": int(data.get("likes") or 0),
            "replies_count": int(data.get("replies_count") or 0),
            "views": int(data.get("views") or 0),
            "visibility": bot_service._get_effective_visibility(data),
            "metrics_updated_at": data.get("metrics_updated_at", ""),
            "timestamp": data.get("timestamp", "")
        })
    items.sort(key=lambda x: x["timestamp"], reverse=True)
    return items

class BatchDeleteHistoryRequest(BaseModel):
    tweet_ids: list[str]

@app.delete("/api/history/{tweet_id}")
def delete_history_item(tweet_id: str):
    success = bot_service.delete_history_item(tweet_id)
    if success:
        return {"status": "success", "message": "删除成功"}
    raise HTTPException(status_code=404, detail="未找到该历史记录")

@app.post("/api/history/batch-delete")
def batch_delete_history(req: BatchDeleteHistoryRequest):
    count = bot_service.delete_history_batch(req.tweet_ids)
    return {"status": "success", "deleted_count": count}

@app.delete("/api/history")
def clear_history():
    count = bot_service.clear_history()
    return {"status": "success", "cleared_count": count}

@app.get("/api/analytics/overview")
def get_analytics_overview():
    return bot_service.get_analytics_overview()

@app.get("/api/analytics/status")
def get_analytics_status():
    return {
        "is_refreshing": bot_service.is_refreshing_analytics,
        "is_checking_health": bot_service.is_checking_health,
        "last_synced_at": getattr(bot_service, "_last_analytics_sync_at", ""),
        "last_sync_message": getattr(bot_service, "_last_analytics_message", ""),
        "last_sync_error": getattr(bot_service, "_last_analytics_error", ""),
    }

@app.post("/api/analytics/refresh")
def refresh_analytics():
    if bot_service.is_refreshing_analytics:
        return {"status": "busy"}
    success = bot_service.trigger_refresh_analytics()
    return {"status": "started" if success else "failed"}

@app.post("/api/health/check")
def trigger_health_check():
    if bot_service.is_checking_health:
        return {"status": "busy"}
    success = bot_service.trigger_health_check()
    return {"status": "started" if success else "failed"}

@app.post("/api/test-generate")
def test_generate(req: TestGenerateRequest):
    if not req.tweet_text.strip():
        raise HTTPException(status_code=400, detail="推文内容不能为空")
    max_len = getattr(config, "MAX_COMMENT_LENGTH", 35)
    hit_kw = bot_service.find_blocked_keyword(req.tweet_text)
    style = req.style if req.style else getattr(config, "COMMENT_STYLE", "human_spicy")
    reply = llm_client.generate_reply(req.tweet_text, max_chars=max_len, style_override=style)
    style_info = getattr(llm_client, "HUMAN_COMMENT_STYLES", {}).get(style, {})
    return {
        "reply": reply,
        "length": len(reply),
        "is_valid": len(reply) <= max_len,
        "max_length": max_len,
        "blocked_keyword": hit_kw,
        "style": style,
        "style_name": style_info.get("name", "活人神评")
    }

class ExtractUrlRequest(BaseModel):
    url: str

@app.post("/api/ai/extract_url")
def api_extract_url(req: ExtractUrlRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="网址不能为空")
    res = article_extractor.extract_content_from_url(url)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "未能从该网址提取到文章正文"))
    return res

class TweetRewriteRequest(BaseModel):
    text: str
    style: str = "all"
    include_tags: bool = True
    include_emojis: bool = True
    include_cta: bool = True
    custom_instruction: str = ""
    language: str = "zh"
    is_premium: Optional[bool] = None
    target_length: Optional[str] = "500"

@app.post("/api/ai/rewrite")
def api_rewrite_tweet(req: TweetRewriteRequest):
    raw = req.text.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="改写素材不能为空")

    extracted_url = None
    extracted_title = None
    extracted_chars = 0
    extracted_images = []
    extracted_videos = []

    # 智能识别输入是否包含网址（支持新闻网页、推特推文链接、博客文章等）
    url_matches = re.findall(r'https?://[^\s<>"]+', raw)
    if url_matches:
        target_url = url_matches[0]
        user_notes = re.sub(r'https?://[^\s<>"]+', '', raw).strip()
        extract_res = article_extractor.extract_content_from_url(target_url)
        if extract_res.get("success"):
            extracted_url = target_url
            extracted_title = extract_res.get("title", "")
            raw = extract_res.get("content", "")
            extracted_chars = len(raw)
            extracted_images = extract_res.get("images", [])
            extracted_videos = extract_res.get("videos", [])
            if user_notes:
                req.custom_instruction = f"{user_notes}\n{req.custom_instruction}".strip() if req.custom_instruction else user_notes
        else:
            if not user_notes or len(user_notes) < 15:
                err_msg = extract_res.get("error", "未能从该网址提取到文章正文")
                raise HTTPException(
                    status_code=400,
                    detail=f"链接正文解析失败：{err_msg}。请直接将文章正文复制粘贴到输入框中进行改写。"
                )

    resolved_is_premium = req.is_premium if req.is_premium is not None else bool(getattr(config, "TWITTER_IS_PREMIUM", False))

    result = llm_client.rewrite_tweet(
        original_text=raw,
        style=req.style,
        include_tags=req.include_tags,
        include_emojis=req.include_emojis,
        include_cta=req.include_cta,
        custom_instruction=req.custom_instruction,
        language=req.language,
        is_premium=resolved_is_premium,
        target_length=req.target_length or "500",
    )
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "AI改写失败，请检查模型配置"))

    if extracted_url:
        result["source_url"] = extracted_url
        result["source_title"] = extracted_title
        result["extracted_chars"] = extracted_chars
        result["images"] = extracted_images
        result["videos"] = extracted_videos

    return result

@app.get("/api/config")
def get_config():
    # 隐藏 API Key 部分字符
    key_display = config.LLM_API_KEY
    if key_display and len(key_display) > 8:
        key_display = key_display[:4] + "*" * (len(key_display) - 8) + key_display[-4:]

    return {
        "llm_provider": config.LLM_PROVIDER,
        "llm_api_key": key_display,
        "llm_base_url": config.LLM_BASE_URL,
        "llm_model": config.LLM_MODEL,
        "daily_limit": config.DAILY_LIMIT,
        "min_delay": config.MIN_DELAY_SECONDS,
        "max_delay": config.MAX_DELAY_SECONDS,
        "comment_mode": getattr(config, "COMMENT_MODE", "mixed"),
        "use_cdp": getattr(config, "USE_CDP", False),
        "cdp_url": getattr(config, "CDP_URL", "http://127.0.0.1:9222"),
        "has_auth_token": bool(getattr(config, "TWITTER_AUTH_TOKEN", "")),
        "auth_token_preview": (config.TWITTER_AUTH_TOKEN[:6] + "..." + config.TWITTER_AUTH_TOKEN[-4:]) if getattr(config, "TWITTER_AUTH_TOKEN", "") else "",
        "is_premium": bool(getattr(config, "TWITTER_IS_PREMIUM", False)),
        "account_handle": getattr(config, "TWITTER_ACCOUNT_HANDLE", ""),
        "browser_channel": getattr(config, "BROWSER_CHANNEL", "chrome"),
        "local_proxy_port": getattr(config, "LOCAL_PROXY_PORT", ""),
        "app_version": getattr(config, "APP_VERSION", "1.7.13"),
        "headless": config.HEADLESS,
        "close_to_tray": getattr(config, "CLOSE_TO_TRAY", True),
        "max_comment_length": getattr(config, "MAX_COMMENT_LENGTH", 25),
        "enable_fresh_filter": getattr(config, "ENABLE_FRESH_FILTER", False),
        "viral_preset": getattr(config, "VIRAL_PRESET", "early"),
        "viral_early_window_mins": getattr(config, "VIRAL_EARLY_WINDOW_MINS", 30),
        "viral_early_min_likes": getattr(config, "VIRAL_EARLY_MIN_LIKES", 2),
        "max_tweet_age_minutes": getattr(config, "MAX_TWEET_AGE_MINUTES", 240),
        "enable_hot_post_filter": getattr(config, "ENABLE_HOT_POST_FILTER", True),
        "min_hot_likes": getattr(config, "MIN_HOT_LIKES", 15),
        "min_hot_replies": getattr(config, "MIN_HOT_REPLIES", 3),
        "min_hot_views": getattr(config, "MIN_HOT_VIEWS", 2000),
        "only_verified_users": getattr(config, "ONLY_VERIFIED_USERS", False),
        "enable_second_reply": getattr(config, "ENABLE_SECOND_REPLY", True),
        "max_second_replies_per_tweet": getattr(config, "MAX_SECOND_REPLIES_PER_TWEET", 1),
        "daily_second_reply_limit": getattr(config, "DAILY_SECOND_REPLY_LIMIT", 20),
        "enable_health_check": getattr(config, "ENABLE_HEALTH_CHECK", True),
        "auto_like_on_reply": getattr(config, "AUTO_LIKE_ON_REPLY", False),
        "target_language": getattr(config, "TARGET_LANGUAGE", "all"),
        "reply_language": getattr(config, "REPLY_LANGUAGE", "zh"),
        "filter_cosmetics": getattr(config, "FILTER_COSMETICS", True),
        "comment_style": getattr(config, "COMMENT_STYLE", "human_spicy"),
        "comment_style_prompt": getattr(config, "COMMENT_STYLE_PROMPT", ""),
        "comment_styles": getattr(llm_client, "HUMAN_COMMENT_STYLES", {}),
        "account_persona": getattr(config, "ACCOUNT_PERSONA", "中文互联网资深冲浪活人博主，接地气、有网梗、幽默辛辣、反内卷，聚焦科技、数码、商业、职场现实与生活趣闻。严禁参与女性美妆护肤、化妆品推销及异国外语广告。")
    }

@app.post("/api/config")
def update_config(req: ConfigUpdateRequest):
    env_path = os.path.join(config.BASE_DIR, ".env")
    lines = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

    # 如果传入的不是星号占位符，更新 key
    new_key = req.llm_api_key
    if "*" in new_key:
        new_key = config.LLM_API_KEY # 维持原值

    target_lang_val = req.target_language
    if isinstance(target_lang_val, list):
        target_lang_str = ",".join(target_lang_val) if target_lang_val else "all"
    else:
        target_lang_str = str(target_lang_val).strip()
    if not target_lang_str:
        target_lang_str = "all"

    new_env_content = f"""# Auto-generated by UI Dashboard
LLM_PROVIDER={req.llm_provider}
LLM_API_KEY={new_key}
LLM_BASE_URL={req.llm_base_url}
LLM_MODEL={req.llm_model}
DAILY_LIMIT={req.daily_limit}
MAX_COMMENT_LENGTH={req.max_comment_length}
MIN_DELAY_SECONDS={req.min_delay}
MAX_DELAY_SECONDS={req.max_delay}
COMMENT_MODE={req.comment_mode}
ENABLE_HOT_POST_FILTER={str(req.enable_hot_post_filter).lower()}
VIRAL_PRESET={req.viral_preset}
VIRAL_EARLY_WINDOW_MINS={req.viral_early_window_mins}
VIRAL_EARLY_MIN_LIKES={req.viral_early_min_likes}
MIN_HOT_LIKES={req.min_hot_likes}
MIN_HOT_REPLIES={req.min_hot_replies}
MIN_HOT_VIEWS={req.min_hot_views}
MAX_TWEET_AGE_MINUTES={req.max_tweet_age_minutes}
ENABLE_FRESH_FILTER={str(req.enable_fresh_filter).lower()}
ONLY_VERIFIED_USERS={str(req.only_verified_users).lower()}
ENABLE_SECOND_REPLY={str(req.enable_second_reply).lower()}
MAX_SECOND_REPLIES_PER_TWEET={req.max_second_replies_per_tweet}
DAILY_SECOND_REPLY_LIMIT={req.daily_second_reply_limit}
ENABLE_HEALTH_CHECK={str(req.enable_health_check).lower()}
AUTO_LIKE_ON_REPLY={str(req.auto_like_on_reply).lower()}
TARGET_LANGUAGE={target_lang_str}
REPLY_LANGUAGE={req.reply_language}
FILTER_COSMETICS={str(req.filter_cosmetics).lower()}
COMMENT_STYLE={req.comment_style}
COMMENT_STYLE_PROMPT={req.comment_style_prompt}
ACCOUNT_PERSONA={req.account_persona}
USE_CDP={str(req.use_cdp).lower()}
CDP_URL={req.cdp_url}
TWITTER_AUTH_TOKEN={getattr(config, "TWITTER_AUTH_TOKEN", "")}
TWITTER_CT0={getattr(config, "TWITTER_CT0", "")}
TWITTER_IS_PREMIUM={str(bool(getattr(config, "TWITTER_IS_PREMIUM", False))).lower()}
TWITTER_ACCOUNT_HANDLE={getattr(config, "TWITTER_ACCOUNT_HANDLE", "")}
BROWSER_CHANNEL={(req.browser_channel or 'chrome').strip()}
LOCAL_PROXY_PORT={req.local_proxy_port.strip()}
HEADLESS={str(req.headless).lower()}
CLOSE_TO_TRAY={str(req.close_to_tray).lower()}
"""
    with open(env_path, "w", encoding="utf-8") as f:
        f.write(new_env_content)

    # 动态热更新当前内存配置
    config.LLM_PROVIDER = req.llm_provider
    config.LLM_API_KEY = new_key
    config.LLM_BASE_URL = req.llm_base_url
    config.LLM_MODEL = req.llm_model
    config.DAILY_LIMIT = req.daily_limit
    config.MAX_COMMENT_LENGTH = req.max_comment_length
    config.MIN_DELAY_SECONDS = req.min_delay
    config.MAX_DELAY_SECONDS = req.max_delay
    config.COMMENT_MODE = req.comment_mode
    config.ENABLE_HOT_POST_FILTER = req.enable_hot_post_filter
    config.VIRAL_PRESET = req.viral_preset
    config.VIRAL_EARLY_WINDOW_MINS = req.viral_early_window_mins
    config.VIRAL_EARLY_MIN_LIKES = req.viral_early_min_likes
    config.MIN_HOT_LIKES = req.min_hot_likes
    config.MIN_HOT_REPLIES = req.min_hot_replies
    config.MIN_HOT_VIEWS = req.min_hot_views
    config.MAX_TWEET_AGE_MINUTES = req.max_tweet_age_minutes
    config.ENABLE_FRESH_FILTER = req.enable_fresh_filter
    config.ONLY_VERIFIED_USERS = req.only_verified_users
    config.ENABLE_SECOND_REPLY = req.enable_second_reply
    config.MAX_SECOND_REPLIES_PER_TWEET = req.max_second_replies_per_tweet
    config.DAILY_SECOND_REPLY_LIMIT = req.daily_second_reply_limit
    config.ENABLE_HEALTH_CHECK = req.enable_health_check
    config.AUTO_LIKE_ON_REPLY = req.auto_like_on_reply
    config.TARGET_LANGUAGE = target_lang_str
    config.REPLY_LANGUAGE = req.reply_language
    config.FILTER_COSMETICS = req.filter_cosmetics
    config.COMMENT_STYLE = req.comment_style
    config.COMMENT_STYLE_PROMPT = req.comment_style_prompt
    config.ACCOUNT_PERSONA = req.account_persona
    config.USE_CDP = req.use_cdp
    config.CDP_URL = req.cdp_url
    config.BROWSER_CHANNEL = (req.browser_channel or "chrome").strip()
    config.LOCAL_PROXY_PORT = req.local_proxy_port.strip()
    config.HEADLESS = req.headless
    config.CLOSE_TO_TRAY = req.close_to_tray

    bot_service.log("系统运行参数已更新并保存至 .env", "success")
    return {"status": "success"}

@app.post("/api/config/test-llm")
def test_llm_api(req: TestLLMRequest):
    # 如果传入星号占位符，还原为系统当前存储的真实密钥
    key = req.llm_api_key.strip()
    if "*" in key:
        key = config.LLM_API_KEY
    
    return llm_client.test_llm_connection(
        provider=req.llm_provider,
        api_key=key,
        base_url=req.llm_base_url,
        model=req.llm_model
    )

@app.get("/api/logs")
def get_logs():
    return list(bot_service.logs)

@app.get("/api/logs/stream")
async def stream_logs(request: Request):
    """Server-Sent Events 实时推送日志"""
    q = queue.Queue()
    bot_service.log_subscribers.append(q)

    async def event_generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    entry = q.get_nowait()
                    data = json.dumps(entry, ensure_ascii=False)
                    yield f"data: {data}\n\n"
                except queue.Empty:
                    await asyncio.sleep(0.5)
        finally:
            if q in bot_service.log_subscribers:
                bot_service.log_subscribers.remove(q)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

# 挂载前端页面
@app.get("/", response_class=HTMLResponse)
def index():
    html_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(html_file):
        with open(html_file, "r", encoding="utf-8") as f:
            return HTMLResponse(
                content=f.read(),
                headers={
                    "Referrer-Policy": "no-referrer",
                    "Cache-Control": "no-store",
                },
            )
    return HTMLResponse("<h1>可视化前端 index.html 正在生成...</h1>")


@app.api_route("/api/media/video-proxy", methods=["GET", "HEAD"])
def proxy_twitter_video(url: str, request: Request):
    """本地流式代理 Twitter 视频，规避 CDN Referer 403 并完整支持 Range 分片拖拽播放"""
    target = (url or "").strip()
    parsed = urllib.parse.urlparse(target)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not (host == "twimg.com" or host.endswith(".twimg.com")):
        raise HTTPException(status_code=400, detail="仅支持代理 twimg.com 媒体资源")

    upstream_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Referer": "https://x.com/",
        "Origin": "https://x.com",
        "Accept": "*/*",
    }
    range_hdr = request.headers.get("range")
    if range_hdr:
        upstream_headers["Range"] = range_hdr

    try:
        upstream = requests.request(
            method=request.method,
            url=target,
            headers=upstream_headers,
            proxies=config.get_requests_proxies(target),
            stream=(request.method == "GET"),
            timeout=(10, 30),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"视频代理请求失败: {e}")

    if upstream.status_code >= 400:
        upstream.close()
        raise HTTPException(status_code=upstream.status_code, detail=f"上游视频返回 {upstream.status_code}")

    resp_headers = {
        "Content-Type": upstream.headers.get("Content-Type") or "video/mp4",
        "Accept-Ranges": upstream.headers.get("Accept-Ranges") or "bytes",
        "Cache-Control": "public, max-age=3600",
    }
    for hdr_name in ("Content-Length", "Content-Range"):
        hdr_val = upstream.headers.get(hdr_name)
        if hdr_val:
            resp_headers[hdr_name] = hdr_val

    if request.method == "HEAD":
        upstream.close()
        return Response(status_code=upstream.status_code, headers=resp_headers)

    def _stream_chunks():
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return StreamingResponse(
        _stream_chunks(),
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=resp_headers["Content-Type"],
    )


def _fetch_rgb_image(url: str):
    """下载远程或 DataURL 图片并转为干净的 RGB PIL.Image 对象"""
    import base64
    import io
    from PIL import Image

    target = (url or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="图片地址不能为空")

    if target.startswith("data:image/"):
        try:
            _, b64_part = target.split(",", 1)
            raw_bytes = base64.b64decode(b64_part)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"无效的 Base64 图片数据: {e}")
    elif target.startswith("/api/media/local/images/"):
        raw_name = urllib.parse.unquote(target.split("/api/media/local/images/", 1)[1].split("?", 1)[0])
        safe_name = os.path.basename(raw_name)
        if not safe_name or safe_name in (".", ".."):
            raise HTTPException(status_code=400, detail="无效的本地图片文件名")
        file_path = os.path.join(config.MEDIA_CACHE_IMAGES_DIR, safe_name)
        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail="本地缓存图片不存在")
        with open(file_path, "rb") as f:
            raw_bytes = f.read()
    else:
        parsed = urllib.parse.urlparse(target)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host:
            raise HTTPException(status_code=400, detail="仅支持 http/https 图片地址")
        referer = "https://x.com/" if (host == "twimg.com" or host.endswith(".twimg.com")) else f"{parsed.scheme}://{parsed.netloc}/"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Referer": referer,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        try:
            resp = requests.get(target, headers=headers, proxies=config.get_requests_proxies(target), timeout=(8, 15))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"下载图片失败: {e}")
        if resp.status_code >= 400:
            raise HTTPException(status_code=resp.status_code, detail=f"图片服务器返回 {resp.status_code}")
        raw_bytes = resp.content

    try:
        img = Image.open(io.BytesIO(raw_bytes))
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            return bg
        return img.convert("RGB")
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"解析图片格式失败: {e}")


class CopyImageRequest(BaseModel):
    url: str


@app.post("/api/media/copy-image")
def copy_image_to_clipboard(req: CopyImageRequest):
    """下载远程图片并直接写入 Windows 系统剪贴板 (CF_DIB)，支持直接 Ctrl+V 粘贴到 X 发推框"""
    import io
    try:
        import win32clipboard
    except ImportError as e:
        raise HTTPException(status_code=501, detail=f"当前环境未启用 win32clipboard: {e}")

    rgb_img = _fetch_rgb_image(req.url)
    output = io.BytesIO()
    rgb_img.save(output, "BMP")
    dib_data = output.getvalue()[14:]

    last_err = None
    for _ in range(4):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_data)
                return {"success": True, "width": rgb_img.width, "height": rgb_img.height}
            finally:
                win32clipboard.CloseClipboard()
        except Exception as e:
            last_err = e
            time.sleep(0.05)

    raise HTTPException(status_code=500, detail=f"写入系统剪贴板失败: {last_err}")


@app.get("/api/media/image-proxy")
def proxy_image_png(url: str):
    """代理远程图片并统一转为 PNG，供前端剪贴板降级方案使用"""
    import io
    rgb_img = _fetch_rgb_image(url)
    buf = io.BytesIO()
    rgb_img.save(buf, "PNG")
    return Response(
        content=buf.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.api_route("/api/media/local/{media_kind}/{filename}", methods=["GET", "HEAD"])
def serve_local_cached_media(media_kind: str, filename: str, request: Request, download: int = 0):
    """提供本地缓存的视频(支持 Range 拖拽播放)与图片访问"""
    kind = (media_kind or "").strip().lower()
    if kind not in ("videos", "images"):
        raise HTTPException(status_code=400, detail="不支持的媒体类型")
    safe_name = os.path.basename(filename or "")
    if not safe_name or safe_name in (".", ".."):
        raise HTTPException(status_code=400, detail="无效文件名")
    base_dir = config.MEDIA_CACHE_VIDEOS_DIR if kind == "videos" else config.MEDIA_CACHE_IMAGES_DIR
    file_path = os.path.join(base_dir, safe_name)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="本地缓存媒体不存在")

    file_size = os.path.getsize(file_path)
    media_type = "video/mp4" if safe_name.lower().endswith(".mp4") else "image/jpeg"
    if safe_name.lower().endswith(".png"):
        media_type = "image/png"

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
    }
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'

    range_hdr = request.headers.get("range")
    if range_hdr and kind == "videos":
        m = re.match(r"bytes=(\d+)-(\d*)", range_hdr.strip())
        if m:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else (file_size - 1)
            end = min(end, file_size - 1)
            if start >= file_size:
                raise HTTPException(status_code=416, detail="Range Not Satisfiable")
            length = end - start + 1
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(length)
            if request.method == "HEAD":
                return Response(status_code=206, headers=headers, media_type=media_type)

            def _iter_range():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    rem = length
                    while rem > 0:
                        chunk = f.read(min(65536, rem))
                        if not chunk:
                            break
                        rem -= len(chunk)
                        yield chunk

            return StreamingResponse(_iter_range(), status_code=206, headers=headers, media_type=media_type)

    headers["Content-Length"] = str(file_size)
    if request.method == "HEAD":
        return Response(status_code=200, headers=headers, media_type=media_type)

    def _iter_full():
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk

    return StreamingResponse(_iter_full(), status_code=200, headers=headers, media_type=media_type)


class MediaRevealRequest(BaseModel):
    path: str


@app.post("/api/media/reveal")
def api_reveal_media(req: MediaRevealRequest):
    """在操作系统的资源管理器中定位并选中媒体文件"""
    file_path = (req.path or "").strip()
    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="本地媒体文件不存在或已被清除")

    norm_path = os.path.normpath(os.path.abspath(file_path))
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer.exe", f"/select,{norm_path}"])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", norm_path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(norm_path)])
        return {"status": "success", "message": f"已在资源管理器中定位: {os.path.basename(norm_path)}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"打开文件目录失败: {e}")


class OpenExternalUrlRequest(BaseModel):
    url: str


@app.post("/api/system/open-external-url")
def api_open_external_url(req: OpenExternalUrlRequest):
    """在用户系统日常默认浏览器（现有浏览器）中打开新标签页发推"""
    target_url = (req.url or "").strip()
    if not target_url:
        raise HTTPException(status_code=400, detail="URL 不能为空")
    if not (target_url.startswith("http://") or target_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="仅支持打开网页链接")

    try:
        import webbrowser
        webbrowser.open(target_url, new=2)
        return {"status": "success", "url": target_url}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"打开现有浏览器失败: {e}")





# -------------------------------------------------------------
# 🎨 仿写管理系统 API 接口 (Imitation Management APIs)
# -------------------------------------------------------------
class AddImitationTargetRequest(BaseModel):
    input_str: str # 用户输入的地址或用户名，如 https://x.com/elonmusk 或 @elonmusk 或 https://x.com/elonmusk/status/xxx
    name: Optional[str] = ""
    category: Optional[str] = "优质博主"

class ImportTweetUrlRequest(BaseModel):
    url: str

class ImportTweetRequest(BaseModel):
    tweet_text: str
    author: Optional[str] = "原创作者"
    author_name: Optional[str] = ""
    author_avatar: Optional[str] = ""
    tweet_url: Optional[str] = ""
    likes: Optional[int] = 1000
    retweets: Optional[int] = 100
    replies: Optional[int] = 50
    quotes: Optional[int] = 0
    bookmarks: Optional[int] = 0
    views: Optional[int] = 50000
    video_views: Optional[int] = 0
    images: Optional[list] = []
    videos: Optional[list] = []

class FetchTargetTweetsRequest(BaseModel):
    username: str
    max_count: Optional[int] = 30
    time_range: Optional[str] = "all"

class FetchAllTweetsRequest(BaseModel):
    time_range: Optional[str] = "all"
    source: Optional[str] = "all"
    source_id: Optional[str] = ""
    channel: Optional[str] = ""
    sort_by: Optional[str] = "likes"
    keyword: Optional[str] = ""
    max_count: Optional[int] = 30
    clear_before_fetch: Optional[bool] = False

class ClearImitationRequest(BaseModel):
    mode: Optional[str] = "all"  # "all", "current_source", "older_than_days"
    days: Optional[int] = 7
    source: Optional[str] = "all"

class ExternalSourceRequest(BaseModel):
    platform: str
    value: str
    source_type: Optional[str] = ""
    name: Optional[str] = ""
    category: Optional[str] = ""
    min_score: Optional[int] = 0

class CacheMediaRequest(BaseModel):
    tweet_id: str
    clean_fingerprint: bool = True
    force: bool = False

class OpenComposerMediaRequest(BaseModel):
    tweet_id: Optional[str] = ""
    text: str
    attach_media: bool = True
    media_mode: Optional[str] = "auto"  # auto | video | images | none
    selected_image_indices: Optional[List[int]] = None
    clean_fingerprint: bool = True

class SaveDraftRequest(BaseModel):
    id: Optional[str] = ""
    source_tweet_id: Optional[str] = ""
    source_author: Optional[str] = ""
    source_text: Optional[str] = ""
    draft_text: str
    style: Optional[str] = "viral"
    language: Optional[str] = "zh"

@app.get("/api/imitation/targets")
def api_get_imitation_targets():
    # 统一从 targets.json 读取包含仿写用途 (imitate 或 both) 的博主
    targets = []
    if os.path.exists(config.TARGETS_FILE):
        try:
            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                targets = json.load(f)
        except Exception:
            targets = []
    return [t for t in targets if t.get("action_type", "both") in ["imitate", "both"]]

@app.post("/api/imitation/targets")
def api_add_imitation_target(req: AddImitationTargetRequest):
    raw = req.input_str.strip()
    if not raw:
        raise HTTPException(status_code=400, detail="博主地址或用户名不能为空")

    parsed = parse_target_input(raw)
    if not parsed:
        raise HTTPException(status_code=400, detail="未能解析出有效的 Twitter 用户名或链接")

    clean_username = parsed["username"]
    target_id = parsed["id"]
    target_url = parsed["url"]
    target_type = parsed["type"]

    targets = []
    if os.path.exists(config.TARGETS_FILE):
        try:
            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                targets = json.load(f)
        except Exception:
            targets = []

    # 检查是否已存在
    existing = None
    for t in targets:
        if t.get("username", "").lower() == clean_username.lower() or t.get("id") == target_id:
            existing = t
            break

    if existing:
        if existing.get("action_type") == "comment":
            existing["action_type"] = "both"
            bot_service.log(f"博主 @{clean_username} 已在监听清单，已自动升级为【🌟 评论+复刻】双重监听！", "success")
        else:
            bot_service.log(f"博主 @{clean_username} 已在复刻监听清单中", "info")
    else:
        new_entry = {
            "id": target_id,
            "type": target_type,
            "username": clean_username,
            "name": (req.name or "").strip() or f"@{clean_username}",
            "url": target_url,
            "category": req.category or "优质博主",
            "priority": "medium",
            "action_type": "both"
        }
        if target_type == "tweet":
            new_entry["tweet_id"] = parsed.get("tweet_id", "")
            new_entry["tweet_url"] = target_url
        targets.insert(0, new_entry)
        bot_service.log(f"已将 @{clean_username} 添加到统一监听清单 (双重监听)", "success")

    with open(config.TARGETS_FILE, "w", encoding="utf-8") as f:
        json.dump(targets, f, ensure_ascii=False, indent=2)

    imitation_targets = [t for t in targets if t.get("action_type", "both") in ["imitate", "both"]]
    return {"status": "success", "targets": imitation_targets}

@app.delete("/api/imitation/targets/{target_id:path}")
def api_delete_imitation_target(target_id: str):
    targets = []
    if os.path.exists(config.TARGETS_FILE):
        try:
            with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                targets = json.load(f)
        except Exception:
            targets = []

    clean_id = str(target_id).strip().lower().lstrip("@")
    for t in targets:
        t_id = str(t.get("id", "")).lower()
        t_user = str(t.get("username", "")).lower().lstrip("@")
        if clean_id in (t_id, t_user):
            # 若是 both，仅移出仿写并保留其评论监听！
            if t.get("action_type") == "both":
                t["action_type"] = "comment"
                bot_service.log(f"已将 @{t.get('username')} 转为【💬 仅评论】，移出复刻列表", "info")
            else:
                targets.remove(t)
                bot_service.log(f"已将 @{t.get('username')} 移出监听清单", "info")
            break

    with open(config.TARGETS_FILE, "w", encoding="utf-8") as f:
        json.dump(targets, f, ensure_ascii=False, indent=2)

    imitation_targets = [t for t in targets if t.get("action_type", "both") in ["imitate", "both"]]
    return {"status": "success", "targets": imitation_targets}

@app.get("/api/imitation/tweets")
def api_get_imitation_tweets(
    author: str = "",
    sort_by: str = "likes",
    keyword: str = "",
    time_range: str = "all",
    source: str = "all",
    channel: str = "",
):
    return bot_service.get_imitation_tweets(
        author=author,
        sort_by=sort_by,
        keyword=keyword,
        time_range=time_range,
        source=source,
        channel=channel,
    )


@app.get("/api/external-sources")
def api_get_external_sources(platform: str = ""):
    return corpus_sources.get_external_sources(platform=platform)


@app.post("/api/external-sources")
def api_add_external_source(req: ExternalSourceRequest):
    try:
        item = corpus_sources.add_external_source(
            platform=req.platform,
            value=req.value,
            source_type=req.source_type or "",
            name=req.name or "",
            category=req.category or "",
            min_score=req.min_score or 0,
        )
        bot_service.log(f"已添加 [{item['platform'].upper()}] 采集源: {item['name']}", "success")
        return {"status": "success", "source": item, "sources": corpus_sources.get_external_sources()}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"添加外部采集源失败: {e}")


@app.delete("/api/external-sources/{source_id:path}")
def api_delete_external_source(source_id: str):
    ok = corpus_sources.delete_external_source(source_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到要删除的外部采集源")
    return {"status": "success", "sources": corpus_sources.get_external_sources()}


# 仿写推文后台抓取任务实时状态追踪
_scrape_lock = threading.Lock()
_scrape_tasks: Dict[str, Any] = {
    "is_scraping": False,
    "current_user": "",
    "status": "idle",
    "message": "",
    "count": 0,
    "new_count": 0,
    "updated_count": 0,
    "new_ids": [],
    "users_count": 0,
    "last_updated": 0
}

@app.get("/api/imitation/tweets/scrape-status")
def api_get_imitation_scrape_status():
    return _scrape_tasks

@app.post("/api/imitation/tweets/discover")
def api_discover_viral_imitation_tweets(req: Optional[FetchAllTweetsRequest] = Body(default=None)):
    req = req or FetchAllTweetsRequest()
    time_range = (req.time_range or "7d").strip().lower()
    if time_range == "all":
        time_range = "7d"
    sort_by = (req.sort_by or "likes").strip().lower()
    keyword = (req.keyword or "").strip()
    max_count = min(max(int(req.max_count or 30), 6), 200)

    tr_labels = {"24h": "过去24小时", "7d": "最近7天", "30d": "最近30天", "all": "全部时间"}
    tr_label = tr_labels.get(time_range, time_range)

    with _scrape_lock:
        now_ts = time.time()
        if _scrape_tasks.get("is_scraping") and (now_ts - float(_scrape_tasks.get("last_updated", 0) or 0) < 180):
            return {"status": "busy", "message": _scrape_tasks.get("message") or "推文抓取任务已在后台执行中，请稍候"}

        _scrape_tasks["is_scraping"] = True
        _scrape_tasks["current_user"] = "discover"
        _scrape_tasks["status"] = "scraping"
        _scrape_tasks["count"] = 0
        _scrape_tasks["new_count"] = 0
        _scrape_tasks["updated_count"] = 0
        _scrape_tasks["new_ids"] = []
        _scrape_tasks["users_count"] = 0
        _scrape_tasks["message"] = f"正在全网探索【{tr_label}】非监控列表高热爆款推文..."
        _scrape_tasks["last_updated"] = now_ts

    def _bg_discover():
        try:
            res = bot_service.discover_viral_imitation_tweets(
                time_range=time_range,
                sort_by=sort_by,
                keyword=keyword,
                max_count=max_count,
            )
            cnt = res.get("scraped_count", 0)
            added = res.get("added_count", 0)
            updated = res.get("updated_count", 0)
            disc_cnt = res.get("discover_count", 0)
            _scrape_tasks["is_scraping"] = False
            _scrape_tasks["current_user"] = ""
            _scrape_tasks["count"] = cnt
            _scrape_tasks["new_count"] = added
            _scrape_tasks["updated_count"] = updated
            _scrape_tasks["new_ids"] = res.get("added_ids", [])[:50]
            if cnt > 0:
                _scrape_tasks["status"] = "success"
                _scrape_tasks["message"] = (
                    f"全网【{tr_label}】探索完成：扫描 {cnt} 篇（含全网非监控 {disc_cnt} 篇），新增 {added} 篇"
                    + (f"，刷新 {updated} 篇互动数据" if updated else "")
                    + "！"
                )
            else:
                _scrape_tasks["status"] = "error" if res.get("error") else "empty"
                _scrape_tasks["message"] = res.get("error") or f"未找到符合【{tr_label}】条件的爆款推文，请尝试切换时间窗口或检查网络/Cookie"
        except Exception as e:
            _scrape_tasks["is_scraping"] = False
            _scrape_tasks["current_user"] = ""
            _scrape_tasks["status"] = "error"
            _scrape_tasks["message"] = f"全网爆款抓取异常: {e}"
        finally:
            _scrape_tasks["last_updated"] = time.time()

    threading.Thread(target=_bg_discover, daemon=True).start()
    return {"status": "started", "message": f"已在后台启动【{tr_label}】全网爆款发现任务，请稍候..."}

@app.post("/api/imitation/tweets/fetch-all")
def api_fetch_all_imitation_tweets(req: Optional[FetchAllTweetsRequest] = Body(default=None)):
    try:
        req = req or FetchAllTweetsRequest()
        time_range = (req.time_range or "all").strip().lower()
        raw_source = (req.source or "all").strip().lower()
        source = {"monitored": "x_monitored", "discover": "x_discover"}.get(raw_source, raw_source)
        source_id = (req.source_id or "").strip()
        channel = (req.channel or "").strip()
        sort_by = (req.sort_by or "likes").strip().lower()
        keyword = (req.keyword or "").strip()
        ext_max_count = min(max(int(req.max_count or 30), 6), 200)
        max_per_user = min(max(int(req.max_count or 30), 6), 200)

        targets = []
        if os.path.exists(config.TARGETS_FILE):
            try:
                with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                    targets = json.load(f)
            except Exception:
                targets = []

        imitate_users = []
        seen_lower = set()
        for t in targets:
            u = ""
            if isinstance(t, dict):
                act = (t.get("action_type") or "both").strip().lower()
                if act in ["imitate", "both", ""]:
                    u = (t.get("username") or "").strip().lstrip("@")
            elif isinstance(t, str):
                u = t.strip().lstrip("@")
            if u and u.lower() not in seen_lower:
                seen_lower.add(u.lower())
                imitate_users.append(u)

        if source == "x_monitored" and not imitate_users:
            raise HTTPException(status_code=400, detail="当前暂无已添加的 X 监控博主，请先在【采集源管理】中添加（用途需包含复刻）")

        if source in ("reddit", "youtube", "tiktok"):
            ext_list = corpus_sources.get_external_sources(platform=source)
            if not ext_list and not keyword:
                raise HTTPException(status_code=400, detail=f"当前尚未配置 {source.upper()} 采集源，请先在【采集源管理】中添加，或在搜索框输入关键词后抓取")

        tr_labels = {"24h": "过去24小时", "7d": "最近7天", "30d": "最近30天", "all": "全部时间"}
        tr_label = tr_labels.get(time_range, time_range)

        with _scrape_lock:
            now_ts = time.time()
            if _scrape_tasks.get("is_scraping") and (now_ts - float(_scrape_tasks.get("last_updated", 0) or 0) < 180):
                return {"status": "busy", "message": _scrape_tasks.get("message") or "语料抓取任务已在后台执行中，请稍候"}

            _scrape_tasks["is_scraping"] = True
            _scrape_tasks["current_user"] = source
            _scrape_tasks["status"] = "scraping"
            _scrape_tasks["count"] = 0
            _scrape_tasks["new_count"] = 0
            _scrape_tasks["updated_count"] = 0
            _scrape_tasks["new_ids"] = []
            _scrape_tasks["users_count"] = len(imitate_users)
            start_label_map = {
                "x_monitored": f"正在抓取 {len(imitate_users)} 位 X 监控博主【{tr_label}】推文...",
                "x_discover": f"正在抓取 Twitter (X) 全网热帖【{tr_label}】...",
                "reddit": f"正在从 Reddit 采集【{tr_label}】高赞图文/视频语料...",
                "youtube": f"正在从 YouTube 采集【{tr_label}】热门视频语料...",
                "tiktok": f"正在从 TikTok 采集热门短视频语料...",
                "all": f"正在同步采集 X + YouTube + TikTok + Reddit 多平台语料...",
            }
            _scrape_tasks["message"] = start_label_map.get(source, f"正在采集【{tr_label}】语料...")
            _scrape_tasks["last_updated"] = now_ts

        def _bg_fetch_all():
            if req.clear_before_fetch:
                bot_service.clear_imitation_tweets(mode="current_source", source=source)

            total_fetched = 0
            total_added = 0
            total_updated = 0
            all_new_ids = []
            seen_new_ids = set()
            errors = []

            def _merge_res(res_dict):
                nonlocal total_fetched, total_added, total_updated
                total_fetched += res_dict.get("scraped_count", 0)
                total_added += res_dict.get("added_count", 0)
                total_updated += res_dict.get("updated_count", 0)
                for nid in res_dict.get("added_ids", []):
                    if nid not in seen_new_ids:
                        seen_new_ids.add(nid)
                        all_new_ids.append(nid)

            try:
                if source in ("all", "x_monitored") and imitate_users:
                    bot_service.log(f"🐦 正在批量抓取 {len(imitate_users)} 位 X 监控博主的【{tr_label}】推文...", "info")
                    for idx, u in enumerate(imitate_users, 1):
                        if channel and channel.lower() != "all" and f"@{u.lower()}" != channel.lower() and u.lower() != channel.lower():
                            continue
                        _scrape_tasks["message"] = f"正在抓取 X 监控博主 ({idx}/{len(imitate_users)}) @{u}..."
                        _scrape_tasks["current_user"] = u
                        _scrape_tasks["last_updated"] = time.time()
                        try:
                            res = bot_service.fetch_imitation_tweets_from_user_detailed(
                                u, max_count=max_per_user, time_range=time_range
                            )
                            _merge_res(res)
                            if res.get("scraped_count", 0) == 0 and res.get("error"):
                                errors.append(f"X @{u}: {res['error']}")
                            if idx < len(imitate_users):
                                time.sleep(1.0)
                        except Exception as e:
                            errors.append(f"X @{u}: {e}")

                if source in ("all", "x_discover"):
                    discover_tr = "7d" if time_range == "all" else time_range
                    _scrape_tasks["message"] = f"正在探索 Twitter (X) 全网爆款推文【{tr_label}】..."
                    _scrape_tasks["current_user"] = "x_discover"
                    _scrape_tasks["last_updated"] = time.time()
                    try:
                        dres = bot_service.discover_viral_imitation_tweets(
                            time_range=discover_tr,
                            sort_by=sort_by,
                            keyword=keyword,
                            max_count=ext_max_count,
                        )
                        _merge_res(dres)
                        if dres.get("scraped_count", 0) == 0 and dres.get("error"):
                            errors.append(f"X 全网热帖: {dres['error']}")
                    except Exception as de:
                        errors.append(f"X 全网热帖: {de}")

                for ext_plat in ("reddit", "youtube", "tiktok"):
                    if source not in ("all", ext_plat):
                        continue
                    _scrape_tasks["message"] = f"正在从 {ext_plat.upper()} 采集最新语料..."
                    _scrape_tasks["current_user"] = ext_plat
                    _scrape_tasks["last_updated"] = time.time()
                    try:
                        ext_list = corpus_sources.get_external_sources(platform=ext_plat)
                        target_src_id = source_id
                        if not target_src_id and channel and channel.lower() != "all":
                            matched = [s for s in ext_list if (s.get("name") or "").lower() == channel.lower() or (s.get("value") or "").lower() == channel.lower()]
                            if matched:
                                target_src_id = matched[0]["id"]

                        if ext_list:
                            eres = bot_service.fetch_external_corpus(
                                platform=ext_plat,
                                time_range=time_range,
                                max_count=ext_max_count,
                                source_id=target_src_id,
                            )
                            _merge_res(eres)
                            if eres.get("scraped_count", 0) == 0 and eres.get("error"):
                                errors.append(f"{ext_plat}: {eres['error']}")
                        elif source == ext_plat and keyword:
                            # 未配订阅源但用户输入了关键词时直接按关键词临时抓取
                            if ext_plat == "reddit":
                                kres = corpus_sources.fetch_reddit_source(keyword, source_type="search", time_range=time_range, max_count=ext_max_count)
                            elif ext_plat == "youtube":
                                kres = corpus_sources.fetch_youtube_source(keyword, source_type="search", time_range=time_range, max_count=ext_max_count)
                            else:
                                kres = corpus_sources.fetch_tiktok_source(keyword, source_type="search", max_count=ext_max_count)
                            k_items = kres.get("items") or []
                            if k_items:
                                sres = bot_service.save_imitation_tweets_detailed(k_items)
                                _merge_res({
                                    "scraped_count": len(k_items),
                                    "added_count": sres["added_count"],
                                    "updated_count": sres["updated_count"],
                                    "added_ids": sres["added_ids"],
                                })
                            elif kres.get("error"):
                                errors.append(f"{ext_plat}: {kres['error']}")
                    except Exception as ee:
                        errors.append(f"{ext_plat}: {ee}")
                    finally:
                        _scrape_tasks["last_updated"] = time.time()

                _scrape_tasks["is_scraping"] = False
                _scrape_tasks["current_user"] = ""
                _scrape_tasks["count"] = total_fetched
                _scrape_tasks["new_count"] = total_added
                _scrape_tasks["updated_count"] = total_updated
                _scrape_tasks["new_ids"] = all_new_ids[:60]

                scope_desc = {
                    "x_monitored": f"X 监控博主 ({len(imitate_users)} 位)",
                    "x_discover": "Twitter (X) 全网热帖",
                    "reddit": "Reddit 精选源",
                    "youtube": "YouTube 频道/搜索",
                    "tiktok": "TikTok 创作者/热词",
                    "all": "全平台多来源",
                }.get(source, source)

                if total_fetched > 0:
                    _scrape_tasks["status"] = "success"
                    if total_added > 0:
                        _scrape_tasks["message"] = (
                            f"{scope_desc}【{tr_label}】采集完成：扫描 {total_fetched} 条，新增 {total_added} 条"
                            + (f"（同步刷新 {total_updated} 条）" if total_updated else "")
                            + "！"
                        )
                    else:
                        _scrape_tasks["message"] = f"{scope_desc}【{tr_label}】共扫描 {total_fetched} 条，暂无更多未收录新语料（已刷新 {total_updated} 条）。"
                    bot_service.log(f"🎉 {_scrape_tasks['message']}", "success")
                else:
                    _scrape_tasks["status"] = "error" if errors else "empty"
                    err_hint = f"（{errors[0]}）" if errors else ""
                    _scrape_tasks["message"] = f"{scope_desc}未能提取到符合【{tr_label}】的新语料{err_hint}"
                    bot_service.log(f"⚠️ {_scrape_tasks['message']}", "warning")
            except Exception as err:
                _scrape_tasks["is_scraping"] = False
                _scrape_tasks["current_user"] = ""
                _scrape_tasks["status"] = "error"
                _scrape_tasks["message"] = f"批量抓取异常: {err}"
                bot_service.log(f"批量抓取异常: {err}", "error")
            finally:
                _scrape_tasks["last_updated"] = time.time()

        t = threading.Thread(target=_bg_fetch_all, daemon=True)
        t.start()
        return {"status": "started", "users_count": len(imitate_users), "message": _scrape_tasks["message"]}
    except HTTPException:
        raise
    except Exception as e:
        bot_service.log(f"批量抓取接口异常: {e}", "error")
        raise HTTPException(status_code=500, detail=f"批量抓取接口异常: {str(e)}")

@app.post("/api/imitation/tweets/fetch")
def api_fetch_imitation_tweets(req: FetchTargetTweetsRequest):
    username = req.username.strip().lstrip("@")
    if not username:
        raise HTTPException(status_code=400, detail="用户名不能为空")

    with _scrape_lock:
        now_ts = time.time()
        if _scrape_tasks.get("is_scraping") and (now_ts - float(_scrape_tasks.get("last_updated", 0) or 0) < 180):
            return {"status": "busy", "message": _scrape_tasks.get("message") or "推文抓取任务已在后台执行中，请稍候"}

        _scrape_tasks["is_scraping"] = True
        _scrape_tasks["current_user"] = username
        _scrape_tasks["status"] = "scraping"
        _scrape_tasks["count"] = 0
        _scrape_tasks["new_count"] = 0
        _scrape_tasks["updated_count"] = 0
        _scrape_tasks["new_ids"] = []
        _scrape_tasks["users_count"] = 1
        _scrape_tasks["message"] = f"正在从 Twitter 抓取 @{username} 最新推文与多媒体素材..."
        _scrape_tasks["last_updated"] = now_ts

    def _bg_fetch():
        try:
            res = bot_service.fetch_imitation_tweets_from_user_detailed(
                username,
                max_count=min(max(int(req.max_count or 30), 6), 200),
                time_range=req.time_range or "all"
            )
            cnt = res.get("scraped_count", 0)
            added = res.get("added_count", 0)
            updated = res.get("updated_count", 0)
            _scrape_tasks["is_scraping"] = False
            _scrape_tasks["current_user"] = ""
            _scrape_tasks["count"] = cnt
            _scrape_tasks["new_count"] = added
            _scrape_tasks["updated_count"] = updated
            _scrape_tasks["new_ids"] = res.get("added_ids", [])[:50]
            if cnt > 0:
                _scrape_tasks["status"] = "success"
                _scrape_tasks["message"] = f"成功抓取 @{username} 的 {cnt} 篇推文（新增 {added} 篇，更新 {updated} 篇）！"
            else:
                _scrape_tasks["status"] = "error" if res.get("error") else "empty"
                _scrape_tasks["message"] = f"未能提取到 @{username} 的推文：{res.get('error') or '可能页面被限制或账号无公开推文'}"
        except Exception as e:
            _scrape_tasks["is_scraping"] = False
            _scrape_tasks["current_user"] = ""
            _scrape_tasks["status"] = "error"
            _scrape_tasks["message"] = f"抓取异常: {e}"
        finally:
            _scrape_tasks["last_updated"] = time.time()

    t = threading.Thread(target=_bg_fetch, daemon=True)
    t.start()
    return {"status": "started", "message": f"已在后台启动 @{username} 推文多媒体与数据抓取，请稍候刷新"}

@app.post("/api/imitation/tweets/import-url")
def api_import_imitation_tweet_by_url(req: ImportTweetUrlRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="链接不能为空")

    plat = corpus_sources.detect_url_platform(url)

    # 1. Reddit 帖子链接
    if plat == "reddit":
        try:
            item = corpus_sources.fetch_reddit_single_url(url)
            if not item:
                raise HTTPException(status_code=400, detail="未能解析该 Reddit 帖子")
            bot_service.save_imitation_tweets_detailed([item])
            return {"status": "success", "tweet": item, "message": f"成功录入 Reddit ({item['source_channel']}) 语料！"}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Reddit 链接抓取失败: {e}")

    # 2. YouTube 视频 / Shorts 链接
    if plat == "youtube":
        try:
            item = corpus_sources.fetch_youtube_single_url(url)
            if not item:
                raise HTTPException(status_code=400, detail="未能解析该 YouTube 视频")
            bot_service.save_imitation_tweets_detailed([item])
            return {"status": "success", "tweet": item, "message": f"成功录入 YouTube ({item['source_channel']}) 视频语料！"}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"YouTube 链接抓取失败: {e}")

    # 3. TikTok 视频链接
    if plat == "tiktok":
        try:
            item = corpus_sources.fetch_tiktok_single_url(url)
            if not item:
                raise HTTPException(status_code=400, detail="未能解析该 TikTok 视频")
            bot_service.save_imitation_tweets_detailed([item])
            return {"status": "success", "tweet": item, "message": f"成功录入 TikTok ({item['source_channel']}) 视频语料！"}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"TikTok 链接抓取失败: {e}")

    # 4. Twitter / X 推文或博主主页
    if "/status/" in url or re.match(r'^\d{10,25}$', url):
        tweet = bot_service.fetch_imitation_single_tweet(url)
        if not tweet:
            raise HTTPException(status_code=400, detail="未能抓取到该推文，请检查推文是否公开或网络是否正常")
        return {"status": "success", "tweet": tweet, "message": f"成功抓取并录入 @{tweet['author']} 的推文素材！"}
    else:
        parsed = parse_target_input(url)
        username = parsed["username"] if parsed else url.replace("https://x.com/", "").replace("@", "").strip("/").split("/")[0]
        if not username:
            raise HTTPException(status_code=400, detail="无法识别的链接格式")
        count = bot_service.fetch_imitation_tweets_from_user(username, max_count=6)
        if count == 0:
            raise HTTPException(status_code=400, detail=f"未能从 @{username} 主页提取到推文素材")
        return {"status": "success", "count": count, "message": f"成功从 @{username} 抓取并录入 {count} 篇最新推文素材！"}


@app.post("/api/imitation/media/cache")
def api_cache_imitation_media(req: CacheMediaRequest):
    """将语料的原视频(MP4)或原图片(JPG)下载到本地缓存目录（默认去特征码）"""
    item = bot_service.get_imitation_tweet_by_id(req.tweet_id)
    if not item:
        raise HTTPException(status_code=404, detail="未找到对应的语料条目")
    res = corpus_sources.ensure_item_media_cached(
        item,
        clean_fingerprint=req.clean_fingerprint,
        force=req.force,
    )
    updated = bot_service.update_imitation_item_media(
        req.tweet_id,
        local_videos=res.get("local_videos") or [],
        local_images=res.get("local_images") or [],
    )
    if not res.get("local_videos") and not res.get("local_images") and res.get("error"):
        raise HTTPException(status_code=400, detail=res["error"])
    return {
        "status": "success",
        "local_videos": res.get("local_videos") or [],
        "local_images": res.get("local_images") or [],
        "error": res.get("error") or "",
        "tweet": updated or item,
    }


@app.post("/api/imitation/open-x-composer")
def api_open_x_composer_with_media(req: OpenComposerMediaRequest):
    """自动缓存原视频/原图片并在可视化 X 发推框中填入文案+上传原媒体"""
    file_paths: List[str] = []
    cached_info = {"local_videos": [], "local_images": []}

    if req.attach_media and req.tweet_id:
        item = bot_service.get_imitation_tweet_by_id(req.tweet_id)
        if not item:
            raise HTTPException(status_code=404, detail="未找到对应的语料条目")
        res = corpus_sources.ensure_item_media_cached(
            item,
            clean_fingerprint=req.clean_fingerprint,
            force=False,
        )
        cached_info = res
        bot_service.update_imitation_item_media(
            req.tweet_id,
            local_videos=res.get("local_videos") or [],
            local_images=res.get("local_images") or [],
        )
        mode = (req.media_mode or "auto").strip().lower()
        local_vids = res.get("local_videos") or []
        local_imgs = res.get("local_images") or []

        if mode in ("auto", "video") and item.get("videos"):
            if local_vids and os.path.exists(local_vids[0]["path"]):
                file_paths.append(local_vids[0]["path"])
            elif mode == "video":
                raise HTTPException(status_code=400, detail=res.get("error") or "原视频下载失败，无法附带视频发布")
            elif local_imgs:
                file_paths.extend([im["path"] for im in local_imgs[:4] if os.path.exists(im["path"])])
        elif mode in ("auto", "images") and local_imgs:
            if req.selected_image_indices:
                for idx in req.selected_image_indices:
                    if 0 <= idx < len(local_imgs) and os.path.exists(local_imgs[idx]["path"]):
                        file_paths.append(local_imgs[idx]["path"])
            else:
                file_paths.extend([im["path"] for im in local_imgs[:4] if os.path.exists(im["path"])])

        if not file_paths and (item.get("videos") or item.get("images")) and res.get("error"):
            raise HTTPException(status_code=400, detail=f"原媒体下载失败: {res['error']}")

    open_res = bot_service.open_x_composer_with_media(req.text, file_paths)
    if not open_res.get("success"):
        raise HTTPException(status_code=400, detail=open_res.get("error") or "打开发推窗口失败")

    return {
        "status": "success",
        "message": open_res.get("message"),
        "attached_count": len(file_paths),
        "local_videos": cached_info.get("local_videos") or [],
        "local_images": cached_info.get("local_images") or [],
    }

@app.post("/api/imitation/tweets/import")
def api_import_imitation_tweet(req: ImportTweetRequest):
    text = req.tweet_text.strip()
    if not text and not req.images and not req.videos:
        raise HTTPException(status_code=400, detail="推文内容或媒体不能完全为空")

    tid = f"tweet_custom_{int(time.time()*1000)}"
    new_item = {
        "id": tid,
        "author": req.author.strip().lstrip("@") or "原创作者",
        "author_name": req.author_name.strip() or f"@{req.author}",
        "author_avatar": req.author_avatar.strip(),
        "tweet_url": req.tweet_url.strip() or f"https://x.com/i/web/status/{tid}",
        "tweet_text": text,
        "likes": int(req.likes or 0),
        "replies": int(req.replies or 0),
        "quotes": int(req.quotes or 0),
        "bookmarks": int(req.bookmarks or 0),
        "views": int(req.views or 0),
        "retweets": int(req.retweets or 0),
        "shares": int(req.retweets or 0),
        "video_views": int(req.video_views or 0) or (int(req.views or 0) if (req.videos or []) else 0),
        "images": req.images or [],
        "videos": req.videos or [],
        "created_at": "刚刚导入",
        "raw_time": datetime.now().isoformat(),
        "target_username": req.author.strip().lstrip("@"),
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M")
    }

    added = bot_service.save_imitation_tweets([new_item])
    bot_service.log(f"已手动导入新推文素材至仿写库 (作者: @{new_item['author']})", "success")
    return {"status": "success", "tweet": new_item}

@app.delete("/api/imitation/tweets/{tweet_id:path}")
def api_delete_imitation_tweet(tweet_id: str):
    success = bot_service.delete_imitation_tweet(tweet_id)
    if success:
        return {"status": "success"}
    raise HTTPException(status_code=404, detail="未找到要删除的推文")

@app.post("/api/imitation/tweets/clear")
def api_clear_imitation_tweets(req: Optional[ClearImitationRequest] = Body(default=None)):
    req = req or ClearImitationRequest()
    res = bot_service.clear_imitation_tweets(
        mode=req.mode or "all",
        days=req.days or 7,
        source=req.source or "all"
    )
    return {
        "status": "success",
        "deleted_count": res.get("deleted_count", 0),
        "remaining_count": res.get("remaining_count", 0),
        "tweets": bot_service.get_imitation_tweets()
    }

@app.get("/api/imitation/drafts")
def api_get_imitation_drafts():
    return bot_service.get_imitation_drafts()

@app.post("/api/imitation/drafts")
def api_save_imitation_draft(req: SaveDraftRequest):
    if not req.draft_text.strip():
        raise HTTPException(status_code=400, detail="草稿内容不能为空")
    draft_data = {
        "id": req.id,
        "source_tweet_id": req.source_tweet_id,
        "source_author": req.source_author,
        "source_text": req.source_text,
        "draft_text": req.draft_text,
        "style": req.style or "viral",
        "language": req.language or "zh"
    }
    drafts = bot_service.save_imitation_draft(draft_data)
    return {"status": "success", "drafts": drafts}

@app.delete("/api/imitation/drafts/{draft_id:path}")
def api_delete_imitation_draft(draft_id: str):
    drafts = bot_service.delete_imitation_draft(draft_id)
    return {"status": "success", "drafts": drafts}


# -------------------------------------------------------------
# 🔥 话题热榜 API 接口 (Trending Topics APIs)
# -------------------------------------------------------------
import topics_service


@app.get("/api/topics/hot")
def api_get_hot_topics(force: bool = False):
    """获取 24h / 48h / 上升榜 爆款热门榜单"""
    return topics_service.fetch_hot_topics(force=force)


@app.get("/api/topics/stream")
def api_get_stream_topics(
    category: str = "",
    keyword: str = "",
    page: int = 1,
    page_size: int = 20,
    force: bool = False
):
    """获取全网聚合实时话题流（支持多源聚合、分类检索、关键词搜索与触底分页）"""
    return topics_service.fetch_stream_topics(
        category=category,
        keyword=keyword,
        page=page,
        page_size=page_size,
        force=force
    )


@app.post("/api/topics/refresh")
def api_refresh_topics():
    """强制刷新最新话题数据"""
    hot = topics_service.fetch_hot_topics(force=True)
    stream = topics_service.fetch_stream_topics(force=True)
    return {
        "status": "success",
        "hot_count": len(hot.get("lists", {}).get("24", [])),
        "stream_count": len(stream.get("items", [])),
        "updatedAt": stream.get("updatedAt", "")
    }



# -------------------------------------------------------------
# 🌐 本地代理测试 & 在线检测更新/升级 API
# -------------------------------------------------------------
class TestProxyRequest(BaseModel):
    local_proxy_port: str = ""


@app.post("/api/config/test-proxy")
def test_proxy_connection(req: TestProxyRequest):
    raw_port = (req.local_proxy_port or "").strip()
    if not raw_port:
        return {"success": False, "error": "请先输入本地代理端口（例如 7890 / 7897 / 10809）"}

    proxy_url = config.normalize_proxy_url(raw_port)
    if not proxy_url:
        return {"success": False, "error": "代理格式无效：请输入 1~65535 端口号，或完整 http://127.0.0.1:端口"}

    parsed = urllib.parse.urlparse(proxy_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port
    if port and host in ("127.0.0.1", "localhost"):
        try:
            with socket.create_connection((host, port), timeout=2.0):
                pass
        except Exception:
            return {
                "success": False,
                "proxy_url": proxy_url,
                "error": f"本地端口 {port} 未监听（连接被拒绝）。请先开启 Clash / v2rayN 等本地代理软件并核对端口。",
            }

    start_ts = time.time()
    try:
        resp = requests.get(
            "https://x.com",
            proxies={"http": proxy_url, "https": proxy_url},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36"},
            timeout=10,
            allow_redirects=True,
        )
        elapsed = round((time.time() - start_ts) * 1000)
        if resp.status_code < 500:
            return {
                "success": True,
                "proxy_url": proxy_url,
                "latency_ms": elapsed,
                "status_code": resp.status_code,
                "message": f"代理 {proxy_url} 已成功连通 X (Twitter)！响应 HTTP {resp.status_code}，耗时 {elapsed} ms",
            }
        return {
            "success": False,
            "proxy_url": proxy_url,
            "latency_ms": elapsed,
            "error": f"代理已连接，但访问 X (Twitter) 返回异常状态 HTTP {resp.status_code}",
        }
    except requests.exceptions.Timeout:
        return {"success": False, "proxy_url": proxy_url, "error": f"通过 {proxy_url} 访问 X (Twitter) 超时（>10s），请检查节点可用性"}
    except Exception as e:
        return {"success": False, "proxy_url": proxy_url, "error": f"代理连通测试失败: {e}"}


@app.get("/api/update/check")
def api_check_update():
    return updater.check_for_updates()


@app.get("/api/update/status")
def api_update_status():
    return updater.get_update_state()


@app.post("/api/update/upgrade")
def api_start_upgrade():
    return updater.start_upgrade()


@app.on_event("startup")
def _auto_detect_account_membership_on_startup():
    """启动时后台静默检测当前 Twitter 账号是否为 X Premium 会员（自动解除 280 字符限制）"""
    def _bg():
        try:
            import time
            time.sleep(1.0)
            if (getattr(config, "TWITTER_AUTH_TOKEN", "") or "").strip() or bot_service.has_browser_profile():
                bot_service.detect_account_membership(use_browser_fallback=True, force=True)
        except Exception:
            pass

    import threading
    threading.Thread(target=_bg, daemon=True).start()
