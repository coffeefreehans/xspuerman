"""
Twitter Bot 服务控制中心
------------------------
支持多线程启动、停止、实时日志推流，为前端 GUI 提供控制接口。
"""

import os
import sys
import re
import time
import json
import random
import threading
import urllib.parse
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, timedelta
from collections import deque
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

import config
import llm_client

def parse_twitter_metric(text: str) -> int:
    """解析 Twitter 页面中的点赞数、回复数、浏览量字符串 (支持 1.2K, 3.5M, 1.2万 等)"""
    if not text:
        return 0
    text = text.strip().replace(",", "")
    match = re.search(r"([\d\.]+)\s*([KMBkmb万]?)", text)
    if not match:
        return 0
    val_str, unit = match.groups()
    try:
        val = float(val_str)
        unit = unit.upper()
        if unit == "K":
            return int(val * 1000)
        elif unit == "M":
            return int(val * 1000000)
        elif unit == "B":
            return int(val * 1000000000)
        elif unit == "万":
            return int(val * 10000)
        return int(val)
    except Exception:
        return 0

class BotService:
    def __init__(self):
        self.is_running = False
        self.current_action = "空闲待命"
        self.stop_requested = False
        self.thread = None
        self.logs = deque(maxlen=300)
        self.log_subscribers = []
        self.lock = threading.Lock()
        self._browser_needs_restart = False
        self._in_rest_logged = False
        self._active_page = None
        self._active_context = None
        self._last_auto_health_check = 0
        self.recent_hot_posts = []
        self._consecutive_home_empty_rounds = 0
        self._imitation_io_lock = threading.Lock()

    def log(self, message: str, level: str = "info"):
        now_str = datetime.now().strftime("%H:%M:%S")
        entry = {
            "time": now_str,
            "message": message,
            "level": level # info, success, warning, error, ai
        }
        self.logs.append(entry)
        # 打印至标准输出
        print(f"[{now_str}] [{level.upper()}] {message}")
        # 通知所有 SSE 监听者
        for q in list(self.log_subscribers):
            try:
                q.put(entry)
            except Exception:
                pass

    def get_history(self) -> dict:
        if os.path.exists(config.HISTORY_FILE):
            try:
                with open(config.HISTORY_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f, strict=False)
                    if isinstance(data, dict):
                        data.setdefault("daily_stats", {})
                        data.setdefault("replied_ids", {})
                        data.setdefault("second_replied_ids", [])
                        data.setdefault("second_reply_counts", {})
                        data.setdefault("daily_second_replies", {})
                        return data
            except Exception:
                pass
        return {
            "daily_stats": {},
            "replied_ids": {},
            "second_replied_ids": [],
            "second_reply_counts": {},
            "daily_second_replies": {}
        }

    def save_history(self, history: dict):
        try:
            with open(config.HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log(f"保存历史记录失败: {e}", "error")

    def get_today_count(self) -> int:
        history = self.get_history()
        today = datetime.now().strftime("%Y-%m-%d")
        return history["daily_stats"].get(today, 0)

    def mark_replied(self, tweet_id: str, author: str, tweet_text: str, reply_text: str, tweet_url: str = ""):
        history = self.get_history()
        today = datetime.now().strftime("%Y-%m-%d")
        history["daily_stats"][today] = history["daily_stats"].get(today, 0) + 1
        history["replied_ids"][tweet_id] = {
            "author": author,
            "tweet_text": tweet_text,
            "reply_text": reply_text,
            "tweet_url": tweet_url,
            "likes": 0,
            "replies_count": 0,
            "views": 0,
            "visibility": "normal",
            "last_checked": datetime.now().isoformat(),
            "timestamp": datetime.now().isoformat()
        }
        self.save_history(history)

    def is_replied(self, tweet_id: str) -> bool:
        history = self.get_history()
        return tweet_id in history.get("replied_ids", {})

    def delete_history_item(self, tweet_id: str) -> bool:
        """从已回复历史中删除指定的推文记录"""
        history = self.get_history()
        replied_ids = history.get("replied_ids", {})
        if tweet_id in replied_ids:
            del replied_ids[tweet_id]
            if tweet_id in history.get("second_replied_ids", []):
                history["second_replied_ids"] = [i for i in history["second_replied_ids"] if i != tweet_id]
            if tweet_id in history.get("second_reply_counts", {}):
                del history["second_reply_counts"][tweet_id]
            self.save_history(history)
            self.log(f"已成功删除推文评论记录: {tweet_id}", "info")
            return True
        return False

    def delete_history_batch(self, tweet_ids: list[str]) -> int:
        """批量删除历史评论记录"""
        history = self.get_history()
        replied_ids = history.get("replied_ids", {})
        count = 0
        id_set = set(tweet_ids)
        for tid in list(replied_ids.keys()):
            if tid in id_set:
                del replied_ids[tid]
                count += 1
                if tid in history.get("second_reply_counts", {}):
                    del history["second_reply_counts"][tid]
        if count > 0:
            if history.get("second_replied_ids"):
                history["second_replied_ids"] = [i for i in history["second_replied_ids"] if i not in id_set]
            self.save_history(history)
            self.log(f"已成功批量删除 {count} 条推文评论记录", "info")
        return count

    def clear_history(self) -> int:
        """清空所有历史评论记录"""
        history = self.get_history()
        replied_ids = history.get("replied_ids", {})
        count = len(replied_ids)
        history["replied_ids"] = {}
        history["second_replied_ids"] = []
        history["second_reply_counts"] = {}
        self.save_history(history)
        self.log(f"已清空全部历史评论记录 (共 {count} 条)", "info")
        return count

    def get_blocked_keywords(self) -> list:
        if os.path.exists(config.BLOCKED_KEYWORDS_FILE):
            try:
                with open(config.BLOCKED_KEYWORDS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return getattr(config, "DEFAULT_BLOCKED_KEYWORDS", [])

    def find_blocked_keyword(self, *texts) -> str | None:
        """检查文本是否包含任何屏蔽关键词，不区分大小写"""
        keywords = self.get_blocked_keywords()
        combined = " ".join([t for t in texts if t]).lower()
        for kw in keywords:
            kw_clean = str(kw).strip().lower()
            if kw_clean and kw_clean in combined:
                return str(kw).strip()
        return None

    def detect_tweet_languages(self, tweet_text: str, dom_lang: str = "", translated_from: str = "") -> set[str]:
        """
        识别推文中包含的目标语种集合，支持以下6种：
        'en' (英文), 'zh' (中文), 'ja' (日文), 'ko' (韩文), 'ru' (俄文), 'es' (西班牙文), 'pt' (葡萄牙文)
        结合 Twitter DOM 原生属性 (lang="en/zh/ja...") 与智能文本多维度特征识别
        """
        detected = set()

        # 0. 优先参考 Twitter 原生机翻来源 (如“翻译自 英语” -> 真实原语言是 en)
        if translated_from:
            detected.add(translated_from.strip().lower())

        # 优先参考 Twitter 原生 DOM lang 属性 (Twitter 服务端原厂官方语种，最权威)
        dom_lang = (dom_lang or "").strip().lower()
        if dom_lang:
            if dom_lang.startswith("en"):
                detected.add("en")
            elif dom_lang.startswith("zh") and not translated_from:
                detected.add("zh")
            elif dom_lang.startswith("ja"):
                detected.add("ja")
            elif dom_lang.startswith("ko"):
                detected.add("ko")
            elif dom_lang.startswith("ru"):
                detected.add("ru")
            elif dom_lang.startswith("es"):
                detected.add("es")
            elif dom_lang.startswith("pt"):
                detected.add("pt")

        text = tweet_text.strip()
        if not text:
            return detected

        # 1. 韩文 (Hangul)
        if re.search(r'[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]', text):
            detected.add('ko')

        # 2. 日文 (Hiragana / Katakana)
        has_kana = bool(re.search(r'[\u3040-\u309f\u30a0-\u30ff]', text))
        if has_kana:
            detected.add('ja')

        # 3. 俄文 (Cyrillic)
        if re.search(r'[\u0400-\u04ff]', text):
            detected.add('ru')

        # 4. 中文 (CJK Ideographs) - 过滤 Twitter 页面中文噪声词（如“由 X 翻译”、“翻译推文”、“转推了”、“置顶推文”）
        clean_text_for_zh = re.sub(r'(由\s*X\s*翻译.*|翻译推文|转推了|置顶推文|显示新推文|推广)', '', text)
        hanzi_chars = re.findall(r'[\u4e00-\u9fff]', clean_text_for_zh)
        hanzi_count = len(hanzi_chars)
        if hanzi_count >= 2 and not has_kana:
            detected.add('zh')
        elif hanzi_count >= 2 and has_kana:
            kana_count = len(re.findall(r'[\u3040-\u309f\u30a0-\u30ff]', clean_text_for_zh))
            if hanzi_count > kana_count * 2:
                detected.add('zh')

        # 5. 西班牙文 (特有符号与高频虚词)
        es_special = bool(re.search(r'[ñáéíóúü¡¿]', text, re.IGNORECASE))
        es_words = bool(re.search(r'\b(el|la|los|las|un|una|unos|unas|en|que|es|por|para|con|del|al|se|su|sus|pero|como|este|esta|estos|estas|fue|son|muy|más|mas)\b', text, re.IGNORECASE))
        if es_special or es_words:
            detected.add('es')

        # 5.5 葡萄牙文 (特有鼻音元音、ç与常见葡语高频词)
        pt_special = bool(re.search(r'[ãõçêô]', text, re.IGNORECASE))
        pt_words = bool(re.search(r'\b(você|voce|não|nao|para|com|por|uma|um|mais|muito|tudo|isso|este|esta|esse|essa|pelo|pela|dos|das|que|está|são|sao|quem|onde|quando|também|tambem)\b', text, re.IGNORECASE))
        if pt_special or pt_words:
            detected.add('pt')

        # 6. 英文 (ASCII 字母与常见英文单词)
        ascii_alphas = sum(1 for c in text if c.isascii() and c.isalpha())
        total_alphas = sum(1 for c in text if c.isalpha())
        has_en_words = bool(re.search(r'\b(the|and|is|this|that|with|for|you|are|was|have|from|what|about|not|all|can|will|one|has|just|more|it|they|be|at|by|or|we|an|so|do|if|my)\b', text, re.IGNORECASE))
        if total_alphas > 0 and (ascii_alphas / total_alphas) > 0.6:
            if not (es_special and not has_en_words):
                detected.add('en')

        return detected

    def check_persona_and_niche(self, tweet_text: str, author: str = "", dom_lang: str = "", translated_from: str = "") -> tuple[bool, str]:
        """
        账号人群画像与赛道严格过滤：
        1. 语言检查：默认仅中文，过滤日文/韩文等外语异国推文；
        2. 赛道过滤：严禁在女性美妆护肤、化妆品、卸妆、医美带货等非目标赛道发评。
        """
        # A. 语言检查（针对目标推文语种过滤，支持多选：en, zh, ja, ko, ru, es 或 all）
        target_lang_setting = getattr(config, "TARGET_LANGUAGE", "all").strip().lower()
        if target_lang_setting == "all" or not target_lang_setting:
            allowed_langs = {"zh", "en", "ja", "ko", "ru", "es", "pt"}
        else:
            allowed_langs = {x.strip().lower() for x in target_lang_setting.split(",") if x.strip()}

        all_langs = {"zh", "en", "ja", "ko", "ru", "es", "pt"}
        if "all" not in allowed_langs and allowed_langs != all_langs:
            detected_langs = self.detect_tweet_languages(tweet_text, dom_lang=dom_lang, translated_from=translated_from)
            matched = detected_langs.intersection(allowed_langs)
            if not matched:
                lang_names = {
                    "zh": "中文", "en": "英文", "ja": "日文",
                    "ko": "韩文", "ru": "俄文", "es": "西班牙文", "pt": "葡萄牙文"
                }
                detected_desc = "/".join([lang_names.get(l, l) for l in detected_langs]) or "其他小语种"
                allowed_desc = "、".join([lang_names.get(l, l) for l in allowed_langs])
                return False, f"推文语种识别为【{detected_desc}】，不在设定的目标推文语种【{allowed_desc}】中"

        # B. 女性美妆/护肤品/化妆品赛道过滤（针对用户痛点）
        filter_cosmetics = getattr(config, "FILTER_COSMETICS", True)
        if filter_cosmetics:
            cosmetic_keywords = [
                "化妆品", "护肤", "卸妆", "美妆", "口红", "唇膏", "眼影", "粉底", "遮瑕", "面膜",
                "抗衰老", "美白", "去角质", "洗面奶", "腮红", "睫毛膏", "防晒霜", "眼霜", "水乳",
                "抗老", "肤质", "彩妆", "香水", "美甲", "玻尿酸", "医美", "スキンケア", "コスメ", "メイク"
            ]
            for kw in cosmetic_keywords:
                if kw.lower() in tweet_text.lower():
                    return False, f"命中不相关垂直赛道【女性美妆/护肤品: {kw}】，不符合账号画像"

        return True, ""

    def is_political_or_sensitive(self, *texts) -> str | None:
        """
        专门识别时政、键政、政治辩论、敏感人物与体制话题，彻底避免去建政推文下发评
        """
        hit = self.find_blocked_keyword(*texts)
        if hit:
            return hit

        combined = " ".join([t for t in texts if t]).lower()
        # 强正则捕获常见建政组合词与代称
        patterns = [
            (r"(全会|公报|政治局|常委|军委|纪委|中纪委|监察委|统战部|网信办)", "政务/全会人事"),
            (r"(总书记|国家主席|国务院总理|副主席|省委书记|市委书记)", "党政高层职务"),
            (r"(包子|一尊|刁大犬|梁家河|总加速师)", "领导人代称"),
            (r"(维稳|国保|便衣|晶哥|截访|黑监狱|上访)", "体制维稳管控"),
            (r"(封杀|封号|禁言|炸号|删帖|敏感词|言论自由)", "舆论审查话题"),
            (r"(走线|润学|润美|润日|政治庇护)", "走线润学话题"),
            (r"(建政|键政|反贼|小粉红|自干五|战狼|支黑|图纸|屠支|献忠)", "网络键政黑话"),
            (r"(暴政|独裁|专制|极权|洗脑|思想罪)", "政体批判争论"),
            (r"(法轮|真善忍|大纪元|新唐人|退党|天灭)", "涉轮宗教政治"),
            (r"(白纸运动|白纸革命|彭载舟|四通桥)", "群体抗议事件"),
            (r"(台海战争|攻台|武统|民进党|赖清德|蔡英文)", "涉台时政争论")
        ]
        for pat, desc in patterns:
            if re.search(pat, combined):
                return desc

        return None

    def get_tweet_age_minutes(self, tweet) -> float | None:
        """
        从推文卡片中提取发布时间并计算距离当前时间的分钟数 (支持 ISO 时间与相对描述 fallback)
        """
        try:
            time_el = tweet.locator("time").first
            if not time_el.count():
                return None
            dt_str = time_el.get_attribute("datetime")
            if dt_str:
                # 兼容形如 2026-10-30T02:15:30.000Z 的 UTC 时间
                clean_dt = dt_str.replace("Z", "+00:00")
                tweet_dt = datetime.fromisoformat(clean_dt)
                now_utc = datetime.now(timezone.utc)
                diff_min = (now_utc - tweet_dt).total_seconds() / 60.0
                return max(0.0, diff_min)

            # 若无 datetime 属性，尝试解析展示文本（如 15m, 2h, 45s）
            txt = time_el.inner_text().strip()
            if txt:
                if txt.endswith("s") or "秒" in txt:
                    return 0.5
                if txt.endswith("m") or "分" in txt:
                    num = "".join(c for c in txt if c.isdigit())
                    return float(num) if num else None
                if txt.endswith("h") or "小时" in txt:
                    num = "".join(c for c in txt if c.isdigit())
                    return float(num) * 60.0 if num else None
                if txt.endswith("d") or "天" in txt:
                    num = "".join(c for c in txt if c.isdigit())
                    return float(num) * 1440.0 if num else None
                return 9999.0
        except Exception:
            pass
        return None

    def extract_tweet_metrics(self, tweet) -> dict:
        """从推文卡片中提取实时互动指标 (赞数、评论数、浏览量、转推数)"""
        metrics = {"likes": 0, "replies": 0, "views": 0, "retweets": 0}
        try:
            like_loc = tweet.locator("button[data-testid='like'], button[data-testid='unlike']")
            if like_loc.count() > 0:
                txt = like_loc.first.inner_text() or like_loc.first.get_attribute("aria-label") or ""
                metrics["likes"] = parse_twitter_metric(txt)

            reply_loc = tweet.locator("button[data-testid='reply']")
            if reply_loc.count() > 0:
                txt = reply_loc.first.inner_text() or reply_loc.first.get_attribute("aria-label") or ""
                metrics["replies"] = parse_twitter_metric(txt)

            rt_loc = tweet.locator("button[data-testid='retweet'], button[data-testid='unretweet']")
            if rt_loc.count() > 0:
                txt = rt_loc.first.inner_text() or rt_loc.first.get_attribute("aria-label") or ""
                metrics["retweets"] = parse_twitter_metric(txt)

            view_loc = tweet.locator("a[href*='/analytics']")
            if view_loc.count() > 0:
                txt = view_loc.first.inner_text() or view_loc.first.get_attribute("aria-label") or ""
                metrics["views"] = parse_twitter_metric(txt)
        except Exception:
            pass
        return metrics

    def extract_tweet_media(self, tweet) -> dict:
        """从推文卡片中提取多媒体内容 (图片列表、视频及封面)"""
        media = {
            "images": [],
            "videos": [],
            "has_media": False
        }
        try:
            # 1. 提取视频/动图 (优先提取视频结构，严格去重)
            video_loc = tweet.locator("video")
            for i in range(video_loc.count()):
                v = video_loc.nth(i)
                v_src = v.get_attribute("src") or ""
                v_poster = v.get_attribute("poster") or ""
                if v_src or v_poster:
                    if not any(ex.get("src") == v_src and ex.get("poster") == v_poster for ex in media["videos"]):
                        media["videos"].append({
                            "src": v_src,
                            "poster": v_poster
                        })

            if not media["videos"]:
                video_box = tweet.locator("div[data-testid='videoComponent'], div[data-testid='videoPlayer']").first
                if video_box.count() > 0:
                    box_img = video_box.locator("img").first
                    poster_url = box_img.get_attribute("src") if box_img.count() else ""
                    if poster_url and not any(ex.get("poster") == poster_url for ex in media["videos"]):
                        media["videos"].append({
                            "src": "",
                            "poster": poster_url
                        })
            # 2. 提取图片 (仅在没有视频时提取图片，或严格排除视频封面/缩略图，杜绝同一视频被重复当成图片展示)
            img_loc = tweet.locator("div[data-testid='tweetPhoto'] img, img[src*='media']")
            count = min(img_loc.count(), 6)
            video_posters = {v.get("poster") for v in media["videos"] if v.get("poster")}
            for i in range(count):
                img = img_loc.nth(i)
                src = img.get_attribute("src") or ""
                if src and "profile_images" not in src and "emoji" not in src and "twemoji" not in src:
                    clean_src = re.sub(r'name=[a-zA-Z0-9_]+', 'name=medium', src)
                    # 严格排除视频海报或缩略图
                    if clean_src in video_posters or "video_thumb" in clean_src or "amplify_video_thumb" in clean_src:
                        continue
                    if clean_src not in media["images"]:
                        media["images"].append(clean_src)

            # 若本推文已有视频，强制清除任何漏网的缩略图图片
            if media["videos"]:
                media["images"] = [
                    im for im in media["images"]
                    if im not in video_posters and "video_thumb" not in im and "amplify_video_thumb" not in im
                ]

            media["has_media"] = bool(media["images"] or media["videos"])
        except Exception:
            pass
        return media

    def check_viral_momentum(self, metrics: dict, age_min: float | None = None) -> tuple[bool, str, str]:
        """
        全新潜力热帖追踪与早鸟抢评动量算法 (Early-Bird Momentum Algorithm):
        解决传统静态热帖门槛在推文起爆后才发评、排名垫底无法获取流量的痛点。

        分阶段动量模型：
        1. 极速早鸟期 (0 ~ early_window 分钟，默认 30 分钟)：
           推文刚发布，评论区空旷。只需微弱互动 (>= early_min_likes 赞 或 >= 200 阅) 即判定为早鸟潜力帖，
           立即发评死死锁定 Top 1~3 黄金前排沙发位，待后续推文爆发自然带飞神评！
        2. 爆发发酵期 (early_window ~ 60 分钟)：
           计算加权互动增速动量 (likes + retweets*2 + replies*1.5) / age_min，
           若增速达标，判定为正在陡峭上升的爆发黑马！
        3. 成熟爆款期 (60 ~ max_age_mins 分钟，默认 4 小时)：
           推文成熟起量，若点赞 >= min_hot_likes 或 浏览 >= min_hot_views，判定为成熟爆款流量池！
        4. 冷门死水淘汰：
           超过 30 分钟仍为 0 赞 0 评，或超过 60 分钟仍 <= 1 赞，判定为冷门死水直接跳过！
        5. 超时淘汰：
           超过 max_age_mins (默认 240 分钟/4小时)，判定为陈旧推文跳过。

        返回: (is_matched: bool, stage_tag: str, detail_reason: str)
        """
        # 1. 未开启过滤，接受全部推文
        if not getattr(config, "ENABLE_HOT_POST_FILTER", True):
            return True, "🟢 未开过滤", "未启用热帖过滤，接受全部推文"

        early_window = float(getattr(config, "VIRAL_EARLY_WINDOW_MINS", 30))
        early_min_likes = int(getattr(config, "VIRAL_EARLY_MIN_LIKES", 2))
        min_hot_likes = int(getattr(config, "MIN_HOT_LIKES", 15))
        min_hot_replies = int(getattr(config, "MIN_HOT_REPLIES", 3))
        min_hot_views = int(getattr(config, "MIN_HOT_VIEWS", 2000))
        max_age_mins = float(getattr(config, "MAX_TWEET_AGE_MINUTES", 240))

        likes = metrics.get("likes", 0)
        replies = metrics.get("replies", 0)
        views = metrics.get("views", 0)
        retweets = metrics.get("retweets", 0)

        # 2. 无法提取到发布时间时，降级按静态门槛判断
        if age_min is None:
            is_hot = (
                (likes >= min_hot_likes) or
                (replies >= min_hot_replies) or
                (views >= min_hot_views) or
                (likes >= early_min_likes)
            )
            if is_hot:
                return True, "🔥 热度达标", f"时间未知，当前热度达标 (赞:{likes}, 评:{replies}, 阅:{views})"
            return False, "📉 未达门槛", f"时间未知且热度偏低 (赞:{likes}/{min_hot_likes}, 评:{replies}/{min_hot_replies})"

        # 3. 超出最大生命周期（默认 240 分钟 / 4 小时），直接淘汰
        if age_min > max_age_mins:
            return False, "⌛ 超出时限", f"推文发布已超 {round(age_min, 1)} 分钟（超过时效上限 {int(max_age_mins)} 分钟），无法抢占前排"

        # 4. 阶段 1：⚡ 极速早鸟抢沙发期 (0 ~ early_window 分钟，默认 0 ~ 30 分钟)
        if age_min <= early_window:
            # 极鲜推文（<= 10 分钟）：只要有 1 个赞或 1 条评论或 50+ 浏览，或门槛<=1，直接抢沙发！
            if age_min <= 10.0 and (likes >= 1 or replies >= 1 or views >= 50 or early_min_likes <= 1):
                return True, "⚡ 极速早鸟抢沙发", f"发布仅 {round(age_min, 1)} 分钟已出苗头({likes}赞/{replies}评/{views}阅)，立即抢占 Top 前排黄金沙发！"
            
            # 10 ~ early_window 分钟：只要达到早鸟门槛（如 2 赞 或 200 浏览 或 1 转推）即冲！
            if likes >= early_min_likes or views >= 200 or retweets >= 1:
                return True, "⚡ 极速早鸟抢沙发", f"发布仅 {round(age_min, 1)} 分钟起步良好({likes}赞/{views}阅)，抢占发酵前排黄金位！"
            
            # 极新鲜推文兜底（<= 5 分钟），即使 0 赞也可抢先占位
            if age_min <= 5.0 and early_min_likes <= 1:
                return True, "⚡ 极速早鸟抢沙发", f"发布仅 {round(age_min, 1)} 分钟最新推文，抢先占座沙发！"
            
            return False, "🌱 早鸟蓄力中", f"发布 {round(age_min, 1)} 分钟尚无足够互动({likes}/{early_min_likes}赞)，等待初次起量"

        # 5. 阶段 2：🔥 爆发发酵期 (early_window ~ 60 分钟)
        if age_min <= 60.0:
            momentum = likes * 1.0 + retweets * 2.0 + replies * 1.5
            velocity = momentum / max(1.0, age_min)
            view_velocity = views / max(1.0, age_min)

            if likes >= max(3, early_min_likes * 2) or velocity >= 0.10 or view_velocity >= 15.0 or views >= 600:
                return True, "🔥 爆发发酵中", f"发布 {round(age_min, 1)} 分钟快速发酵中(增速:{round(velocity, 2)}互动/分, {likes}赞/{views}阅)，抢先评论借势起飞！"
            
            # 超过 30 分钟依然 0 赞 0 评，判定为冷门死水直接淘汰
            if likes == 0 and replies == 0:
                return False, "📉 冷门死水淘汰", f"发布已 {round(age_min, 1)} 分钟仍为 0 赞 0 评，无爆发迹象已跳过"
            
            return False, "📉 动量平平", f"发布 {round(age_min, 1)} 分钟动量偏缓({likes}赞/{views}阅)，换下一个潜力热帖"

        # 6. 阶段 3：🏆 成熟爆款期 (60 ~ max_age_mins 分钟)
        if (min_hot_likes > 0 and likes >= min_hot_likes) or \
           (min_hot_replies > 0 and replies >= min_hot_replies) or \
           (min_hot_views > 0 and views >= min_hot_views):
            return True, "🏆 成熟爆款好帖", f"成熟大流量爆款(发布 {round(age_min, 1)} 分钟, {likes}/{min_hot_likes}赞, {replies}/{min_hot_replies}评, {views}/{min_hot_views}阅)"

        # 7. 阶段 4：冷门死水淘汰
        return False, "📉 冷门死水淘汰", f"发布已 {round(age_min, 1)} 分钟未达成熟爆款门槛({likes}/{min_hot_likes}赞, {views}/{min_hot_views}阅)，果断放弃"

    def check_hot_post_threshold(self, metrics: dict) -> tuple[bool, str]:
        """向后兼容的代理方法"""
        is_ok, tag, detail = self.check_viral_momentum(metrics, None)
        return is_ok, detail

    def record_hot_post(self, tweet_id: str, author: str, tweet_text: str, tweet_url: str, metrics: dict, replied: bool = False, stage_tag: str = ""):
        """记录监听到的爆款与潜力热帖"""
        self.recent_hot_posts = [p for p in self.recent_hot_posts if p.get("tweet_id") != tweet_id]
        if replied:
            status_text = f"{stage_tag} (已发评)" if stage_tag else "已发神评"
        else:
            status_text = stage_tag if stage_tag else "监听命中"
        item = {
            "tweet_id": tweet_id,
            "author": author,
            "tweet_text": tweet_text[:120],
            "tweet_url": tweet_url,
            "likes": metrics.get("likes", 0),
            "replies": metrics.get("replies", 0),
            "views": metrics.get("views", 0),
            "retweets": metrics.get("retweets", 0),
            "time": datetime.now().strftime("%H:%M:%S"),
            "status": status_text,
            "stage_tag": stage_tag
        }
        self.recent_hot_posts.insert(0, item)
        if len(self.recent_hot_posts) > 30:
            self.recent_hot_posts = self.recent_hot_posts[:30]

    def get_recent_hot_posts(self) -> list:
        return list(self.recent_hot_posts)

    def get_rest_periods(self) -> list:
        if os.path.exists(config.REST_PERIODS_FILE):
            try:
                with open(config.REST_PERIODS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return getattr(config, "DEFAULT_REST_PERIODS", [])

    def get_active_rest_period(self) -> dict | None:
        """
        检查当前本地时间是否处于任何一个已启用的休息时间段内。
        支持跨午夜时段（例如 23:30 ~ 08:00）以及跨度内的普通时段（例如 12:00 ~ 13:30）。
        """
        periods = self.get_rest_periods()
        if not periods:
            return None

        now = datetime.now().time()
        for p in periods:
            if not p.get("enabled", True):
                continue
            start_str = str(p.get("start", "")).strip()
            end_str = str(p.get("end", "")).strip()
            if not start_str or not end_str:
                continue
            try:
                sh, sm = map(int, start_str.split(":"))
                eh, em = map(int, end_str.split(":"))
                start_time = datetime.strptime(f"{sh:02d}:{sm:02d}", "%H:%M").time()
                end_time = datetime.strptime(f"{eh:02d}:{em:02d}", "%H:%M").time()

                if start_time > end_time:
                    # 跨午夜 (例如 23:30 ~ 08:00)
                    if now >= start_time or now < end_time:
                        return p
                else:
                    # 同一天内 (例如 12:30 ~ 13:30)
                    if start_time <= now < end_time:
                        return p
            except Exception:
                continue

        return None

    def like_current_tweet(self, page) -> bool:
        """在当前推文详情页上，为原推文点赞"""
        try:
            time.sleep(random.uniform(0.8, 1.5))
            # 优先在主推文 article 中定位点赞按钮
            articles = page.locator("article").all()
            target_scope = articles[0] if articles else page

            # 先检查是否已经点赞过 (data-testid='unlike')
            unlike_btn = target_scope.locator("button[data-testid='unlike']").first
            if unlike_btn.count() > 0 and unlike_btn.is_visible():
                self.log("原推文此前已处于点赞状态，无需重复点赞", "info")
                return True

            like_btn = target_scope.locator("button[data-testid='like']").first
            if like_btn.count() > 0 and like_btn.is_visible():
                like_btn.scroll_into_view_if_needed(timeout=3000)
                time.sleep(random.uniform(0.3, 0.8))
                like_btn.click()
                time.sleep(1)
                self.log("❤️ 已同步为原推文点赞！", "success")
                return True

            # 备用容错：如果主 article 内未直接命中，尝试页面全局第一个未点赞按钮
            global_like = page.locator("button[data-testid='like']").first
            if global_like.count() > 0 and global_like.is_visible():
                global_like.scroll_into_view_if_needed(timeout=3000)
                time.sleep(random.uniform(0.3, 0.8))
                global_like.click()
                time.sleep(1)
                self.log("❤️ 已同步为原推文点赞（全局定位）！", "success")
                return True

            self.log("未定位到原推文的点赞按钮或已被点赞", "info")
            return False
        except Exception as e:
            self.log(f"自动点赞原推文失败: {e}", "warning")
            return False

    def reply_to_tweet(self, page, tweet_url: str, reply_text: str) -> bool:
        # 双重保险：发评瞬间再次校验是否刚进入休息时段
        active_rest = self.get_active_rest_period()
        if active_rest:
            self.log(f"当前已进入休息时段【{active_rest.get('name', '休息')}】，放弃本次发评", "info")
            return False

        try:
            self.current_action = f"打开推文并输入回复"
            self.log(f"访问推文: {tweet_url}", "info")
            page.goto(tweet_url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")
            time.sleep(3)

            if self.stop_requested:
                return False

            textarea = page.locator("div[data-testid='tweetTextarea_0'], div[role='textbox']").first
            textarea.wait_for(state="visible", timeout=10000)
            textarea.click()
            time.sleep(1)

            self.log(f"AI 生成评论 [{len(reply_text)}字]: \"{reply_text}\"", "ai")
            for char in reply_text:
                if self.stop_requested:
                    return False
                textarea.type(char, delay=random.randint(40, 90))

            time.sleep(1.5)

            submit_btn = page.locator(
                "button[data-testid='tweetButtonInline'], button[data-testid='tweetButton']"
            ).first
            submit_btn.wait_for(state="visible", timeout=5000)

            if submit_btn.is_enabled():
                submit_btn.click()
                time.sleep(3)
                self.log(f"评论已成功发送至推文！", "success")

                if getattr(config, "AUTO_LIKE_ON_REPLY", False):
                    try:
                        self.like_current_tweet(page)
                    except Exception as like_err:
                        self.log(f"同步点赞异常（不影响评论已发送）: {like_err}", "warning")

                return True
            else:
                self.log("发送按钮未激活，跳过此条", "warning")
                return False

        except PlaywrightTimeoutError:
            self.log(f"页面超时或未找到回复框: {tweet_url}", "warning")
            return False
        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
            else:
                self.log(f"发送异常: {e}", "error")
            return False

    def scan_target(self, page, target: dict) -> int:
        username = target.get("username", "")
        target_type = target.get("type", "user")
        tweet_url = target.get("tweet_url") or (target.get("url") if target_type == "tweet" else "")

        # -------------------------------------------------------------
        # 针对输入的是具体推文地址 (Tweet URL) 的直接定向发评与监听
        # -------------------------------------------------------------
        if target_type == "tweet" and tweet_url:
            tweet_id = target.get("tweet_id") or tweet_url.split("/status/")[-1].split("?")[0].split("/")[0]
            if self.is_replied(tweet_id):
                return 0  # 已经发评过，跳过

            self.current_action = f"正在扫描指定推文: @{username}"
            self.log(f"正在检查指定监听推文: {tweet_url} ({target.get('name', '')})", "info")

            try:
                page.goto(tweet_url, timeout=30000)
                page.wait_for_load_state("domcontentloaded")
                try:
                    page.wait_for_selector("article", timeout=10000)
                except Exception:
                    time.sleep(2)

                if "login" in page.url or "onboarding" in page.url or "i/flow" in page.url:
                    self.log("⚠️ 检测到尚未登录 Twitter！请在控制台点击【🔑 登录 Twitter】免弹窗登录", "warning")
                    return 0

                if self.stop_requested:
                    return 0

                articles = page.locator("article").all()
                if not articles:
                    self.log(f"指定推文页面未能加载推文内容: {tweet_url}", "warning")
                    return 0

                main_tweet = articles[0]
                text_el = main_tweet.locator("div[data-testid='tweetText']").first
                tweet_text = text_el.inner_text().strip() if text_el.count() else ""
                if not tweet_text:
                    self.log(f"指定推文未能提取到正文文本: {tweet_url}", "warning")
                    return 0

                inner_text = main_tweet.inner_text()
                author = username or "unknown"
                blocked_kw = self.is_political_or_sensitive(tweet_text, inner_text, author)
                if blocked_kw:
                    self.log(f"指定推文涉及建政/敏感词【{blocked_kw}】，放弃发评: {tweet_url}", "warning")
                    return 0

                metrics = self.extract_tweet_metrics(main_tweet)
                self.log(f"🎯 正在为指定监听推文生成神评 [@{author}]: {tweet_text[:35]}...", "info")

                self.current_action = "AI 正在分析并生成短评..."
                reply = llm_client.generate_reply(tweet_text)
                if not reply or not reply.strip():
                    err_msg = llm_client.get_last_error()
                    self.log(f"AI 未能生成有效短评（{err_msg}）", "warning")
                    return 0

                success = self.reply_to_tweet(page, tweet_url, reply)
                if success:
                    self.record_hot_post(tweet_id, author, tweet_text, tweet_url, metrics, replied=True)
                    self.mark_replied(tweet_id, author, tweet_text, reply, tweet_url)
                    done = self.get_today_count()
                    self.log(f"已成功对指定监听推文发送神评！今日进度: {done}/{config.DAILY_LIMIT} 条", "success")

                    # 冷却休眠
                    sleep_time = random.randint(config.MIN_DELAY_SECONDS, config.MAX_DELAY_SECONDS)
                    self.current_action = f"冷却休眠 ({sleep_time}s)"
                    self.log(f"安全防风控休眠 {sleep_time} 秒 (~{round(sleep_time/60, 1)}分钟)...", "info")
                    for _ in range(sleep_time):
                        if self.stop_requested:
                            break
                        time.sleep(1)
                    return 1
            except Exception as e:
                if self._is_browser_closed_error(e):
                    self._browser_needs_restart = True
                    self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
                    return -2
                self.log(f"处理指定推文异常: {e}", "error")
            return 0

        # -------------------------------------------------------------
        # 针对博主主页进行巡检并抢最新热帖 (支持区分: 仅发评 / 仅仿写 / 双重监听)
        # -------------------------------------------------------------
        action_type = target.get("action_type", "both")
        url = target.get("url") if (target.get("url") and "status" not in target.get("url")) else f"https://x.com/{username}"
        self.current_action = f"正在扫描 @{username}"

        # 若是【仅仿写对标博主】，抓取最新素材入库后跳过发评，避免打扰大 V
        if action_type == "imitate":
            self.log(f"🎨 博主 @{username} 为【仅仿写对标博主】，正在同步推文至仿写库 (不执行自动发评)...", "info")
            try:
                self.fetch_imitation_tweets_from_user(username, max_count=5)
            except Exception:
                pass
            return 0

        self.log(f"正在检查目标: @{username} ({target.get('name', '')}) [用途: {action_type}]", "info")

        try:
            page.goto(url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")

            # 等待 Twitter 单页应用异步渲染推文组件 (最多等 10 秒)
            try:
                page.wait_for_selector("article", timeout=10000)
            except Exception:
                time.sleep(2)

            # 检查是否被 Twitter 拦截到登录界面
            if "login" in page.url or "onboarding" in page.url or "i/flow" in page.url:
                self.log("⚠️ 检测到尚未登录 Twitter！请在控制台点击【🔑 登录 Twitter】粘贴 auth_token 或 Cookie 免弹窗登录", "warning")
                self.current_action = "等待 Twitter 授权"
                time.sleep(5)
                return 0

            if self.stop_requested:
                return 0

            # 获取所有推文卡片（article 标签）
            tweet_elements = page.locator("article").all()
            if not tweet_elements:
                self.log(f"@{username} 页面暂未发现推文内容", "info")
                return 0

            for tweet in tweet_elements[:3]:
                if self.stop_requested:
                    return 0

                if self.get_today_count() >= config.DAILY_LIMIT:
                    self.log(f"今日已达成 {config.DAILY_LIMIT} 条上限！", "success")
                    return -1

                status_link = tweet.locator("a[href*='/status/']").first
                if not status_link.count():
                    continue

                href = status_link.get_attribute("href")
                if not href or "/status/" not in href:
                    continue

                parts = href.split("/status/")
                tweet_id = parts[1].split("?")[0].split("/")[0]

                if self.is_replied(tweet_id):
                    continue

                # 针对 Twitter 原生机翻功能：若页面被 Twitter 自动翻译为中文，检测来源并点击“显示原文”还原
                inner_text = tweet.inner_text()
                translated_from = ""
                m_trans = re.search(r'(?:翻译自|由)\s*([^\s\n]+?)(?:\s*翻译)?', inner_text)
                if m_trans:
                    orig_lang_name = m_trans.group(1).strip()
                    if any(k in orig_lang_name for k in ["英", "English"]):
                        translated_from = "en"
                    elif any(k in orig_lang_name for k in ["葡", "Portuguese"]):
                        translated_from = "pt"
                    elif any(k in orig_lang_name for k in ["西", "Spanish"]):
                        translated_from = "es"
                    elif any(k in orig_lang_name for k in ["日", "Japanese"]):
                        translated_from = "ja"
                    elif any(k in orig_lang_name for k in ["韩", "朝", "Korean"]):
                        translated_from = "ko"
                    elif any(k in orig_lang_name for k in ["俄", "Russian"]):
                        translated_from = "ru"

                try:
                    show_orig_btn = tweet.locator("button[aria-label*='显示原文'], button:has-text('显示原文'), button[aria-label*='Show original'], button:has-text('Show original')").first
                    if show_orig_btn.count() > 0 and show_orig_btn.is_visible():
                        show_orig_btn.click()
                        time.sleep(0.5)
                except Exception:
                    pass

                text_el = tweet.locator("div[data-testid='tweetText']").first
                tweet_text = text_el.inner_text().strip() if text_el.count() else ""
                dom_lang = text_el.get_attribute("lang") or "" if text_el.count() else ""
                if not tweet_text or len(tweet_text) < 5:
                    continue

                author = href.strip("/").split("/status/")[0] if "/status/" in href else username

                # 敏感词与屏蔽关键词前置拦截（坚决不碰建政）
                blocked_kw = self.is_political_or_sensitive(tweet_text, inner_text, author)
                if blocked_kw:
                    self.log(f"推文涉及建政/敏感词【{blocked_kw}】，已自动跳过: @{author}", "warning")
                    continue

                # 账号人群画像与赛道过滤（严格过滤外语及女性美妆）
                matched_persona, persona_reason = self.check_persona_and_niche(tweet_text, author, dom_lang=dom_lang, translated_from=translated_from)
                if not matched_persona:
                    self.log(f"🎯 人群画像拦截：{persona_reason}，已自动跳过: @{author}", "info")
                    continue

                # 潜力热帖追踪与早鸟抢评动量判定 (发酵前抢先抢占黄金沙发)
                metrics = self.extract_tweet_metrics(tweet)
                age_min = self.get_tweet_age_minutes(tweet)
                is_matched, stage_tag, stage_reason = self.check_viral_momentum(metrics, age_min)

                if not is_matched:
                    self.log(f"{stage_tag}：{stage_reason}，已自动跳过: @{author}", "info")
                    continue

                full_tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                self.record_hot_post(tweet_id, author, tweet_text, full_tweet_url, metrics, replied=False, stage_tag=stage_tag)

                self.log(f"🎯 命中潜力热帖 [{stage_tag}] [@{author}]: {tweet_text[:35]}... ({stage_reason})", "success")

                # 调用 LLM
                self.current_action = "AI 正在分析并生成短评..."
                reply = llm_client.generate_reply(tweet_text)
                if not reply or not reply.strip():
                    err_msg = llm_client.get_last_error()
                    if "建政" in err_msg or "政治" in err_msg:
                        self.log(f"🚫 AI 话题识别：推文涉及建政/时政话题，放弃发评并直接换下一个推文: @{author}", "info")
                    elif err_msg:
                        self.log(f"AI 未能生成短评（{err_msg}），严格遵循不兜底原则，已自动换下一个: @{author}", "info")
                    else:
                        self.log(f"AI 未能生成有效短评，已自动换下一个: @{author}", "info")
                    time.sleep(1.5)
                    continue

                success = self.reply_to_tweet(page, full_tweet_url, reply)

                if success:
                    self.record_hot_post(tweet_id, author, tweet_text, full_tweet_url, metrics, replied=True, stage_tag=stage_tag)
                    self.mark_replied(tweet_id, author, tweet_text, reply, full_tweet_url)
                    done = self.get_today_count()
                    self.log(f"今日进度更新: {done}/{config.DAILY_LIMIT} 条", "success")

                    # 冷却休眠
                    sleep_time = random.randint(config.MIN_DELAY_SECONDS, config.MAX_DELAY_SECONDS)
                    self.current_action = f"冷却休眠 ({sleep_time}s)"
                    self.log(f"安全防风控休眠 {sleep_time} 秒 (~{round(sleep_time/60, 1)}分钟)...", "info")

                    # 可被中途打断的休眠
                    for _ in range(sleep_time):
                        if self.stop_requested:
                            break
                        time.sleep(1)

                    return 1

        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
                return -2
            self.log(f"扫描 @{username} 异常: {e}", "error")

        return 0

    def scan_home_feed(self, page) -> int:
        """扫描 Twitter 个人主页时间线 (Home Timeline)，抓取日常最新推文发评"""
        url = "https://x.com/home"
        self.current_action = "正在扫描个人时间线推文"
        self.log("正在检查【自己的主页时间线 (Home Timeline)】推文...", "info")

        try:
            # 1. 深度刷新机制：如果连续轮询未获得新推文，强制硬刷新并智能探索关注流
            try:
                if "/home" in page.url:
                    if getattr(self, "_consecutive_home_empty_rounds", 0) >= 1:
                        self.log("🔄 连续未发现合适推文，正在强制刷新页面以拉取最新动态...", "info")
                        page.reload(timeout=30000)
                    else:
                        home_nav = page.locator("a[data-testid='AppTabBar_Home_Link']").first
                        if home_nav.count() > 0:
                            home_nav.click()
                            time.sleep(2)
                        else:
                            page.reload(timeout=30000)
                else:
                    page.goto(url, timeout=30000)
                page.wait_for_load_state("domcontentloaded")
            except Exception:
                try:
                    page.goto(url, timeout=30000)
                except Exception:
                    pass

            # 智能时间线导航：防止非中文模式死锁在纯中文关注流中
            try:
                target_lang_setting = getattr(config, "TARGET_LANGUAGE", "all").strip().lower()
                allowed_langs = {x.strip().lower() for x in target_lang_setting.split(",") if x.strip()} if target_lang_setting != "all" else {"zh"}
                has_zh_allowed = ("all" in target_lang_setting) or ("zh" in allowed_langs) or not target_lang_setting

                tabs = page.locator("div[role='tablist'] a[role='tab'], div[role='tablist'] div[role='tab']").all()
                if not has_zh_allowed:
                    # 纯外语运营模式：优先保持在【为你推荐 (For you)】，因为账号个人关注列表通常全是中文博主
                    for t in tabs:
                        t_text = t.inner_text()
                        if "For you" in t_text or "推荐" in t_text:
                            is_selected = t.get_attribute("aria-selected") == "true"
                            if not is_selected:
                                t.click()
                                self.log("⚡ 纯外语运营模式：已自动切换至【为你推荐 (For you)】时间线获取国际推荐推文...", "info")
                                time.sleep(2)
                            break
                else:
                    # 允许中文模式：连续未发现推文时在【推荐】与【关注】之间轮流探索，绝不永久锁死在单一流
                    empty_rounds = getattr(self, "_consecutive_home_empty_rounds", 0)
                    if empty_rounds >= 2 and empty_rounds % 2 == 0:
                        for t in tabs:
                            t_text = t.inner_text()
                            if "Following" in t_text or "关注" in t_text:
                                is_selected = t.get_attribute("aria-selected") == "true"
                                if not is_selected:
                                    t.click()
                                    self.log("⚡ 自动切换至【正在关注 (Following)】时间线，探索纯正最新关注流...", "info")
                                    time.sleep(2)
                                break
                    elif empty_rounds >= 3 and empty_rounds % 2 == 1:
                        for t in tabs:
                            t_text = t.inner_text()
                            if "For you" in t_text or "推荐" in t_text:
                                is_selected = t.get_attribute("aria-selected") == "true"
                                if not is_selected:
                                    t.click()
                                    self.log("⚡ 自动切回【为你推荐 (For you)】时间线，探索算法热门推文...", "info")
                                    time.sleep(2)
                                break
            except Exception:
                pass

            try:
                page.wait_for_selector("article", timeout=10000)
            except Exception:
                time.sleep(2)

            # 2. 检查是否有 Twitter 顶部的“显示新推文”浮动按钮，若有立即点击加载最新实时推文
            try:
                pill = page.locator("button[data-testid='pill-new-tweets'], div[role='button']:has-text('Show'), div[role='button']:has-text('推文')").first
                if pill.count() > 0 and pill.is_visible():
                    pill.click()
                    self.log("⚡ 检测到 Twitter 顶部有新推文提醒，已点击加载最新实时推文！", "info")
                    time.sleep(2)
            except Exception:
                pass

            if "login" in page.url or "onboarding" in page.url or "i/flow" in page.url:
                self.log("⚠️ 检测到尚未登录 Twitter！请在控制台点击【🔑 登录 Twitter】粘贴 auth_token 或 Cookie 免弹窗登录", "warning")
                self.current_action = "等待 Twitter 授权"
                time.sleep(5)
                return 0

            if self.stop_requested:
                return 0

            # 本轮扫描推文防重集合与指标统计，防止在滚屏时重复扫描同一条推文并刷屏日志
            seen_in_round = set()
            skipped_due_to_age = 0
            skipped_due_to_lang = 0
            max_age = getattr(config, "MAX_TWEET_AGE_MINUTES", 20)

            # 滚动检查寻找一条非建政的正常推文（最多翻滚 6 屏）
            for scroll_round in range(10):
                if self.stop_requested:
                    return 0

                tweet_elements = page.locator("article").all()
                if not tweet_elements:
                    time.sleep(2)
                    continue

                for tweet in tweet_elements:
                    if self.stop_requested:
                        return 0

                    if self.get_today_count() >= config.DAILY_LIMIT:
                        self.log(f"今日已达成 {config.DAILY_LIMIT} 条上限！", "success")
                        return -1

                    status_link = tweet.locator("a[href*='/status/']").first
                    if not status_link.count():
                        continue

                    href = status_link.get_attribute("href")
                    if not href or "/status/" not in href:
                        continue

                    parts = href.split("/status/")
                    tweet_id = parts[1].split("?")[0].split("/")[0]

                    # 本轮去重：避免多轮滚屏时重复评估同一篇推文而刷屏日志
                    if tweet_id in seen_in_round:
                        continue
                    seen_in_round.add(tweet_id)

                    if self.is_replied(tweet_id):
                        continue

                    # 排除推广广告
                    inner_text = tweet.inner_text()
                    if "Promoted" in inner_text or "推广" in inner_text or "Ad" in inner_text:
                        continue

                    # 针对 Twitter 原生机翻功能：若页面被 Twitter 自动翻译为中文，检测来源并点击“显示原文”还原
                    translated_from = ""
                    m_trans = re.search(r'(?:翻译自|由)\s*([^\s\n]+?)(?:\s*翻译)?', inner_text)
                    if m_trans:
                        orig_lang_name = m_trans.group(1).strip()
                        if any(k in orig_lang_name for k in ["英", "English"]):
                            translated_from = "en"
                        elif any(k in orig_lang_name for k in ["西", "Spanish"]):
                            translated_from = "es"
                        elif any(k in orig_lang_name for k in ["日", "Japanese"]):
                            translated_from = "ja"
                        elif any(k in orig_lang_name for k in ["韩", "朝", "Korean"]):
                            translated_from = "ko"
                        elif any(k in orig_lang_name for k in ["俄", "Russian"]):
                            translated_from = "ru"

                    try:
                        show_orig_btn = tweet.locator("button[aria-label*='显示原文'], button:has-text('显示原文'), button[aria-label*='Show original'], button:has-text('Show original')").first
                        if show_orig_btn.count() > 0 and show_orig_btn.is_visible():
                            show_orig_btn.click()
                            time.sleep(0.5)
                    except Exception:
                        pass

                    text_el = tweet.locator("div[data-testid='tweetText']").first
                    tweet_text = text_el.inner_text().strip() if text_el.count() else ""
                    dom_lang = text_el.get_attribute("lang") or "" if text_el.count() else ""
                    if not tweet_text or len(tweet_text) < 5:
                        continue

                    author = href.strip("/").split("/status/")[0]

                    # 敏感词与屏蔽关键词前置拦截（坚决不碰建政）
                    blocked_kw = self.is_political_or_sensitive(tweet_text, inner_text, author)
                    if blocked_kw:
                        self.log(f"主页推文涉及建政/敏感词【{blocked_kw}】，已自动跳过: @{author}", "warning")
                        continue

                    # 账号人群画像与赛道过滤（严格过滤异国外文及女性美妆护肤推文）
                    matched_persona, persona_reason = self.check_persona_and_niche(tweet_text, author, dom_lang=dom_lang, translated_from=translated_from)
                    if not matched_persona:
                        if "不在设定的目标推文语种" in persona_reason:
                            skipped_due_to_lang += 1
                        self.log(f"🎯 人群画像拦截：{persona_reason}，已自动跳过: @{author}", "info")
                        continue

                    # 大 V 认证过滤 (仅回复拥有蓝标/金标官方认证的大 V 账号)
                    if getattr(config, "ONLY_VERIFIED_USERS", False):
                        is_verified = tweet.locator("svg[data-testid='icon-verified']").count() > 0
                        if not is_verified:
                            self.log(f"⚪ 博主 @{author} 为非认证普通账号，已自动跳过（开启了仅评大 V 模式）", "info")
                            continue

                    # 潜力热帖追踪与早鸟抢评动量判定 (发酵前抢先抢占黄金沙发)
                    metrics = self.extract_tweet_metrics(tweet)
                    age_min = self.get_tweet_age_minutes(tweet)
                    is_matched, stage_tag, stage_reason = self.check_viral_momentum(metrics, age_min)

                    if not is_matched:
                        self.log(f"{stage_tag}：{stage_reason}，已自动跳过: @{author}", "info")
                        continue

                    full_tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                    self.record_hot_post(tweet_id, author, tweet_text, full_tweet_url, metrics, replied=False, stage_tag=stage_tag)

                    self.log(f"🎯 命中时间线潜力热帖 [{stage_tag}] [@{author}]: {tweet_text[:35]}... ({stage_reason})", "success")

                    self.current_action = "AI 正在分析并生成短评..."
                    reply = llm_client.generate_reply(tweet_text)
                    if not reply or not reply.strip():
                        err_msg = llm_client.get_last_error()
                        if "建政" in err_msg or "政治" in err_msg:
                            self.log(f"🚫 AI 话题识别：推文涉及建政/时政话题，放弃发评并直接换下一个推文: @{author}", "info")
                        elif "画像" in err_msg or "SKIP_NICHE" in err_msg:
                            self.log(f"🎯 AI 审查：推文话题（女性美妆/外语广告）不符合账号人群画像，放弃发评换下一个: @{author}", "info")
                        elif err_msg:
                            self.log(f"AI 未能生成短评（{err_msg}），严格遵循不兜底原则，已自动换下一个: @{author}", "info")
                        else:
                            self.log(f"AI 未能生成有效短评，已自动换下一个: @{author}", "info")
                        time.sleep(1.5)
                        continue

                    success = self.reply_to_tweet(page, full_tweet_url, reply)

                    if success:
                        self.record_hot_post(tweet_id, author, tweet_text, full_tweet_url, metrics, replied=True, stage_tag=stage_tag)
                        self.mark_replied(tweet_id, author, tweet_text, reply, full_tweet_url)
                        done = self.get_today_count()
                        self.log(f"今日进度更新: {done}/{config.DAILY_LIMIT} 条", "success")

                        sleep_time = random.randint(config.MIN_DELAY_SECONDS, config.MAX_DELAY_SECONDS)
                        self.current_action = f"冷却休眠 ({sleep_time}s)"
                        self.log(f"安全防风控休眠 {sleep_time} 秒 (~{round(sleep_time/60, 1)}分钟)...", "info")

                        for _ in range(sleep_time):
                            if self.stop_requested:
                                break
                            time.sleep(1)

                        self._consecutive_home_empty_rounds = 0
                        return 1

                # 模拟轻度滚屏加载更多新鲜时间线
                try:
                    page.mouse.wheel(0, 1100)
                    time.sleep(2)
                except Exception:
                    pass

            # 若本轮未发评，且有多条推文因抢沙发时限被跳过，给出智能优化建议
            if skipped_due_to_age > 0:
                self.log(f"💡 诊断提示：本轮时间线上有 {skipped_due_to_age} 条推文发布时间超过 {max_age} 分钟（Twitter 首页常展示数小时前的旧推荐）。若想提升发评频率，建议在设置中适度放宽抢沙发时限（如 30~60 分钟），或在【🎯 监控账号管理】中添加大 V 使用定向抢首发模式。", "info")

            if skipped_due_to_lang > 0 and not has_zh_allowed:
                empty_rounds = getattr(self, "_consecutive_home_empty_rounds", 0)
                if empty_rounds in (1, 3, 6, 12):
                    self.log(f"💡 运营提示：本轮主页时间线上有 {skipped_due_to_lang} 条推文因语种为中文被跳过（因当前设置仅评外语）。主页时间线受账号历史关注影响，若想稳定高频回复英文，建议将评论模式切换为【🎯 仅监控指定博主】并在监控清单中添加英文博主！", "info")

        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
                return -2
            self.log(f"扫描主页时间线异常: {e}", "error")

        self._consecutive_home_empty_rounds += 1
        return 0

    def check_reply_visibility_on_tweet(self, page, tweet_url: str, reply_text: str) -> dict:
        """
        P0 防坑自检 & P3 互动数据复盘:
        访问已回复的推文页面，检测我们的评论是否被正常公开展示、被折叠 (probable spam)，
        同时抓取点赞数、二次回复数、浏览量。
        """
        res = {
            "visibility": "normal",
            "likes": 0,
            "replies_count": 0,
            "views": 0
        }
        if not tweet_url:
            return res

        try:
            page.goto(tweet_url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")
            time.sleep(3)

            page.evaluate("window.scrollBy(0, 500)")
            time.sleep(1.5)

            page_text = page.content().lower()
            spam_indicators = ["probable spam", "可能存在垃圾内容", "offensive content", "冒犯性内容", "show more replies"]
            has_spam_warning = any(ind in page_text for ind in spam_indicators)

            search_prefix = reply_text[:12] if len(reply_text) >= 12 else reply_text
            articles = page.locator("article").all()
            matched_article = None

            for art in articles[1:]:
                try:
                    art_text = art.inner_text()
                    if search_prefix in art_text:
                        matched_article = art
                        break
                except Exception:
                    continue

            if matched_article:
                res["visibility"] = "normal"
                try:
                    like_loc = matched_article.locator("button[data-testid='like'], button[data-testid='unlike']")
                    if like_loc.count() > 0:
                        txt = like_loc.first.inner_text() or like_loc.first.get_attribute("aria-label") or ""
                        res["likes"] = parse_twitter_metric(txt)

                    reply_loc = matched_article.locator("button[data-testid='reply']")
                    if reply_loc.count() > 0:
                        txt = reply_loc.first.inner_text() or reply_loc.first.get_attribute("aria-label") or ""
                        res["replies_count"] = parse_twitter_metric(txt)

                    view_loc = matched_article.locator("a[href*='/analytics']")
                    if view_loc.count() > 0:
                        txt = view_loc.first.inner_text() or view_loc.first.get_attribute("aria-label") or ""
                        res["views"] = parse_twitter_metric(txt)
                except Exception:
                    pass
            else:
                if has_spam_warning:
                    res["visibility"] = "folded"
                else:
                    res["visibility"] = "normal"
        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")

        return res

    def run_health_check(self, page, limit: int = 3) -> dict:
        """
        P0 批量防坑自检：抽检最近 limit 条已评推文，检查账号是否遭遇 shadowban 或折叠
        """
        history = self.get_history()
        replied_dict = history.get("replied_ids", {})
        if not replied_dict:
            self.log("[防坑自检] 暂无已发布的评论历史记录，无需自检", "info")
            return {"total": 0, "normal": 0, "health_rate": 100}

        sorted_items = sorted(
            replied_dict.items(),
            key=lambda item: item[1].get("timestamp", ""),
            reverse=True
        )
        sample = [x for x in sorted_items if x[1].get("tweet_url")][:limit]
        if not sample:
            self.log("[防坑自检] 历史记录中未包含完整推文 URL，自检跳过", "info")
            return {"total": 0, "normal": 0, "health_rate": 100}

        self.log(f"🛡️ 启动 P0 防坑可见度自检，正在抽查最近 {len(sample)} 条已发短评...", "info")
        normal_count = 0
        for tid, data in sample:
            url = data.get("tweet_url")
            author = data.get("author", "博主")
            reply_text = data.get("reply_text", "")
            self.log(f"正在核验推文: @{author} ({url})...", "info")
            chk = self.check_reply_visibility_on_tweet(page, url, reply_text)

            data["visibility"] = chk["visibility"]
            data["likes"] = max(data.get("likes", 0), chk["likes"])
            data["replies_count"] = max(data.get("replies_count", 0), chk["replies_count"])
            data["views"] = max(data.get("views", 0), chk["views"])
            data["last_checked"] = datetime.now().isoformat()

            if chk["visibility"] == "normal":
                normal_count += 1
                self.log(f" 自检结果 [@{author}]: 正常公开展示 (获赞: {chk['likes']}, 二次互动: {chk['replies_count']})", "success")
            elif chk["visibility"] == "folded":
                self.log(f"⚠️ 自检预警 [@{author}]: 评论疑似被 Twitter 系统折叠（Probable Spam），建议提高发评间隔与文案多样性！", "warning")
            time.sleep(2)

        self.save_history(history)
        rate = round((normal_count / len(sample)) * 100, 1)
        self.log(f"🛡️ 防坑自检完成！抽检 {len(sample)} 条，正常公开展示率: {rate}%", "success" if rate >= 80 else "warning")
        return {"total": len(sample), "normal": normal_count, "health_rate": rate}

    def refresh_interaction_analytics(self, page, limit: int = 10) -> int:
        """
        P3 效果复盘：批量回访最近已发布的神评，拉取最新的点赞数、回复数和曝光数据
        """
        history = self.get_history()
        replied_dict = history.get("replied_ids", {})
        if not replied_dict:
            self.log("[效果复盘] 暂无可复盘的评论数据", "info")
            return 0

        sorted_items = sorted(
            replied_dict.items(),
            key=lambda item: item[1].get("timestamp", ""),
            reverse=True
        )
        sample = [x for x in sorted_items if x[1].get("tweet_url")][:limit]
        self.log(f"🔄 启动 P3 效果复盘，正在回访最近 {len(sample)} 条神评互动数据...", "info")

        refreshed = 0
        for tid, data in sample:
            url = data.get("tweet_url")
            author = data.get("author", "未知")
            reply_text = data.get("reply_text", "")
            chk = self.check_reply_visibility_on_tweet(page, url, reply_text)

            data["likes"] = chk["likes"]
            data["replies_count"] = chk["replies_count"]
            data["views"] = chk["views"]
            data["visibility"] = chk["visibility"]
            data["last_checked"] = datetime.now().isoformat()
            refreshed += 1
            time.sleep(1.5)

        self.save_history(history)
        self.log(f" 效果复盘完成！已同步更新 {refreshed} 条神评互动数据", "success")
        return refreshed

    def check_notifications_and_followup(self, page):
        """
        P1 算法加权 - 巡检通知中心并自动二阶跟帖互动:
        检测是否有博主或网友回复了我们的神评，由 AI 接梗二次回复，形成高热度互动帖。
        严格限制跟帖次数，防止自言自语与反复刷屏。
        """
        if not getattr(config, "ENABLE_SECOND_REPLY", True):
            return

        max_followup = getattr(config, "MAX_SECOND_REPLIES_PER_TWEET", 1)
        if max_followup <= 0:
            return

        daily_limit = getattr(config, "DAILY_SECOND_REPLY_LIMIT", 20)

        try:
            history = self.get_history()
            today = datetime.now().strftime("%Y-%m-%d")
            daily_second_replies = history.setdefault("daily_second_replies", {})
            today_count = daily_second_replies.get(today, 0)

            if today_count >= daily_limit:
                if not getattr(self, "_logged_second_reply_limit_today", False):
                    self.log(f"⏸️ 今日二阶跟帖已达到设定的每日上限 ({today_count}/{daily_limit}次)，今日不再重复巡检通知", "info")
                    self._logged_second_reply_limit_today = True
                return

            self.log("🔔 [二阶跟帖] 巡检通知中心，检查是否有网友或博主新回复...", "info")
            page.goto("https://x.com/notifications", timeout=30000)
            page.wait_for_load_state("domcontentloaded")
            time.sleep(3)

            second_replied_ids = history.setdefault("second_replied_ids", [])
            second_reply_counts = history.setdefault("second_reply_counts", {})

            cells = page.locator("div[data-testid='cellInnerDiv']").all()
            for cell in cells[:6]:
                try:
                    txt = cell.inner_text().strip()
                    if not txt:
                        continue

                    # 1. 严格排除自身发起的通知（防止自己跟帖自己，杜绝自言自语）
                    if txt.startswith("你") or txt.startswith("You ") or "你回复了" in txt or "你转了" in txt:
                        continue

                    # 2. 识别回复/提及类通知
                    txt_lower = txt.lower()
                    if not ("replied" in txt_lower or "回复" in txt or "提及" in txt or "mentioned" in txt_lower):
                        continue

                    links = cell.locator("a[href*='/status/']").all()
                    if not links:
                        continue

                    href = links[0].get_attribute("href")
                    if not href:
                        continue

                    tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                    status_match = re.search(r"/status/(\d+)", tweet_url)
                    if not status_match:
                        continue

                    status_id = status_match.group(1)

                    # 3. 严格跟帖次数判断：单帖已达到上限则坚决不反复跟帖
                    curr_count = second_reply_counts.get(status_id, 0)
                    if curr_count >= max_followup or status_id in second_replied_ids:
                        continue

                    # 4. 进入推文详情页，前置防自评自复检测
                    page.goto(tweet_url, timeout=30000)
                    page.wait_for_load_state("domcontentloaded")
                    time.sleep(2.5)

                    if self.stop_requested:
                        return

                    # 提取对话流最后一篇推文的内容
                    articles = page.locator("article").all()
                    target_text = txt[:80]
                    if articles:
                        last_art = articles[-1]
                        last_text = last_art.inner_text().strip()
                        # 若最后一条内容过短或有特定特征，取最后一条正文作为接梗素材
                        text_el = last_art.locator("div[data-testid='tweetText']").first
                        if text_el.count() > 0:
                            target_text = text_el.inner_text().strip()

                    # 5. 安全合规前置检查：若网友回复涉及建政或违规词，坚决不跟帖
                    if self.is_political_or_sensitive(target_text, txt):
                        self.log(f"🚫 互动回复内容涉及建政/敏感词，放弃二阶跟帖: {status_id}", "warning")
                        second_replied_ids.append(status_id)
                        second_reply_counts[status_id] = max_followup
                        self.save_history(history)
                        continue

                    self.log(f"发现网友回复，准备进行第 {curr_count + 1}/{max_followup} 次二阶接梗: \"{target_text[:35]}...\"", "info")
                    reply_prompt = f"有推特网友对我刚才的推特神评回复了内容：“{target_text[:70]}”。请作为真实活人博主输出一句简短、接地气、有梗的真人互动接梗（不超过35字，严禁建政）："
                    followup_comment = llm_client.generate_reply(reply_prompt)

                    if followup_comment:
                        # 执行发送回复
                        if self.reply_to_tweet(page, tweet_url, followup_comment):
                            # 更新跟帖计数器与历史
                            new_count = curr_count + 1
                            second_reply_counts[status_id] = new_count
                            if new_count >= max_followup:
                                second_replied_ids.append(status_id)
                            daily_second_replies[today] = today_count + 1

                            history["second_reply_counts"] = second_reply_counts
                            history["second_replied_ids"] = list(set(second_replied_ids))
                            history["daily_second_replies"] = daily_second_replies
                            self.save_history(history)

                            self.log(f"💬 [二阶跟帖] 成功跟帖互动 ({new_count}/{max_followup}次): \"{followup_comment}\"！加权完成并锁定防反复", "success")
                            time.sleep(random.randint(15, 25))
                            break
                except Exception as ce:
                    continue
        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
            else:
                self.log(f"二阶跟帖巡检异常: {e}", "warning")

    def _run_standalone_action(self, action_name: str, action_func):
        """支持在工作线程运行中复用 page，或者在停止时启动独立临时浏览器执行"""
        def _exec():
            if (
                self.is_running
                and threading.current_thread() == getattr(self, "thread", None)
                and hasattr(self, "_active_page")
                and self._active_page
                and self._is_browser_healthy(getattr(self, "_active_context", None), self._active_page)
            ):
                try:
                    action_func(self._active_page)
                except Exception as e:
                    self.log(f"{action_name} 执行异常: {e}", "error")
            else:
                try:
                    self.log(f"正在调起后台浏览器执行: {action_name}...", "info")
                    with sync_playwright() as p:
                        try:
                            browser = p.chromium.launch(channel=config.BROWSER_CHANNEL, headless=True)
                        except Exception:
                            browser = p.chromium.launch(headless=True)
                        context = browser.new_context(
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
                        )
                        auth_token = getattr(config, "TWITTER_AUTH_TOKEN", "").strip()
                        if auth_token:
                            context.add_cookies([{
                                "name": "auth_token",
                                "value": auth_token,
                                "domain": ".x.com",
                                "path": "/",
                                "secure": True,
                                "httpOnly": True
                            }])
                        page = context.new_page()
                        action_func(page)
                        browser.close()
                except Exception as e:
                    self.log(f"{action_name} 临时浏览器执行失败: {e}", "error")

        th = threading.Thread(target=_exec, daemon=True)
        th.start()
        return True

    def trigger_health_check(self) -> bool:
        return self._run_standalone_action("防坑自检", lambda p: self.run_health_check(p, limit=3))

    def trigger_refresh_analytics(self) -> bool:
        return self._run_standalone_action("复盘互动数据", lambda p: self.refresh_interaction_analytics(p, limit=8))

    def get_analytics_overview(self) -> dict:
        """
        P3 汇总神评获赞、二次回复、账号可见度健康率、爆款金榜 Top 5 与引流博主榜
        """
        history = self.get_history()
        replied_dict = history.get("replied_ids", {})

        total_replied = len(replied_dict)
        total_likes = 0
        total_second_replies = 0
        max_likes = 0
        normal_count = 0
        checked_count = 0

        author_likes = {}
        all_items = []

        for tid, data in replied_dict.items():
            l = data.get("likes", 0)
            r = data.get("replies_count", 0)
            v = data.get("views", 0)
            vis = data.get("visibility", "normal")
            author = data.get("author", "未知")

            total_likes += l
            total_second_replies += r
            if l > max_likes:
                max_likes = l

            if "last_checked" in data:
                checked_count += 1
                if vis == "normal":
                    normal_count += 1

            author_likes[author] = author_likes.get(author, 0) + l

            all_items.append({
                "tweet_id": tid,
                "author": author,
                "tweet_text": data.get("tweet_text", ""),
                "reply_text": data.get("reply_text", ""),
                "tweet_url": data.get("tweet_url", ""),
                "likes": l,
                "replies_count": r,
                "views": v,
                "visibility": vis,
                "timestamp": data.get("timestamp", "")
            })

        top_comments = sorted(all_items, key=lambda x: (x["likes"], x["replies_count"]), reverse=True)[:5]
        top_authors = sorted(author_likes.items(), key=lambda x: x[1], reverse=True)[:5]
        top_authors_list = [{"author": a, "likes": l} for a, l in top_authors]
        health_rate = round((normal_count / checked_count * 100), 1) if checked_count > 0 else 100.0

        return {
            "total_replied": total_replied,
            "total_likes": total_likes,
            "total_second_replies": total_second_replies,
            "max_likes": max_likes,
            "health_rate": health_rate,
            "checked_count": checked_count,
            "top_comments": top_comments,
            "top_authors": top_authors_list,
            "hot_posts": self.get_recent_hot_posts()
        }

    def _is_browser_closed_error(self, err) -> bool:
        """识别是否属于浏览器被用户关闭、页面崩溃或 Playwright 通道断开异常"""
        if not err:
            return False
        err_msg = str(err).lower()
        keywords = [
            "target page, context or browser has been closed",
            "has been closed",
            "target closed",
            "connection closed",
            "browser has been closed",
            "session closed",
            "connection reset",
            "broken pipe"
        ]
        return any(k in err_msg for k in keywords)

    def _is_browser_healthy(self, browser_context, page) -> bool:
        """检查当前浏览器上下文与页面是否真实存活且可正常交互"""
        if not browser_context or not page:
            return False
        try:
            if hasattr(page, "is_closed") and page.is_closed():
                return False
            res = page.evaluate("() => document.readyState")
            return bool(res)
        except Exception:
            return False

    def _launch_browser_session(self, p, old_context=None):
        """启动或重新启动全新的浏览器与页面会话，自动完成 CDP/独立环境启动与 Cookie 注入"""
        if old_context:
            try:
                old_context.close()
            except Exception:
                pass
        self._active_page = None
        self._active_context = None
        self._clean_lingering_locks()
        time.sleep(1)

        real_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        browser_context = None

        # 选项 1：直接接管已打开的真实 Chrome (通过 9222 调试端口，无需新建浏览器)
        if getattr(config, "USE_CDP", False):
            try:
                cdp_url = getattr(config, "CDP_URL", "http://127.0.0.1:9222")
                self.log(f"正在接管本地已运行 Chrome ({cdp_url})...", "info")
                cdp_browser = p.chromium.connect_over_cdp(cdp_url)
                browser_context = cdp_browser.contexts[0] if cdp_browser.contexts else cdp_browser.new_context()
                try:
                    browser_context.add_init_script("document.documentElement.setAttribute('translate', 'no');")
                except Exception:
                    pass
                self.log("成功接管当前运行中的 Chrome，无需新建浏览器！", "success")
            except Exception as cdp_err:
                self.log(f"接管本地 Chrome 失败: {cdp_err}，正在使用独立环境", "warning")

        # 选项 2：独立启动环境
        if browser_context is None:
            for attempt in range(3):
                try:
                    browser_context = p.chromium.launch_persistent_context(
                        user_data_dir=config.PROFILE_DIR,
                        channel=config.BROWSER_CHANNEL,
                        headless=config.HEADLESS,
                        user_agent=real_ua,
                        viewport={"width": 1280, "height": 800},
                        locale="en-US",
                        args=[
                            "--disable-blink-features=AutomationControlled",
                            "--no-sandbox",
                            "--disable-features=Translate",
                            "--disable-translate",
                            "--lang=en-US"
                        ]
                    )
                    try:
                        browser_context.add_init_script("document.documentElement.setAttribute('translate', 'no');")
                    except Exception:
                        pass
                    break
                except Exception as err:
                    if "ProcessSingleton" in str(err) and attempt < 2:
                        self.log(f"检测到浏览器文件被占用，等待释放并重试 ({attempt+1}/3)...", "warning")
                        self._clean_lingering_locks()
                        time.sleep(2.5)
                    else:
                        raise err

        # 自动注入已保存的 Twitter Cookie 授权令牌 (auth_token)，彻底告别新建浏览器登录
        auth_token = getattr(config, "TWITTER_AUTH_TOKEN", "").strip()
        if auth_token:
            cookies_to_add = [
                {
                    "name": "auth_token",
                    "value": auth_token,
                    "domain": ".x.com",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "None"
                },
                {
                    "name": "auth_token",
                    "value": auth_token,
                    "domain": ".twitter.com",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "None"
                }
            ]
            ct0_val = getattr(config, "TWITTER_CT0", "").strip()
            if ct0_val:
                cookies_to_add.extend([
                    {"name": "ct0", "value": ct0_val, "domain": ".x.com", "path": "/", "secure": True},
                    {"name": "ct0", "value": ct0_val, "domain": ".twitter.com", "path": "/", "secure": True}
                ])
            try:
                browser_context.add_cookies(cookies_to_add)
                self.log("已自动应用 Twitter Cookie 授权凭据 (auth_token)，实现免登录自动化", "info")
            except Exception as ck_err:
                self.log(f"注入 Cookie 失败: {ck_err}", "warning")

        page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()
        self._active_page = page
        self._active_context = browser_context
        return browser_context, page

    def _ensure_active_page(self, p, browser_context, current_page):
        """确保获得有效存活的 page 与 browser_context，支持轻量级新建 Tab 或重量级重启浏览器会话"""
        if self._is_browser_healthy(browser_context, current_page):
            return browser_context, current_page

        # 尝试轻量级复活：如果 browser_context 仍存活，尝试获取现有未关闭的 tab 或新建 page
        if browser_context:
            try:
                open_pages = [pg for pg in browser_context.pages if not pg.is_closed()]
                if open_pages:
                    candidate = open_pages[-1]
                    if self._is_browser_healthy(browser_context, candidate):
                        self._active_page = candidate
                        self.log("🔄 检测到当前页面已失效，已自动切换至活跃标签页", "info")
                        return browser_context, candidate
                new_pg = browser_context.new_page()
                if self._is_browser_healthy(browser_context, new_pg):
                    self._active_page = new_pg
                    self.log("🔄 检测到标签页已关闭，已自动在当前浏览器中重新拉起新页面", "info")
                    return browser_context, new_pg
            except Exception:
                pass

        # 重量级复活：重新拉起整个浏览器进程
        self.log("🔄 检测到浏览器已退出或断开连接，正在自动自愈并重新拉起全新浏览器会话...", "warning")
        browser_context, new_pg = self._launch_browser_session(p, browser_context)
        self.log("🎉 浏览器与页面自愈恢复成功，继续执行自动化运营任务！", "success")
        return browser_context, new_pg

    def _clean_lingering_locks(self):
        """清理残留的 Chrome 锁文件与僵尸进程，防止 ProcessSingleton 冲突"""
        try:
            # 清理可能占用 browser_profile 的孤儿 chrome 进程
            cmd = 'Get-CimInstance Win32_Process -Filter "Name = \'chrome.exe\'" | Where-Object { $_.CommandLine -like "*browser_profile*" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }'
            import subprocess
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            subprocess.run(["powershell", "-Command", cmd], capture_output=True, timeout=5, creationflags=creationflags)
        except Exception:
            pass

        # 尝试删除根目录下的残留锁文件
        for lock_name in ["SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"]:
            fpath = os.path.join(config.PROFILE_DIR, lock_name)
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

    def _worker_loop(self):
        self.log("Twitter AI 自动运营工作线程已启动", "success")
        os.makedirs(config.PROFILE_DIR, exist_ok=True)
        self._clean_lingering_locks()
        time.sleep(1)

        while not self.stop_requested:
            try:
                with sync_playwright() as p:
                    browser_context, page = self._launch_browser_session(p)
                    self._browser_needs_restart = False

                    while not self.stop_requested:
                        # 每一轮循环开始前，严格校验浏览器与页面健康状态，若被用户关闭或崩溃断开，自动自愈！
                        if getattr(self, "_browser_needs_restart", False) or not self._is_browser_healthy(browser_context, page):
                            self._browser_needs_restart = False
                            browser_context, page = self._ensure_active_page(p, browser_context, page)

                        # 检查是否处于设定的休息时间段 (支持多时段暂停不发评)
                        active_rest = self.get_active_rest_period()
                        if active_rest:
                            period_name = active_rest.get('name') or '休息时段'
                            time_range = f"{active_rest.get('start')} ~ {active_rest.get('end')}"
                            self.current_action = f"休眠休息中 ({period_name} {time_range})"
                            if not getattr(self, "_in_rest_logged", False):
                                self.log(f"🌙 进入休息时段【{period_name} ({time_range})】，期间暂停发评，模拟真实作息防风控...", "info")
                                self._in_rest_logged = True

                            for _ in range(6):
                                if self.stop_requested:
                                    break
                                time.sleep(5)
                            continue
                        else:
                            if getattr(self, "_in_rest_logged", False):
                                self.log("☀️ 休息时段已结束，自动恢复自动化扫描与发评！", "success")
                                self._in_rest_logged = False

                        today_count = self.get_today_count()
                        if today_count >= config.DAILY_LIMIT:
                            self.current_action = "今日配额已满，等待次日"
                            self.log(f"今日评论已满 {config.DAILY_LIMIT} 条，暂停扫描", "info")
                            for _ in range(3600):
                                if self.stop_requested:
                                    break
                                time.sleep(1)
                            continue

                        mode = getattr(config, "COMMENT_MODE", "mixed")
                        replied_in_round = 0

                        if mode == "foryou":
                            # 模式 1: 仅主页推荐流
                            res = self.scan_home_feed(page)
                            if res == 1:
                                replied_in_round += 1
                        elif mode == "targets":
                            # 模式 2: 仅监控列表博主
                            targets = []
                            if os.path.exists(config.TARGETS_FILE):
                                with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                                    targets = json.load(f)

                            if not targets:
                                self.log("监控清单为空，请在设置中添加目标账号", "warning")
                                time.sleep(10)
                                continue

                            shuffled_targets = list(targets)
                            random.shuffle(shuffled_targets)

                            for t in shuffled_targets:
                                if self.stop_requested or getattr(self, "_browser_needs_restart", False):
                                    break
                                res = self.scan_target(page, t)
                                if res == -2 or getattr(self, "_browser_needs_restart", False):
                                    break
                                if res == -1:
                                    break
                                if res == 1:
                                    replied_in_round += 1
                        else:
                            # 模式 3 (默认): 监控博主优先 + 日常主页时间线回复 (mixed)
                            targets = []
                            if os.path.exists(config.TARGETS_FILE):
                                with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                                    targets = json.load(f)

                            # 1. 优先扫描监控目标账号 (targets.json)，若有新推文优先抢沙发神评
                            for t in targets:
                                if self.stop_requested or getattr(self, "_browser_needs_restart", False):
                                    break
                                res = self.scan_target(page, t)
                                if res == -2 or getattr(self, "_browser_needs_restart", False):
                                    break
                                if res == -1:
                                    break
                                if res == 1:
                                    replied_in_round += 1

                            # 2. 日常回复核心：从自己的主页时间线 (Home Timeline) 抓取推文发评
                            if not self.stop_requested and not getattr(self, "_browser_needs_restart", False) and self.get_today_count() < config.DAILY_LIMIT:
                                res = self.scan_home_feed(page)
                                if res == 1:
                                    replied_in_round += 1

                        # 若触发了浏览器重启标志，跳过后续动作并立即进入下一轮自愈
                        if getattr(self, "_browser_needs_restart", False):
                            time.sleep(1)
                            continue

                        # P1 算法加权: 巡检通知中心并二阶跟帖接梗互动
                        if getattr(config, "ENABLE_SECOND_REPLY", True) and not self.stop_requested:
                            try:
                                self.check_notifications_and_followup(page)
                            except Exception:
                                pass

                        # P0 防坑自检: 定期轻量自检（每 45 分钟巡查一次最近已发评论的展示状态）
                        if getattr(config, "ENABLE_HEALTH_CHECK", True) and not self.stop_requested:
                            now_t = time.time()
                            if now_t - getattr(self, "_last_auto_health_check", 0) > 2700:
                                try:
                                    self.run_health_check(page, limit=2)
                                except Exception:
                                    pass
                                self._last_auto_health_check = now_t

                        if getattr(self, "_browser_needs_restart", False):
                            time.sleep(1)
                            continue

                        if not self.stop_requested and replied_in_round == 0:
                            idle_wait = random.randint(120, 200)
                            self.current_action = f"本轮未扫描到合适推文，等待 {idle_wait}s 刷新"
                            self.log(f"本轮未发现可评论的新推文，等待 {idle_wait} 秒后重新轮询...", "info")
                            for _ in range(idle_wait):
                                if self.stop_requested or getattr(self, "_browser_needs_restart", False):
                                    break
                                time.sleep(1)

                    try:
                        if browser_context:
                            browser_context.close()
                    except Exception:
                        pass
                    self._active_context = None
                    self._active_page = None

            except Exception as e:
                if self.stop_requested:
                    break
                self.log(f"工作线程底层 Playwright 实例异常: {e}，正在自动重启底层引擎...", "warning")
                self._clean_lingering_locks()
                time.sleep(3)

        self._active_page = None
        self._active_context = None
        self.is_running = False
        self.stop_requested = False
        self.current_action = "已停止"
        self.log("Twitter AI 自动运营工作线程已停止", "warning")


    def get_imitation_targets(self) -> list:
        """从统一监控清单 targets.json 中读取包含仿写用途 (imitate 或 both) 的博主"""
        target_file = getattr(config, "TARGETS_FILE", "targets.json")
        if os.path.exists(target_file):
            try:
                with open(target_file, "r", encoding="utf-8") as f:
                    all_targets = json.load(f)
                    return [t for t in all_targets if t.get("action_type", "both") in ["imitate", "both"]]
            except Exception:
                pass
        
        # 默认推荐的优质科技/商业仿写博主预置
        default_targets = [
            {
                "id": "target_elonmusk",
                "username": "elonmusk",
                "name": "Elon Musk",
                "url": "https://x.com/elonmusk",
                "category": "科技巨头 / 商业爆款",
                "tweets_count": 3,
                "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")
            },
            {
                "id": "target_sama",
                "username": "sama",
                "name": "Sam Altman",
                "url": "https://x.com/sama",
                "category": "人工智能 / OpenAI",
                "tweets_count": 2,
                "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")
            }
        ]
        try:
            with open(target_file, "w", encoding="utf-8") as f:
                json.dump(default_targets, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return default_targets

    def save_imitation_target(self, target: dict) -> list:
        """保存或更新仿写目标博主"""
        targets = self.get_imitation_targets()
        username = (target.get("username") or "").strip().lstrip("@")
        if not username:
            return targets
        
        target_id = target.get("id") or f"target_{username.lower()}"
        name = target.get("name") or f"@{username}"
        url = target.get("url") or f"https://x.com/{username}"
        category = target.get("category") or "优质博主"
        
        found = False
        for t in targets:
            if t.get("username", "").lower() == username.lower() or t.get("id") == target_id:
                t["name"] = name
                t["url"] = url
                t["category"] = category
                found = True
                break
        
        if not found:
            targets.insert(0, {
                "id": target_id,
                "username": username,
                "name": name,
                "url": url,
                "category": category,
                "tweets_count": 0,
                "added_at": datetime.now().strftime("%Y-%m-%d %H:%M")
            })
            
        target_file = getattr(config, "IMITATION_TARGETS_FILE", "imitation_targets.json")
        with open(target_file, "w", encoding="utf-8") as f:
            json.dump(targets, f, ensure_ascii=False, indent=2)
        return targets

    def delete_imitation_target(self, target_id: str) -> list:
        """删除仿写目标博主"""
        targets = self.get_imitation_targets()
        clean_id = str(target_id).strip().lower()
        targets = [t for t in targets if str(t.get("id", "")).lower() != clean_id and str(t.get("username", "")).lower() != clean_id.lstrip("@")]
        target_file = getattr(config, "IMITATION_TARGETS_FILE", "imitation_targets.json")
        with open(target_file, "w", encoding="utf-8") as f:
            json.dump(targets, f, ensure_ascii=False, indent=2)
        return targets

    def get_default_imitation_tweets(self) -> list:
        """初始内置的高质量爆款仿写示范推文库（包含真实图文、视频与互动数据）"""
        return [
            {
                "id": "tweet_demo_elon_01",
                "author": "elonmusk",
                "author_name": "Elon Musk",
                "author_avatar": "https://pbs.twimg.com/profile_images/1848419748680376320/6c7a-9k-_400x400.jpg",
                "tweet_url": "https://x.com/elonmusk/status/1850123456789012345",
                "tweet_text": "Next year, Grok 3 will be trained on 100k H100s. It should be something truly special.\n\nThe speed of AI improvement is the fastest of any technology in human history by far.",
                "likes": 58200,
                "retweets": 8400,
                "replies": 4100,
                "views": 4200000,
                "images": [
                    "https://images.unsplash.com/photo-1618005182384-a83a8bd57fbe?w=800&auto=format&fit=crop&q=80"
                ],
                "videos": [],
                "created_at": "3小时前",
                "raw_time": "2026-11-01T12:00:00Z",
                "target_username": "elonmusk",
                "saved_at": "2026-11-01 22:30"
            },
            {
                "id": "tweet_demo_sama_02",
                "author": "sama",
                "author_name": "Sam Altman",
                "author_avatar": "https://pbs.twimg.com/profile_images/805173099955363840/0L8L_c9q_400x400.jpg",
                "tweet_url": "https://x.com/sama/status/1850987654321098765",
                "tweet_text": "The hardest part of building something transformative isn't the technical challenge, it's having the conviction to stick with it through the years when everyone tells you it's impossible.",
                "likes": 32100,
                "retweets": 4300,
                "replies": 1850,
                "views": 2100000,
                "images": [],
                "videos": [
                    {
                        "src": "",
                        "poster": "https://images.unsplash.com/photo-1526374965328-7f61d4dc18c5?w=800&auto=format&fit=crop&q=80"
                    }
                ],
                "created_at": "5小时前",
                "raw_time": "2026-11-01T10:00:00Z",
                "target_username": "sama",
                "saved_at": "2026-11-01 22:30"
            },
            {
                "id": "tweet_demo_tech_03",
                "author": "TechVanguard",
                "author_name": "科技商业前哨",
                "author_avatar": "https://images.unsplash.com/photo-1534528741775-53994a69daeb?w=200&auto=format&fit=crop&q=80",
                "tweet_url": "https://x.com/TechVanguard/status/1851234567890123456",
                "tweet_text": "很多人没意识到：2026 年是个人超级个体彻底爆发的元年。\n\n一个懂 LLM 编排 + 会用自动化工具的内容创作者，其生产力相当于 2020 年的一整个 10 人工作室。\n\n核心不在于你会不会写代码，而在于你能不能精准定义问题。",
                "likes": 12800,
                "retweets": 2600,
                "replies": 760,
                "views": 890000,
                "images": [
                    "https://images.unsplash.com/photo-1551288049-bebda4e38f71?w=800&auto=format&fit=crop&q=80",
                    "https://images.unsplash.com/photo-1460925895917-afdab827c52f?w=800&auto=format&fit=crop&q=80"
                ],
                "videos": [],
                "created_at": "8小时前",
                "raw_time": "2026-11-01T07:00:00Z",
                "target_username": "TechVanguard",
                "saved_at": "2026-11-01 22:30"
            }
        ]

    @staticmethod
    def _parse_tweet_sort_ts(item: dict) -> float:
        for key in ("raw_time", "saved_at"):
            val = (item.get(key) or "").strip()
            if not val:
                continue
            try:
                norm = val.replace("Z", "+00:00")
                if re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", norm):
                    norm = norm.replace(" ", "T")
                dt = datetime.fromisoformat(norm)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                continue
        return 0.0

    @staticmethod
    def _parse_twitter_created_at(created_str: str) -> tuple[str, str]:
        """将 Twitter GraphQL 的 created_at ('Mon Nov 09 03:13:03 +0000 2026') 转为 ISO UTC 与展示文案"""
        raw = (created_str or "").strip()
        if not raw:
            return "", "推特"
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_utc = dt.astimezone(timezone.utc)
            iso_str = dt_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            diff_sec = max(0.0, (datetime.now(timezone.utc) - dt_utc).total_seconds())
            if diff_sec < 60:
                disp = "刚刚"
            elif diff_sec < 3600:
                disp = f"{int(diff_sec // 60)}分钟"
            elif diff_sec < 86400:
                disp = f"{int(diff_sec // 3600)}小时"
            else:
                local_dt = dt_utc.astimezone()
                disp = f"{local_dt.month}月{local_dt.day}日"
            return iso_str, disp
        except Exception:
            return "", raw

    def _get_monitored_handles_set(self) -> set[str]:
        """读取 targets.json 中当前所有监控博主的 lowercase 用户名集合"""
        handles = set()
        target_file = getattr(config, "TARGETS_FILE", "targets.json")
        if os.path.exists(target_file):
            try:
                with open(target_file, "r", encoding="utf-8") as f:
                    all_targets = json.load(f)
                for t in all_targets:
                    u = ""
                    if isinstance(t, dict):
                        u = (t.get("username") or "").strip().lower().lstrip("@")
                    elif isinstance(t, str):
                        u = t.strip().lower().lstrip("@")
                    if u:
                        handles.add(u)
            except Exception:
                pass
        return handles

    @staticmethod
    def _tweet_video_views(item: dict) -> int:
        try:
            vv = int(item.get("video_views") or 0)
            if vv > 0:
                return vv
            if item.get("videos"):
                return int(item.get("views") or 0)
        except Exception:
            pass
        return 0

    @staticmethod
    def _tweet_shares(item: dict) -> int:
        try:
            return int(item.get("shares") if item.get("shares") is not None else (item.get("retweets") or 0))
        except Exception:
            return 0

    def _parse_graphql_tweet_node(self, node: dict, fallback_author: str = "") -> dict | None:
        """解析单条 Twitter GraphQL Tweet 节点，提取完整正文、作者、7 项互动数据、高清图与 MP4 视频"""
        if not isinstance(node, dict):
            return None
        if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
            node = node["tweet"]
        leg = node.get("legacy")
        if not isinstance(leg, dict):
            return None

        # 如果是转推包装壳，优先解包真正的原推文
        rt_res = (leg.get("retweeted_status_result") or {}).get("result")
        if isinstance(rt_res, dict) and rt_res:
            return self._parse_graphql_tweet_node(rt_res, fallback_author=fallback_author)

        tid = str(leg.get("id_str") or node.get("rest_id") or "").strip()
        if not tid:
            return None

        user_res = ((node.get("core") or {}).get("user_results") or {}).get("result") or {}
        if user_res.get("__typename") == "UserUnavailable":
            return None
        u_core = user_res.get("core") or {}
        u_leg = user_res.get("legacy") or {}
        author = (u_core.get("screen_name") or u_leg.get("screen_name") or fallback_author or "").strip().lstrip("@")
        author_name = (u_core.get("name") or u_leg.get("name") or (f"@{author}" if author else "推特用户")).strip()
        author_avatar = (
            (user_res.get("avatar") or {}).get("image_url")
            or u_leg.get("profile_image_url_https")
            or ""
        ).strip()

        note_text = ""
        try:
            note_text = (
                ((node.get("note_tweet") or {}).get("note_tweet_results") or {})
                .get("result", {})
                .get("text", "")
            )
        except Exception:
            note_text = ""
        full_text = (note_text or leg.get("full_text") or "").strip()

        ext_media = (leg.get("extended_entities") or {}).get("media") or (leg.get("entities") or {}).get("media") or []
        images = []
        videos = []
        explicit_video_views = 0
        for m in ext_media:
            if not isinstance(m, dict):
                continue
            m_type = m.get("type", "")
            media_url = (m.get("media_url_https") or "").strip()
            if m_type in ("video", "animated_gif"):
                try:
                    vv = (
                        (m.get("mediaStats") or {}).get("viewCount")
                        or (m.get("ext_media_stats") or {}).get("viewCount")
                        or (((m.get("media_results") or {}).get("result") or {}).get("mediaStats") or {}).get("viewCount")
                        or 0
                    )
                    if vv:
                        explicit_video_views = max(explicit_video_views, int(vv))
                except Exception:
                    pass
                variants = (m.get("video_info") or {}).get("variants") or []
                mp4_variants = [
                    v for v in variants
                    if isinstance(v, dict) and "mp4" in (v.get("content_type") or "") and v.get("url")
                ]
                mp4_variants.sort(key=lambda v: int(v.get("bitrate") or 0), reverse=True)
                best_src = mp4_variants[0]["url"] if mp4_variants else ""
                videos.append({"src": best_src, "poster": media_url})
            elif m_type == "photo" and media_url:
                clean_img = media_url if "?" in media_url else f"{media_url}?name=medium"
                if clean_img not in images:
                    images.append(clean_img)

        if (images or videos) and full_text:
            full_text = re.sub(r"\s*https://t\.co/[A-Za-z0-9]+$", "", full_text).strip()

        if not full_text and not images and not videos:
            return None

        try:
            views_int = int((node.get("views") or {}).get("count") or 0)
        except Exception:
            views_int = 0
        try:
            likes_int = int(leg.get("favorite_count") or 0)
            replies_int = int(leg.get("reply_count") or 0)
            retweets_int = int(leg.get("retweet_count") or 0)
            quotes_int = int(leg.get("quote_count") or 0)
            bookmarks_int = int(leg.get("bookmark_count") or 0)
        except Exception:
            likes_int = replies_int = retweets_int = quotes_int = bookmarks_int = 0

        video_views_int = explicit_video_views if explicit_video_views > 0 else (views_int if videos else 0)
        raw_time, created_disp = self._parse_twitter_created_at(leg.get("created_at", ""))
        url_author = author or fallback_author or "i/web"

        return {
            "id": f"tweet_{tid}",
            "_raw_id": tid,
            "author": author or fallback_author or "未知作者",
            "author_name": author_name,
            "author_avatar": author_avatar,
            "tweet_url": f"https://x.com/{url_author}/status/{tid}",
            "tweet_text": full_text,
            "likes": likes_int,
            "replies": replies_int,
            "quotes": quotes_int,
            "bookmarks": bookmarks_int,
            "retweets": retweets_int,
            "shares": retweets_int,
            "views": views_int,
            "video_views": video_views_int,
            "images": images,
            "videos": videos,
            "created_at": created_disp,
            "raw_time": raw_time,
            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    def _extract_graphql_tweets_from_payload(self, data, target_dict: dict, fallback_author: str = "", include_quoted: bool = False):
        """递归遍历 GraphQL 响应提取 timeline 推文到 target_dict[raw_tid] (自动跳过内嵌 quoted 干扰)"""
        def _walk(obj):
            if isinstance(obj, dict):
                if "legacy" in obj and isinstance(obj["legacy"], dict) and (
                    "full_text" in obj["legacy"] or "favorite_count" in obj["legacy"] or "retweeted_status_result" in obj["legacy"]
                ):
                    parsed = self._parse_graphql_tweet_node(obj, fallback_author=fallback_author)
                    if parsed:
                        raw_id = parsed.pop("_raw_id", "")
                        if raw_id:
                            prev = target_dict.get(raw_id)
                            if not prev or len(parsed.get("tweet_text", "")) > len(prev.get("tweet_text", "")) or (parsed.get("videos") and not prev.get("videos")):
                                target_dict[raw_id] = parsed
                    if include_quoted and isinstance(obj.get("quoted_status_result"), dict):
                        _walk(obj["quoted_status_result"])
                    return
                for k, v in obj.items():
                    if k == "quoted_status_result" and not include_quoted:
                        continue
                    _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    _walk(item)
        _walk(data)

    def _execute_in_scrape_page(self, fn):
        """复用主工作线程上下文或安全启动无头浏览器执行仿写抓取"""
        if (
            self.is_running
            and threading.current_thread() == getattr(self, "thread", None)
            and hasattr(self, "_active_context")
            and self._active_context
        ):
            temp_page = self._active_context.new_page()
            try:
                fn(temp_page)
                return
            finally:
                temp_page.close()

        with sync_playwright() as p:
            launch_args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
            auth_token = getattr(config, "TWITTER_AUTH_TOKEN", "").strip()
            ct0 = getattr(config, "TWITTER_CT0", "").strip()
            browser = None
            context = None
            close_context_directly = False

            if not auth_token and not self.is_running and os.path.exists(getattr(config, "PROFILE_DIR", "")):
                try:
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=config.PROFILE_DIR,
                        channel=getattr(config, "BROWSER_CHANNEL", "chrome"),
                        headless=True,
                        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                        viewport={"width": 1280, "height": 800},
                        args=launch_args,
                    )
                    close_context_directly = True
                except Exception:
                    context = None

            if context is None:
                for ch in [getattr(config, "BROWSER_CHANNEL", "chrome"), "chrome", "msedge"]:
                    try:
                        browser = p.chromium.launch(channel=ch, headless=True, args=launch_args)
                        break
                    except Exception:
                        continue
                if not browser:
                    browser = p.chromium.launch(headless=True, args=launch_args)

                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                    viewport={"width": 1280, "height": 800},
                )

            if auth_token:
                cookies = [
                    {"name": "auth_token", "value": auth_token, "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True, "sameSite": "None"},
                    {"name": "auth_token", "value": auth_token, "domain": ".twitter.com", "path": "/", "secure": True, "httpOnly": True, "sameSite": "None"},
                ]
                if ct0:
                    cookies.extend([
                        {"name": "ct0", "value": ct0, "domain": ".x.com", "path": "/", "secure": True, "httpOnly": False},
                        {"name": "ct0", "value": ct0, "domain": ".twitter.com", "path": "/", "secure": True, "httpOnly": False},
                    ])
                try:
                    context.add_cookies(cookies)
                except Exception:
                    pass

            page = context.pages[0] if (close_context_directly and context.pages) else context.new_page()
            try:
                fn(page)
            finally:
                if close_context_directly:
                    context.close()
                elif browser:
                    browser.close()

    def get_imitation_tweets(self, author: str = "", sort_by: str = "likes", keyword: str = "", time_range: str = "all", source: str = "all") -> list:
        """获取仿写推文列表，支持按博主、来源(all/monitored/discover)、时间范围(all/24h/7d/30d)、关键词与 7 种排序策略筛选"""
        tweets_file = getattr(config, "IMITATION_TWEETS_FILE", "imitation_tweets.json")
        with self._imitation_io_lock:
            items = []
            if os.path.exists(tweets_file):
                try:
                    with open(tweets_file, "r", encoding="utf-8") as f:
                        items = json.load(f)
                except Exception:
                    items = []

            if not items:
                items = self.get_default_imitation_tweets()
                try:
                    with open(tweets_file, "w", encoding="utf-8") as f:
                        json.dump(items, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass

        monitored_handles = self._get_monitored_handles_set()
        normalized_items = []
        for raw_item in items:
            item = dict(raw_item)
            a_low = (item.get("author") or "").strip().lower().lstrip("@")
            t_low = (item.get("target_username") or "").strip().lower().lstrip("@")
            is_mon = (a_low in monitored_handles) or (t_low in monitored_handles and item.get("source") != "discover")
            item["source"] = "monitored" if is_mon else "discover"
            item.setdefault("quotes", 0)
            item.setdefault("bookmarks", 0)
            if "shares" not in item:
                item["shares"] = item.get("retweets", 0)
            item["video_views"] = self._tweet_video_views(item)
            normalized_items.append(item)

        filtered = normalized_items

        # 1. 来源过滤 (all / monitored / discover)
        src_clean = (source or "all").strip().lower()
        if src_clean == "monitored":
            filtered = [p for p in filtered if p.get("source") == "monitored"]
        elif src_clean == "discover":
            filtered = [p for p in filtered if p.get("source") != "monitored"]

        # 2. 指定博主过滤
        if author and author.strip() and author.lower() != "all":
            clean_author = author.strip().lower().lstrip("@")
            filtered = [
                p for p in filtered
                if p.get("author", "").lower().lstrip("@") == clean_author
                or p.get("target_username", "").lower().lstrip("@") == clean_author
            ]

        # 3. 时间范围过滤 (all / 24h / 7d / 30d)
        tr_clean = (time_range or "all").strip().lower()
        tr_seconds = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}.get(tr_clean, 0)
        if tr_seconds > 0:
            cutoff_ts = time.time() - tr_seconds
            filtered = [p for p in filtered if self._parse_tweet_sort_ts(p) >= cutoff_ts]

        # 4. 关键词过滤
        if keyword and keyword.strip():
            kw = keyword.strip().lower()
            filtered = [
                p for p in filtered
                if kw in p.get("tweet_text", "").lower()
                or kw in p.get("author", "").lower()
                or kw in p.get("author_name", "").lower()
                or kw in p.get("target_username", "").lower()
            ]

        # 5. 多维度排序
        sb = (sort_by or "likes").strip().lower()
        if sb == "likes":
            filtered.sort(key=lambda x: int(x.get("likes") or 0), reverse=True)
        elif sb == "replies":
            filtered.sort(key=lambda x: int(x.get("replies") or 0), reverse=True)
        elif sb == "quotes":
            filtered.sort(key=lambda x: int(x.get("quotes") or 0), reverse=True)
        elif sb == "bookmarks":
            filtered.sort(key=lambda x: int(x.get("bookmarks") or 0), reverse=True)
        elif sb in ("retweets", "shares"):
            filtered.sort(key=self._tweet_shares, reverse=True)
        elif sb == "video_views":
            filtered.sort(key=self._tweet_video_views, reverse=True)
        elif sb == "views":
            filtered.sort(key=lambda x: int(x.get("views") or 0), reverse=True)
        elif sb == "time":
            filtered.sort(key=self._parse_tweet_sort_ts, reverse=True)

        return filtered

    def save_imitation_tweets_detailed(self, new_tweets: list) -> dict:
        """保存新抓取或导入的推文入库，返回新增数、更新数与新增推文 ID 列表"""
        tweets_file = getattr(config, "IMITATION_TWEETS_FILE", "imitation_tweets.json")
        with self._imitation_io_lock:
            current = []
            if os.path.exists(tweets_file):
                try:
                    with open(tweets_file, "r", encoding="utf-8") as f:
                        current = json.load(f)
                except Exception:
                    current = []

            # 如果已有真实推文录入，彻底移除初始占位假数据 (demo 演示数据)
            if new_tweets:
                current = [t for t in current if not str(t.get("id", "")).startswith("tweet_demo_")]

            existing_map = {}
            for cur in current:
                cid = cur.get("id") or cur.get("tweet_url")
                if cid:
                    existing_map[cid] = cur

            added_items = []
            added_ids = []
            updated_count = 0

            # 先按时间从新到旧规范化入库列表
            ordered_new = sorted(new_tweets or [], key=self._parse_tweet_sort_ts, reverse=True)
            for item in ordered_new:
                tid = item.get("id") or item.get("tweet_url")
                if not tid:
                    continue
                if tid not in existing_map:
                    existing_map[tid] = item
                    added_items.append(item)
                    added_ids.append(tid)
                else:
                    cur = existing_map[tid]
                    cur["likes"] = max(int(cur.get("likes") or 0), int(item.get("likes") or 0))
                    cur["replies"] = max(int(cur.get("replies") or 0), int(item.get("replies") or 0))
                    cur["views"] = max(int(cur.get("views") or 0), int(item.get("views") or 0))
                    cur["retweets"] = max(int(cur.get("retweets") or 0), int(item.get("retweets") or 0))
                    cur["quotes"] = max(int(cur.get("quotes") or 0), int(item.get("quotes") or 0))
                    cur["bookmarks"] = max(int(cur.get("bookmarks") or 0), int(item.get("bookmarks") or 0))
                    cur["shares"] = max(int(cur.get("shares") or cur.get("retweets") or 0), int(item.get("shares") or item.get("retweets") or 0))
                    new_vv = self._tweet_video_views(item)
                    if new_vv > 0:
                        cur["video_views"] = max(int(cur.get("video_views") or 0), new_vv)
                    if not cur.get("raw_time") and item.get("raw_time"):
                        cur["raw_time"] = item["raw_time"]
                    if item.get("created_at"):
                        cur["created_at"] = item["created_at"]
                    if item.get("author_avatar"):
                        cur["author_avatar"] = item["author_avatar"]
                    if item.get("author_name"):
                        cur["author_name"] = item["author_name"]
                    if not cur.get("images") and item.get("images"):
                        cur["images"] = item["images"]
                    # 如果新抓取到真实 HTTP MP4 流，升级旧的 blob: 或空视频字段
                    new_videos = item.get("videos") or []
                    cur_videos = cur.get("videos") or []
                    if new_videos:
                        cur_has_real_mp4 = any((v.get("src") or "").startswith("http") for v in cur_videos if isinstance(v, dict))
                        new_has_real_mp4 = any((v.get("src") or "").startswith("http") for v in new_videos if isinstance(v, dict))
                        if not cur_videos or (new_has_real_mp4 and not cur_has_real_mp4):
                            cur["videos"] = new_videos
                    if not cur.get("target_username") and item.get("target_username"):
                        cur["target_username"] = item["target_username"]
                    if item.get("source") and (not cur.get("source") or item.get("source") == "monitored"):
                        cur["source"] = item["source"]
                    updated_count += 1

            # 最新新增推文放在最前面
            if added_items:
                current = added_items + current

            with open(tweets_file, "w", encoding="utf-8") as f:
                json.dump(current, f, ensure_ascii=False, indent=2)

            return {
                "added_count": len(added_items),
                "updated_count": updated_count,
                "added_ids": added_ids,
            }

    def save_imitation_tweets(self, new_tweets: list) -> int:
        """保存新抓取或导入的推文入库 (自动清除占位假数据并去重)"""
        res = self.save_imitation_tweets_detailed(new_tweets)
        return res["added_count"]

    def delete_imitation_tweet(self, tweet_id: str) -> bool:
        """删除单条仿写推文"""
        tweets_file = getattr(config, "IMITATION_TWEETS_FILE", "imitation_tweets.json")
        with self._imitation_io_lock:
            if not os.path.exists(tweets_file):
                return False
            try:
                with open(tweets_file, "r", encoding="utf-8") as f:
                    items = json.load(f)
                clean_id = str(tweet_id).strip()
                filtered = [t for t in items if str(t.get("id", "")) != clean_id and str(t.get("tweet_url", "")) != clean_id]
                with open(tweets_file, "w", encoding="utf-8") as f:
                    json.dump(filtered, f, ensure_ascii=False, indent=2)
                return True
            except Exception:
                return False

    def fetch_imitation_tweets_from_user_detailed(self, username: str, max_count: int = 10, time_range: str = "all") -> dict:
        """在浏览器中打开博主主页，结合 GraphQL 拦截与 DOM 抓取推文（含赞/评/引用/书签/分享/视播），支持时间范围筛选"""
        clean_user = username.strip().lstrip("@")
        if not clean_user:
            return {"scraped_count": 0, "added_count": 0, "updated_count": 0, "added_ids": [], "error": "无效用户名"}

        tr_clean = (time_range or "all").strip().lower()
        tr_seconds = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}.get(tr_clean, 0)
        since_ts = int(time.time()) - tr_seconds if tr_seconds > 0 else 0

        target_url = f"https://x.com/{clean_user}"
        self.log(f"🎨 正在从 Twitter 抓取 @{clean_user} 的推文素材与完整互动数据 (范围: {tr_clean})...", "info")
        dom_by_id = {}
        gql_by_id = {}
        scrape_error = ""

        def _extract_articles_from_page(page):
            nonlocal scrape_error
            cur_url = page.url or ""
            if "login" in cur_url or "onboarding" in cur_url or "i/flow" in cur_url:
                scrape_error = "Twitter 登录态已失效或触发登录墙，请在右上角重新配置 Cookie"
                self.log(f"⚠️ 抓取 @{clean_user} 时跳转到登录页 ({cur_url})，请检查 Twitter 授权状态", "warning")
                return False

            articles = page.locator("article").all()
            for art in articles:
                try:
                    try:
                        art_head = art.inner_text(timeout=1500)
                        if "Promoted" in art_head.splitlines()[:2] or "广告" in art_head.splitlines()[:2]:
                            continue
                    except Exception:
                        pass

                    status_link = art.locator("a[href*='/status/']").first
                    if not status_link.count():
                        continue
                    href = status_link.get_attribute("href") or ""
                    if "/status/" not in href:
                        continue

                    tweet_id = href.split("/status/")[1].split("?")[0].split("/")[0]
                    if not tweet_id or tweet_id in dom_by_id:
                        continue

                    full_tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                    href_author = ""
                    m_author = re.match(r"^(?:https?://[^/]+)?/([^/]+)/status/", href)
                    if m_author and m_author.group(1).lower() not in ("i", "web"):
                        href_author = m_author.group(1).strip()

                    is_pinned = False
                    try:
                        sc_loc = art.locator("span[data-testid='socialContext'], div[data-testid='socialContext']").first
                        if sc_loc.count():
                            sc_txt = sc_loc.inner_text().strip()
                            if "置顶" in sc_txt or "Pinned" in sc_txt:
                                is_pinned = True
                    except Exception:
                        pass

                    text_el = art.locator("div[data-testid='tweetText']").first
                    tweet_text = text_el.inner_text().strip() if text_el.count() else ""

                    metrics = self.extract_tweet_metrics(art)
                    media = self.extract_tweet_media(art)

                    author_name = ""
                    author_avatar = ""
                    user_name_el = art.locator("div[data-testid='User-Name']").first
                    if user_name_el.count():
                        author_name = user_name_el.inner_text().split("\n")[0].strip()
                    avatar_el = art.locator("div[data-testid*='UserAvatar'] img").first
                    if avatar_el.count():
                        author_avatar = avatar_el.get_attribute("src") or ""

                    time_el = art.locator("time").first
                    time_text = time_el.inner_text().strip() if time_el.count() else "刚刚"
                    raw_time = time_el.get_attribute("datetime") if time_el.count() else ""

                    if tweet_text or media.get("has_media"):
                        dom_by_id[tweet_id] = {
                            "id": f"tweet_{tweet_id}",
                            "author": href_author or clean_user,
                            "author_name": author_name or f"@{href_author or clean_user}",
                            "author_avatar": author_avatar,
                            "tweet_url": full_tweet_url,
                            "tweet_text": tweet_text,
                            "likes": metrics.get("likes", 0),
                            "replies": metrics.get("replies", 0),
                            "views": metrics.get("views", 0),
                            "retweets": metrics.get("retweets", 0),
                            "shares": metrics.get("retweets", 0),
                            "images": media.get("images", []),
                            "videos": media.get("videos", []),
                            "created_at": time_text,
                            "raw_time": raw_time,
                            "target_username": clean_user,
                            "source": "monitored",
                            "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                            "_is_pinned": is_pinned,
                        }
                except Exception:
                    continue
            return True

        def _do_scrape(page):
            nonlocal scrape_error
            def on_response(resp):
                u = resp.url
                if "/graphql/" in u and any(k in u for k in ("UserTweets", "UserOriginalsTimeline", "UserMedia", "SearchTimeline")):
                    try:
                        if "json" in (resp.headers.get("content-type") or "").lower():
                            self._extract_graphql_tweets_from_payload(resp.json(), gql_by_id, fallback_author=clean_user)
                    except Exception:
                        pass

            page.on("response", on_response)
            try:
                page.goto(target_url, timeout=35000)
                page.wait_for_load_state("domcontentloaded")
                try:
                    page.wait_for_selector("article", timeout=15000)
                except Exception:
                    pass
                time.sleep(1.5)

                if not _extract_articles_from_page(page):
                    return

                for _ in range(3):
                    non_pinned_cnt = sum(1 for v in dom_by_id.values() if not v.get("_is_pinned"))
                    if max(non_pinned_cnt, len(gql_by_id)) >= max_count + 4:
                        break
                    try:
                        page.mouse.wheel(0, 800)
                        time.sleep(1.0)
                        if not _extract_articles_from_page(page):
                            break
                    except Exception:
                        break

                # 若选择 7d / 30d 或 24h 首屏覆盖不足，补充用高质量 Top Search 拉取该博主周期内高互动推文
                if since_ts > 0 and (tr_clean in ("7d", "30d") or len(gql_by_id) < max_count):
                    q = f"from:{clean_user} since_time:{since_ts} -filter:replies"
                    s_url = f"https://x.com/search?q={urllib.parse.quote(q)}&src=typed_query&f=top"
                    try:
                        page.goto(s_url, timeout=30000)
                        page.wait_for_load_state("domcontentloaded")
                        try:
                            page.wait_for_selector("article", timeout=10000)
                        except Exception:
                            pass
                        time.sleep(1.5)
                        _extract_articles_from_page(page)
                        page.mouse.wheel(0, 800)
                        time.sleep(1.0)
                    except Exception:
                        pass
            except Exception as e:
                scrape_error = str(e)
                self.log(f"抓取 @{clean_user} 页面异常: {e}", "warning")
            finally:
                try:
                    page.remove_listener("response", on_response)
                except Exception:
                    pass

        try:
            self._execute_in_scrape_page(_do_scrape)
        except Exception as e:
            scrape_error = str(e)
            self.log(f"抓取 @{clean_user} 浏览器初始化异常: {e}", "error")

        # 合并 GraphQL 完整互动数据 (quotes / bookmarks / video_views / MP4) 与 DOM
        merged_by_id = {}
        all_tids = set(dom_by_id.keys()) | set(gql_by_id.keys())
        for tid in all_tids:
            d = dom_by_id.get(tid)
            g = gql_by_id.get(tid)
            if d and g:
                item = dict(g)
                # 保留 DOM 中文机翻原文（除非 GraphQL note_tweet 更完整）
                if d.get("tweet_text") and len(g.get("tweet_text", "")) <= len(d.get("tweet_text", "")) + 50:
                    item["tweet_text"] = d["tweet_text"]
                item["likes"] = max(int(g.get("likes") or 0), int(d.get("likes") or 0))
                item["replies"] = max(int(g.get("replies") or 0), int(d.get("replies") or 0))
                item["views"] = max(int(g.get("views") or 0), int(d.get("views") or 0))
                item["retweets"] = max(int(g.get("retweets") or 0), int(d.get("retweets") or 0))
                item["shares"] = item["retweets"]
                item["quotes"] = int(g.get("quotes") or 0)
                item["bookmarks"] = int(g.get("bookmarks") or 0)
                item["video_views"] = self._tweet_video_views(item)
                if not item.get("videos") and d.get("videos"):
                    item["videos"] = d["videos"]
                    item["video_views"] = self._tweet_video_views(item)
                if not item.get("images") and d.get("images"):
                    item["images"] = d["images"]
                if not item.get("raw_time") and d.get("raw_time"):
                    item["raw_time"] = d["raw_time"]
                item["target_username"] = clean_user
                item["source"] = "monitored"
                item["_is_pinned"] = d.get("_is_pinned", False)
                merged_by_id[tid] = item
            elif g:
                item = dict(g)
                item["target_username"] = clean_user
                item["source"] = "monitored"
                merged_by_id[tid] = item
            elif d:
                merged_by_id[tid] = dict(d)

        all_items = list(merged_by_id.values())
        if since_ts > 0:
            recent_items = [x for x in all_items if self._parse_tweet_sort_ts(x) >= since_ts]
            if recent_items:
                all_items = recent_items

        non_pinned_items = [x for x in all_items if not x.get("_is_pinned")]
        pinned_items = [x for x in all_items if x.get("_is_pinned")]
        non_pinned_items.sort(key=self._parse_tweet_sort_ts, reverse=True)
        pinned_items.sort(key=self._parse_tweet_sort_ts, reverse=True)

        selected = non_pinned_items[:max_count]
        if len(selected) < max_count and pinned_items:
            selected.extend(pinned_items[: max_count - len(selected)])

        for item in selected:
            item.pop("_is_pinned", None)

        scraped_tweets = selected
        if scraped_tweets:
            save_res = self.save_imitation_tweets_detailed(scraped_tweets)
            self.log(
                f"🎉 成功抓取 @{clean_user} 的 {len(scraped_tweets)} 篇推文！(新增 {save_res['added_count']} 篇，更新 {save_res['updated_count']} 篇)",
                "success"
            )

            try:
                if os.path.exists(config.TARGETS_FILE):
                    with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                        t_list = json.load(f)
                    for t in t_list:
                        if t.get("username", "").lower().lstrip("@") == clean_user.lower():
                            t["tweets_count"] = len(self.get_imitation_tweets(author=clean_user))
                            break
                    with open(config.TARGETS_FILE, "w", encoding="utf-8") as f:
                        json.dump(t_list, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

            return {
                "scraped_count": len(scraped_tweets),
                "added_count": save_res["added_count"],
                "updated_count": save_res["updated_count"],
                "added_ids": save_res["added_ids"],
                "error": scrape_error,
            }
        else:
            self.log(f"⚠️ 未能在 @{clean_user} 主页提取到推文，可能页面被限制、未登录或账号无公开推文", "warning")
            return {
                "scraped_count": 0,
                "added_count": 0,
                "updated_count": 0,
                "added_ids": [],
                "error": scrape_error or "页面未提取到公开推文",
            }

    def fetch_imitation_tweets_from_user(self, username: str, max_count: int = 8) -> int:
        """兼容旧调用：在浏览器中打开该博主主页抓取最新推文，返回抓取总数"""
        return self.fetch_imitation_tweets_from_user_detailed(username, max_count=max_count)["scraped_count"]

    def discover_viral_imitation_tweets(self, time_range: str = "7d", sort_by: str = "likes", keyword: str = "", max_count: int = 24) -> dict:
        """从 Twitter 全网（不限于监控博主清单）发现并抓取指定时间窗口与指标维度的真实爆款推文"""
        tr_clean = (time_range or "7d").strip().lower()
        tr_seconds = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}.get(tr_clean, 0)
        since_ts = int(time.time()) - tr_seconds if tr_seconds > 0 else 0
        since_clause = f" since_time:{since_ts}" if since_ts > 0 else ""

        sb = (sort_by or "likes").strip().lower()
        kw = (keyword or "").strip().lstrip("@")

        if not kw:
            if sb == "video_views":
                primary_q = f"filter:native_video min_faves:3000{since_clause} -filter:replies"
                fallback_q = f"filter:native_video min_faves:1000{since_clause} -filter:replies"
            elif sb == "replies":
                primary_q = f"min_replies:300 min_faves:500{since_clause} -filter:replies"
                fallback_q = f"min_replies:100{since_clause} -filter:replies"
            elif sb in ("shares", "retweets", "quotes"):
                primary_q = f"min_retweets:1500{since_clause} -filter:replies"
                fallback_q = f"min_retweets:400{since_clause} -filter:replies"
            else:
                primary_q = f"min_faves:5000{since_clause} -filter:replies"
                fallback_q = f"min_faves:1500{since_clause} -filter:replies"
        else:
            if sb == "video_views":
                primary_q = f"{kw} filter:native_video min_faves:200{since_clause} -filter:replies"
                fallback_q = f"{kw} filter:native_video{since_clause} -filter:replies"
            elif sb == "replies":
                primary_q = f"{kw} min_replies:30{since_clause} -filter:replies"
                fallback_q = f"{kw}{since_clause} -filter:replies"
            elif sb in ("shares", "retweets", "quotes"):
                primary_q = f"{kw} min_retweets:50{since_clause} -filter:replies"
                fallback_q = f"{kw}{since_clause} -filter:replies"
            else:
                primary_q = f"{kw} min_faves:300{since_clause} -filter:replies"
                fallback_q = f"{kw}{since_clause} -filter:replies"

        self.log(f"🌐 正在全网探索爆款推文 (时间: {tr_clean}, 维度: {sb}, 搜索: {primary_q})...", "info")
        gql_by_id = {}
        scrape_error = ""

        def _do_discover(page):
            nonlocal scrape_error
            def on_response(resp):
                u = resp.url
                if "/graphql/" in u and ("SearchTimeline" in u or "HomeTimeline" in u):
                    try:
                        if "json" in (resp.headers.get("content-type") or "").lower():
                            self._extract_graphql_tweets_from_payload(resp.json(), gql_by_id)
                    except Exception:
                        pass

            page.on("response", on_response)
            try:
                def _run_search(query_str, scrolls=3):
                    s_url = f"https://x.com/search?q={urllib.parse.quote(query_str)}&src=typed_query&f=top"
                    page.goto(s_url, timeout=35000)
                    page.wait_for_load_state("domcontentloaded")
                    try:
                        page.wait_for_selector("article", timeout=12000)
                    except Exception:
                        pass
                    time.sleep(2.0)
                    cur_url = page.url or ""
                    if "login" in cur_url or "onboarding" in cur_url or "i/flow" in cur_url:
                        return "Twitter 登录态已失效或触发登录墙，请在右上角重新配置 Cookie"
                    for _ in range(scrolls):
                        if len(gql_by_id) >= max_count + 10:
                            break
                        page.mouse.wheel(0, 900)
                        time.sleep(1.1)
                    return ""

                err = _run_search(primary_q, scrolls=3)
                if err:
                    scrape_error = err
                    return
                if len(gql_by_id) < 6 and fallback_q != primary_q:
                    err2 = _run_search(fallback_q, scrolls=2)
                    if err2:
                        scrape_error = err2
            except Exception as e:
                scrape_error = str(e)
                self.log(f"全网探索爆款页面异常: {e}", "warning")
            finally:
                try:
                    page.remove_listener("response", on_response)
                except Exception:
                    pass

        try:
            self._execute_in_scrape_page(_do_discover)
        except Exception as e:
            scrape_error = str(e)
            self.log(f"全网探索爆款浏览器异常: {e}", "error")

        monitored_handles = self._get_monitored_handles_set()
        candidates = list(gql_by_id.values())
        if since_ts > 0:
            recent = [x for x in candidates if self._parse_tweet_sort_ts(x) >= since_ts]
            if recent:
                candidates = recent

        if sb == "video_views":
            vid_only = [x for x in candidates if x.get("videos")]
            if vid_only:
                candidates = vid_only

        for item in candidates:
            a_low = (item.get("author") or "").strip().lower().lstrip("@")
            item["target_username"] = item.get("author") or "discover"
            item["source"] = "monitored" if a_low in monitored_handles else "discover"

        sort_key_fn = {
            "likes": lambda x: int(x.get("likes") or 0),
            "replies": lambda x: int(x.get("replies") or 0),
            "quotes": lambda x: int(x.get("quotes") or 0),
            "bookmarks": lambda x: int(x.get("bookmarks") or 0),
            "retweets": self._tweet_shares,
            "shares": self._tweet_shares,
            "video_views": self._tweet_video_views,
            "views": lambda x: int(x.get("views") or 0),
            "time": self._parse_tweet_sort_ts,
        }.get(sb, lambda x: int(x.get("likes") or 0))

        # 优先收录非监控列表的全网爆款博主推文，避免被已监控博主占满配额
        non_monitored = [x for x in candidates if x.get("source") != "monitored"]
        monitored_extras = [x for x in candidates if x.get("source") == "monitored"]
        non_monitored.sort(key=sort_key_fn, reverse=True)
        monitored_extras.sort(key=sort_key_fn, reverse=True)

        selected = non_monitored[:max_count]
        if len(selected) < max_count and monitored_extras:
            selected.extend(monitored_extras[: max_count - len(selected)])

        if selected:
            save_res = self.save_imitation_tweets_detailed(selected)
            discover_cnt = sum(1 for x in selected if x.get("source") == "discover")
            self.log(
                f"🔥 全网爆款探索完成：扫描 {len(selected)} 篇（含全网非监控 {discover_cnt} 篇），新增 {save_res['added_count']} 篇，更新 {save_res['updated_count']} 篇！",
                "success",
            )
            return {
                "scraped_count": len(selected),
                "added_count": save_res["added_count"],
                "updated_count": save_res["updated_count"],
                "added_ids": save_res["added_ids"],
                "discover_count": discover_cnt,
                "error": scrape_error,
            }
        else:
            self.log("⚠️ 全网爆款搜索未返回符合条件的推文，可尝试放宽时间范围或更换关键词", "warning")
            return {
                "scraped_count": 0,
                "added_count": 0,
                "updated_count": 0,
                "added_ids": [],
                "discover_count": 0,
                "error": scrape_error or "未找到符合当前筛选条件的全网推文",
            }

    def fetch_imitation_single_tweet(self, tweet_url_or_id: str) -> dict | None:
            """从给定的 Twitter 推文链接或 ID 中精准抓取单篇推文的正文、作者头像、多媒体与互动数据并持久化存入仿写库"""
            clean_url = tweet_url_or_id.strip()
            if not clean_url:
                return None
    
            # 兼容只输入纯数字 ID 或完整链接
            if "/status/" not in clean_url:
                digits = re.findall(r'\d{10,25}', clean_url)
                if digits:
                    clean_url = f"https://x.com/i/web/status/{digits[0]}"
                else:
                    return None
    
            try:
                tweet_id = clean_url.split("/status/")[1].split("?")[0].split("/")[0]
            except Exception:
                tweet_id = f"tweet_{int(time.time()*1000)}"
    
            self.log(f"🎨 正在从 Twitter 精准抓取单篇推文素材 ({clean_url})...", "info")
            scraped_item = None
            gql_single = {}
    
            def _do_scrape_tweet(page):
                nonlocal scraped_item
                def on_resp_single(resp):
                    if "/graphql/" in resp.url and "TweetDetail" in resp.url:
                        try:
                            if "json" in (resp.headers.get("content-type") or "").lower():
                                self._extract_graphql_tweets_from_payload(resp.json(), gql_single)
                        except Exception:
                            pass
                page.on("response", on_resp_single)
                try:
                    page.goto(clean_url, timeout=35000)
                    page.wait_for_load_state("domcontentloaded")
                    try:
                        page.wait_for_selector("article", timeout=12000)
                    except Exception:
                        pass
                    time.sleep(2)
    
                    articles = page.locator("article").all()
                    target_art = None
                    for art in articles:
                        link = art.locator(f"a[href*='{tweet_id}']").first
                        if link.count() > 0 or len(articles) == 1:
                            target_art = art
                            break
                    if not target_art and articles:
                        target_art = articles[0]
    
                    if not target_art:
                        self.log(f"⚠️ 未在页面中定位到推文组件，可能该推文已被删除或设有访问限制", "warning")
                        return
    
                    # 提取作者信息
                    author_username = ""
                    author_name = ""
                    author_avatar = ""
                    user_name_el = target_art.locator("div[data-testid='User-Name']").first
                    if user_name_el.count():
                        lines = [l.strip() for l in user_name_el.inner_text().split("\n") if l.strip()]
                        if lines:
                            author_name = lines[0]
                        for l in lines:
                            if l.startswith("@"):
                                author_username = l.lstrip("@")
                                break
    
                    if not author_username and "/x.com/" in clean_url:
                        parts = clean_url.split("/x.com/")[1].split("/status/")[0].split("/")
                        if parts:
                            author_username = parts[0]
    
                    avatar_el = target_art.locator("div[data-testid*='UserAvatar'] img, div[data-testid='Tweet-User-Avatar'] img").first
                    if avatar_el.count():
                        author_avatar = avatar_el.get_attribute("src") or ""
    
                    # 提取正文
                    text_el = target_art.locator("div[data-testid='tweetText']").first
                    tweet_text = text_el.inner_text().strip() if text_el.count() else ""
    
                    # 提取互动数据与媒体
                    metrics = self.extract_tweet_metrics(target_art)
                    media = self.extract_tweet_media(target_art)
    
                    time_el = target_art.locator("time").first
                    time_text = time_el.inner_text().strip() if time_el.count() else "刚刚"
                    raw_time = time_el.get_attribute("datetime") if time_el.count() else datetime.now().isoformat()
    
                    g_item = gql_single.get(tweet_id) or {}
                    mon_set = self._get_monitored_handles_set()
                    final_author = author_username or g_item.get("author") or "未知作者"
                    final_retweets = max(int(metrics.get("retweets", 0) or 0), int(g_item.get("retweets", 0) or 0))
                    final_views = max(int(metrics.get("views", 0) or 0), int(g_item.get("views", 0) or 0))
                    final_videos = g_item.get("videos") or media.get("videos", [])
                    scraped_item = {
                        "id": f"tweet_{tweet_id}",
                        "author": final_author,
                        "author_name": author_name or g_item.get("author_name") or (f"@{final_author}" if final_author else "推特用户"),
                        "author_avatar": author_avatar or g_item.get("author_avatar", ""),
                        "tweet_url": clean_url,
                        "tweet_text": tweet_text or g_item.get("tweet_text", ""),
                        "likes": max(int(metrics.get("likes", 0) or 0), int(g_item.get("likes", 0) or 0)),
                        "replies": max(int(metrics.get("replies", 0) or 0), int(g_item.get("replies", 0) or 0)),
                        "quotes": int(g_item.get("quotes", 0) or 0),
                        "bookmarks": int(g_item.get("bookmarks", 0) or 0),
                        "views": final_views,
                        "retweets": final_retweets,
                        "shares": final_retweets,
                        "video_views": int(g_item.get("video_views", 0) or 0) or (final_views if final_videos else 0),
                        "images": g_item.get("images") or media.get("images", []),
                        "videos": final_videos,
                        "created_at": time_text or g_item.get("created_at", "刚刚"),
                        "raw_time": raw_time or g_item.get("raw_time", ""),
                        "target_username": final_author or "custom",
                        "source": "monitored" if final_author.lower().lstrip("@") in mon_set else "discover",
                        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M")
                    }
                except Exception as e:
                    self.log(f"抓取单篇推文异常: {e}", "warning")
                finally:
                    try:
                        page.remove_listener("response", on_resp_single)
                    except Exception:
                        pass
    
            # 1. 仅当在机器人工作主线程内时才能复用上下文（规避 Playwright 跨线程 greenlet 异常）
            if (
                self.is_running
                and threading.current_thread() == getattr(self, "thread", None)
                and hasattr(self, "_active_context")
                and self._active_context
            ):
                try:
                    temp_page = self._active_context.new_page()
                    try:
                        _do_scrape_tweet(temp_page)
                    finally:
                        temp_page.close()
                except Exception as e:
                    self.log(f"复用运行上下文抓取单篇失败: {e}", "warning")
    
            # 2. 否则独立启动 Playwright 执行抓取
            if not scraped_item:
                try:
                    with sync_playwright() as p:
                        browser = None
                        launch_args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
                        for ch in [getattr(config, "BROWSER_CHANNEL", "chrome"), "chrome", "msedge"]:
                            try:
                                browser = p.chromium.launch(channel=ch, headless=True, args=launch_args)
                                break
                            except Exception:
                                continue
                        if not browser:
                            browser = p.chromium.launch(headless=True, args=launch_args)
    
                        context = browser.new_context(
                            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                            viewport={"width": 1280, "height": 800}
                        )
    
                        auth_token = getattr(config, "TWITTER_AUTH_TOKEN", "").strip()
                        ct0 = getattr(config, "TWITTER_CT0", "").strip()
                        cookies = []
                        if auth_token:
                            cookies.append({"name": "auth_token", "value": auth_token, "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True})
                        if ct0:
                            cookies.append({"name": "ct0", "value": ct0, "domain": ".x.com", "path": "/", "secure": False, "httpOnly": False})
                        if cookies:
                            context.add_cookies(cookies)
    
                        page = context.new_page()
                        try:
                            _do_scrape_tweet(page)
                        finally:
                            browser.close()
                except Exception as e:
                    self.log(f"独立抓取单篇推文异常: {e}", "error")
    
            if scraped_item:
                self.save_imitation_tweets([scraped_item])
                self.log(f"🎉 成功录入推文素材！(作者: @{scraped_item['author']})", "success")
                return scraped_item
            return None
    
    def get_imitation_drafts(self) -> list:
        """获取已保存的仿写草稿库"""
        drafts_file = getattr(config, "IMITATION_DRAFTS_FILE", "imitation_drafts.json")
        if os.path.exists(drafts_file):
            try:
                with open(drafts_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return []

    def save_imitation_draft(self, draft: dict) -> list:
        """保存一条仿写草稿"""
        drafts = self.get_imitation_drafts()
        draft_id = draft.get("id") or f"draft_{int(time.time()*1000)}"
        draft["id"] = draft_id
        draft["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        if "created_at" not in draft:
            draft["created_at"] = draft["updated_at"]
        
        # 替换或新增
        found = False
        for idx, d in enumerate(drafts):
            if d.get("id") == draft_id:
                drafts[idx] = draft
                found = True
                break
        if not found:
            drafts.insert(0, draft)

        drafts_file = getattr(config, "IMITATION_DRAFTS_FILE", "imitation_drafts.json")
        with open(drafts_file, "w", encoding="utf-8") as f:
            json.dump(drafts, f, ensure_ascii=False, indent=2)
        return drafts

    def delete_imitation_draft(self, draft_id: str) -> list:
        """删除一条仿写草稿"""
        drafts = self.get_imitation_drafts()
        clean_id = str(draft_id).strip()
        drafts = [d for d in drafts if str(d.get("id", "")) != clean_id]
        drafts_file = getattr(config, "IMITATION_DRAFTS_FILE", "imitation_drafts.json")
        with open(drafts_file, "w", encoding="utf-8") as f:
            json.dump(drafts, f, ensure_ascii=False, indent=2)
        return drafts

    def start(self) -> bool:
        with self.lock:
            if self.is_running:
                return False
            self.is_running = True
            self.stop_requested = False
            self.current_action = "正在初始化浏览器..."
            self.thread = threading.Thread(target=self._worker_loop, daemon=True)
            self.thread.start()
            return True

    def stop(self) -> bool:
        with self.lock:
            if not self.is_running:
                return False
            self.stop_requested = True
            self.current_action = "正在停止..."
            self.log("收到停止指令，正在安全关闭当前任务...", "warning")
            return True

# 全局单例
bot_service = BotService()
