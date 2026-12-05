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
import shutil
import random
import threading
import urllib.parse
from typing import Optional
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
        self._history_io_lock = threading.Lock()
        self.is_refreshing_analytics = False
        self.is_checking_health = False
        self._my_handle_cache = getattr(config, "TWITTER_ACCOUNT_HANDLE", "")
        self._is_premium_cache = bool(getattr(config, "TWITTER_IS_PREMIUM", False))
        self._membership_checked_at = 0.0
        self._membership_lock = threading.Lock()
        self._last_auto_analytics_sync = 0.0
        self._last_analytics_sync_at = ""
        self._last_analytics_message = ""
        self._last_analytics_error = ""
        self._login_lock = threading.Lock()
        self._login_cancel_evt = threading.Event()
        self._login_thread = None
        self._active_login_window = None
        self._login_state = {
            "status": "idle",
            "mode": "",
            "message": "",
            "account_handle": "",
            "is_premium": False,
            "updated_at": 0.0,
        }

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
        tmp_path = f"{config.HISTORY_FILE}.{threading.get_ident()}.tmp"
        try:
            parent_dir = os.path.dirname(os.path.abspath(config.HISTORY_FILE))
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, config.HISTORY_FILE)
        except Exception as e:
            self.log(f"保存历史记录失败: {e}", "error")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

    def get_today_count(self) -> int:
        history = self.get_history()
        today = datetime.now().strftime("%Y-%m-%d")
        return history["daily_stats"].get(today, 0)

    def _get_effective_visibility(self, data: dict) -> str:
        if not isinstance(data, dict):
            return "unchecked"
        vis = (data.get("visibility") or "").strip()
        if vis in ("unchecked", "unknown"):
            return vis
        if vis == "folded":
            return "folded"
        if data.get("visibility_verified") is True:
            return vis if vis else "normal"
        last_chk = (data.get("last_checked") or "").strip()
        if not last_chk:
            return "unchecked"
        ts = (data.get("timestamp") or "").strip()
        if ts:
            try:
                t_chk = datetime.fromisoformat(last_chk)
                t_ts = datetime.fromisoformat(ts)
                if abs((t_chk - t_ts).total_seconds()) < 15:
                    return "unchecked"
            except Exception:
                pass
        return vis or "unchecked"

    def _normalize_reply_match_text(self, text: str) -> str:
        if not text:
            return ""
        cleaned = re.sub(r"^(?:@[A-Za-z0-9_]+\s+)+", "", text.strip())
        cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
        return cleaned

    @staticmethod
    def _parse_any_timestamp(val) -> float:
        """兼容 float/int、ISO 8601 字符串与 Twitter created_at 字符串，统一转为 Unix 秒级时间戳"""
        if val is None or val == "":
            return 0.0
        if isinstance(val, (int, float)):
            return float(val) if val > 0 else 0.0
        s = str(val).strip()
        if not s:
            return 0.0
        try:
            norm = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(norm)
            return dt.timestamp()
        except Exception:
            pass
        try:
            dt = parsedate_to_datetime(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return 0.0

    def mark_replied(self, tweet_id: str, author: str, tweet_text: str, reply_text: str, tweet_url: str = ""):
        with self._history_io_lock:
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
                "visibility": "unchecked",
                "visibility_verified": False,
                "last_checked": "",
                "timestamp": datetime.now().isoformat()
            }
            self.save_history(history)

    def is_replied(self, tweet_id: str) -> bool:
        history = self.get_history()
        return tweet_id in history.get("replied_ids", {})

    def delete_history_item(self, tweet_id: str) -> bool:
        """从已回复历史中删除指定的推文记录"""
        with self._history_io_lock:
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
        with self._history_io_lock:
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
        with self._history_io_lock:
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

    def _detect_translation_source(self, inner_text: str) -> str:
        """仅当命中 X 官方翻译提示语（如 '翻译自 英语' / '由 Grok 翻译自 英语' / 'Translated from English'）时返回原语种代码"""
        text = inner_text or ""
        m_trans = re.search(
            r"(?:翻译自|由\s*(?:Grok|Google|Microsoft|X)\s*翻译(?:自)?|Translated\s+from)\s*([^\s\n]+)",
            text,
            re.IGNORECASE,
        )
        if not m_trans:
            return ""
        orig_lang_name = m_trans.group(1).strip()
        lang_map = (
            (["英", "English"], "en"),
            (["葡", "Portuguese"], "pt"),
            (["西", "Spanish"], "es"),
            (["法", "French"], "fr"),
            (["德", "German"], "de"),
            (["日", "Japanese"], "ja"),
            (["韩", "朝", "Korean"], "ko"),
            (["俄", "Russian"], "ru"),
        )
        for keys, code in lang_map:
            if any(k.lower() in orig_lang_name.lower() for k in keys):
                return code
        return ""

    def _prepare_tweet_content(self, tweet) -> tuple[str, str, str, str]:
        """提取推文原文与真实 DOM 语种：若 X 自动显示译文，点击“显示原文”并轮询等待原文加载后再读取"""
        inner_text = tweet.inner_text()
        translated_from = self._detect_translation_source(inner_text)
        text_el = tweet.locator("div[data-testid='tweetText']").first
        before_text = text_el.inner_text().strip() if text_el.count() else ""
        try:
            show_orig_btn = tweet.locator(
                "button[aria-label*='显示原文'], button:has-text('显示原文'), "
                "button:has-text('查看原文'), div[role='button']:has-text('显示原文'), "
                "div[role='button']:has-text('查看原文'), "
                "button[aria-label*='Show original'], button:has-text('Show original')"
            ).first
            if show_orig_btn.count() > 0 and show_orig_btn.is_visible():
                show_orig_btn.scroll_into_view_if_needed()
                show_orig_btn.click()
                for _ in range(10):
                    time.sleep(0.2)
                    cur = text_el.inner_text().strip() if text_el.count() else ""
                    if cur and cur != before_text:
                        break
                inner_text = tweet.inner_text()
        except Exception:
            pass

        text_el = tweet.locator("div[data-testid='tweetText']").first
        tweet_text = text_el.inner_text().strip() if text_el.count() else ""
        dom_lang = text_el.get_attribute("lang") or "" if text_el.count() else ""
        return inner_text, tweet_text, dom_lang, translated_from

    def _get_dominant_non_latin_script(self, tweet_text: str) -> str:
        """检测提取到的实际正文中是否以中文/日文/韩文/俄文文字为主（忽略 URL/@账号/X UI 噪点）"""
        text = re.sub(r"(https?://\S+|@\w+|由\s*\S*\s*翻译.*|翻译推文|转推了|置顶推文|显示新推文|推广)", " ", tweet_text or "")
        kana_count = len(re.findall(r"[\u3040-\u309f\u30a0-\u30ff]", text))
        hangul_count = len(re.findall(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]", text))
        cyrillic_count = len(re.findall(r"[\u0400-\u04ff]", text))
        hanzi_count = len(re.findall(r"[\u4e00-\u9fff]", text))
        ascii_alphas = sum(1 for c in text if c.isascii() and c.isalpha())

        other_scripts = len(re.findall(r"[\u0e00-\u0e7f\u0600-\u06ff\u0900-\u09ff]", text))
        if hangul_count >= 3:
            return "ko"
        if kana_count >= 2 and kana_count >= hanzi_count * 0.25:
            return "ja"
        if cyrillic_count >= 4 and cyrillic_count >= ascii_alphas * 0.4:
            return "ru"
        if other_scripts >= 4:
            return "other"
        # 只要实际正文中包含 >= 4 个汉字且占明显比例（过滤仅提1个中文词的纯英文推文），视为实际中文文本
        if hanzi_count >= 4 and (ascii_alphas == 0 or (hanzi_count * 2.5) >= ascii_alphas):
            return "zh"
        return ""

    def detect_tweet_languages(self, tweet_text: str, dom_lang: str = "", translated_from: str = "") -> set[str]:
        """
        识别推文中包含的目标语种集合，支持以下语种：
        'en' (英语), 'zh' (中文), 'ja' (日语), 'ko' (韩语), 'ru' (俄语), 'es' (西班牙语), 'pt' (葡萄牙语), 'fr' (法语), 'de' (德语)
        结合 Twitter DOM 原生属性与正文字符特征识别；若正文实际仍为汉字主导，绝不因 DOM 标签误判为英语。
        """
        detected = set()
        dominant_script = self._get_dominant_non_latin_script(tweet_text)
        if dominant_script:
            detected.add(dominant_script)

        # 0. 参考 Twitter 原生机翻来源（仅在正文未被固定为非目标译文时作为辅助参考）
        if translated_from:
            detected.add(translated_from.strip().lower())

        # 参考 Twitter 原生 DOM lang 属性（当提取正文实际为汉字主导时不采信 dom_lang='en' 的误标）
        dom_lang = (dom_lang or "").strip().lower()
        if dom_lang:
            if dom_lang.startswith("en") and dominant_script not in ("zh", "other"):
                detected.add("en")
            elif dom_lang.startswith("zh") and not translated_from:
                detected.add("zh")
            elif dom_lang.startswith("ja"):
                detected.add("ja")
            elif dom_lang.startswith("ko"):
                detected.add("ko")
            elif dom_lang.startswith("ru"):
                detected.add("ru")
            elif dom_lang.startswith("es") and dominant_script not in ("zh", "other"):
                detected.add("es")
            elif dom_lang.startswith("pt") and dominant_script not in ("zh", "other"):
                detected.add("pt")
            elif dom_lang.startswith("fr") and dominant_script not in ("zh", "other"):
                detected.add("fr")
            elif dom_lang.startswith("de") and dominant_script not in ("zh", "other"):
                detected.add("de")

        text = re.sub(r"(https?://\S+|@\w+)", " ", (tweet_text or "").strip())
        if not text:
            return detected

        # 1. 韩语 (Hangul)
        if re.search(r'[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]', text):
            detected.add('ko')

        # 2. 日语 (Hiragana / Katakana)
        has_kana = bool(re.search(r'[\u3040-\u309f\u30a0-\u30ff]', text))
        if has_kana:
            detected.add('ja')

        # 3. 俄语 (Cyrillic)
        if re.search(r'[\u0400-\u04ff]', text):
            detected.add('ru')

        # 4. 中文 (CJK Ideographs) - 过滤 Twitter 页面中文噪声词
        clean_text_for_zh = re.sub(r'(由\s*[^\s]*\s*翻译.*|翻译推文|转推了|置顶推文|显示新推文|推广)', '', text)
        hanzi_chars = re.findall(r'[\u4e00-\u9fff]', clean_text_for_zh)
        hanzi_count = len(hanzi_chars)
        if hanzi_count >= 2 and not has_kana:
            detected.add('zh')
        elif hanzi_count >= 2 and has_kana:
            kana_count = len(re.findall(r'[\u3040-\u309f\u30a0-\u30ff]', clean_text_for_zh))
            if hanzi_count > kana_count * 2:
                detected.add('zh')

        # 5. 西班牙语 (特有符号与高频虚词)
        es_special = bool(re.search(r'[ñáéíóúü¡¿]', text, re.IGNORECASE))
        es_words = bool(re.search(r'\b(el|la|los|las|un|una|unos|unas|en|que|es|por|para|con|del|al|se|su|sus|pero|como|este|esta|estos|estas|fue|son|muy|más|mas)\b', text, re.IGNORECASE))
        if es_special or es_words:
            detected.add('es')

        # 5.5 葡萄牙语 (特有鼻音元音、ç与常见葡语高频词)
        pt_special = bool(re.search(r'[ãõçêô]', text, re.IGNORECASE))
        pt_words = bool(re.search(r'\b(você|voce|não|nao|para|com|por|uma|um|mais|muito|tudo|isso|este|esta|esse|essa|pelo|pela|dos|das|que|está|são|sao|quem|onde|quando|também|tambem)\b', text, re.IGNORECASE))
        if pt_special or pt_words:
            detected.add('pt')

        # 5.6 法语 (特有变音符号与高频法语词)
        fr_special = bool(re.search(r'[àâæçéèêëîïôœùûüÿ]', text, re.IGNORECASE))
        fr_word_hits = len(re.findall(r"\b(les|des|une|dans|pour|avec|sur|pas|plus|mais|nous|vous|sont|qui|que|cette|chez|très|bien|aussi|fait|tout|est|c'est|j'ai|qu'il)\b", text, re.IGNORECASE))
        fr_strong = fr_special or fr_word_hits >= 2
        if fr_strong:
            detected.add('fr')

        # 5.7 德语 (特有变元音/ß与高频德语词)
        de_special = bool(re.search(r'[äöüß]', text, re.IGNORECASE))
        de_word_hits = len(re.findall(r'\b(der|die|das|und|ist|ein|eine|einer|nicht|mit|für|auf|von|zu|den|dem|des|wir|ihr|sie|sind|auch|aber|schon|oder|über|wie|noch|dass|wenn|hier)\b', text, re.IGNORECASE))
        de_strong = de_special or de_word_hits >= 2
        if de_strong:
            detected.add('de')

        # 6. 英语 (ASCII 字母与常见英语单词；若命中法/德/西/葡特征且无英语虚词，不误判为英语)
        ascii_alphas = sum(1 for c in text if c.isascii() and c.isalpha())
        total_alphas = sum(1 for c in text if c.isalpha())
        has_en_words = bool(re.search(r'\b(the|and|is|this|that|with|for|you|are|was|have|from|what|about|not|all|can|will|one|has|just|more|it|they|be|at|by|or|we|an|so|do|if|my)\b', text, re.IGNORECASE))
        has_other_latin = es_special or pt_special or fr_strong or de_strong
        if dominant_script not in ("zh", "other") and total_alphas > 0 and (ascii_alphas / total_alphas) > 0.6:
            if has_en_words or not has_other_latin:
                detected.add('en')

        return detected

    def check_persona_and_niche(self, tweet_text: str, author: str = "", dom_lang: str = "", translated_from: str = "") -> tuple[bool, str]:
        """
        账号人群画像与赛道严格过滤：
        1. 语言检查：严格匹配目标推文语种，且若提取出的实际正文以未勾选的语种（如中文/日语/韩语）为主，即使原帖带外语标签或被自动翻译也严格拦截；
        2. 赛道过滤：严禁在女性美妆护肤、化妆品、卸妆、医美带货等非目标赛道发评。
        """
        lang_names = {
            "zh": "中文", "en": "英语", "ja": "日语",
            "ko": "韩语", "ru": "俄语", "es": "西班牙语", "pt": "葡萄牙语",
            "fr": "法语", "de": "德语",
            "other": "其他小语种(泰/阿/印等)"
        }
        # A. 语言检查（针对目标推文语种过滤，支持多选或 all）
        target_lang_setting = getattr(config, "TARGET_LANGUAGE", "all").strip().lower()
        all_langs = {"zh", "en", "ja", "ko", "ru", "es", "pt", "fr", "de"}
        if target_lang_setting == "all" or not target_lang_setting:
            allowed_langs = set(all_langs)
        else:
            allowed_langs = {x.strip().lower() for x in target_lang_setting.split(",") if x.strip()}

        if "all" not in allowed_langs and allowed_langs != all_langs:
            allowed_desc = "、".join([lang_names.get(l, l) for l in allowed_langs])
            dominant_script = self._get_dominant_non_latin_script(tweet_text)
            if dominant_script and dominant_script not in allowed_langs:
                dom_name = lang_names.get(dominant_script, dominant_script)
                return False, f"推文实际正文为【{dom_name}】（含原帖误标或X自动翻译未还原），不在设定的目标推文语种【{allowed_desc}】中"

            detected_langs = self.detect_tweet_languages(tweet_text, dom_lang=dom_lang, translated_from=translated_from)
            matched = detected_langs.intersection(allowed_langs)
            if not matched:
                detected_desc = "/".join([lang_names.get(l, l) for l in detected_langs]) or "其他小语种"
                return False, f"推文语种识别为【{detected_desc}】，不在设定的目标推文语种【{allowed_desc}】中"

        # B. 女性美妆/护肤品/化妆品赛道过滤（针对用户痛点）
        filter_cosmetics = getattr(config, "FILTER_COSMETICS", True)
        if filter_cosmetics:
            cosmetic_keywords = [
                "化妆品", "护肤", "卸妆", "美妆", "口红", "唇膏", "眼影", "粉底", "遮瑕", "面膜",
                "抗衰老", "美白", "去角质", "洗面奶", "腮红", "睫毛膏", "防晒霜", "眼霜", "水乳",
                "抗老", "肤质", "彩妆", "香水", "美甲", "玻尿酸", "医美", "スキンケア", "コスメ", "メイク",
                "makeup", "skincare", "cosmetics", "lipstick", "concealer", "eyeshadow", "mascara", "sephora", "loreal", "l'oreal"
            ]
            tweet_low = tweet_text.lower()
            for kw in cosmetic_keywords:
                if kw in tweet_low:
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
                inner_text, tweet_text, dom_lang, translated_from = self._prepare_tweet_content(tweet)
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

            seen_in_round = set()
            max_age = getattr(config, "MAX_TWEET_AGE_MINUTES", 20)
            target_lang_setting = getattr(config, "TARGET_LANGUAGE", "all").strip().lower()
            allowed_langs = {x.strip().lower() for x in target_lang_setting.split(",") if x.strip()} if target_lang_setting != "all" else {"zh"}
            has_zh_allowed = ("all" in target_lang_setting) or ("zh" in allowed_langs) or not target_lang_setting

            res, stats = self._process_feed_articles(
                page,
                seen_in_round=seen_in_round,
                source_label="时间线",
                max_scrolls=8,
            )
            if res != 0:
                return res

            skipped_due_to_age = stats.get("skipped_age", 0)
            skipped_due_to_lang = stats.get("skipped_lang", 0)

            # 若本轮未发评，且有多条推文因抢沙发时限被跳过，给出智能优化建议
            if skipped_due_to_age > 0:
                self.log(f"💡 诊断提示：本轮时间线上有 {skipped_due_to_age} 条推文发布时间超过 {max_age} 分钟（Twitter 首页常展示数小时前的旧推荐）。", "info")

            if skipped_due_to_lang > 0 and not has_zh_allowed:
                empty_rounds = getattr(self, "_consecutive_home_empty_rounds", 0)
                if empty_rounds in (0, 2, 5):
                    self.log(f"💡 发现主页含 {skipped_due_to_lang} 条中文推送已被拦截，将立即切换至 X 目标语种热帖区主动搜寻！", "info")

        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
                return -2
            self.log(f"扫描主页时间线异常: {e}", "error")

        self._consecutive_home_empty_rounds += 1
        return 0

    def _process_feed_articles(self, page, seen_in_round: set, source_label: str = "时间线", max_scrolls: int = 8) -> tuple[int, dict]:
        """共享推文流扫描引擎：依次去重、去机翻、语种与画像过滤、动量判定、AI 生成并发送回复"""
        stats = {"skipped_age": 0, "skipped_lang": 0}
        for _scroll_round in range(max_scrolls):
            if self.stop_requested:
                return 0, stats

            tweet_elements = page.locator("article").all()
            if not tweet_elements:
                time.sleep(2)
                continue

            for tweet in tweet_elements:
                if self.stop_requested:
                    return 0, stats

                if self.get_today_count() >= config.DAILY_LIMIT:
                    self.log(f"今日已达成 {config.DAILY_LIMIT} 条上限！", "success")
                    return -1, stats

                status_link = tweet.locator("a[href*='/status/']").first
                if not status_link.count():
                    continue

                href = status_link.get_attribute("href")
                if not href or "/status/" not in href:
                    continue

                parts = href.split("/status/")
                tweet_id = parts[1].split("?")[0].split("/")[0]
                if tweet_id in seen_in_round:
                    continue
                seen_in_round.add(tweet_id)

                if self.is_replied(tweet_id):
                    continue

                # 精确过滤推广广告（避免误伤包含 'Ad' 字母的英文正常单词如 Adobe / Android）
                inner_text_peek = tweet.inner_text()
                if re.search(r"(?m)^\s*(?:Ad|Promoted|Sponsored|推广|广告)\s*$", inner_text_peek):
                    continue

                inner_text, tweet_text, dom_lang, translated_from = self._prepare_tweet_content(tweet)
                if not tweet_text or len(tweet_text) < 5:
                    continue

                author = href.strip("/").split("/status/")[0]

                blocked_kw = self.is_political_or_sensitive(tweet_text, inner_text, author)
                if blocked_kw:
                    self.log(f"{source_label}推文涉及建政/敏感词【{blocked_kw}】，已自动跳过: @{author}", "warning")
                    continue

                matched_persona, persona_reason = self.check_persona_and_niche(
                    tweet_text, author, dom_lang=dom_lang, translated_from=translated_from
                )
                if not matched_persona:
                    if "不在设定的目标推文语种" in persona_reason:
                        stats["skipped_lang"] += 1
                    self.log(f"🎯 人群画像拦截：{persona_reason}，已自动跳过: @{author}", "info")
                    continue

                if getattr(config, "ONLY_VERIFIED_USERS", False):
                    is_verified = tweet.locator("svg[data-testid='icon-verified']").count() > 0
                    if not is_verified:
                        self.log(f"⚪ 博主 @{author} 为非认证普通账号，已自动跳过（开启了仅评大 V 模式）", "info")
                        continue

                metrics = self.extract_tweet_metrics(tweet)
                age_min = self.get_tweet_age_minutes(tweet)
                is_matched, stage_tag, stage_reason = self.check_viral_momentum(metrics, age_min)
                if not is_matched:
                    if stage_tag == "⌛ 超出时限":
                        stats["skipped_age"] += 1
                    self.log(f"{stage_tag}：{stage_reason}，已自动跳过: @{author}", "info")
                    continue

                full_tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                self.record_hot_post(tweet_id, author, tweet_text, full_tweet_url, metrics, replied=False, stage_tag=stage_tag)
                self.log(f"🎯 命中{source_label}潜力热帖 [{stage_tag}] [@{author}]: {tweet_text[:35]}... ({stage_reason})", "success")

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
                    return 1, stats

            try:
                page.mouse.wheel(0, 1100)
                time.sleep(2)
            except Exception:
                pass

        return 0, stats

    _DISCOVERY_TOPIC_POOLS = {
        "en": [
            "(AI OR OpenAI OR Gemini OR Claude OR ChatGPT OR LLM)",
            "(startup OR SaaS OR coding OR software OR developer OR app)",
            "(tech OR Apple OR Nvidia OR Google OR Tesla OR iPhone OR Mac)",
            "(business OR founder OR remote OR career OR work OR product)",
            "(science OR space OR robotics OR gaming OR internet)",
        ],
        "pt": [
            "(IA OR tecnologia OR software OR startup OR dev OR app)",
            "(trabalho OR empresa OR dinheiro OR internet OR Brasil)",
            "(vida OR humor OR carreira OR produto OR dica)",
        ],
        "es": [
            "(IA OR tecnologia OR software OR startup OR app OR codigo)",
            "(trabajo OR dinero OR empresa OR internet OR vida)",
        ],
        "ru": [
            "(ИИ OR нейросеть OR технологии OR стартап OR код)",
            "(работа OR бизнес OR разработка OR интернет)",
        ],
        "ja": [
            "(AI OR 生成AI OR 開発 OR エンジニア OR アプリ OR テクノロジー)",
            "(仕事 OR ガジェット OR スタートアップ OR iPhone OR サービス)",
        ],
        "ko": [
            "(AI OR 개발 OR 스타트업 OR 테크 OR 아이폰 OR 서비스)",
            "(회사 OR 직장 OR 생산성 OR 앱)",
        ],
        "zh": [
            "(AI OR 大模型 OR 程序员 OR 科技 OR 产品 OR 创业)",
            "(职场 OR 互联网 OR 效率 OR 数码)",
        ],
        "fr": [
            "(IA OR technologie OR startup OR logiciel OR dev OR app)",
            "(travail OR entreprise OR argent OR internet OR France OR vie)",
        ],
        "de": [
            "(KI OR Technologie OR Software OR Startup OR Entwickler OR App)",
            "(Arbeit OR Wirtschaft OR Internet OR Leben OR Technik)",
        ],
    }

    def _build_discovery_search_candidates(self) -> list[tuple[str, str, str]]:
        """根据 TARGET_LANGUAGE、REPLY_LANGUAGE、认证/热度阈值构建轮转跨语种 X 搜索计划 [(lang_code, url, desc), ...]"""
        raw_target = getattr(config, "TARGET_LANGUAGE", "all").strip().lower()
        reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").strip().lower()
        supported = ["en", "pt", "es", "fr", "de", "ru", "ja", "ko", "zh"]

        if not raw_target or raw_target == "all":
            enabled = [reply_lang] if reply_lang in self._DISCOVERY_TOPIC_POOLS else ["en", "zh"]
        else:
            enabled = [x.strip().lower() for x in raw_target.split(",") if x.strip().lower() in self._DISCOVERY_TOPIC_POOLS]
            if not enabled:
                enabled = [reply_lang] if reply_lang in self._DISCOVERY_TOPIC_POOLS else ["en"]

        # 若同时选中多个语种，将主回复语种穿插优先排列，兼顾高出评率与多语种覆盖
        weighted_langs = []
        if reply_lang in enabled and len(enabled) > 1:
            for code in [c for c in enabled if c != reply_lang]:
                weighted_langs.extend([reply_lang, code])
        else:
            weighted_langs = list(enabled)

        cursor = getattr(self, "_discovery_cursor", 0)
        self._discovery_cursor = cursor + 1

        only_verified = bool(getattr(config, "ONLY_VERIFIED_USERS", False))
        enable_hot = bool(getattr(config, "ENABLE_HOT_POST_FILTER", True))
        viral_preset = getattr(config, "VIRAL_PRESET", "early").strip().lower()
        min_hot = max(1, int(getattr(config, "MIN_HOT_LIKES", 15)))
        early_min = max(1, int(getattr(config, "VIRAL_EARLY_MIN_LIKES", 2)))

        if not enable_hot:
            base_faves, f_mode = 2, "live"
        elif viral_preset == "mature":
            # 成熟爆款轮流检索 live(偏新鲜>=20赞) 与 top(当日高热>=min_hot)
            if cursor % 2 == 0:
                base_faves, f_mode = min(max(12, min_hot // 2), 35), "live"
            else:
                base_faves, f_mode = min(max(20, min_hot), 50), "top"
        else:
            base_faves, f_mode = min(max(2, early_min), 15), "live"

        candidates = []
        # 每次最多准备 4 条不同语种/话题/热度梯度的备选搜索（首条没出立即秒切下一条，不傻等）
        for offset in range(min(4, max(len(weighted_langs), 2))):
            lang_code = weighted_langs[(cursor + offset) % len(weighted_langs)]
            topics = self._DISCOVERY_TOPIC_POOLS.get(lang_code) or self._DISCOVERY_TOPIC_POOLS["en"]
            topic_expr = topics[(cursor // max(1, len(weighted_langs)) + offset) % len(topics)]
            fave_floor = base_faves if offset < 2 else max(2, min(base_faves // 3, early_min))
            cur_f_mode = f_mode if offset < 2 else "live"

            parts = [topic_expr, f"lang:{lang_code}", f"min_faves:{fave_floor}"]
            if only_verified:
                parts.append("filter:blue_verified")
            parts.append("-filter:replies")
            query = " ".join(parts)
            url = f"https://x.com/search?q={urllib.parse.quote(query)}&src=typed_query&f={cur_f_mode}"
            desc = f"lang:{lang_code} · min_faves:{fave_floor} · {cur_f_mode}"
            candidates.append((lang_code, url, desc))

        return candidates

    def scan_discovery_feed(self, page) -> int:
        """直切 X 对应语种热帖搜索区，主动寻找符合设定的高热外语/目标语种推文进行评论"""
        candidates = self._build_discovery_search_candidates()
        seen_in_round = set()

        try:
            for idx, (lang_code, search_url, desc) in enumerate(candidates):
                if self.stop_requested or getattr(self, "_browser_needs_restart", False):
                    return 0

                self.current_action = f"跨语种雷达搜寻 [{desc}]"
                self.log(f"🚀 直切目标语区搜索 ({idx + 1}/{len(candidates)}): {desc}", "info")

                try:
                    page.goto(search_url, timeout=30000)
                    page.wait_for_load_state("domcontentloaded")
                except Exception as nav_err:
                    self.log(f"搜索页加载波动: {nav_err}", "warning")
                    continue

                if "login" in page.url or "onboarding" in page.url or "i/flow" in page.url:
                    self.log("⚠️ 检测到尚未登录 Twitter！请在控制台点击【🔑 登录 Twitter】授权", "warning")
                    return 0

                try:
                    page.wait_for_selector("article", timeout=10000)
                    time.sleep(1.2)
                except Exception:
                    self.log(f"当前检索条件 [{desc}] 暂无新帖，秒切下一组目标语区...", "info")
                    continue

                res, _stats = self._process_feed_articles(
                    page,
                    seen_in_round=seen_in_round,
                    source_label=f"语区雷达({lang_code})",
                    max_scrolls=4,
                )
                if res != 0:
                    return res

        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
                return -2
            self.log(f"跨语种热帖搜索异常: {e}", "error")

        return 0

    def _extract_replies_from_graphql_payload(self, data, out_by_id: dict, my_handle: str = ""):
        """从 UserRepliesTimeline / UserTweetsAndReplies / TweetDetail GraphQL 载荷中提取回复节点与精确互动指标"""
        my_low = (my_handle or "").strip().lower().lstrip("@")

        def _walk(obj):
            if isinstance(obj, dict):
                node = obj
                is_vis_wrapped = False
                if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
                    is_vis_wrapped = bool(node.get("tweetInterstitial") or node.get("softInterventionPivot"))
                    node = node["tweet"]

                leg = node.get("legacy")
                if isinstance(leg, dict) and ("full_text" in leg or "favorite_count" in leg):
                    if not leg.get("retweeted_status_result"):
                        tid = str(leg.get("id_str") or node.get("rest_id") or "").strip()
                        if tid:
                            user_res = ((node.get("core") or {}).get("user_results") or {}).get("result") or {}
                            u_core = user_res.get("core") or {}
                            u_leg = user_res.get("legacy") or {}
                            author = (u_core.get("screen_name") or u_leg.get("screen_name") or "").strip().lstrip("@")
                            if not my_low or (author and author.lower() == my_low):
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
                                in_reply_to = str(leg.get("in_reply_to_status_id_str") or "").strip()
                                try:
                                    likes = int(leg.get("favorite_count") or 0)
                                    replies_count = int(leg.get("reply_count") or 0)
                                    views = int((node.get("views") or {}).get("count") or 0)
                                except Exception:
                                    likes = replies_count = views = 0
                                created_raw = leg.get("created_at", "")
                                raw_time, _ = self._parse_twitter_created_at(created_raw)
                                raw_ts = self._parse_any_timestamp(raw_time or created_raw)
                                prev = out_by_id.get(tid)
                                if not prev or likes >= prev.get("likes", 0):
                                    out_by_id[tid] = {
                                        "tid": tid,
                                        "author": author,
                                        "in_reply_to_status_id": in_reply_to,
                                        "full_text": full_text,
                                        "likes": likes,
                                        "replies_count": replies_count,
                                        "views": views,
                                        "raw_time": raw_time,
                                        "raw_ts": raw_ts,
                                        "is_spam_wrapped": is_vis_wrapped,
                                    }
                    return

                for k, v in obj.items():
                    if k in ("quoted_status_result", "retweeted_status_result"):
                        continue
                    _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    _walk(item)

        _walk(data)

    def _parse_viewer_payload(self, data: dict) -> tuple:
        """从 Twitter viewerQuery GraphQL 响应提取 (handle, is_premium, valid)"""
        if not isinstance(data, dict):
            return "", False, False
        viewer = (data.get("data") or {}).get("viewer") or {}
        if not isinstance(viewer, dict) or not viewer:
            return "", False, False
        ur = (viewer.get("user_results") or {}).get("result") or {}
        core = ur.get("core") or {}
        legacy = ur.get("legacy") or {}
        handle = (core.get("screen_name") or legacy.get("screen_name") or "").strip().lstrip("@")
        verif = bool((ur.get("verification") or {}).get("is_blue_verified") or ur.get("is_blue_verified"))
        claims = [
            r.get("rest_id")
            for c in (viewer.get("claims") or [])
            if isinstance(c, dict)
            for r in (c.get("resources") or [])
            if isinstance(r, dict)
        ]
        has_prem_claim = any(
            "twitter_blue" in str(x)
            or "subscriptions_feature_" in str(x)
            or "subscriptions_long_video" in str(x)
            or str(x) == "feature/tweet_edit"
            for x in claims
        )
        valid = bool(handle or ur or claims)
        return handle, bool(verif or has_prem_claim), valid

    def _save_account_membership(self, handle: str = "", is_premium: bool | None = None, ct0: str = ""):
        """更新内存与 .env 中的账号 Handle 与会员状态"""
        updates = {}
        clean_handle = (handle or "").strip().lstrip("@")
        if clean_handle:
            self._my_handle_cache = clean_handle
            config.TWITTER_ACCOUNT_HANDLE = clean_handle
            updates["TWITTER_ACCOUNT_HANDLE"] = clean_handle
        if is_premium is not None:
            flag = bool(is_premium)
            self._is_premium_cache = flag
            config.TWITTER_IS_PREMIUM = flag
            updates["TWITTER_IS_PREMIUM"] = "true" if flag else "false"
        if ct0 and ct0.strip():
            config.TWITTER_CT0 = ct0.strip()
            updates["TWITTER_CT0"] = config.TWITTER_CT0
        if updates:
            try:
                config.persist_env_vars(updates)
            except Exception:
                pass
        self._membership_checked_at = time.time()

    def _attach_viewer_listener(self, page):
        """在 Playwright 页面上静默挂载 viewerQuery / UserByScreenName 监听器，自动更新会员状态"""
        if not page or getattr(page, "_membership_listener_attached", False):
            return
        try:
            def _on_resp(resp):
                u = resp.url
                if "viewerQuery" in u and "json" in (resp.headers.get("content-type") or "").lower():
                    try:
                        h, prem, valid = self._parse_viewer_payload(resp.json())
                        if valid:
                            self._save_account_membership(handle=h, is_premium=prem)
                    except Exception:
                        pass
            page.on("response", _on_resp)
            setattr(page, "_membership_listener_attached", True)
        except Exception:
            pass

    def _detect_membership_via_http(self) -> tuple:
        """毫秒级通过 Twitter GraphQL viewerQuery 判断当前账号是否开通 X Premium 会员"""
        import requests as req_lib
        auth_token = (getattr(config, "TWITTER_AUTH_TOKEN", "") or "").strip()
        if not auth_token:
            return False, "", False, "未配置 auth_token"

        ct0 = (getattr(config, "TWITTER_CT0", "") or "").strip()
        bearer = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
        url = "https://api.x.com/graphql/MI3lNBwpRLeVYwc3E9Tltw/viewerQuery"
        params = {"variables": json.dumps({"__relay_internal__pv__appviewerisloggedinprovider": True})}

        configured_proxies = config.get_requests_proxies(url)
        route_list = [configured_proxies] if configured_proxies else [{}, None]

        for route_proxies in route_list:
            sess = req_lib.Session()
            if route_proxies is not None:
                sess.trust_env = False
                sess.proxies = dict(route_proxies)
            else:
                sess.trust_env = True
            sess.cookies.set("auth_token", auth_token, domain=".x.com")
            if ct0:
                sess.cookies.set("ct0", ct0, domain=".x.com")
            headers = {
                "Authorization": f"Bearer {bearer}",
                "x-twitter-auth-type": "OAuth2Session",
                "x-twitter-active-user": "yes",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
            }
            if ct0:
                headers["x-csrf-token"] = ct0
            try:
                resp = sess.get(url, headers=headers, params=params, timeout=12)
                fresh_ct0 = sess.cookies.get("ct0") or ct0
                if resp.status_code == 403 and fresh_ct0 and fresh_ct0 != headers.get("x-csrf-token"):
                    headers["x-csrf-token"] = fresh_ct0
                    resp = sess.get(url, headers=headers, params=params, timeout=12)
                if resp.status_code == 200:
                    h, prem, valid = self._parse_viewer_payload(resp.json())
                    if valid:
                        self._save_account_membership(handle=h, is_premium=prem, ct0=fresh_ct0 if fresh_ct0 != ct0 else "")
                        return True, h, prem, ""
                elif resp.status_code in (401, 403):
                    return False, "", False, "Twitter 凭据已失效或被风控，请重新登录"
            except Exception as err:
                last_err = str(err)
                continue
            finally:
                try:
                    sess.close()
                except Exception:
                    pass
        return False, "", False, "GraphQL 接口未能直接识别"

    def _detect_membership_via_browser(self) -> tuple:
        """无头浏览器兜底：打开 x.com/home 拦截 viewerQuery 或查自己主页认证蓝标"""
        if self.is_running:
            return (
                bool(self._my_handle_cache),
                self._my_handle_cache,
                bool(getattr(config, "TWITTER_IS_PREMIUM", False)),
                "",
            )
        auth_token = (getattr(config, "TWITTER_AUTH_TOKEN", "") or "").strip()
        ct0 = (getattr(config, "TWITTER_CT0", "") or "").strip()
        if not auth_token and not self.has_browser_profile():
            return False, "", False, "尚未登录 Twitter 账号"

        captured = {"valid": False, "handle": "", "is_premium": False}
        try:
            with sync_playwright() as p:
                browser = None
                if auth_token:
                    browser = config.launch_browser_with_fallback(p, headless=True)
                    ctx = browser.new_context(
                        viewport={"width": 1280, "height": 800},
                        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
                    )
                    cookies = [{"name": "auth_token", "value": auth_token, "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True}]
                    if ct0:
                        cookies.append({"name": "ct0", "value": ct0, "domain": ".x.com", "path": "/", "secure": True})
                    ctx.add_cookies(cookies)
                else:
                    ctx = config.launch_persistent_context_with_fallback(
                        p,
                        user_data_dir=config.PROFILE_DIR,
                        headless=True,
                        viewport={"width": 1280, "height": 800},
                    )
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                def _on_resp(resp):
                    u = resp.url
                    if "viewerQuery" in u and "json" in (resp.headers.get("content-type") or "").lower():
                        try:
                            h, prem, valid = self._parse_viewer_payload(resp.json())
                            if valid:
                                captured.update({"valid": True, "handle": h, "is_premium": prem})
                        except Exception:
                            pass

                page.on("response", _on_resp)
                page.goto("https://x.com/home", timeout=30000, wait_until="domcontentloaded")
                for _ in range(25):
                    if captured["valid"]:
                        break
                    page.wait_for_timeout(300)

                handle = captured["handle"] or self._resolve_my_handle(page)
                is_prem = captured["is_premium"]

                if not captured["valid"] and handle:
                    page.goto(f"https://x.com/{handle}", timeout=25000, wait_until="domcontentloaded")
                    try:
                        page.wait_for_selector("div[data-testid='UserName']", timeout=10000)
                    except Exception:
                        pass
                    uname_el = page.locator("div[data-testid='UserName']").first
                    if uname_el.count() > 0:
                        is_prem = uname_el.locator("svg[data-testid='icon-verified']").count() > 0
                        captured["valid"] = True

                captured_auth_token = ""
                captured_ct0 = ""
                if not auth_token and (captured["valid"] or handle):
                    try:
                        for ck in ctx.cookies(["https://x.com", "https://twitter.com"]):
                            cname = ck.get("name", "")
                            cval = (ck.get("value") or "").strip()
                            if cname == "auth_token" and len(cval) >= 20 and not captured_auth_token:
                                captured_auth_token = cval
                            elif cname == "ct0" and cval and not captured_ct0:
                                captured_ct0 = cval
                    except Exception:
                        pass

                try:
                    ctx.close()
                except Exception:
                    pass
                if browser:
                    try:
                        browser.close()
                    except Exception:
                        pass

                if captured["valid"] or handle:
                    if captured_auth_token:
                        config.TWITTER_AUTH_TOKEN = captured_auth_token
                        env_up = {"TWITTER_AUTH_TOKEN": captured_auth_token}
                        if captured_ct0:
                            config.TWITTER_CT0 = captured_ct0
                            env_up["TWITTER_CT0"] = captured_ct0
                        try:
                            config.persist_env_vars(env_up)
                        except Exception:
                            pass
                    self._save_account_membership(handle=handle, is_premium=is_prem, ct0=captured_ct0)
                    return True, handle, is_prem, ""
                return False, "", False, "未能读取当前登录账号主页（请检查凭据或代理连通性）"
        except Exception as err:
            return False, "", False, f"检测异常: {err}"

    def detect_account_membership(self, use_browser_fallback: bool = True, force: bool = False) -> dict:
        """自动判断当前绑定的 Twitter(X) 账号是否为 X Premium 会员（决定是否受 280 字符限制）"""
        with self._membership_lock:
            now = time.time()
            if (
                not force
                and self._membership_checked_at > 0
                and (now - self._membership_checked_at) < 300
                and self._my_handle_cache
            ):
                return {
                    "success": True,
                    "is_premium": bool(getattr(config, "TWITTER_IS_PREMIUM", False)),
                    "account_handle": self._my_handle_cache,
                    "source": "cache",
                }

            ok, handle, is_prem, err = self._detect_membership_via_http()
            source = "api"
            if not ok and use_browser_fallback:
                ok, handle, is_prem, err = self._detect_membership_via_browser()
                source = "browser"

            if ok:
                if is_prem:
                    self.log(f"👑 已自动识别 X Premium 会员账号 @{handle or '当前号'}，已解除 280 字符限制！", "success")
                else:
                    self.log(f"⚪ 已自动识别普通 X 账号 @{handle or '当前号'}，保留 280 字符上限保护。", "info")
                return {
                    "success": True,
                    "is_premium": bool(is_prem),
                    "account_handle": handle,
                    "source": source,
                }

            return {
                "success": False,
                "is_premium": bool(getattr(config, "TWITTER_IS_PREMIUM", False)),
                "account_handle": getattr(config, "TWITTER_ACCOUNT_HANDLE", ""),
                "error": err or "暂时无法识别账号会员状态",
            }

    def _resolve_my_handle(self, page) -> str:
        """从已登录的 Twitter 页面中识别当前账号 Handle"""
        if self._my_handle_cache:
            return self._my_handle_cache
        try:
            cur_url = page.url or ""
            if "x.com" not in cur_url and "twitter.com" not in cur_url:
                page.goto("https://x.com/home", timeout=30000)
                page.wait_for_load_state("domcontentloaded")
            try:
                page.wait_for_selector(
                    "a[data-testid='AppTabBar_Profile_Link'], div[data-testid='SideNav_AccountSwitcher_Button']",
                    timeout=10000,
                )
            except Exception:
                pass

            prof = page.locator("a[data-testid='AppTabBar_Profile_Link']").first
            if prof.count() > 0:
                href = (prof.get_attribute("href") or "").strip("/")
                if href and "/" not in href and href.lower() not in ("home", "explore", "notifications", "messages", "i"):
                    self._my_handle_cache = href
                    return href

            acc = page.locator("div[data-testid='SideNav_AccountSwitcher_Button']").first
            if acc.count() > 0:
                txt = acc.inner_text() or ""
                m = re.search(r"@([A-Za-z0-9_]+)", txt)
                if m:
                    self._my_handle_cache = m.group(1)
                    return self._my_handle_cache
        except Exception as e:
            self.log(f"识别当前账号 Handle 失败: {e}", "warning")
        return ""

    def _sync_analytics_from_my_profile_replies(self, page) -> dict:
        """
        通过访问自己主页的【回复】信息流 (/with_replies) 拦截 UserRepliesTimeline / UserTweetsAndReplies GraphQL，
        一次性批量同步全量已发布评论的真实获赞、二次回复和曝光数据。
        """
        my_handle = self._resolve_my_handle(page)
        if not my_handle:
            return {"matched_ids": set(), "handle": "", "scraped_count": 0, "error": "未能识别当前 Twitter 账号，请检查登录授权状态"}

        history = self.get_history()
        replied_dict = history.get("replied_ids", {})
        if not replied_dict:
            return {"matched_ids": set(), "handle": my_handle, "scraped_count": 0, "error": ""}

        oldest_history_ts = 0.0
        by_reply_tid = {}
        for tid, data in replied_dict.items():
            rtid = (data.get("reply_tweet_id") or "").strip()
            if rtid:
                by_reply_tid[rtid] = tid
            ts_val = self._parse_any_timestamp(data.get("timestamp"))
            if ts_val > 0 and (oldest_history_ts == 0.0 or ts_val < oldest_history_ts):
                oldest_history_ts = ts_val

        gql_replies = {}
        saw_gql = [False]
        latest_batch_max_ts = [0.0]

        def on_response(resp):
            u = resp.url
            if "/graphql/" in u and any(k in u for k in ("UserRepliesTimeline", "UserTweetsAndReplies", "UserTweets")):
                try:
                    if hasattr(page, "is_closed") and page.is_closed():
                        return
                    if "json" in (resp.headers.get("content-type") or "").lower():
                        body = resp.json()
                        saw_gql[0] = True
                        batch = {}
                        self._extract_replies_from_graphql_payload(body, batch, my_handle=my_handle)
                        if batch:
                            gql_replies.update(batch)
                            reply_ts_vals = [
                                self._parse_any_timestamp(v.get("raw_ts") or v.get("raw_time"))
                                for v in batch.values()
                                if v.get("in_reply_to_status_id")
                            ]
                            ts_vals = reply_ts_vals or (
                                [
                                    self._parse_any_timestamp(v.get("raw_ts") or v.get("raw_time"))
                                    for v in batch.values()
                                ]
                                if "Replies" in u
                                else []
                            )
                            ts_vals = [t for t in ts_vals if t > 0]
                            if ts_vals:
                                latest_batch_max_ts[0] = max(ts_vals)
                except Exception:
                    pass

        def _count_matched():
            matched = set()
            for rnode in gql_replies.values():
                pt = rnode.get("in_reply_to_status_id", "")
                if pt and pt in replied_dict:
                    matched.add(pt)
                elif rnode["tid"] in by_reply_tid:
                    matched.add(by_reply_tid[rnode["tid"]])
            return matched

        def _scan_dom_articles():
            my_low = my_handle.lower().lstrip("@")
            try:
                for art in page.locator("article").all():
                    try:
                        status_links = art.locator("a[href*='/status/']").all()
                        rtid = ""
                        for sl in status_links:
                            href = sl.get_attribute("href") or ""
                            m = re.search(rf"/{re.escape(my_low)}/status/(\d+)", href, re.IGNORECASE)
                            if m:
                                rtid = m.group(1)
                                break
                        if not rtid or rtid in gql_replies:
                            continue
                        txt_el = art.locator("div[data-testid='tweetText']").first
                        ftext = txt_el.inner_text().strip() if txt_el.count() > 0 else ""
                        likes = 0
                        replies_c = 0
                        views_c = 0
                        like_loc = art.locator("button[data-testid='like'], button[data-testid='unlike']")
                        if like_loc.count() > 0:
                            likes = parse_twitter_metric(like_loc.first.inner_text() or like_loc.first.get_attribute("aria-label") or "")
                        reply_loc = art.locator("button[data-testid='reply']")
                        if reply_loc.count() > 0:
                            replies_c = parse_twitter_metric(reply_loc.first.inner_text() or reply_loc.first.get_attribute("aria-label") or "")
                        view_loc = art.locator("a[href*='/analytics']")
                        if view_loc.count() > 0:
                            views_c = parse_twitter_metric(view_loc.first.inner_text() or view_loc.first.get_attribute("aria-label") or "")
                        gql_replies[rtid] = {
                            "tid": rtid,
                            "author": my_handle,
                            "in_reply_to_status_id": "",
                            "full_text": ftext,
                            "likes": likes,
                            "replies_count": replies_c,
                            "views": views_c,
                            "raw_time": "",
                            "raw_ts": 0.0,
                            "is_spam_wrapped": False,
                        }
                    except Exception:
                        continue
            except Exception:
                pass

        sync_error = ""
        page.on("response", on_response)
        try:
            profile_url = f"https://x.com/{my_handle}/with_replies"
            self.log(f"🔍 正在访问 @{my_handle} 主页【回复】流批量拉取全量真实互动数据...", "info")
            page.goto(profile_url, timeout=35000)
            page.wait_for_load_state("domcontentloaded")
            try:
                page.wait_for_selector("article", timeout=12000)
            except Exception:
                pass
            time.sleep(2.0)

            cur_url = page.url or ""
            if "login" in cur_url or "onboarding" in cur_url or "i/flow" in cur_url:
                sync_error = "Twitter 登录态已失效或触发登录墙，请重新配置 Cookie"
                self.log(f"⚠️ 拉取 @{my_handle} 互动数据时触发登录墙 ({cur_url})", "warning")
                return {"matched_ids": set(), "handle": my_handle, "scraped_count": 0, "error": sync_error}

            if not saw_gql[0] or not gql_replies:
                _scan_dom_articles()

            stale_rounds = 0
            prev_count = len(gql_replies)
            for _ in range(50):
                if self.stop_requested:
                    break
                if len(_count_matched()) >= len(replied_dict):
                    break
                cur_batch_max = latest_batch_max_ts[0]
                if cur_batch_max == 0.0 and gql_replies:
                    all_ts = [
                        self._parse_any_timestamp(v.get("raw_ts") or v.get("raw_time"))
                        for v in gql_replies.values()
                    ]
                    all_ts = [t for t in all_ts if t > 0]
                    cur_batch_max = min(all_ts) if all_ts else 0.0
                if oldest_history_ts > 0 and cur_batch_max > 0 and cur_batch_max < (oldest_history_ts - 86400):
                    break

                try:
                    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                except Exception:
                    break
                time.sleep(1.8)
                if not saw_gql[0]:
                    _scan_dom_articles()
                cur_count = len(gql_replies)
                if cur_count == prev_count:
                    stale_rounds += 1
                    if stale_rounds == 1:
                        try:
                            page.evaluate("window.scrollBy(0, -300)")
                            time.sleep(0.3)
                            page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                            time.sleep(1.2)
                            cur_count = len(gql_replies)
                        except Exception:
                            pass
                    if cur_count > prev_count:
                        stale_rounds = 0
                        prev_count = cur_count
                        continue
                    if stale_rounds >= 4:
                        break
                else:
                    stale_rounds = 0
                    prev_count = cur_count

            if not gql_replies:
                _scan_dom_articles()
        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
            sync_error = str(e)
            self.log(f"拉取 @{my_handle} 主页回复流异常: {e}", "warning")
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

        matched_ids = set()
        if gql_replies:
            with self._history_io_lock:
                fresh_history = self.get_history()
                fresh_replied = fresh_history.get("replied_ids", {})
                now_iso = datetime.now().isoformat()

                fresh_text_index = {}
                for tid, data in fresh_replied.items():
                    n_rt = self._normalize_reply_match_text(data.get("reply_text", ""))
                    if len(n_rt) >= 10:
                        fresh_text_index.setdefault(n_rt[:22], []).append(tid)

                def _reply_match_score(hist_reply: str, cand_reply: str) -> int:
                    nh = self._normalize_reply_match_text(hist_reply)
                    nc = self._normalize_reply_match_text(cand_reply)
                    if not nh or not nc:
                        return 0
                    if nh == nc:
                        return 3
                    if len(nh) >= 8 and nh[:16] in nc:
                        return 2
                    if len(nc) >= 8 and nc[:16] in nh:
                        return 1
                    return 0

                matched_best = {}
                for rnode in gql_replies.values():
                    target_tid = ""
                    pt = rnode.get("in_reply_to_status_id", "")
                    if pt and pt in fresh_replied:
                        target_tid = pt
                    elif rnode["tid"] in by_reply_tid and by_reply_tid[rnode["tid"]] in fresh_replied:
                        target_tid = by_reply_tid[rnode["tid"]]
                    else:
                        n_gt = self._normalize_reply_match_text(rnode.get("full_text", ""))
                        if len(n_gt) >= 10:
                            cands = fresh_text_index.get(n_gt[:22], [])
                            if len(cands) == 1:
                                target_tid = cands[0]

                    if not target_tid:
                        continue

                    score = _reply_match_score(fresh_replied[target_tid].get("reply_text", ""), rnode.get("full_text", ""))
                    likes_val = int(rnode.get("likes") or 0)
                    prev_best = matched_best.get(target_tid)
                    if prev_best and (score, likes_val) < prev_best:
                        continue
                    matched_best[target_tid] = (score, likes_val)

                    d = fresh_replied[target_tid]
                    d["likes"] = likes_val
                    d["replies_count"] = int(rnode.get("replies_count") or 0)
                    d["views"] = max(int(d.get("views") or 0), int(rnode.get("views") or 0))
                    d["reply_tweet_id"] = rnode["tid"]
                    d["reply_url"] = f"https://x.com/{my_handle}/status/{rnode['tid']}"
                    d["metrics_updated_at"] = now_iso
                    if rnode.get("is_spam_wrapped"):
                        d["visibility"] = "folded"
                        d["visibility_verified"] = True
                        d["last_checked"] = now_iso
                    elif (d["likes"] > 0 or d["replies_count"] > 0) and self._get_effective_visibility(d) in ("unchecked", "unknown"):
                        d["visibility"] = "normal"
                        d["visibility_verified"] = True
                        d["last_checked"] = now_iso
                    matched_ids.add(target_tid)

                if matched_ids:
                    self.save_history(fresh_history)

        return {"matched_ids": matched_ids, "handle": my_handle, "scraped_count": len(gql_replies), "error": sync_error}

    def check_reply_visibility_on_tweet(
        self, page, tweet_url: str, reply_text: str, target_tweet_id: str = "", reply_tweet_id: str = ""
    ) -> dict:
        """
        P0 防坑自检 & P3 互动数据复盘:
        访问已回复的推文页面，结合 TweetDetail GraphQL 与 DOM 检测评论是否被正常公开展示或折叠，
        同时抓取点赞数、二次回复数、浏览量。未定位到评论时不再误报 normal/folded 或把点赞清零。
        """
        res = {
            "found": False,
            "visibility": "unknown",
            "likes": 0,
            "replies_count": 0,
            "views": 0,
            "reply_tweet_id": reply_tweet_id or "",
        }
        if not tweet_url:
            return res

        gql_nodes = {}

        def on_response(resp):
            if "/graphql/" in resp.url and "TweetDetail" in resp.url:
                try:
                    if hasattr(page, "is_closed") and page.is_closed():
                        return
                    if "json" in (resp.headers.get("content-type") or "").lower():
                        self._extract_replies_from_graphql_payload(resp.json(), gql_nodes, my_handle=self._my_handle_cache)
                except Exception:
                    pass

        page.on("response", on_response)
        try:
            page.goto(tweet_url, timeout=30000)
            page.wait_for_load_state("domcontentloaded")
            try:
                page.wait_for_selector("article", timeout=10000)
            except Exception:
                pass
            time.sleep(2.0)

            if not self._my_handle_cache:
                try:
                    prof = page.locator("a[data-testid='AppTabBar_Profile_Link']").first
                    if prof.count() > 0:
                        href = (prof.get_attribute("href") or "").strip("/")
                        if href and "/" not in href and href.lower() not in ("home", "explore", "notifications", "messages", "i"):
                            self._my_handle_cache = href
                except Exception:
                    pass

            my_low = (self._my_handle_cache or "").strip().lower().lstrip("@")
            norm_reply = self._normalize_reply_match_text(reply_text)
            search_prefix = norm_reply[:12] if len(norm_reply) >= 12 else norm_reply
            matched_article = None
            matched_gql = None
            has_spam_warning = False
            is_unavailable_page = False
            spam_indicators = [
                "probable spam",
                "show probable spam",
                "可能存在垃圾内容",
                "查看可能存在的垃圾内容",
                "offensive content",
                "冒犯性内容",
                "show additional replies, including those that may contain offensive content",
                "显示更多回复，包括可能包含冒犯性内容的回复",
            ]
            unavailable_indicators = [
                "hmm...this page doesn’t exist",
                "hmm...this page doesn't exist",
                "this post was deleted",
                "this post is from a suspended account",
                "此帖子已删除",
                "此页面不存在",
            ]

            for step in range(3):
                if step > 0:
                    try:
                        page.evaluate("window.scrollBy(0, 800)")
                    except Exception:
                        pass
                    time.sleep(1.2)

                try:
                    main_loc = page.locator("main").first
                    if main_loc.count() > 0:
                        visible_text = main_loc.inner_text().lower()
                    else:
                        visible_text = page.locator("body").inner_text().lower()
                    if any(ind in visible_text for ind in unavailable_indicators):
                        is_unavailable_page = True
                    if not is_unavailable_page and any(ind in visible_text for ind in spam_indicators):
                        has_spam_warning = True
                except Exception:
                    pass

                for node in gql_nodes.values():
                    node_author = (node.get("author") or "").strip().lower().lstrip("@")
                    if my_low and node_author and node_author != my_low:
                        continue
                    if reply_tweet_id and node["tid"] == reply_tweet_id:
                        matched_gql = node
                        break
                    if target_tweet_id and node.get("in_reply_to_status_id") == target_tweet_id:
                        n_txt = self._normalize_reply_match_text(node.get("full_text", ""))
                        text_hit = False
                        if not norm_reply:
                            text_hit = bool(my_low and node_author == my_low)
                        elif n_txt:
                            text_hit = (
                                (n_txt == norm_reply)
                                or (len(search_prefix) >= 8 and search_prefix in n_txt)
                                or (len(n_txt) >= 8 and n_txt in norm_reply)
                                or (len(norm_reply) < 8 and bool(my_low and node_author == my_low) and norm_reply in n_txt)
                            )
                        if text_hit:
                            matched_gql = node
                            break
                    if search_prefix and len(search_prefix) >= 8 and node["tid"] != target_tweet_id:
                        n_txt = self._normalize_reply_match_text(node.get("full_text", ""))
                        if n_txt and search_prefix in n_txt:
                            matched_gql = node
                            break

                articles = page.locator("article").all()
                for idx, art in enumerate(articles):
                    try:
                        if target_tweet_id and art.locator(f"a[href*='/status/{target_tweet_id}'] time").count() > 0:
                            continue
                        if not target_tweet_id and idx == 0:
                            continue
                        if reply_tweet_id and art.locator(f"a[href*='/status/{reply_tweet_id}']").count() > 0:
                            matched_article = art
                            break
                        if search_prefix:
                            if len(search_prefix) < 6:
                                if not my_low or art.locator(f"a[href='/{my_low}' i]").count() == 0:
                                    continue
                            art_text = self._normalize_reply_match_text(art.inner_text())
                            if art_text and search_prefix in art_text:
                                matched_article = art
                                break
                    except Exception:
                        continue

                if matched_gql or matched_article or is_unavailable_page:
                    break

            if matched_gql or matched_article:
                res["found"] = True
                res["visibility"] = "folded" if (matched_gql and matched_gql.get("is_spam_wrapped")) else "normal"
                g_likes = int(matched_gql.get("likes") or 0) if matched_gql else 0
                g_replies = int(matched_gql.get("replies_count") or 0) if matched_gql else 0
                g_views = int(matched_gql.get("views") or 0) if matched_gql else 0
                if matched_gql and matched_gql.get("tid"):
                    res["reply_tweet_id"] = matched_gql["tid"]

                d_likes = d_replies = d_views = 0
                if matched_article:
                    try:
                        like_loc = matched_article.locator("button[data-testid='like'], button[data-testid='unlike']")
                        if like_loc.count() > 0:
                            txt = like_loc.first.inner_text() or like_loc.first.get_attribute("aria-label") or ""
                            d_likes = parse_twitter_metric(txt)

                        reply_loc = matched_article.locator("button[data-testid='reply']")
                        if reply_loc.count() > 0:
                            txt = reply_loc.first.inner_text() or reply_loc.first.get_attribute("aria-label") or ""
                            d_replies = parse_twitter_metric(txt)

                        view_loc = matched_article.locator("a[href*='/analytics']")
                        if view_loc.count() > 0:
                            txt = view_loc.first.inner_text() or view_loc.first.get_attribute("aria-label") or ""
                            d_views = parse_twitter_metric(txt)
                    except Exception:
                        pass

                res["likes"] = max(g_likes, d_likes)
                res["replies_count"] = max(g_replies, d_replies)
                res["views"] = max(g_views, d_views)
            else:
                res["visibility"] = "folded" if (has_spam_warning and not is_unavailable_page) else "unknown"
        except Exception as e:
            if self._is_browser_closed_error(e):
                self._browser_needs_restart = True
                self.log(f"⚠️ 浏览器连接断开: {e}，即将自动自愈重启", "warning")
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

        return res

    def run_health_check(self, page, limit: int = 5) -> dict:
        """
        P0 批量防坑自检：优先抽检尚未检测或久未检测的已评推文，真实核验公开展示率
        """
        history = self.get_history()
        replied_dict = history.get("replied_ids", {})
        if not replied_dict:
            self.log("[防坑自检] 暂无已发布的评论历史记录，无需自检", "info")
            return {"total": 0, "normal": 0, "health_rate": None}

        if not self._my_handle_cache:
            self._resolve_my_handle(page)

        now_dt = datetime.now()

        def _sort_key(item):
            tid, d = item
            eff_vis = self._get_effective_visibility(d)
            ts = d.get("timestamp", "")
            age_ok = True
            try:
                if ts and (now_dt - datetime.fromisoformat(ts)).total_seconds() < 120:
                    age_ok = False
            except Exception:
                pass
            if eff_vis == "unchecked" and age_ok:
                prio = 0
            elif eff_vis == "unknown" and age_ok:
                prio = 1
            elif eff_vis == "unchecked":
                prio = 2
            else:
                prio = 3
            chk_ts = d.get("last_checked") or ""
            return (prio, chk_ts if prio in (1, 3) else "", tid)

        candidates = [x for x in replied_dict.items() if x[1].get("tweet_url")]
        candidates.sort(key=_sort_key)
        sample = candidates[:limit]
        if not sample:
            self.log("[防坑自检] 历史记录中未包含完整推文 URL，自检跳过", "info")
            return {"total": 0, "normal": 0, "health_rate": None}

        self.log(f"🛡️ 启动 P0 防坑可见度自检，正在核验 {len(sample)} 条已发短评...", "info")
        normal_count = 0
        verified_count = 0
        for tid, data in sample:
            url = data.get("tweet_url")
            author = data.get("author", "博主")
            reply_text = data.get("reply_text", "")
            rtid = data.get("reply_tweet_id", "")
            self.log(f"正在核验推文: @{author} ({url})...", "info")
            chk = self.check_reply_visibility_on_tweet(page, url, reply_text, target_tweet_id=tid, reply_tweet_id=rtid)

            with self._history_io_lock:
                fresh_history = self.get_history()
                d = fresh_history.get("replied_ids", {}).get(tid)
                if d:
                    now_chk = datetime.now().isoformat()
                    if chk["visibility"] in ("normal", "folded"):
                        d["visibility"] = chk["visibility"]
                        d["visibility_verified"] = True
                        d["last_checked"] = now_chk
                    else:
                        if self._get_effective_visibility(d) == "unchecked":
                            d["visibility"] = "unknown"
                        d["last_checked"] = now_chk
                    if chk.get("found"):
                        d["likes"] = max(int(d.get("likes") or 0), chk["likes"])
                        d["replies_count"] = max(int(d.get("replies_count") or 0), chk["replies_count"])
                        d["views"] = max(int(d.get("views") or 0), chk["views"])
                        if chk.get("reply_tweet_id"):
                            d["reply_tweet_id"] = chk["reply_tweet_id"]
                    self.save_history(fresh_history)

            if chk["visibility"] == "normal":
                normal_count += 1
                verified_count += 1
                self.log(f" 自检结果 [@{author}]: 正常公开展示 (获赞: {chk['likes']}, 二次互动: {chk['replies_count']})", "success")
            elif chk["visibility"] == "folded":
                verified_count += 1
                self.log(f"⚠️ 自检预警 [@{author}]: 评论疑似被 Twitter 系统折叠（Probable Spam），建议提高发评间隔与文案多样性！", "warning")
            else:
                self.log(f"ℹ️ 自检结果 [@{author}]: 原推评论区较多或推文不可访问，暂未在前排定位到本条回复（不计入异常）", "info")
            time.sleep(1.5)

        rate = round((normal_count / verified_count) * 100, 1) if verified_count > 0 else None
        if rate is not None:
            self.log(f"🛡️ 防坑自检完成！有效核验 {verified_count}/{len(sample)} 条，正常公开展示率: {rate}%", "success" if rate >= 80 else "warning")
        else:
            self.log(f"🛡️ 防坑自检完成！本次 {len(sample)} 条均在热帖深层评论区暂未定位，建议点击【刷新互动数据】从个人主页同步", "info")
        return {"total": verified_count, "normal": normal_count, "health_rate": rate}

    def refresh_interaction_analytics(self, page, limit: int = 12) -> int:
        """
        P3 效果复盘：先通过自己主页 /with_replies 一次性同步全量真实赞/评/曝光，
        再对未覆盖到的历史记录回访补充拉取。
        """
        history = self.get_history()
        replied_dict = history.get("replied_ids", {})
        if not replied_dict:
            self.log("[效果复盘] 暂无可复盘的评论数据", "info")
            return 0

        self.log("🔄 启动 P3 效果复盘，开始全量同步神评互动数据...", "info")
        self._last_analytics_error = ""
        sync_res = self._sync_analytics_from_my_profile_replies(page)
        matched_ids = sync_res.get("matched_ids", set())
        sync_err = sync_res.get("error", "")
        if sync_err and not matched_ids:
            self._last_analytics_error = sync_err
            self._last_analytics_sync_at = datetime.now().isoformat()
            self._last_analytics_message = ""
            self.log(f"⚠️ 效果复盘中断: {sync_err}", "warning")
            return 0

        if matched_ids:
            self.log(f"✅ 已从个人主页【回复】流批量同步 {len(matched_ids)} 条评论的真实获赞与二次回复数据！", "success")

        fresh_history = self.get_history()
        fresh_replied = fresh_history.get("replied_ids", {})
        now_dt = datetime.now()
        remaining = []
        for tid, data in fresh_replied.items():
            if tid in matched_ids or not data.get("tweet_url"):
                continue
            age_secs = 999999.0
            ts_val = self._parse_any_timestamp(data.get("timestamp"))
            if ts_val > 0:
                age_secs = now_dt.timestamp() - ts_val
            if age_secs < 300:
                continue
            remaining.append((data.get("metrics_updated_at") or "", tid, data))
        remaining.sort(key=lambda x: x[0])

        extra_refreshed = 0
        for _, tid, data in remaining[:limit]:
            url = data.get("tweet_url")
            reply_text = data.get("reply_text", "")
            rtid = data.get("reply_tweet_id", "")
            chk = self.check_reply_visibility_on_tweet(page, url, reply_text, target_tweet_id=tid, reply_tweet_id=rtid)
            with self._history_io_lock:
                cur_h = self.get_history()
                d = cur_h.get("replied_ids", {}).get(tid)
                if d:
                    now_chk = datetime.now().isoformat()
                    d["metrics_updated_at"] = now_chk
                    if chk.get("found"):
                        d["likes"] = chk["likes"]
                        d["replies_count"] = chk["replies_count"]
                        d["views"] = max(int(d.get("views") or 0), chk["views"])
                        d["visibility"] = chk["visibility"]
                        d["visibility_verified"] = True
                        d["last_checked"] = now_chk
                        if chk.get("reply_tweet_id"):
                            d["reply_tweet_id"] = chk["reply_tweet_id"]
                    elif self._get_effective_visibility(d) == "unchecked":
                        d["visibility"] = chk["visibility"]
                        d["last_checked"] = now_chk
                    self.save_history(cur_h)
            if chk.get("found"):
                extra_refreshed += 1
            time.sleep(1.0)

        final_replied = self.get_history().get("replied_ids", {})
        sum_likes = sum(int(v.get("likes") or 0) for v in final_replied.values())
        sum_replies = sum(int(v.get("replies_count") or 0) for v in final_replied.values())
        total_updated = len(matched_ids) + extra_refreshed
        self._last_analytics_sync_at = datetime.now().isoformat()
        self._last_analytics_message = f"已同步 {total_updated}/{len(final_replied)} 条（{sum_likes} 赞 / {sum_replies} 回复）"
        self.log(f"🎉 效果复盘完成！本次同步更新 {total_updated} 条，当前总获赞 {sum_likes} / 网友回复 {sum_replies}", "success")
        return total_updated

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
                    orig_snippet = (txt or "").strip()[:60]
                    cur_reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").lower()
                    if cur_reply_lang != "zh":
                        reply_prompt = (
                            f"My earlier comment: \"{orig_snippet}\"\n"
                            f"User's reply to me: \"{target_text[:140]}\"\n"
                            "Write one short, natural, witty follow-up banter reply matching the configured reply language ONLY. Do not restate what they said, avoid AI clichés, no politics:"
                        )
                    else:
                        reply_prompt = (
                            f"我刚才发的评论是：“{orig_snippet}”。\n"
                            f"网友最新回复我：“{target_text[:100]}”。\n"
                            "请以真实活人博主口吻直接接梗回怼或顺着聊一句（严禁复述网友刚说过的话，严禁“不是…而是…”或“说实话/讲真”开头，不超过35字，严禁建政）："
                        )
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

    def _run_standalone_action(self, action_name: str, action_func, status_attr: str = ""):
        """支持在停止时复用持久化 profile 或 cookie 启动独立无头浏览器执行，并安全维护运行标志"""
        if status_attr and getattr(self, status_attr, False):
            return False
        if status_attr:
            setattr(self, status_attr, True)

        def _exec():
            try:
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
                        self._execute_in_scrape_page(action_func)
                    except Exception as e:
                        self.log(f"{action_name} 临时浏览器执行失败: {e}", "error")
            finally:
                if status_attr:
                    setattr(self, status_attr, False)

        th = threading.Thread(target=_exec, daemon=True)
        th.start()
        return True

    def trigger_health_check(self) -> bool:
        return self._run_standalone_action(
            "防坑自检", lambda p: self.run_health_check(p, limit=12), status_attr="is_checking_health"
        )

    def trigger_refresh_analytics(self) -> bool:
        return self._run_standalone_action(
            "复盘互动数据", lambda p: self.refresh_interaction_analytics(p, limit=12), status_attr="is_refreshing_analytics"
        )

    def get_analytics_overview(self) -> dict:
        """
        P3 汇总神评获赞、二次回复、曝光、账号可见度健康率、同步状态、爆款金榜 Top 5 与引流博主榜
        """
        history = self.get_history()
        replied_dict = history.get("replied_ids", {})

        total_replied = len(replied_dict)
        total_likes = 0
        total_second_replies = 0
        total_views = 0
        max_likes = 0
        normal_count = 0
        folded_count = 0
        metrics_synced_count = 0
        latest_metrics_ts = 0.0
        latest_metrics_iso = ""
        has_stale_unsynced = False
        now_ts = time.time()

        author_likes = {}
        all_items = []

        for tid, data in replied_dict.items():
            l = int(data.get("likes") or 0)
            r = int(data.get("replies_count") or 0)
            v = int(data.get("views") or 0)
            vis = self._get_effective_visibility(data)
            author = data.get("author", "未知")
            m_at = (data.get("metrics_updated_at") or "").strip()

            total_likes += l
            total_second_replies += r
            total_views += v
            if l > max_likes:
                max_likes = l

            if m_at:
                metrics_synced_count += 1
                m_ts = self._parse_any_timestamp(m_at)
                if m_ts > latest_metrics_ts:
                    latest_metrics_ts = m_ts
                    latest_metrics_iso = m_at
            else:
                post_ts = self._parse_any_timestamp(data.get("timestamp"))
                if post_ts == 0.0 or (now_ts - post_ts) > 120:
                    has_stale_unsynced = True

            if vis == "normal":
                normal_count += 1
            elif vis == "folded":
                folded_count += 1

            author_likes[author] = author_likes.get(author, 0) + l

            all_items.append({
                "tweet_id": tid,
                "author": author,
                "tweet_text": data.get("tweet_text", ""),
                "reply_text": data.get("reply_text", ""),
                "tweet_url": data.get("tweet_url", ""),
                "reply_url": data.get("reply_url", ""),
                "likes": l,
                "replies_count": r,
                "views": v,
                "visibility": vis,
                "timestamp": data.get("timestamp", "")
            })

        checked_count = normal_count + folded_count
        top_comments = sorted(all_items, key=lambda x: (x["likes"], x["replies_count"]), reverse=True)[:5]
        top_authors = sorted(author_likes.items(), key=lambda x: x[1], reverse=True)[:5]
        top_authors_list = [{"author": a, "likes": l} for a, l in top_authors]
        health_rate = round((normal_count / checked_count * 100), 1) if checked_count > 0 else None

        last_synced_at = getattr(self, "_last_analytics_sync_at", "") or latest_metrics_iso
        last_sync_ts = max(latest_metrics_ts, self._parse_any_timestamp(last_synced_at))
        needs_sync = bool(total_replied > 0 and (has_stale_unsynced or last_sync_ts == 0.0 or (now_ts - last_sync_ts) > 1800))

        return {
            "total_replied": total_replied,
            "total_likes": total_likes,
            "total_second_replies": total_second_replies,
            "total_views": total_views,
            "max_likes": max_likes,
            "health_rate": health_rate,
            "checked_count": checked_count,
            "normal_count": normal_count,
            "folded_count": folded_count,
            "metrics_synced_count": metrics_synced_count,
            "last_synced_at": last_synced_at,
            "last_sync_message": getattr(self, "_last_analytics_message", ""),
            "last_sync_error": getattr(self, "_last_analytics_error", ""),
            "needs_sync": needs_sync,
            "is_refreshing": self.is_refreshing_analytics,
            "is_checking_health": self.is_checking_health,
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
                    browser_context = config.launch_persistent_context_with_fallback(
                        p,
                        config.PROFILE_DIR,
                        log_fn=self.log,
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
        self._attach_viewer_listener(page)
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
        """清理残留的浏览器锁文件与僵尸进程，防止 ProcessSingleton 冲突"""
        try:
            # 清理可能占用 browser_profile 的孤儿 chrome/msedge/chromium 进程
            cmd = 'Get-CimInstance Win32_Process | Where-Object { ($_.Name -in @("chrome.exe", "msedge.exe", "chromium.exe")) -and ($_.CommandLine -like "*browser_profile*") } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }'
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

                        mode = getattr(config, "COMMENT_MODE", "mixed").strip().lower()
                        replied_in_round = 0

                        target_lang_cfg = getattr(config, "TARGET_LANGUAGE", "all").strip().lower()
                        allowed_set = {x.strip().lower() for x in target_lang_cfg.split(",") if x.strip()} if target_lang_cfg != "all" else {"zh"}
                        has_zh_allowed = ("all" in target_lang_cfg) or ("zh" in allowed_set) or not target_lang_cfg

                        if mode == "discover":
                            # 模式 1: 纯目标语种全网主动搜寻（直切对应语区热帖流，不受主页历史关注束缚）
                            res = self.scan_discovery_feed(page)
                            if res == 1:
                                replied_in_round += 1
                        elif mode == "foryou":
                            # 模式 2: 仅主页推荐流
                            res = self.scan_home_feed(page)
                            if res == 1:
                                replied_in_round += 1
                        elif mode == "targets":
                            # 模式 3: 仅监控列表博主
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
                            # 模式 4 (默认 mixed): 监控博主优先 -> 非中文自动优先直切 X 语区寻帖 / 中文或混合回退跨区寻帖
                            targets = []
                            if os.path.exists(config.TARGETS_FILE):
                                with open(config.TARGETS_FILE, "r", encoding="utf-8") as f:
                                    targets = json.load(f)

                            # 1. 优先扫描监控目标账号 (targets.json)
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

                            # 2. 日常寻帖：若未勾选中文，优先直接切到目标语种搜索区抓取热点，告别主页中文刷屏空等！
                            if not self.stop_requested and not getattr(self, "_browser_needs_restart", False) and self.get_today_count() < config.DAILY_LIMIT:
                                if not has_zh_allowed:
                                    res = self.scan_discovery_feed(page)
                                    if res == 1:
                                        replied_in_round += 1
                                    elif res == 0 and not self.stop_requested and not getattr(self, "_browser_needs_restart", False):
                                        # 兜底顺带巡检一次主页时间线
                                        if getattr(self, "_discovery_cursor", 0) % 3 == 0:
                                            h_res = self.scan_home_feed(page)
                                            if h_res == 1:
                                                replied_in_round += 1
                                else:
                                    res = self.scan_home_feed(page)
                                    if res == 1:
                                        replied_in_round += 1
                                    elif res == 0 and not self.stop_requested and not getattr(self, "_browser_needs_restart", False):
                                        # 主页未命中合适热帖时，当轮立即切换到全网热帖雷达补搜
                                        d_res = self.scan_discovery_feed(page)
                                        if d_res == 1:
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

                        # P3 互动数据自动复盘: 每 30 分钟从个人主页 /with_replies 全量同步赞/评/曝光
                        if not self.stop_requested and not self.is_refreshing_analytics:
                            now_t = time.time()
                            if now_t - getattr(self, "_last_auto_analytics_sync", 0) > 1800:
                                try:
                                    hist_replied = self.get_history().get("replied_ids", {})
                                    if hist_replied:
                                        sync_res = self._sync_analytics_from_my_profile_replies(page)
                                        matched_cnt = len(sync_res.get("matched_ids") or ())
                                        if sync_res.get("error"):
                                            self._last_analytics_error = sync_res["error"]
                                        elif matched_cnt > 0:
                                            self._last_analytics_error = ""
                                            self._last_analytics_sync_at = datetime.now().isoformat()
                                            sum_l = sum(int(v.get("likes") or 0) for v in self.get_history().get("replied_ids", {}).values())
                                            self._last_analytics_message = f"自动同步 {matched_cnt}/{len(hist_replied)} 条（累计 {sum_l} 赞）"
                                            self.log(f"📊 [效果复盘] 已自动同步 {matched_cnt} 条评论互动数据（累计获赞 {sum_l}）", "success")
                                except Exception:
                                    pass
                                self._last_auto_analytics_sync = now_t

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
                            idle_wait = random.randint(25, 45) if mode in ("mixed", "discover") else random.randint(120, 200)
                            self.current_action = f"本轮未扫描到合适推文，等待 {idle_wait}s 切换下一组寻帖"
                            self.log(f"本轮暂未命中符合门槛的新推文，短暂休整 {idle_wait} 秒后立即换区继续搜寻...", "info")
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
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-features=Translate",
                "--disable-translate",
                "--lang=en-US",
            ]
            auth_token = getattr(config, "TWITTER_AUTH_TOKEN", "").strip()
            ct0 = getattr(config, "TWITTER_CT0", "").strip()
            browser = None
            context = None
            close_context_directly = False

            if not auth_token and not self.is_running and os.path.exists(getattr(config, "PROFILE_DIR", "")):
                try:
                    context = config.launch_persistent_context_with_fallback(
                        p,
                        config.PROFILE_DIR,
                        log_fn=self.log,
                        headless=True,
                        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                        viewport={"width": 1280, "height": 800},
                        args=launch_args,
                    )
                    close_context_directly = True
                except Exception:
                    context = None

            if context is None:
                browser = config.launch_browser_with_fallback(p, log_fn=self.log, headless=True, args=launch_args)

                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                    viewport={"width": 1280, "height": 800},
                    locale="en-US",
                )
                try:
                    context.add_init_script("document.documentElement.setAttribute('translate', 'no');")
                except Exception:
                    pass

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

    def get_imitation_tweets(self, author: str = "", sort_by: str = "likes", keyword: str = "", time_range: str = "all", source: str = "all", channel: str = "all") -> list:
        """获取仿写语料列表，支持按来源(all/x_monitored/x_discover/youtube/tiktok/reddit)、二级频道、时间范围、关键词与多维排序筛选"""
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
            raw_plat = (item.get("source_platform") or item.get("source") or "").strip().lower()
            if raw_plat in ("youtube", "tiktok", "reddit"):
                item["source_platform"] = raw_plat
                item["source"] = raw_plat
                ch_cur = (item.get("source_channel") or item.get("target_username") or raw_plat).strip()
                if raw_plat == "tiktok" and ch_cur.startswith("TikTok 热门发现 · "):
                    ch_cur = "TikTok 热门发现"
                item["source_channel"] = ch_cur
                item.setdefault("source_url", item.get("tweet_url") or "")
            else:
                a_low = (item.get("author") or "").strip().lower().lstrip("@")
                t_low = (item.get("target_username") or "").strip().lower().lstrip("@")
                is_mon = (a_low in monitored_handles) or (t_low in monitored_handles and item.get("source") != "discover")
                item["source"] = "monitored" if is_mon else "discover"
                item["source_platform"] = "x_monitored" if is_mon else "x_discover"
                if not is_mon:
                    item["source_channel"] = "X 全网热帖"
                elif not item.get("source_channel"):
                    tgt = (item.get("target_username") or item.get("author") or "").strip().lstrip("@")
                    item["source_channel"] = f"@{tgt}" if tgt else "X 监控账号"
                item.setdefault("source_url", item.get("tweet_url") or "")
            item.setdefault("quotes", 0)
            item.setdefault("bookmarks", 0)
            if "shares" not in item:
                item["shares"] = item.get("retweets", 0)
            item["video_views"] = self._tweet_video_views(item)
            normalized_items.append(item)

        filtered = normalized_items

        # 1. 一级来源过滤 (all / x_monitored / x_discover / youtube / tiktok / reddit)
        src_clean = (source or "all").strip().lower()
        src_alias = {"monitored": "x_monitored", "discover": "x_discover"}.get(src_clean, src_clean)
        if src_alias and src_alias != "all":
            filtered = [p for p in filtered if p.get("source_platform") == src_alias]

        # 1.5 二级频道/版块过滤
        if channel and channel.strip() and channel.strip().lower() != "all":
            ch_low = channel.strip().lower()
            filtered = [p for p in filtered if (p.get("source_channel") or "").strip().lower() == ch_low]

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
                or kw in p.get("title", "").lower()
                or kw in p.get("author", "").lower()
                or kw in p.get("author_name", "").lower()
                or kw in p.get("source_channel", "").lower()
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
                    if item.get("source") and (not cur.get("source") or item.get("source") in ("monitored", "youtube", "tiktok", "reddit")):
                        cur["source"] = item["source"]
                    for meta_k in ("source_platform", "source_channel", "source_url", "author_url", "title", "platform_metrics"):
                        if item.get(meta_k) and (not cur.get(meta_k) or (meta_k == "source_channel" and str(cur.get(meta_k)).startswith("TikTok 热门发现 · "))):
                            cur[meta_k] = item[meta_k]
                    if isinstance(item.get("platform_metrics"), dict) and item["platform_metrics"]:
                        cur["platform_metrics"] = item["platform_metrics"]
                    if item.get("local_videos") and not cur.get("local_videos"):
                        cur["local_videos"] = item["local_videos"]
                    if item.get("local_images") and not cur.get("local_images"):
                        cur["local_images"] = item["local_images"]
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

    def clear_imitation_tweets(self, mode: str = "all", days: int = 7, source: str = "all") -> dict:
        """
        清理或清空仿写语料素材库：
        - mode == "all": 清空全部语料
        - mode == "current_source": 清空指定平台来源 (source="x_monitored" / "x_discover" / "youtube" / "tiktok" / "reddit" 等)
        - mode == "older_than_days": 清理 N 天前的过期陈旧素材（根据 raw_time / saved_at / created_at）
        """
        tweets_file = getattr(config, "IMITATION_TWEETS_FILE", "imitation_tweets.json")
        with self._imitation_io_lock:
            if not os.path.exists(tweets_file):
                return {"deleted_count": 0, "remaining_count": 0}
            try:
                with open(tweets_file, "r", encoding="utf-8") as f:
                    items = json.load(f)
                if not isinstance(items, list):
                    items = []
                initial_count = len(items)
                now_ts = time.time()
                cutoff_ts = now_ts - (max(1, int(days or 7)) * 86400)

                clean_mode = str(mode or "all").strip().lower()
                clean_src = str(source or "all").strip().lower()

                if clean_mode == "all":
                    remaining = []
                elif clean_mode in ("current_source", "source"):
                    if clean_src in ("all", ""):
                        remaining = []
                    else:
                        remaining = []
                        for t in items:
                            sp = (t.get("source_platform") or t.get("source") or "").strip().lower()
                            if clean_src in ("x_monitored", "monitored") and sp in ("x_monitored", "monitored"):
                                continue
                            if clean_src in ("x_discover", "discover") and sp in ("x_discover", "discover"):
                                continue
                            if sp == clean_src:
                                continue
                            remaining.append(t)
                elif clean_mode in ("older_than_days", "older_than", "days"):
                    remaining = []
                    for t in items:
                        t_ts = self._parse_tweet_sort_ts(t)
                        if t_ts > 0 and t_ts < cutoff_ts:
                            continue
                        remaining.append(t)
                else:
                    remaining = items

                deleted_count = initial_count - len(remaining)
                with open(tweets_file, "w", encoding="utf-8") as f:
                    json.dump(remaining, f, ensure_ascii=False, indent=2)

                self.log(f"已清理仿写语料库：已删除 {deleted_count} 条，剩余 {len(remaining)} 条 (模式: {clean_mode})", "info")
                return {
                    "deleted_count": deleted_count,
                    "remaining_count": len(remaining),
                }
            except Exception as e:
                self.log(f"清理语料素材库异常: {e}", "error")
                return {"deleted_count": 0, "remaining_count": len(items) if 'items' in locals() else 0, "error": str(e)}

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

                scroll_rounds = max(4, min(30, int(max_count or 15) // 3 + 4))
                for _ in range(scroll_rounds):
                    non_pinned_cnt = sum(1 for v in dom_by_id.values() if not v.get("_is_pinned"))
                    if max(non_pinned_cnt, len(gql_by_id)) >= max_count + 6:
                        break
                    try:
                        page.mouse.wheel(0, 900)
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
                        for _ in range(max(2, min(15, int(max_count or 15) // 6 + 2))):
                            if max(len(dom_by_id), len(gql_by_id)) >= max_count + 6:
                                break
                            page.mouse.wheel(0, 900)
                            time.sleep(1.0)
                            _extract_articles_from_page(page)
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

                scroll_rounds = max(4, min(30, int(max_count or 24) // 4 + 4))
                err = _run_search(primary_q, scrolls=scroll_rounds)
                if err:
                    scrape_error = err
                    return
                if len(gql_by_id) < max_count and fallback_q != primary_q:
                    err2 = _run_search(fallback_q, scrolls=max(3, scroll_rounds // 2))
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
                    if "/graphql/" in resp.url and any(k in resp.url for k in ("TweetDetail", "TweetResultByRestId")):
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
                        launch_args = ["--disable-blink-features=AutomationControlled", "--no-sandbox"]
                        browser = config.launch_browser_with_fallback(p, log_fn=self.log, headless=True, args=launch_args)
    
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

    def get_imitation_tweet_by_id(self, tweet_id: str) -> Optional[dict]:
        clean_id = str(tweet_id or "").strip()
        if not clean_id:
            return None
        for item in self.get_imitation_tweets():
            if str(item.get("id", "")) == clean_id or str(item.get("tweet_url", "")) == clean_id:
                return item
        return None

    def update_imitation_item_media(self, tweet_id: str, local_videos: list = None, local_images: list = None) -> Optional[dict]:
        """更新语料条目已缓存的本地视频/图片路径并持久化"""
        tweets_file = getattr(config, "IMITATION_TWEETS_FILE", "imitation_tweets.json")
        clean_id = str(tweet_id or "").strip()
        if not clean_id:
            return None
        with self._imitation_io_lock:
            if not os.path.exists(tweets_file):
                return None
            try:
                with open(tweets_file, "r", encoding="utf-8") as f:
                    items = json.load(f)
            except Exception:
                return None
            updated = None
            for cur in items:
                if str(cur.get("id", "")) == clean_id or str(cur.get("tweet_url", "")) == clean_id:
                    if local_videos:
                        cur["local_videos"] = local_videos
                    if local_images:
                        cur["local_images"] = local_images
                    updated = dict(cur)
                    break
            if updated is not None:
                with open(tweets_file, "w", encoding="utf-8") as f:
                    json.dump(items, f, ensure_ascii=False, indent=2)
            return updated

    def fetch_external_corpus(self, platform: str, time_range: str = "7d", max_count: int = 8, source_id: str = "") -> dict:
        """从独立外部平台 (reddit / youtube / tiktok) 抓取语料入库"""
        import corpus_sources
        plat = (platform or "").strip().lower()
        sources = corpus_sources.get_external_sources(platform=plat)
        if source_id:
            sources = [s for s in sources if s.get("id") == source_id]
        if not sources:
            return {"scraped_count": 0, "added_count": 0, "updated_count": 0, "added_ids": [], "error": f"尚未配置 {plat} 采集源"}

        all_items = []
        errors = []
        for s in sources:
            val = s.get("value") or ""
            st = s.get("source_type") or "search"
            min_score = int(s.get("min_score") or 0)
            try:
                if plat == "reddit":
                    res = corpus_sources.fetch_reddit_source(val, source_type=st, time_range=time_range, min_score=min_score, max_count=max_count)
                elif plat == "youtube":
                    res = corpus_sources.fetch_youtube_source(val, source_type=st, time_range=time_range, max_count=max_count)
                elif plat == "tiktok":
                    res = corpus_sources.fetch_tiktok_source(val, source_type=st, max_count=max_count)
                else:
                    res = {"items": [], "error": f"不支持的平台: {plat}"}
                items = res.get("items") or []
                if items:
                    all_items.extend(items)
                    corpus_sources.update_external_source_count(s["id"], len(items))
                elif res.get("error"):
                    errors.append(f"{s.get('name', val)}: {res['error']}")
            except Exception as e:
                errors.append(f"{s.get('name', val)}: {e}")

        if all_items:
            save_res = self.save_imitation_tweets_detailed(all_items)
            self.log(f"📡 [{plat.upper()}] 语料采集完成：扫描 {len(all_items)} 条，新增 {save_res['added_count']} 条！", "success")
            return {
                "scraped_count": len(all_items),
                "added_count": save_res["added_count"],
                "updated_count": save_res["updated_count"],
                "added_ids": save_res["added_ids"],
                "error": "; ".join(errors) if errors else "",
            }
        return {
            "scraped_count": 0,
            "added_count": 0,
            "updated_count": 0,
            "added_ids": [],
            "error": "; ".join(errors) if errors else f"未能从 {plat} 提取到符合条件的语料",
        }

    def open_x_composer_with_media(self, text: str, file_paths: list) -> dict:
        """
        打开可视化的 X 发推编辑框，自动填入改写文案并上传本地原视频/原图片，
        窗口保持打开供用户最后一眼确认后点击发布。
        """
        clean_text = (text or "").strip()
        valid_files = [p for p in (file_paths or []) if p and os.path.exists(p)]
        if not clean_text and not valid_files:
            return {"success": False, "error": "文案和媒体文件不能同时为空"}

        ready_evt = threading.Event()
        result_box = {"success": False, "error": "", "message": ""}

        def _composer_worker():
            try:
                with sync_playwright() as p:
                    launch_args = [
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-features=Translate",
                        "--disable-translate",
                    ]
                    auth_token = getattr(config, "TWITTER_AUTH_TOKEN", "").strip()
                    ct0 = getattr(config, "TWITTER_CT0", "").strip()
                    browser = None
                    context = None
                    close_context_directly = False
                    is_cdp = False

                    # 优先检测：是否可接管本地已运行的 Chrome (CDP 调试端口)
                    cdp_candidate = getattr(config, "CDP_URL", "http://127.0.0.1:9222")
                    should_try_cdp = getattr(config, "USE_CDP", False)
                    if not should_try_cdp:
                        try:
                            import urllib.request
                            with urllib.request.urlopen("http://127.0.0.1:9222/json/version", timeout=0.3) as resp:
                                if resp.status == 200:
                                    should_try_cdp = True
                        except Exception:
                            should_try_cdp = False

                    if should_try_cdp:
                        try:
                            self.log(f"发推窗口：正在接管本地已运行的 Chrome ({cdp_candidate})...", "info")
                            cdp_browser = p.chromium.connect_over_cdp(cdp_candidate)
                            context = cdp_browser.contexts[0] if cdp_browser.contexts else cdp_browser.new_context()
                            is_cdp = True
                            self.log("发推窗口：成功接管现有 Chrome，将在新标签页中打开并挂载媒体！", "success")
                        except Exception as cdp_err:
                            self.log(f"发推窗口：接管本地 Chrome 失败 ({cdp_err})，自动使用独立窗口", "warning")
                            context = None

                    # 若未接管 CDP，且后台未运行，优先使用本地持久化 profile 启动
                    if context is None and not auth_token and not self.is_running and os.path.exists(getattr(config, "PROFILE_DIR", "")):
                        try:
                            context = config.launch_persistent_context_with_fallback(
                                p,
                                config.PROFILE_DIR,
                                log_fn=self.log,
                                headless=False,
                                viewport={"width": 1200, "height": 860},
                                args=launch_args,
                            )
                            close_context_directly = True
                        except Exception:
                            context = None

                    if context is None:
                        browser = config.launch_browser_with_fallback(p, log_fn=self.log, headless=False, args=launch_args)
                        context = browser.new_context(viewport={"width": 1200, "height": 860})

                    if auth_token and not is_cdp:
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

                    page = context.new_page() if is_cdp else (context.pages[0] if (close_context_directly and context.pages) else context.new_page())
                    page.goto("https://x.com/compose/post", timeout=35000)
                    page.wait_for_load_state("domcontentloaded")
                    time.sleep(1.5)

                    cur_url = page.url or ""
                    if "login" in cur_url or "i/flow" in cur_url:
                        result_box["error"] = "Twitter 未登录或 Cookie 已失效，请在刚打开的窗口中登录或先在工作台右上角配置 Cookie"
                        ready_evt.set()
                    else:
                        try:
                            textarea = page.locator('[data-testid="tweetTextarea_0"]').first
                            textarea.wait_for(state="visible", timeout=15000)
                            if clean_text:
                                textarea.click()
                                time.sleep(0.3)
                                try:
                                    textarea.fill(clean_text)
                                except Exception:
                                    pass
                                try:
                                    val = textarea.inner_text().strip()
                                    if not val:
                                        page.keyboard.insert_text(clean_text)
                                except Exception:
                                    pass
                                time.sleep(0.4)

                            if valid_files:
                                file_input = page.locator('input[data-testid="fileInput"], input[type="file"]').first
                                file_input.set_input_files(valid_files)
                                time.sleep(2.5)

                            result_box["success"] = True
                            target_desc = "现有 Chrome 浏览器（新标签页）" if is_cdp else "自动化发推窗口"
                            result_box["message"] = (
                                f"已在{target_desc}打开并自动填入文案"
                                + (f" + 上传 {len(valid_files)} 个原媒体文件，请在浏览器中确认后点击 Post！" if valid_files else "！")
                            )
                            ready_evt.set()
                        except Exception as inner_e:
                            result_box["error"] = f"打开发推框并填表失败: {inner_e}"
                            ready_evt.set()

                    if is_cdp:
                        # CDP 模式下是在用户自己的日常 Chrome 中新建标签页，完成填入后直接返回，不阻塞线程也不关闭浏览器
                        return

                    # 保持可视化浏览器开启，直到用户关闭所有标签页
                    while True:
                        try:
                            if not context.pages or all(pg.is_closed() for pg in context.pages):
                                break
                        except Exception:
                            break
                        time.sleep(1.0)

                    try:
                        if close_context_directly:
                            context.close()
                        elif browser:
                            browser.close()
                    except Exception:
                        pass
            except Exception as e:
                result_box["error"] = f"启动 X 发推窗口异常: {e}"
                ready_evt.set()

        t = threading.Thread(target=_composer_worker, daemon=True)
        t.start()
        ready_evt.wait(timeout=45)
        if not ready_evt.is_set():
            return {"success": False, "error": "打开发推窗口超时，请检查代理或浏览器状态"}
        return result_box

    def has_browser_profile(self) -> bool:
        """检查本地 browser_profile 目录是否包含有效的浏览器登录态数据"""
        profile_dir = getattr(config, "PROFILE_DIR", "")
        if not profile_dir or not os.path.isdir(profile_dir):
            return False
        markers = [
            os.path.join(profile_dir, "Default", "Network", "Cookies"),
            os.path.join(profile_dir, "Default", "Cookies"),
            os.path.join(profile_dir, "Default", "Preferences"),
        ]
        return any(os.path.exists(p) for p in markers)

    def apply_login_credentials(self, auth_token: str, ct0: str = ""):
        """线程安全地保存登录凭据并重置旧账号/会员缓存"""
        clean_token = (auth_token or "").strip()
        clean_ct0 = (ct0 or "").strip()
        with self._membership_lock:
            config.TWITTER_AUTH_TOKEN = clean_token
            config.TWITTER_CT0 = clean_ct0
            config.TWITTER_IS_PREMIUM = False
            config.TWITTER_ACCOUNT_HANDLE = ""
            config.persist_env_vars({
                "TWITTER_AUTH_TOKEN": clean_token,
                "TWITTER_CT0": clean_ct0,
                "TWITTER_IS_PREMIUM": "false",
                "TWITTER_ACCOUNT_HANDLE": "",
            })
            self._my_handle_cache = ""
            self._is_premium_cache = False
            self._membership_checked_at = 0.0

    def _set_login_state(
        self,
        status: str,
        message: str = "",
        mode: Optional[str] = None,
        account_handle: str = "",
        is_premium: bool = False,
    ):
        with self._login_lock:
            if mode is not None:
                self._login_state["mode"] = mode
            self._login_state["status"] = status
            self._login_state["message"] = message
            self._login_state["account_handle"] = account_handle
            self._login_state["is_premium"] = bool(is_premium)
            self._login_state["updated_at"] = time.time()

    def _is_webview_available(self) -> bool:
        """检查当前是否运行在已初始化的 PyWebView 桌面窗口环境中"""
        try:
            import webview
            return bool(getattr(webview, "guilib", None) and len(getattr(webview, "windows", [])) > 0)
        except Exception:
            return False

    def get_login_status(self) -> dict:
        with self._login_lock:
            state = dict(self._login_state)
        state["webview_available"] = self._is_webview_available()
        return state

    def cancel_interactive_login(self) -> dict:
        """取消正在进行中的交互式登录会话并关闭登录窗口"""
        self._login_cancel_evt.set()
        win = self._active_login_window
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass
        with self._login_lock:
            cur_status = self._login_state.get("status", "idle")
            if cur_status in ("waiting", "verifying"):
                self._login_state["status"] = "cancelled"
                self._login_state["message"] = "已取消登录"
                self._login_state["updated_at"] = time.time()
        return self.get_login_status()

    def _finish_captured_login(self, auth_token: str, ct0: str, mode_used: str):
        """保存捕获到的 auth_token/ct0 并立即识别账号 Handle 与 X Premium 会员状态"""
        self.apply_login_credentials(auth_token, ct0)
        self._set_login_state(
            "verifying",
            "已获取登录凭据，正在识别账号与 X Premium 会员状态...",
            mode=mode_used,
        )
        mem_res = self.detect_account_membership(use_browser_fallback=True, force=True)
        handle = (mem_res.get("account_handle") or getattr(config, "TWITTER_ACCOUNT_HANDLE", "") or "").strip()
        is_prem = bool(mem_res.get("is_premium") or getattr(config, "TWITTER_IS_PREMIUM", False))

        if handle:
            tier_text = "👑 X Premium 会员 · 无 280 字符限制" if is_prem else "普通账号 · 280 字符上限"
            msg = f"登录成功！已绑定账号 @{handle}（{tier_text}）"
        else:
            msg = "登录成功！Twitter (X) 授权凭据已自动保存生效"

        self._set_login_state(
            "success",
            msg,
            mode=mode_used,
            account_handle=handle,
            is_premium=is_prem,
        )
        self.log(msg, "success")

    def _extract_webview_twitter_cookies(self, cookie_list) -> tuple[str, str]:
        auth_token = ""
        ct0 = ""
        if not cookie_list:
            return auth_token, ct0
        for item in cookie_list:
            try:
                if hasattr(item, "items"):
                    for k, morsel in item.items():
                        val = getattr(morsel, "value", morsel)
                        val_str = str(val or "").strip()
                        if k == "auth_token" and len(val_str) >= 20 and not auth_token:
                            auth_token = val_str
                        elif k == "ct0" and val_str and not ct0:
                            ct0 = val_str
            except Exception:
                continue
        return auth_token, ct0

    def _run_webview_login(self):
        """在桌面客户端内部创建登录子窗口，实时捕获 Twitter (X) 登录 Cookie 后自动关闭"""
        import webview

        closed_evt = threading.Event()
        login_win = None
        orig_open_ext = webview.settings.get("OPEN_EXTERNAL_LINKS_IN_BROWSER", True)
        captured_token = ""
        captured_ct0 = ""

        try:
            webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
            login_win = webview.create_window(
                "登录 Twitter (X) 账号",
                "https://x.com/i/flow/login",
                width=520,
                height=760,
                resizable=True,
                focus=True,
            )
            if login_win is None:
                self._set_login_state("error", "无法创建应用内登录窗口", mode="webview")
                return

            self._active_login_window = login_win

            def _on_closed():
                closed_evt.set()

            login_win.events.closed += _on_closed
            login_win.events.closing += _on_closed

            # 等待页面初步加载完成（最多 15 秒）
            load_deadline = time.time() + 15.0
            while time.time() < load_deadline:
                if closed_evt.is_set() or self._login_cancel_evt.is_set():
                    break
                if login_win.events.loaded.wait(0.2):
                    break

            # 轮询检测 X 登录 Cookie，最长等待 10 分钟
            poll_deadline = time.time() + 600.0
            token_found_at = 0.0
            while time.time() < poll_deadline:
                if closed_evt.is_set() or self._login_cancel_evt.is_set():
                    break
                try:
                    cur_url = (login_win.get_current_url() or "").lower()
                    if "x.com" in cur_url or "twitter.com" in cur_url:
                        raw_cookies = login_win.get_cookies()
                        tok, c0 = self._extract_webview_twitter_cookies(raw_cookies)
                        if tok:
                            captured_token = tok
                            if c0:
                                captured_ct0 = c0
                                break
                            if token_found_at == 0.0:
                                token_found_at = time.time()
                            elif time.time() - token_found_at >= 2.0:
                                break
                except Exception:
                    pass
                time.sleep(1.0)
        except Exception as err:
            if not self._login_cancel_evt.is_set():
                self._set_login_state("error", f"应用内登录窗口异常: {err}", mode="webview")
                self.log(f"应用内登录窗口异常: {err}", "error")
            return
        finally:
            self._active_login_window = None
            webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = orig_open_ext
            if login_win is not None and captured_token and not closed_evt.is_set():
                try:
                    login_win.destroy()
                except Exception:
                    pass

        if captured_token:
            self._finish_captured_login(captured_token, captured_ct0, "webview")
        elif self._login_cancel_evt.is_set():
            self._set_login_state("cancelled", "已取消登录", mode="webview")
        elif closed_evt.is_set():
            self._set_login_state("cancelled", "登录窗口已关闭，未检测到有效登录凭据", mode="webview")
            self.log("登录窗口已关闭，未检测到有效登录凭据", "warning")
        else:
            self._set_login_state("cancelled", "登录等待超时，请重试", mode="webview")

    def _run_chrome_login(self):
        """在独立 Chrome 窗口中打开登录页，实时轮询登录 Cookie 并在成功后自动关闭保存"""
        if self.is_running:
            self.stop()
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if not self.is_running and (self.thread is None or not self.thread.is_alive()):
                    break
                time.sleep(0.2)

        os.makedirs(config.PROFILE_DIR, exist_ok=True)
        self._clean_lingering_locks()
        captured_token = ""
        captured_ct0 = ""
        closed_evt = threading.Event()

        try:
            with sync_playwright() as p:
                browser_context = config.launch_persistent_context_with_fallback(
                    p,
                    config.PROFILE_DIR,
                    log_fn=self.log,
                    headless=False,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                    ],
                )
                browser_context.on("close", lambda *_: closed_evt.set())
                page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()
                page.on("close", lambda *_: closed_evt.set())
                page.goto("https://x.com/i/flow/login", timeout=45000, wait_until="domcontentloaded")

                poll_deadline = time.time() + 600.0
                token_found_at = 0.0
                while time.time() < poll_deadline:
                    if closed_evt.is_set() or self._login_cancel_evt.is_set():
                        break
                    try:
                        open_pages = [pg for pg in browser_context.pages if not pg.is_closed()]
                        if not open_pages:
                            closed_evt.set()
                            break
                        for ck in browser_context.cookies(["https://x.com", "https://twitter.com"]):
                            cname = ck.get("name", "")
                            cval = (ck.get("value") or "").strip()
                            if cname == "auth_token" and len(cval) >= 20 and not captured_token:
                                captured_token = cval
                            elif cname == "ct0" and cval and not captured_ct0:
                                captured_ct0 = cval
                        if captured_token:
                            if captured_ct0:
                                break
                            if token_found_at == 0.0:
                                token_found_at = time.time()
                            elif time.time() - token_found_at >= 2.0:
                                break
                    except Exception:
                        pass
                    time.sleep(1.0)

                try:
                    browser_context.close()
                except Exception:
                    pass
        except Exception as err:
            if not self._login_cancel_evt.is_set():
                self._set_login_state("error", f"启动或监听 Chrome 登录失败: {err}", mode="chrome")
                self.log(f"Chrome 登录异常: {err}", "error")
            return

        if captured_token:
            self._finish_captured_login(captured_token, captured_ct0, "chrome")
        elif self._login_cancel_evt.is_set():
            self._set_login_state("cancelled", "已取消登录", mode="chrome")
        elif closed_evt.is_set():
            self._set_login_state("cancelled", "Chrome 登录窗口已关闭，未检测到有效登录凭据", mode="chrome")
            self.log("Chrome 登录窗口已关闭，未检测到有效登录凭据", "warning")
        else:
            self._set_login_state("cancelled", "登录等待超时，请重试", mode="chrome")

    def start_interactive_login(self, mode: str = "auto") -> dict:
        """启动应用内登录窗口（或独立 Chrome 窗口），自动检测并保存登录态"""
        with self._login_lock:
            if self._login_thread and self._login_thread.is_alive():
                cur = dict(self._login_state)
                cur["webview_available"] = self._is_webview_available()
                return cur

            req_mode = (mode or "auto").strip().lower()
            if req_mode == "chrome":
                resolved_mode = "chrome"
            elif self._is_webview_available():
                resolved_mode = "webview"
            else:
                resolved_mode = "chrome"

            self._login_cancel_evt.clear()
            msg = (
                "已打开应用内登录窗口，完成 Twitter (X) 登录后将自动识别并关闭窗口..."
                if resolved_mode == "webview"
                else "已打开独立 Chrome 登录窗口，完成 Twitter (X) 登录后将自动识别并关闭窗口..."
            )
            self._login_state = {
                "status": "waiting",
                "mode": resolved_mode,
                "message": msg,
                "account_handle": "",
                "is_premium": False,
                "updated_at": time.time(),
            }
            target = self._run_webview_login if resolved_mode == "webview" else self._run_chrome_login
            t = threading.Thread(target=target, daemon=True)
            self._login_thread = t

        self.log(msg, "info")
        t.start()
        return self.get_login_status()

    def logout_twitter(self, clear_browser_profile: bool = True) -> dict:
        """退出当前 Twitter (X) 账号登录，清除 Cookie/CDP 配置与本地浏览器登录态"""
        self.cancel_interactive_login()
        self._set_login_state("idle", "", mode="")
        prev_handle = (getattr(config, "TWITTER_ACCOUNT_HANDLE", "") or self._my_handle_cache or "").strip().lstrip("@")

        if self.is_running:
            self.stop()
            deadline = time.time() + 6.0
            while time.time() < deadline:
                if not self.is_running and (self.thread is None or not self.thread.is_alive()):
                    break
                time.sleep(0.2)

        with self._membership_lock:
            config.TWITTER_AUTH_TOKEN = ""
            config.TWITTER_CT0 = ""
            config.TWITTER_IS_PREMIUM = False
            config.TWITTER_ACCOUNT_HANDLE = ""
            config.USE_CDP = False
            config.persist_env_vars({
                "TWITTER_AUTH_TOKEN": "",
                "TWITTER_CT0": "",
                "TWITTER_IS_PREMIUM": "false",
                "TWITTER_ACCOUNT_HANDLE": "",
                "USE_CDP": "false",
            })
            self._my_handle_cache = ""
            self._is_premium_cache = False
            self._membership_checked_at = 0.0

        profile_cleared = True
        warning_msg = ""
        if clear_browser_profile:
            profile_dir = getattr(config, "PROFILE_DIR", "")
            if profile_dir and os.path.exists(profile_dir):
                self._clean_lingering_locks()
                for attempt in range(3):
                    try:
                        shutil.rmtree(profile_dir)
                        break
                    except OSError:
                        if attempt < 2:
                            time.sleep(0.5)
                if os.path.exists(profile_dir):
                    fallback_targets = [
                        os.path.join(profile_dir, "Default", "Network", "Cookies"),
                        os.path.join(profile_dir, "Default", "Network", "Cookies-journal"),
                        os.path.join(profile_dir, "Default", "Cookies"),
                        os.path.join(profile_dir, "Default", "Cookies-journal"),
                        os.path.join(profile_dir, "Default", "Local Storage"),
                        os.path.join(profile_dir, "Default", "Session Storage"),
                    ]
                    for target_path in fallback_targets:
                        try:
                            if os.path.isdir(target_path):
                                shutil.rmtree(target_path, ignore_errors=True)
                            elif os.path.exists(target_path):
                                os.remove(target_path)
                        except Exception:
                            pass
                    shutil.rmtree(profile_dir, ignore_errors=True)

                profile_cleared = not self.has_browser_profile()
                if not profile_cleared:
                    warning_msg = "Cookie 与配置已清除，但本地浏览器缓存仍有文件被占用，请关闭独立登录浏览器窗口后再试。"

        handle_desc = f" (@{prev_handle})" if prev_handle else ""
        if warning_msg:
            self.log(f"已退出 Twitter 账号{handle_desc}，但部分缓存清理受阻: {warning_msg}", "warning")
        else:
            self.log(f"已安全退出 Twitter (X) 账号{handle_desc}，所有登录凭据与本地会话已清除。", "info")

        return {
            "status": "success",
            "logged_out_handle": prev_handle,
            "profile_cleared": profile_cleared,
            "warning": warning_msg,
        }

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
