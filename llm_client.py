import sys
import os
import re
import json
import random
import requests
import config

if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_last_error = ""


def get_last_error() -> str:
    """获取最后一次生成短评失败的具体原因"""
    global _last_error
    return _last_error


def _set_last_error(msg: str):
    global _last_error
    _last_error = msg


_LATIN_REPLY_LANGS = ("en", "pt", "es", "fr", "de")


def sanitize_human_text(text: str, is_multiline: bool = False, lang: str = "zh") -> str:
    """
    依据 Humanizer (§8, §19, §20, §21, §22) 规范化清洗大模型生成文本：
    1. 清除 <think>...</think> 思考过程；
    2. 剥离聊天机器人套话残余（如 "Here's...", "Sure!", "好的，", "希望能帮到你"）；
    3. 去除装饰性 Markdown 加粗 **...**、__...__ 与标题符号；
    4. 清除滥用的破折号（—— / — / --），自然替换为逗号或顿挫分隔；
    5. 英文/葡文场景统一规范为直引号，避免弯引号 AI 痕迹。
    """
    if not text:
        return ""

    out = re.sub(r"<think>[\s\S]*?</think>", "", str(text), flags=re.DOTALL).strip()

    # §22 清除常见 AI 对话包装头尾（支持多段叠加前缀如 "好的，以下为您改写："）
    lead_patterns = [
        r"^(?:sure|of course|certainly|great question|happy to help)[!！.,:：\s]*",
        r"^(?:here(?:'s| is| are)\s+(?:(?:a|an|the|some|your|my|5)\s+)?(?:(?:rewritten|humanized|draft|new|clean|final|tweet|x|reply|comment|version|option|posts?)\b\s*)+[:：\s-]*)",
        r"^(?:好的|当然可以|没问题|收到)[，,。!！:：\s]*",
        r"^(?:以下(?:为您|是)[^：\n]{0,20}|为您(?:整理|改写|生成)[^：\n]{0,16})[：:\s]*",
    ]
    for _ in range(3):
        prev = out
        for pat in lead_patterns:
            out = re.sub(pat, "", out, flags=re.IGNORECASE).strip()
        if out == prev:
            break

    tail_patterns = [
        r"(?:\n|\s)+(?:i\s+)?hope\s+this\s+helps[!.]*$",
        r"(?:\n|\s)+(?:let\s+me\s+know|feel\s+free\s+to\s+ask|would\s+you\s+like\s+me\s+to)[^\n]*$",
        r"(?:\n|\s)+(?:希望能帮到你|如有需要请随时告诉我)[^\n]*$",
    ]
    for pat in tail_patterns:
        out = re.sub(pat, "", out, flags=re.IGNORECASE).strip()

    # §19/§20 清除装饰性加粗、斜体与 Markdown 标题井号（保留正文 #hashtag）
    out = re.sub(r"\*\*([^\*\n]+?)\*\*", r"\1", out)
    out = re.sub(r"__([^_\n]+?)__", r"\1", out)
    out = re.sub(r"(?m)^#{1,4}\s+", "", out)
    out = re.sub(r"(?m)^[-•]\s+([^:\n]{2,12})[:：]\s+", r"\1: " if lang != "zh" else r"\1，", out)

    # §8 清除破折号泛滥（保护 URL 内部的连字符，先占位再还原）
    urls = []
    def _save_url(m):
        urls.append(m.group(0))
        return f"__URL_TOKEN_{len(urls) - 1}__"
    out = re.sub(r"https?://\S+", _save_url, out)

    comma_sep = ", " if lang in ("en", "pt", "es", "fr", "de") else "，"
    out = re.sub(r"\s*[—]{1,2}\s*", comma_sep, out)
    out = re.sub(r"\s+[–-]{1,2}\s+", comma_sep, out)
    out = re.sub(r"[，,]{2,}", comma_sep.strip(), out)
    out = re.sub(r"[，,]\s*([。！？.!?])", r"\1", out)

    for idx, u in enumerate(urls):
        out = out.replace(f"__URL_TOKEN_{idx}__", u)

    # §21 西方拉丁语系规范为直引号
    if lang in ("en", "pt", "es", "fr", "de"):
        out = out.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")

    if is_multiline:
        out = re.sub(r"[ \t]+\n", "\n", out)
        out = re.sub(r"\n{3,}", "\n\n", out)
    else:
        out = re.sub(r"\s*\n+\s*", " ", out)
        out = re.sub(r" {2,}", " ", out)

    return out.strip()


def clean_comment(text: str, max_chars: int = None) -> str:
    """清理和规范化评论文本，严格遵守字数上限，保证句子完整闭合，绝对不截断半句话"""
    if not text:
        return ""
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 35)
    if not getattr(config, "TWITTER_IS_PREMIUM", False) and max_chars > 260:
        max_chars = 260

    reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").lower()
    text = sanitize_human_text(text, is_multiline=False, lang=reply_lang)

    # 2. 去除外部包裹的双引号、单引号、括号和无用符号
    cleaned = text.strip().strip('"\'“”‘’`*#（）()【】[]')

    # 3. 去除开头的“回复:”、“AI评论:”、编号等，并再次清理内层残余包裹引号
    cleaned = re.sub(r"^(回复|评论|推评|神评|短评|Reply|Comment)[:：\s]+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^\d+[\.\、\s]+", "", cleaned)
    cleaned = cleaned.strip().strip('"\'“”‘’`*#（）()【】[]').strip()

    # 4. 清理句末遗留的未闭合逗号/顿号/分号
    if reply_lang in _LATIN_REPLY_LANGS:
        cleaned = re.sub(r"[，,；;、\s]+$", "", cleaned)
    else:
        cleaned = re.sub(r"[，,；;、\s]+$", "。", cleaned)
    cleaned = re.sub(r"^[，,；;、\s]+", "", cleaned)

    # 5. 如果小于等于最大允许字数，直接返回完整句子（严格遵守用户设定的字数上限）
    if len(cleaned) <= max_chars:
        return cleaned

    # 6. 如果超出了用户设定的字数：优先寻找在 max_chars 以内的完整句末标点
    puncts = [".", "!", "?", "。", "！", "？", "~", "；", ";"] if reply_lang in _LATIN_REPLY_LANGS else ["，", "。", "！", "？", "!", "?", "；", ";", "~", "…", "."]
    best_cut = -1
    for i in range(max_chars, 4, -1):
        if i <= len(cleaned) and cleaned[i-1] in puncts:
            best_cut = i
            break

    if best_cut > 0:
        truncated = cleaned[:best_cut].strip()
        if reply_lang not in _LATIN_REPLY_LANGS:
            truncated = re.sub(r"[，；,;~…、]+$", "。", truncated)
        else:
            truncated = re.sub(r"[，,;]+$", "", truncated)
        if len(truncated) <= max_chars and len(truncated) >= 5:
            return truncated

    # 7. 严格铁律：如果超出 max_chars 且无法在句末标点处自然闭合完整断句，
    #    绝对禁止在词语或主谓宾中间暴力切片！
    #    直接返回 "" 触发浓缩重写或严格拦截，宁缺毋滥。
    return ""


def is_english(text: str) -> bool:
    """粗略判断推文是否主要为英文"""
    ascii_chars = sum(1 for c in text if ord(c) < 128 and c.isalpha())
    total_alpha = sum(1 for c in text if c.isalpha())
    return (ascii_chars / total_alpha) > 0.6 if total_alpha > 0 else True


def get_recent_replies(limit: int = 25) -> list:
    """从已发送历史记录中提取最近已发过的评论文本，用于防重防雷同"""
    try:
        hist_file = getattr(config, "HISTORY_FILE", "replied_history.json")
        if os.path.exists(hist_file):
            with open(hist_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                replied_dict = data.get("replied_ids", {})
                replies = []
                for v in replied_dict.values():
                    t = v.get("reply_text", "").strip()
                    if t:
                        replies.append(t)
                return replies[-limit:]
    except Exception:
        pass
    return []


BANNED_TEMPLATE_PATTERNS = [
    "建议查查", "不像演的", "算盘珠子", "算盘打", "崩我脸上", "玩明白了",
    "不是哥们", "谁懂啊", "破防了", "绝绝子", "尊嘟假嘟",
    "大受震撼", "蚌埠住了", "属实是", "不得不说", "有一说一",
    "全票通过", "这波我站", "笑死我了", "也是没谁了", "懂的都懂",
    "演我", "承包了", "坐宇宙", "像龙卷风", "感动到哭"
]

_ZH_AI_TELL_REGEXES = [
    (r"(?:这)?并?不是[^，。！？\n]{1,18}[，,]?而是", "命中 Humanizer §1 强 AI 对比句式（不是…而是…）"),
    (r"(?:这)?不仅(?:仅)?是?[^，。！？\n]{1,18}[，,]?(?:更是|也是|而且)", "命中 Humanizer §1 强 AI 对比句式（不仅…更/也是…）"),
    (r"不只是[^，。！？\n]{1,18}[，,]?(?:更是|而是)", "命中 Humanizer §1 强 AI 对比句式（不只是…更是…）"),
    (r"与其说[^，。！？\n]{1,16}[，,]?不如说", "命中 Humanizer §1 强 AI 对比句式（与其说…不如说…）"),
    (r"^(?:说实话|讲真|老实说|不吹不黑|说白了|坦白讲|试想一下)[，,:：\s]", "命中 Humanizer §4 刻意铺垫开头"),
    (r"(?:建议细品|让我们拭目以待|这才是真正的|引发了深思|值得深思|耐人寻味|综上所述|归根结底|在当今快节奏|数字化时代|生态闭环)", "命中 Humanizer §2/§12/§13 AI 假大空套话"),
]

_EN_AI_TELL_REGEXES = [
    (r"\bnot\s+(?:just|only|merely)\b[^.!?\n]{1,45}\bbut\b", "Hits Humanizer §1 'not just/only ... but' cliché"),
    (r"\bit'?s\s+not\s+[^.!?\n]{1,35},\s*it'?s\b", "Hits Humanizer §1 'it's not X, it's Y' cliché"),
    (r",\s+not\s+(?:a|an|the)\s+[a-z][a-z -]{1,25}[.!?]", "Hits Humanizer §1 'X, not a Y' clipped contrast"),
    (r"^(?:honestly[?,!]|(?:here'?s the thing|the thing is|let'?s be honest|real talk|let'?s dive in|let'?s break this down|without further ado)\b)", "Hits Humanizer §4 staged run-up opener"),
    (r"^(?:to be clear|don'?t get me wrong|i'?m not saying)\b", "Hits Humanizer §5 strawman defense"),
    (r"\b(?:let that sink in|read that again|that distinction matters|that'?s the real win)\b", "Hits Humanizer §2 cheesy one-line closer"),
    (r"\b(?:delve(?:s|d|ing)?|tapestry|testament to|pivotal|crucial role|evolving landscape|game[- ]changer|unlock the power|needless to say|it goes without saying|serves as a|stands as a|boasts a)\b", "Hits Humanizer §12/§13/§16/§18 stock AI vocabulary"),
]


_ALPHABETIC_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "to", "of",
    "in", "it", "its", "and", "or", "but", "for", "on", "at", "with", "as",
    "by", "that", "this", "these", "those", "my", "your", "you", "i", "we",
    "they", "he", "she", "so", "just", "not", "do", "does", "did", "have",
    "has", "had", "if", "from", "all", "lol", "tbh", "ngl", "fr", "bro",
    "de", "da", "do", "dos", "das", "que", "um", "uma", "em", "na", "no",
    "para", "com", "por", "el", "la", "los", "las", "un", "una", "en", "y",
    "le", "les", "des", "une", "et", "est", "du", "au", "pas", "plus", "qui",
    "der", "die", "das", "und", "ist", "ein", "eine", "mit", "zu", "auf", "nicht",
}


def _matches_reply_language(text: str, lang: str = None) -> tuple[bool, str]:
    """严格校验生成的评论语种是否与设定的 REPLY_LANGUAGE 一致，防止非中文模式下误发中文评论"""
    clean_text = (text or "").strip()
    if not clean_text:
        return False, "生成内容为空"

    effective_lang = (lang or getattr(config, "REPLY_LANGUAGE", "zh")).strip().lower()
    has_hanzi = bool(re.search(r"[\u4e00-\u9fff]", clean_text))
    has_kana = bool(re.search(r"[\u3040-\u309f\u30a0-\u30ff]", clean_text))
    has_hangul = bool(re.search(r"[\uac00-\ud7af\u1100-\u11ff]", clean_text))
    has_cyrillic = bool(re.search(r"[\u0400-\u04ff]", clean_text))
    latin_alphas = sum(1 for c in clean_text if c.isalpha() and ord(c) < 0x0250)
    ascii_alphas = sum(1 for c in clean_text if c.isascii() and c.isalpha())

    if effective_lang == "en":
        if has_hanzi or has_kana or has_hangul or has_cyrillic:
            return False, "设定回复语种为英语 (en)，但生成结果包含中文/非英语字符"
        if ascii_alphas < 2:
            return False, "生成结果缺少有效英语正文"
        return True, ""

    if effective_lang in ("pt", "es", "fr", "de"):
        if has_hanzi or has_kana or has_hangul or has_cyrillic:
            return False, f"设定回复语种为 {effective_lang}，但生成结果包含中文/非拉丁语系字符"
        if latin_alphas < 2:
            return False, f"生成结果缺少有效 {effective_lang} 正文"
        return True, ""

    if effective_lang == "ja":
        if has_hangul or has_cyrillic:
            return False, "设定回复语种为日文 (ja)，但包含韩文/俄文字符"
        if not has_kana:
            return False, "设定回复语种为日文 (ja)，但生成结果缺少日文假名（疑似误输出为纯中文）"
        return True, ""

    if effective_lang == "zh":
        if not has_hanzi:
            return False, "设定回复语种为中文 (zh)，但生成结果未包含中文汉字"
        return True, ""

    return True, ""


def detect_ai_tells(text: str, lang: str = None) -> str:
    """依据 Humanizer §1-§22 检测文本中的高置信度 AI 腔与模式化套话，返回命中原因或空字符串"""
    clean_text = (text or "").strip()
    if not clean_text:
        return ""

    effective_lang = (lang or getattr(config, "REPLY_LANGUAGE", "zh")).lower()
    if effective_lang == "zh":
        for pat in BANNED_TEMPLATE_PATTERNS:
            if pat in clean_text:
                return f"命中禁用的网络模板/烂梗套词【{pat}】"
        for rx, reason in _ZH_AI_TELL_REGEXES:
            if re.search(rx, clean_text):
                return reason
    else:
        for rx, reason in _EN_AI_TELL_REGEXES:
            if re.search(rx, clean_text, flags=re.IGNORECASE):
                return reason
    return ""


def _extract_meaningful_words(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9\u00c0-\u024f']+", (text or "").lower())
    return [w for w in words if w not in _ALPHABETIC_STOPWORDS and len(w) > 1]


def validate_reply_uniqueness(text: str, recent_replies: list, lang: str = None) -> tuple:
    """严格校验生成的短评语种匹配度、禁用模板词/Humanizer AI 破绽，以及按语种区分的去重校验"""
    if not text or not text.strip():
        return False, "生成内容为空"

    clean_text = text.strip()
    effective_lang = (lang or getattr(config, "REPLY_LANGUAGE", "zh")).strip().lower()

    # 0. 语种一致性硬性门禁（绝不让中文回复混入英文/葡文/西文/日文设定中）
    lang_ok, lang_reason = _matches_reply_language(clean_text, effective_lang)
    if not lang_ok:
        return False, lang_reason

    # 1. 严格拦截网络模板、烂梗黑名单与 Humanizer §1/§2/§4/§12 AI 腔
    tell_reason = detect_ai_tells(clean_text, lang=effective_lang)
    if tell_reason:
        return False, tell_reason

    # 2. 与近期已发评论做精确比对与相似度去重（英语/西/葡/法/德按词级比较，避免 26 个字母误碰撞）
    if effective_lang in _LATIN_REPLY_LANGS:
        cand_all_words = re.findall(r"[a-z0-9\u00c0-\u024f']+", clean_text.lower())
        cand_kw = set(_extract_meaningful_words(clean_text))
        for past in recent_replies:
            past_clean = past.strip()
            if not past_clean:
                continue
            if clean_text.lower() == past_clean.lower():
                return False, f"与历史已发评论完全重复: 【{past_clean}】"
            past_all_words = re.findall(r"[a-z0-9\u00c0-\u024f']+", past_clean.lower())
            if not past_all_words:
                continue
            if len(cand_all_words) >= 3 and len(past_all_words) >= 3 and cand_all_words[:3] == past_all_words[:3]:
                return False, f"与近期已发评论开头句式【{' '.join(cand_all_words[:3])}】相同"
            past_kw = set(_extract_meaningful_words(past_clean))
            if cand_kw and past_kw:
                overlap = len(cand_kw & past_kw)
                min_len = min(len(cand_kw), len(past_kw))
                if min_len >= 3 and (overlap / min_len) >= 0.65:
                    return False, f"与近期已发评论【{past_clean}】关键词高度雷同 (词重合 {round(overlap/min_len*100)}%)"
        return True, ""

    cand_chars = set(clean_text) - set(" ，。！？😂🤣💀👀🙏~…、.!?:;\"' \t\r\n")
    for past in recent_replies:
        past_clean = past.strip()
        if not past_clean:
            continue

        # 绝对完全重复
        if clean_text == past_clean:
            return False, f"与历史已发评论完全重复: 【{past_clean}】"

        # 常见前缀重复检测
        if len(clean_text) >= 4 and len(past_clean) >= 4:
            if clean_text[:4] == past_clean[:4]:
                return False, f"与近期已发评论开头前缀【{clean_text[:4]}】相同"

        # 核心字词重叠度检测 (CJK 字级 Jaccard Overlap)
        past_chars = set(past_clean) - set(" ，。！？😂🤣💀👀🙏~…、.!?:;\"' \t\r\n")
        if cand_chars and past_chars:
            overlap = len(cand_chars & past_chars)
            min_len = min(len(cand_chars), len(past_chars))
            if min_len >= 4 and (overlap / min_len) >= 0.60:
                return False, f"与近期已发评论【{past_clean}】文字高度雷同 (相似度 {round(overlap/min_len*100)}%)"

    return True, ""


HUMAN_COMMENT_STYLES = {
    "human_spicy": {
        "name": "🎭 毒舌吐槽嘴替 (推荐)",
        "name_en": "Sharp Deadpan Wit",
        "tag": "毒舌吐槽",
        "desc": "反讽犀利、辛辣幽默、嘴毒心善、精准戳破虚伪与荒谬。就事论事地直击原推文中最滑稽或自相矛盾之处，用冷幽默一针见血，严禁套用任何已知网络烂梗模板。",
        "desc_en": "Sharp, sarcastic, dry humor that spots absurdities, inflated claims, or contradictions in the tweet cleanly without meanness or internet clichés."
    },
    "human_worker": {
        "name": "💼 真实打工人共鸣",
        "name_en": "Relatable Everyday Grumble",
        "tag": "打工人共鸣",
        "desc": "真实扎心、打工人视角、自嘲自黑、生活共鸣感拉满、反内卷。针对推文中的成本、现实差距、日常琐事进行接地气的吐槽与反问，拒绝口号与假大空套话。",
        "desc_en": "Grounded, self-deprecating everyday worker perspective poking fun at costs, real-life trade-offs, and mundane absurdities."
    },
    "human_meme": {
        "name": "🤣 抽象冲浪乐子人",
        "name_en": "Playful Internet Banter",
        "tag": "冲浪乐子人",
        "desc": "网感敏锐、切入角度刁钻、解构荒谬现实，语言精炼生动，每条回复都针对推文主体全新定制，绝不复读已知旧梗。",
        "desc_en": "Witty, irreverent, meme-literate angle mocking absurd moments freshly per tweet with zero recycled catchphrases."
    },
    "human_insight": {
        "name": "🧐 刁钻清醒洞察",
        "name_en": "Skeptical Sharp Observation",
        "tag": "清醒洞察",
        "desc": "反直觉视角、发现推文中别人忽略的刁钻细节与利益关系，一语道破玄机或抛出引人深思的反问。",
        "desc_en": "Counter-intuitive, lucid observation pointing out hidden incentives or overlooked details with a crisp pointed question."
    },
    "human_daily": {
        "name": "☕ 随性生活老友",
        "name_en": "Casual Friend Reply",
        "tag": "随性老友",
        "desc": "平易近人、像老友随手打招呼回复，自然亲切、轻松随性，完全不端架子。",
        "desc_en": "Relaxed, conversational, low-key reply like texting a friend in passing, zero stiffness or preaching."
    },
    "custom": {
        "name": "✍️ 自定义活人人设",
        "name_en": "Custom Persona",
        "tag": "自定义",
        "desc": "完全遵循自定义提示词的人设与口吻进行即兴发挥。",
        "desc_en": "Follow custom style instructions directly."
    }
}


def build_human_system_prompt(max_chars: int = 35, style_override: str = None, recent_replies: list = None) -> str:
    style_key = style_override or getattr(config, "COMMENT_STYLE", "human_spicy")
    style_info = HUMAN_COMMENT_STYLES.get(style_key, HUMAN_COMMENT_STYLES["human_spicy"])
    persona = getattr(config, "ACCOUNT_PERSONA", "").strip() or "中文互联网资深冲浪活人博主，接地气、有梗、幽默辛辣、反内卷，聚焦科技、数码、商业、职场现实与生活趣闻"
    custom_prompt = getattr(config, "COMMENT_STYLE_PROMPT", "").strip()
    reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").strip().lower()

    if recent_replies is None:
        recent_replies = get_recent_replies(limit=15)

    filtered_recent = [r for r in (recent_replies or []) if _matches_reply_language(r, reply_lang)[0]][-15:]
    recent_section = ""
    if filtered_recent:
        recent_list_str = "\n".join([f"- \"{r}\"" for r in filtered_recent])
        if reply_lang == "zh":
            recent_section = (
                f"\n【近期已发布过的评论列表（绝对死命令 · 严禁雷同、重复或相近套话）】：\n"
                f"{recent_list_str}\n"
                f"👉 严格禁止生成与上述已发评论相同、句式相仿、共用关键词或语义重叠的任何内容！必须采用全新的切入角度和词汇创作！\n"
            )
        else:
            recent_section = (
                f"\n[Recent replies already posted (DO NOT repeat ideas, phrasing, or openers)]:\n"
                f"{recent_list_str}\n"
                f"Write a completely fresh reaction with different phrasing.\n"
            )

    soft_target = max(8, int(max_chars * (0.72 if reply_lang in _LATIN_REPLY_LANGS else 0.78)))
    word_budget = max(2, soft_target // 6)
    style_en = f"{style_info.get('name_en', style_info['name'])} - {style_info.get('desc_en', style_info['desc'])}"
    custom_en = f"\n[Extra user style directive]: {custom_prompt}" if custom_prompt else ""
    persona_en_note = (
        f"[Topic focus guidance (note may be written in Chinese — interpret only the niche/topic boundaries, NEVER output Chinese text)]: {persona}\n"
        f"[Tone]: {style_en}{custom_en}"
    )

    if reply_lang == "pt":
        return (
            f"Você é um usuário real, perspicaz e bem-humorado no Twitter/X. "
            f"Seus comentários DEVEM parecer 100% humanos, naturais e espontâneos, sem nenhum jargão corporativo ou clichês de IA.\n\n"
            f"{persona_en_note}\n"
            f"{recent_section}\n"
            "【Regra 1: Tópicos Proibidos】:\n"
            "1. Se o tweet for sobre política sensível, brigas partidárias ou propaganda: responda APENAS com: SKIP_POLITICS.\n"
            "2. Se o tweet for spam, cosméticos/skincare ou fora do nicho: responda APENAS com: SKIP_NICHE.\n\n"
            "【Regra 2: Regras Humanizer (ZERO traços de IA)】:\n"
            "1. Vá direto ao ponto: o autor e os leitores já viram o tweet original — NUNCA resuma ou repita o contexto do tweet antes de reagir.\n"
            "2. Proibido usar contrastes artificiais do tipo 'não é X, é Y' ou 'não apenas X, mas Y'. Diga o que pensa direto.\n"
            "3. Proibido começar com aberturas encenadas ('Sinceramente?', 'Olha,', 'A verdade é que') ou terminar com frases de efeito genéricas.\n"
            "4. Proibido usar travessões (— / – / --) ou listas triplas paralelas.\n"
            "5. Reaja a um detalhe concreto do tweet (número, nome, contradição) com humor seco ou pergunta que gere resposta do autor (+75 pts no algoritmo); no máx 1 emoji (💀, 😂, 👀).\n\n"
            "【Regra 3: Limite de Caracteres e Idioma (CRÍTICO)】:\n"
            f"1. Teto máximo rigoroso: {max_chars} caracteres! Mire em cerca de {soft_target} caracteres (máx ~{word_budget} palavras curtas) para caber com folga.\n"
            "2. Deve ser uma frase completa, fechada e natural. NUNCA corte pela metade.\n"
            "3. Idioma de saída: Português APENAS. Zero caracteres chineses ou ingleses completos.\n"
            "4. Formato: Apenas o texto puro do comentário, sem aspas, negrito ou explicações."
        )

    if reply_lang == "fr":
        return (
            f"Tu es un vrai utilisateur francophone vif et naturel qui répond sur Twitter/X. "
            f"Tes réponses DOIVENT sonner 100% humaines, spontanées, sans clichés d'IA.\n\n"
            f"{persona_en_note}\n"
            f"{recent_section}\n"
            "【Règle 1 : Filtres】:\n"
            "1. Si le tweet parle de politique sensible, querelles partisanes ou propagande : réponds UNIQUEMENT : SKIP_POLITICS.\n"
            "2. Si c'est du spam, cosmétiques/skincare ou hors sujet : réponds UNIQUEMENT : SKIP_NICHE.\n\n"
            "【Règle 2 : Zéro trace IA】:\n"
            "1. Va droit au but : ne résume jamais le tweet.\n"
            "2. Interdit d'utiliser 'ce n'est pas X, c'est Y', les tirets longs ('—', '--') ou les formules toutes faites.\n"
            "3. Réagis à un détail précis (chiffre, contradiction) avec humour sec ou question courte ; max 1 emoji (💀, 😂, 👀).\n\n"
            "【Règle 3 : Limite et Langue (CRITIQUE)】:\n"
            f"1. Plafond strict : {max_chars} caractères ! Vise <= {soft_target} caractères (~{word_budget} mots courts).\n"
            "2. Une phrase complète et naturelle. Ne coupe jamais au milieu.\n"
            "3. Langue de sortie : Français UNIQUEMENT. Zéro caractère chinois.\n"
            "4. Format : Texte brut uniquement, sans guillemets."
        )

    if reply_lang == "de":
        return (
            f"Du bist ein echter, schlagfertiger deutschsprachiger Nutzer auf Twitter/X. "
            f"Deine Antworten MÜSSEN 100% menschlich und locker klingen, ohne KI-Floskeln.\n\n"
            f"{persona_en_note}\n"
            f"{recent_section}\n"
            "【Regel 1: Themenfilter】:\n"
            "1. Bei sensibler Politik, Parteistreit oder Propaganda: antworte NUR mit SKIP_POLITICS.\n"
            "2. Bei Spam, Kosmetik/Skincare oder komplett fachfremd: antworte NUR mit SKIP_NICHE.\n\n"
            "【Regel 2: Null KI-Spuren】:\n"
            "1. Direkt auf den Punkt: fasse niemals den Tweet zusammen.\n"
            "2. Keine 'Es ist nicht X, sondern Y'-Floskeln, keine Gedankenstriche ('—', '--').\n"
            "3. Reagiere trocken auf ein konkretes Detail; maximal 1 Emoji (💀, 😂, 👀).\n\n"
            "【Regel 3: Länge & Sprache (KRITISCH)】:\n"
            f"1. Harte Grenze: maximal {max_chars} Zeichen! Ziele auf <= {soft_target} Zeichen (~{word_budget} kurze Wörter).\n"
            "2. Ein kompletter, natürlicher Satz. Niemals mitten im Satz abbrechen.\n"
            "3. Ausgabesprache: NUR Deutsch. Keine chinesischen Zeichen.\n"
            "4. Format: Nur reiner Text ohne Anführungszeichen."
        )

    if reply_lang == "es":
        return (
            f"Eres un usuario real, agudo y natural respondiendo en Twitter/X. "
            f"Tus respuestas DEBEN sonar 100% humanas, sin frases hechas ni tono de IA.\n\n"
            f"{persona_en_note}\n"
            f"{recent_section}\n"
            "【Regla 1: Filtros】:\n"
            "1. Si el tuit trata de política sensible, bandos partidarios o propaganda: responde SOLO: SKIP_POLITICS.\n"
            "2. Si es spam, cosméticos/skincare o totalmente ajeno al nicho: responde SOLO: SKIP_NICHE.\n\n"
            "【Regla 2: Reglas Humanizer (CERO tono IA)】:\n"
            "1. Ve directo al grano: nunca resumas el tuit antes de reaccionar.\n"
            "2. Prohibido usar contrastes artificiales tipo 'no es X, es Y' o 'no solo X, sino Y'.\n"
            "3. Prohibido empezar con muletillas ('La verdad,', 'Sinceramente,') o usar rayas ('—', '–', '--').\n"
            "4. Reacciona a un detalle concreto (cifra, nombre, contradicción) con humor seco o pregunta natural; máx 1 emoji (💀, 😂, 👀).\n\n"
            "【Regla 3: Límite e Idioma (CRÍTICO)】:\n"
            f"1. Límite estricto: {max_chars} caracteres! Apunta a <= {soft_target} caracteres (~{word_budget} palabras cortas).\n"
            "2. Una sola frase completa y cerrada. NUNCA cortes a mitad de idea.\n"
            "3. Idioma de salida: Español ÚNICAMENTE. Cero caracteres chinos.\n"
            "4. Formato: Solo texto plano, sin comillas ni explicaciones."
        )

    if reply_lang == "ja":
        return (
            f"あなたはX(Twitter)で日常的に自然な日本語でリプライする実在のユーザーです。AIっぽさやテンプレート感を完全に消してください。\n\n"
            f"{persona_en_note}\n"
            f"{recent_section}\n"
            "【ルール1：除外対象】\n"
            "1. センシティブな政治・思想対立・プロパガンダに関する投稿なら：SKIP_POLITICS のみ返信。\n"
            "2. スパム・美容コスメ宣伝・無関係な広告なら：SKIP_NICHE のみ返信。\n\n"
            "【ルール2：人間味ルール】\n"
            "1. 元ツイートの要約やオウム返しをせず、具体的な数字や矛盾点に一言で鋭くツッコミを入れる（最大絵文字1個：💀, 😂, 👀）。\n"
            "2. 過度な「—」「――」や「XではなくYだ」構文、説教くさい締め言葉は禁止。\n\n"
            "【ルール3：文字数と言語（厳守）】\n"
            f"1. 厳格上限：{max_chars} 文字以内！余裕をもって {soft_target} 文字前後で自然な1文にまとめる（途中切れ厳禁）。\n"
            "2. 出力言語：自然な日本語のみ（ひらがな・カタカナを含む日本語、中国語のみの出力は厳禁）。\n"
            "3. 出力形式：コメント本文のプレーンテキストのみ。引用符や解説は不要。"
        )

    if reply_lang == "en":
        return (
            f"You are a real, sharp, culturally fluent human user replying directly on Twitter/X from your phone. "
            f"Your comments MUST pass strict human editorial scrutiny (zero AI tells, zero staged phrasing, zero robotic fluff).\n\n"
            f"{persona_en_note}\n"
            f"{recent_section}\n"
            "【Rule 1: Topic Guardrails】:\n"
            "1. If the tweet is about sensitive politics, partisan bickering, government propaganda, or toxic ideological conflicts:\n"
            "   👉 MUST reply ONLY with the word: SKIP_POLITICS (no explanation, no punctuation).\n"
            "2. If the tweet is irrelevant spam, cosmetics/skincare promotions, or completely out of niche:\n"
            "   👉 MUST reply ONLY with the word: SKIP_NICHE.\n\n"
            "【Rule 2: Humanizer Rules (ZERO AI WRITING TELLS)】:\n"
            "1. Never re-explain the tweet (§26): The author and readers just read the tweet. Never summarize its setup; jump straight into your reaction, dry joke, or pointed question (author reply = +75 ranking weight).\n"
            "2. Ban 'Not X but Y' (§1): Never write 'it's not X, it's Y', 'not just X, but Y', or 'X rather than Y'. State the point plainly.\n"
            "3. Ban staged run-ups & fake closers (§2, §4): Never start with 'Honestly?', 'Here's the thing', 'Look,', 'Real talk', and never end with dramatic fragments like 'Let that sink in' or 'Read that again'.\n"
            "4. Ban em/en-dashes & triads (§6, §8): Zero '—', '–', or '--'. Avoid neat three-item parallel lists.\n"
            "5. Ban stock AI words (§12): Never use 'delve', 'crucial', 'pivotal', 'testament', 'landscape', 'showcase', 'underscore', 'Great perspective', 'Couldn't agree more'. Casual lowercase vibes & abbreviations (tbh, ngl, lol, fr) welcome where natural; max 1 emoji (💀, 😂, 👀, 😭).\n\n"
            "【Rule 3: Output & Length Constraints (CRITICAL)】:\n"
            f"1. HARD CAP: strictly <= {max_chars} characters total (including spaces & punctuation)! Aim for <= {soft_target} chars (~{word_budget} short words max) so it ALWAYS fits comfortably under {max_chars}.\n"
            f"2. Write ONE short punchy clause, never two sentences or extra padding if {max_chars} is tight. NEVER cut mid-thought.\n"
            "3. Output language: English ONLY. CRITICAL: Even if the input tweet or persona note contains Chinese characters, NEVER output any Chinese characters — reply strictly in English.\n"
            "4. Output format: Pure plain text only. No quotation marks, no markdown bold, no explanations."
        )

    custom_section = f"\n【额外个性化微调指令】：{custom_prompt}" if custom_prompt else ""
    return (
        f"你是一个真实活跃在推特(X)上的中文互联网冲浪活人博主。你随手敲出的回复必须达到【极强真人编辑水准】，彻底剥除一切 AI 写作破绽与套话。\n\n"
        f"【我的账号人群画像与赛道定位】：{persona}\n"
        f"【当前评论风格与说话口吻】：{style_info['name']}\n"
        f"【风格指导】：{style_info['desc']}{custom_section}\n"
        f"{recent_section}\n"
        "【第一步：赛道与话题属性审查（坚决不碰建政，严格契合画像）】：\n"
        "1. 如果该推文属于任何形式的【建政、政治辩论、时政争议、体制批判、高层人事、党政公报、阵营对立谩骂、涉华/涉外政治敏感争论】：\n"
        "   👉 必须绝对拒绝参与评论，直接回复单词：SKIP_POLITICS，严禁输出任何评论、解释或反驳！\n"
        "2. 如果该推文属于【女性美妆护肤、化妆品推销、女性穿搭包包、日韩外语异国广告营销、带货刷量】，或与本账号画像定位严重不符：\n"
        "   👉 必须绝对拒绝发评，直接回复单词：SKIP_NICHE，严禁无脑参与！\n\n"
        "【第二步：Humanizer 去 AI 味铁律 + X 算法高权重规则】：\n"
        "1. 【严禁复述原推背景（Wrong Reader 铁律）】：原推作者和网友刚看完原推，绝对禁止先总结“这事确实……/你说的很对……”再点评！直接对着推文里的具体数字、人名、反常细节接梗或抛出反问（诱发作者回复 +75 分最高权重）。\n"
        "2. 【严禁“不是X而是Y”对比句式】：绝不写“不是…而是…”、“不只是…更是…”、“与其说…不如说…”这类 AI 强调模板，有观点直接说。\n"
        "3. 【严禁装腔开场与升华收尾】：绝不用“说实话、/讲真、/有一说一、/不得不说、/试想一下”起手；绝不用“值得深思/时代变了/建议细品”这类假深沉句尾。\n"
        "4. 【严禁破折号与排比三件套】：绝不使用 `——`、`—`、`--`；严禁对仗工整的排比/打油诗句式。\n"
        "5. 【严禁通用网络烂梗模板与 AI 高频词】：禁用“建议查查/不像演的/算盘珠子/崩我脸上/玩明白了/不是哥们/谁懂啊/破防了/家人们/绝绝子/属实是/赋能/重塑/印证了/标志着/归根结底”，每条针对当下推文具体事件现场现写，最多带 1 个应景 Emoji（如 😂、💀、👀、🤣、😭）。\n\n"
        "【核心输出要求】：\n"
        "1. 若话题涉及建政/政治：只回复 SKIP_POLITICS。\n"
        "2. 若话题属于女性美妆/外语广告/不相关赛道：只回复 SKIP_NICHE。\n"
        f"3. 【字数铁律 · 严格死命令】：输出总字数（含标点与Emoji）绝对不得超过 {max_chars} 个字！请自觉按 {soft_target} 字左右构思一句完整短评，宁精勿长，严禁说半截话！\n"
        "4. 底线红线：绝不输出反华或诋毁中国的内容。\n"
        "5. 纯净输出：只输出评论纯文本本身，严禁带引号、**加粗**、前后缀或标签说明。"
    )


def _invoke_llm(system_prompt: str, user_prompt: str, temperature: float = 0.85, timeout: int = 30) -> tuple:
    """统一底层 LLM 请求入口（兼容 Gemini 与 OpenAI 协议），返回 (text, err_msg)"""
    model_name = (getattr(config, "LLM_MODEL", "") or "").strip()
    if config.LLM_PROVIDER == "gemini":
        m_name = model_name or "gemini-1.5-flash"
        model_path = m_name if m_name.startswith("models/") else f"models/{m_name}"
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={config.LLM_API_KEY}"
        headers = {"Content-Type": "application/json"}
        combined = f"{system_prompt}\n\n{user_prompt}" if system_prompt else user_prompt
        payload = {
            "contents": [{"parts": [{"text": combined}]}],
            "generationConfig": {"temperature": temperature},
        }
        resp = requests.post(url, headers=headers, json=payload, proxies=config.get_requests_proxies(url), timeout=timeout)
        if resp.status_code != 200:
            try:
                err_detail = resp.json().get("error", {}).get("message", resp.text[:200])
            except Exception:
                err_detail = resp.text[:200]
            return "", f"Gemini 接口报错 (HTTP {resp.status_code}): {err_detail}"
        data = resp.json()
        if "candidates" in data and data["candidates"]:
            raw = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            return re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.DOTALL).strip(), ""
        if "error" in data:
            return "", data["error"].get("message", "Gemini API 响应异常")
        return "", "模型未返回有效候选内容"

    base_url = (getattr(config, "LLM_BASE_URL", "") or "https://api.deepseek.com/v1").rstrip("/")
    url = f"{base_url}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config.LLM_API_KEY}",
    }
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_prompt})
    payload = {
        "model": model_name or "deepseek-chat",
        "messages": messages,
        "temperature": temperature,
    }
    resp = requests.post(url, headers=headers, json=payload, proxies=config.get_requests_proxies(url), timeout=timeout)
    if resp.status_code != 200:
        try:
            err_detail = resp.json().get("error", {}).get("message", str(resp.json()))
        except Exception:
            err_detail = resp.text[:200]
        return "", f"HTTP {resp.status_code} 报错: {err_detail}"

    data = resp.json()
    choices = data.get("choices", [])
    if not choices:
        return "", f"模型未返回 choices 数据: {data}"
    choice0 = choices[0]
    msg = choice0.get("message", {})
    raw_content = msg.get("content") or msg.get("reasoning_content") or ""
    if not raw_content and choice0.get("finish_reason") == "length":
        return "", "模型思考阶段耗尽了 Token 上限，未能生成正文回复"
    return re.sub(r"<think>[\s\S]*?</think>", "", raw_content, flags=re.DOTALL).strip(), ""


def call_gemini(tweet_text: str, max_chars: int = None, style_override: str = None) -> str:
    """调用 Google Gemini 官方 API 生成具备强烈真实活人感的高网感神评"""
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 35)
    if not getattr(config, "TWITTER_IS_PREMIUM", False) and max_chars > 260:
        max_chars = 260
    system_inst = build_human_system_prompt(max_chars=max_chars, style_override=style_override)
    text, err = _invoke_llm(system_inst, f"目标推文: {tweet_text}", temperature=0.8, timeout=30)
    if err:
        raise Exception(err)
    return text

def test_llm_connection(provider: str, api_key: str, base_url: str, model: str) -> dict:
    """
    测试大模型 API 连通性，测量延迟并返回简明诊断
    """
    import time

    api_key = api_key.strip()
    if not api_key or api_key == "your_api_key_here" or api_key.startswith("sk-xxxx"):
        return {
            "success": False,
            "error": "API Key 不能为空或默认占位符，请填入真实的 API Key 后重试"
        }

    provider = (provider or "openai_compatible").lower()
    start_time = time.time()

    # 1. Google Gemini 测试
    if provider == "gemini":
        model_name = model.strip() if model and model.strip() else "gemini-1.5-flash"
        if not model_name.startswith("models/"):
            model_path = f"models/{model_name}"
        else:
            model_path = model_name
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={api_key}"
        headers = {"Content-Type": "application/json"}
        payload = {
            "contents": [
                {"parts": [{"text": "请只回复两个字: '正常'"}]}
            ],
            "generationConfig": {"maxOutputTokens": 200}
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, proxies=config.get_requests_proxies(url), timeout=20)
            elapsed = round((time.time() - start_time) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                return {
                    "success": True,
                    "latency_ms": elapsed,
                    "model": model_name,
                    "message": f"Gemini API 连通成功！耗时 {elapsed}ms，模型返回: \"{reply}\""
                }
            else:
                try:
                    err_json = resp.json()
                    err_detail = err_json.get("error", {}).get("message", str(err_json))
                except Exception:
                    err_detail = resp.text[:200]
                return {
                    "success": False,
                    "latency_ms": elapsed,
                    "status_code": resp.status_code,
                    "error": f"HTTP {resp.status_code} 报错: {err_detail}"
                }
        except requests.exceptions.Timeout:
            return {"success": False, "error": "请求超时（超过 20 秒），请检查网络连接或代理环境"}
        except Exception as e:
            return {"success": False, "error": f"连接异常: {e}"}

    # 2. OpenAI 兼容协议测试 (DeepSeek, OpenAI, Kimi, Zhipu, Ollama 等)
    else:
        base_url = (base_url or "https://api.deepseek.com/v1").rstrip("/")
        model_name = model.strip() if model and model.strip() else "deepseek-chat"
        url = f"{base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}"
        }
        # 完全不限制 max_tokens，避免对任何模型造成人为截断
        payload = {
            "model": model_name,
            "messages": [
                {"role": "user", "content": "请只回复两个字: '正常'"}
            ]
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, proxies=config.get_requests_proxies(url), timeout=25)
            elapsed = round((time.time() - start_time) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                msg = data["choices"][0]["message"]
                raw_reply = msg.get("content") or msg.get("reasoning_content") or ""
                reply = clean_comment(raw_reply).strip() or "正常"
                return {
                    "success": True,
                    "latency_ms": elapsed,
                    "model": model_name,
                    "message": f"OpenAI 协议连接成功！耗时 {elapsed}ms，模型返回: \"{reply}\""
                }
            else:
                try:
                    err_json = resp.json()
                    err_detail = err_json.get("error", {}).get("message", str(err_json))
                except Exception:
                    err_detail = resp.text[:200]
                return {
                    "success": False,
                    "latency_ms": elapsed,
                    "status_code": resp.status_code,
                    "error": f"HTTP {resp.status_code} 报错: {err_detail}"
                }
        except requests.exceptions.Timeout:
            return {"success": False, "error": f"请求超时（超过 25 秒），请检查 Base URL: {base_url} 是否能正常访问"}
        except requests.exceptions.ConnectionError:
            return {"success": False, "error": f"无法建立连接，请检查 Base URL: {base_url} 地址是否正确且服务已启动"}
        except Exception as e:
            return {"success": False, "error": f"测试异常: {e}"}

def _try_clean_or_strip_emoji(text: str, max_chars: int, reply_lang: str = None) -> str:
    """尝试直接按上限清洗并校验语种；若仅因末尾多出 1 个 Emoji 略微超长，自动摘除末尾 Emoji 再校验"""
    eff_lang = (reply_lang or getattr(config, "REPLY_LANGUAGE", "zh")).strip().lower()
    for candidate in (
        text,
        re.sub(r"\s*[\U00010000-\U0010ffff\u2600-\u27bf]+\s*$", "", str(text or "")).strip(),
    ):
        if not candidate:
            continue
        cleaned = clean_comment(candidate, max_chars=max_chars)
        if cleaned and _matches_reply_language(cleaned, eff_lang)[0]:
            return cleaned
    return ""


def _build_fit_prompt(cur_raw: str, tweet_text: str, tight_target: int, word_budget: int, max_chars: int, reply_lang: str, use_fresh: bool) -> str:
    """按目标回复语种构造精准的改短或语种重写提示词（避免非中文模式回退成中文提示）"""
    cur_len = len(cur_raw)
    if reply_lang == "en":
        if not use_fresh and _matches_reply_language(cur_raw, "en")[0]:
            return (
                f"Too long ({cur_len} chars, hard cap is {max_chars}): \"{cur_raw}\"\n"
                f"Rewrite the SAME reaction in at most {tight_target} chars (~{word_budget} short words max, no emoji). "
                f"Must be a complete punchy English sentence, no dashes, zero Chinese. Output ONLY the shortened reply:"
            )
        return (
            f"Write ONE super-short witty X reply strictly in ENGLISH ONLY (ZERO Chinese characters) under {tight_target} chars "
            f"(~{word_budget} words max, hard cap {max_chars} chars, no emoji, zero AI clichés) reacting directly to:\n{tweet_text[:280]}"
        )
    if reply_lang == "pt":
        if not use_fresh and _matches_reply_language(cur_raw, "pt")[0]:
            return (
                f"Muito longo ({cur_len} caracteres, limite é {max_chars}): \"{cur_raw}\"\n"
                f"Reescreva em Português no máximo {tight_target} caracteres (~{word_budget} palavras curtas, sem emoji). "
                f"Frase completa em português, zero chinês, responda apenas o texto final:"
            )
        return (
            f"Escreva UM comentário curto no X apenas em PORTUGUÊS (zero chinês) com no máximo {tight_target} caracteres "
            f"(~{word_budget} palavras, limite {max_chars}) reagindo direto a:\n{tweet_text[:280]}"
        )
    if reply_lang == "fr":
        if not use_fresh and _matches_reply_language(cur_raw, "fr")[0]:
            return (
                f"Trop long ({cur_len} caractères, limite {max_chars}) : \"{cur_raw}\"\n"
                f"Réécris en Français en maximum {tight_target} caractères (~{word_budget} mots courts, sans emoji). "
                f"Phrase complète en français, zéro chinois, réponds uniquement le texte final :"
            )
        return (
            f"Écris UN court commentaire sur X uniquement en FRANÇAIS (zéro chinois) de maximum {tight_target} caractères "
            f"(~{word_budget} mots, limite {max_chars}) réagissant directement à :\n{tweet_text[:280]}"
        )
    if reply_lang == "de":
        if not use_fresh and _matches_reply_language(cur_raw, "de")[0]:
            return (
                f"Zu lang ({cur_len} Zeichen, Limit {max_chars}): \"{cur_raw}\"\n"
                f"Formuliere auf Deutsch in maximal {tight_target} Zeichen (~{word_budget} kurze Wörter, ohne Emoji) um. "
                f"Vollständiger deutscher Satz, kein Chinesisch, nur den finalen Text ausgeben:"
            )
        return (
            f"Schreibe EINEN kurzen X-Kommentar ausschließlich auf DEUTSCH (kein Chinesisch) mit maximal {tight_target} Zeichen "
            f"(~{word_budget} Wörter, Limit {max_chars}) als direkte Reaktion auf:\n{tweet_text[:280]}"
        )

    if reply_lang == "es":
        if not use_fresh and _matches_reply_language(cur_raw, "es")[0]:
            return (
                f"Demasiado largo ({cur_len} caracteres, límite {max_chars}): \"{cur_raw}\"\n"
                f"Reescribe en Español en máximo {tight_target} caracteres (~{word_budget} palabras cortas, sin emoji). "
                f"Frase completa en español, cero chino, responde solo el texto final:"
            )
        return (
            f"Escribe UN comentario corto en X únicamente en ESPAÑOL (cero chino) de máximo {tight_target} caracteres "
            f"(~{word_budget} palabras, límite {max_chars}) reaccionando directo a:\n{tweet_text[:280]}"
        )
    if reply_lang == "ja":
        if not use_fresh and _matches_reply_language(cur_raw, "ja")[0]:
            return (
                f"長すぎます（現在 {cur_len} 文字、上限 {max_chars} 文字）：\"{cur_raw}\"\n"
                f"自然な日本語（ひらがな/カタカナを含む）だけで {tight_target} 文字以内の1文に短く言い換えてください（絵文字なし・中国語禁止）："
            )
        return (
            f"次の投稿に対して、自然な日本語のみ（中国語禁止・{tight_target}文字以内・上限{max_chars}文字）で鋭い一言リプライを1文だけ書いてください：\n{tweet_text[:280]}"
        )

    if not use_fresh and _matches_reply_language(cur_raw, "zh")[0]:
        return (
            f"下面这句话共 {cur_len} 字，超出了 {max_chars} 字上限：“{cur_raw}”\n"
            f"请保留原吐槽核心意思，直接压短到 {tight_target} 字以内的完整口语短句（不加emoji、不写“不是…而是…”、不说半截话），只输出改短后的纯句子："
        )
    return (
        f"请直接针对下面推文写一句超短中文口语神评，严格不超过 {tight_target} 字（绝不超 {max_chars} 字、不要Emoji、完整闭合短句）：\n{tweet_text[:280]}"
    )


def _fit_comment_within_limit(raw_content: str, tweet_text: str, max_chars: int, reply_lang: str) -> str:
    """
    确保生成的短评严格匹配设定语种、控制在 max_chars 以内且语义完整闭合：
    若初稿超长或输出语种跑偏，带着精确要求递进重写（最多 3 次），而非放行错语种或残句。
    """
    cleaned = _try_clean_or_strip_emoji(raw_content, max_chars=max_chars, reply_lang=reply_lang)
    if cleaned:
        return cleaned

    cur_raw = sanitize_human_text(raw_content, is_multiline=False, lang=reply_lang).strip().strip('"\'“”‘’')
    ratios = (0.76, 0.62, 0.50)

    for attempt, ratio in enumerate(ratios, 1):
        tight_target = max(8, int(max_chars * ratio))
        word_budget = max(2, tight_target // 6)
        use_fresh = (attempt >= 3) or not cur_raw or not _matches_reply_language(cur_raw, reply_lang)[0]
        try:
            prompt = _build_fit_prompt(cur_raw, tweet_text, tight_target, word_budget, max_chars, reply_lang, use_fresh)
            cand, err = _invoke_llm("", prompt, temperature=0.7 if use_fresh else 0.45, timeout=15)
            if err or not cand:
                continue
            cand_clean_raw = sanitize_human_text(cand, is_multiline=False, lang=reply_lang).strip().strip('"\'“”‘’')
            if cand_clean_raw:
                cur_raw = cand_clean_raw
            fitted = _try_clean_or_strip_emoji(cand, max_chars=max_chars, reply_lang=reply_lang)
            if fitted:
                return fitted
        except Exception:
            continue

    return ""


def generate_reply(tweet_text: str, max_chars: int = None, style_override: str = None) -> str:
    """
    统一生成入口：
    调用大模型生成具备极强【真实活人感】的高赞推评。
    融合真实人设、场景情绪共鸣与 Humanizer 去 AI 化规则（拦截不是X而是Y、铺垫套话、破折号、复述原推与排比），
    并通过递进字数校准确保稳定输出规定字数内的完整句子。
    【死命令】：若模型响应超时、接口报错或无有效生成内容，直接返回空字符串，绝不进行任何模板套话兜底！
    """
    global _last_error
    _last_error = ""

    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 35)
    if not getattr(config, "TWITTER_IS_PREMIUM", False) and max_chars > 260:
        max_chars = 260

    has_custom_key = config.LLM_API_KEY and config.LLM_API_KEY != "your_api_key_here" and not config.LLM_API_KEY.startswith("sk-xxxx")
    if not has_custom_key:
        _set_last_error("未配置有效的 API Key")
        print("[LLM跳过] 未配置有效的模型服务通道，放弃本次发评（不兜底）")
        return ""

    try:
        recent_replies = get_recent_replies(limit=20)
        system_prompt = build_human_system_prompt(max_chars=max_chars, style_override=style_override, recent_replies=recent_replies)
        raw_content, err_msg = _invoke_llm(system_prompt, tweet_text, temperature=0.85, timeout=30)
        if err_msg:
            _set_last_error(err_msg)
            print(f"[LLM接口报错] {_last_error}")
            return ""

        if not raw_content:
            _set_last_error("模型未生成任何回复内容")
            return ""

        # 话题与赛道人群画像判定
        raw_lower = raw_content.lower()
        if "skip_politics" in raw_lower or "skippolitics" in raw_lower:
            _set_last_error("推文话题判定为建政/政治讨论，已自动换下一个推文")
            print(f"[话题安全跳过] {_last_error}")
            return ""
        if "skip_niche" in raw_lower or "skipniche" in raw_lower:
            _set_last_error("推文赛道判定为女性美妆/外语广告或不符合账号人群画像，已自动换下一个推文")
            print(f"[人群画像跳过] {_last_error}")
            return ""

        # 过滤大模型政治或安全拒答套话（避免把大模型的自我拒答当做评论发出去）
        refusal_patterns = [
            "对不起，我还没有学会",
            "抱歉，我无法",
            "抱歉，我不能",
            "作为一个人工智能",
            "作为ai",
            "无法回答此类问题",
            "无法提供此类内容",
            "我无法对此进行评论",
            "sorry, as an ai",
            "i cannot assist with",
            "i am unable to"
        ]
        if any(rp in raw_lower for rp in refusal_patterns):
            _set_last_error("模型针对敏感推文触发安全拒答，已自动换下一个推文")
            print(f"[LLM拒答过滤] {_last_error}")
            return ""

        reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").strip().lower()
        cleaned = _fit_comment_within_limit(raw_content, tweet_text, max_chars=max_chars, reply_lang=reply_lang)

        if not cleaned:
            _set_last_error(f"多次收敛后仍超出设定的 {max_chars} 字上限或不符合设定的回复语种【{reply_lang}】，已放弃本次发评")
            print(f"[字数/语种严格拦截] {_last_error}")
            return ""

        # 严格语种核验、词/字级去重、模板黑名单与 Humanizer AI 破绽拦截审查
        recent_replies = get_recent_replies(limit=25)
        is_valid, reject_reason = validate_reply_uniqueness(cleaned, recent_replies, lang=reply_lang)
        retry_count = 0
        while not is_valid and retry_count < 2:
            retry_count += 1
            print(f"[拦截 AI 腔/重复短评] {reject_reason}，正在强制换角重写 ({retry_count}/2)...")
            try:
                soft_target = max(8, int(max_chars * (0.72 if reply_lang in _LATIN_REPLY_LANGS else 0.78)))
                if reply_lang == "en":
                    regen_prompt = (
                        f"Your previous draft \"{cleaned}\" was rejected: {reject_reason}.\n"
                        f"Original tweet:\n{tweet_text}\n\n"
                        f"Rewrite rules:\n"
                        f"1. Reply strictly in ENGLISH ONLY (ZERO Chinese characters).\n"
                        f"2. React directly to a concrete detail/number without summarizing the tweet.\n"
                        f"3. Zero 'not X but Y', zero staged openers ('Honestly?', 'Here's the thing'), zero em-dashes, zero AI clichés.\n"
                        f"4. Hard cap {max_chars} chars (aim <= {soft_target} chars), complete natural sentence, raw text only:"
                    )
                elif reply_lang == "pt":
                    regen_prompt = (
                        f"Seu rascunho anterior \"{cleaned}\" foi rejeitado: {reject_reason}.\n"
                        f"Tweet original:\n{tweet_text}\n\n"
                        f"Reescreva APENAS em Português (zero chinês) reagindo direto a um detalhe concreto, sem travessões, sem clichês, mire <= {soft_target} caracteres (máx {max_chars}), frase completa e pura:"
                    )
                elif reply_lang == "fr":
                    regen_prompt = (
                        f"Ton brouillon précédent \"{cleaned}\" a été rejeté : {reject_reason}.\n"
                        f"Tweet original :\n{tweet_text}\n\n"
                        f"Réécris UNIQUEMENT en Français (zéro chinois) en réagissant à un détail concret, sans tirets ni clichés, <= {soft_target} caractères (max {max_chars}), phrase complète :"
                    )
                elif reply_lang == "de":
                    regen_prompt = (
                        f"Dein vorheriger Entwurf \"{cleaned}\" wurde abgelehnt: {reject_reason}.\n"
                        f"Original-Tweet:\n{tweet_text}\n\n"
                        f"Schreibe NUR auf Deutsch (kein Chinesisch) mit Bezug auf ein konkretes Detail, ohne Gedankenstriche, <= {soft_target} Zeichen (max {max_chars}), vollständiger Satz:"
                    )
                elif reply_lang == "es":
                    regen_prompt = (
                        f"Tu borrador anterior \"{cleaned}\" fue rechazado: {reject_reason}.\n"
                        f"Tuit original:\n{tweet_text}\n\n"
                        f"Reescribe SOLO en Español (cero chino) reaccionando a un detalle concreto, sin rayas ni clichés, <= {soft_target} caracteres (máx {max_chars}), frase completa:"
                    )
                elif reply_lang == "ja":
                    regen_prompt = (
                        f"前回の案「{cleaned}」は却下されました（理由：{reject_reason}）。\n"
                        f"元の投稿：\n{tweet_text}\n\n"
                        f"必ず自然な日本語のみ（ひらがな・カタカナを含む、中国語禁止）で、具体的な点に一言で鋭く返信を書き直してください（目標 {soft_target} 文字以内、上限 {max_chars} 文字）："
                    )
                else:
                    regen_prompt = (
                        f"你刚才构思的回复“{cleaned}”被拦截，原因：{reject_reason}。\n"
                        f"原推文内容为：\n{tweet_text}\n\n"
                        f"【重写死命令】：\n"
                        f"1. 直接抓原推文里的具体数字、人名或矛盾点吐槽/反问，禁止复述原推背景！\n"
                        f"2. 禁止“不是…而是…”、禁止“说实话/讲真”开头、禁止“——”破折号、禁止任何网络烂梗模板！\n"
                        f"3. 总字数控制在 {soft_target} 字以内（绝不超 {max_chars} 字），完整自然闭合短句，只输出纯文本："
                    )
                regen_sys = build_human_system_prompt(max_chars=max_chars, style_override=style_override, recent_replies=recent_replies)
                r_text, r_err = _invoke_llm(regen_sys, regen_prompt, temperature=0.95, timeout=22)
                if r_err or not r_text:
                    break
                fitted_retry = _fit_comment_within_limit(r_text, tweet_text, max_chars=max_chars, reply_lang=reply_lang)
                if not fitted_retry:
                    reject_reason = f"重写后仍超 {max_chars} 字上限或语种不符"
                    continue
                cleaned = fitted_retry
                is_valid, reject_reason = validate_reply_uniqueness(cleaned, recent_replies, lang=reply_lang)
            except Exception as re_err:
                print(f"[重写异常] {re_err}")
                break

        if not is_valid:
            _set_last_error(f"短评多次构思未通过校验（{reject_reason}），坚决不兜底，已放弃本次发评")
            print(f"[严格拦截放弃] {_last_error}")
            return ""

        lang_ok, lang_err = _matches_reply_language(cleaned, reply_lang)
        if not lang_ok:
            _set_last_error(f"生成结果语种与设置【{reply_lang}】不符（{lang_err}），已严格拦截放弃")
            print(f"[语种严格拦截] {_last_error}: {cleaned}")
            return ""

        # 后置校验：如果生成的评论包含政治敏感或建政词汇，坚决拦截不发
        political_post_check = [
            "中共", "共产党", "军委", "政治局", "常委", "公报", "全会", "体制",
            "习近平", "习总", "总书记", "包子", "独裁", "专制", "极权", "暴政",
            "白纸", "六四", "台独", "港独", "法轮", "大纪元", "建政", "键政", "支那"
        ]
        if any(ppc in cleaned for ppc in political_post_check):
            _set_last_error("生成的评论内容命中建政敏感词，已被自动拦截废弃")
            print(f"[后置拦截] {_last_error}: {cleaned}")
            return ""

        _last_error = ""
        return cleaned

    except requests.exceptions.Timeout:
        _set_last_error("模型服务请求超时 (已等待 30 秒无响应)")
        print(f"[LLM调用失败/超时] {_last_error}")
        return ""
    except requests.exceptions.ConnectionError:
        _set_last_error(f"无法连接到模型服务 (请检查 Base URL: {config.LLM_BASE_URL} 是否正常运行)")
        print(f"[LLM连接失败] {_last_error}")
        return ""
    except Exception as e:
        _set_last_error(f"调用失败: {e}")
        print(f"[LLM异常] {_last_error}")
        return ""


def _normalize_rewrite_language(language: str, original_text: str = "") -> str:
    """
    智能语言判定：
    1. 显式指定 'en' / '英文' / '英语' 时强制输出纯正英语 ('en')；
    2. 显式指定 'zh' / '中文' 时强制输出地道中文 ('zh')；
    3. 为 'auto'、为空或未指定时：智能检测素材主要语言。若素材中英文字母/单词数显著多于汉字，自动匹配为 'en'；否则默认 'zh'。
    """
    val = str(language or "auto").strip().lower()
    if val in ("en", "english", "en-us", "en-gb", "us", "英文", "英语"):
        return "en"
    if val in ("zh", "zh-cn", "chinese", "中文"):
        return "zh"

    # auto 智能判定素材主要语种
    if original_text:
        zh_count = len(re.findall(r'[\u4e00-\u9fa5]', original_text))
        en_words = len(re.findall(r'[a-zA-Z]{2,}', original_text))
        if en_words > 6 and en_words > zh_count * 1.5:
            return "en"
    return "zh"


def _extract_versions_json(raw_output: str, lang: str = "zh") -> list:
    """
    超强容错提取 5 套改写方案（多级解析与正则逐项抢救）：
    1. 剥离 Markdown 围栏 (```json ... ```) 与前后闲聊。
    2. 尝试标准 json.loads() 与尾随逗号自动修复。
    3. 若全局 JSON 解析失败，逐个对象使用独立正则抓取提取（确保单项语法错误不影响其他 4 套方案）。
    4. 若大模型输出为非 JSON 纯文本格式，自动按方案标识/风格名切分。
    """
    if not raw_output or not raw_output.strip():
        return []

    clean = raw_output.strip()
    clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\s*```$", "", clean)
    clean = clean.strip()

    zh_styles = [
        {"id": 1, "name": "🛠️ 硬核干货版", "stage": "硬核干货 · 深度拆解", "hook": "深度切入核心功能、解决的具体痛点与底层原理"},
        {"id": 2, "name": "💡 冷眼观察版", "stage": "行业洞察 · 逆向思考", "hook": "内行视角戳破行业炒作与盲从，冷静提出反常识真相"},
        {"id": 3, "name": "📌 极简省流版", "stage": "核心事实 · 高效速览", "hook": "3~5 句话直陈最核心事实、关键数据与突发变化"},
        {"id": 4, "name": "🧵 实战避坑版", "stage": "实操手册 · 避坑指南", "hook": "以同行实操视角直接点出暗坑、配置盲区或实操建议"},
        {"id": 5, "name": "🤔 开放思辨版", "stage": "两难选择 · 深度思辨", "hook": "抛出有门槛的真实两难抉择或思维实验，引发深度思考"},
    ]
    en_styles = [
        {"id": 1, "name": "🛠️ Tool Deep-Dive", "stage": "Concrete Utility", "hook": "Core pain point solved, mechanics, and concrete teardown"},
        {"id": 2, "name": "💡 Contrarian Take", "stage": "Independent Thinking", "hook": "Sober skepticism cutting through hype with contrarian insight"},
        {"id": 3, "name": "📌 TL;DR Summary", "stage": "Punchy Briefing", "hook": "3-5 line punchy briefing of core facts and key takeaways"},
        {"id": 4, "name": "🧵 Playbook & Gotchas", "stage": "Actionable Best Practices", "hook": "Hard-won practical advice, pitfalls, and builder lessons"},
        {"id": 5, "name": "🤔 Open Dilemma", "stage": "Community Debate", "hook": "Thoughtful trade-off scenario inviting high-signal replies"},
    ]
    default_styles = en_styles if lang == "en" else zh_styles

    # 1. 尝试全局候选 JSON 解析
    candidates = []
    m_vers = re.search(r'\{[\s\S]*"versions"[\s\S]*\}', clean)
    if m_vers:
        candidates.append(m_vers.group(0))
    m_arr = re.search(r'\[\s*\{[\s\S]*\}\s*\]', clean)
    if m_arr:
        candidates.append(m_arr.group(0))
    candidates.append(clean)

    for cand in candidates:
        for text_attempt in [cand, re.sub(r',\s*([\]}])', r'\1', cand)]:
            try:
                parsed = json.loads(text_attempt)
                vers = []
                if isinstance(parsed, dict) and "versions" in parsed and isinstance(parsed["versions"], list):
                    vers = parsed["versions"]
                elif isinstance(parsed, list):
                    vers = parsed
                if len(vers) >= 2:
                    return vers
                elif len(vers) == 1 and not re.search(r'"id"\s*:\s*[2-5]', clean):
                    return vers
            except Exception:
                continue

    # 2. 逐对象独立提取 (Object-by-Object Regex Salvage，防止个别单项错误拖累全部)
    salvaged = []
    obj_matches = re.finditer(r'\{[^{}]*?"id"\s*:\s*([1-5])[\s\S]*?(?=\n\s*\{|\n\s*\]|\Z)', clean)
    for m in obj_matches:
        block = m.group(0).strip()
        if not block.endswith("}"):
            block += "}"
        try:
            fixed_block = re.sub(r',\s*([\]}])', r'\1', block)
            obj = json.loads(fixed_block)
            if isinstance(obj, dict) and obj.get("content"):
                salvaged.append(obj)
                continue
        except Exception:
            pass

        # 正则提取单项字段
        vid_match = re.search(r'"id"\s*:\s*([1-5])', block)
        vid = int(vid_match.group(1)) if vid_match else len(salvaged) + 1

        style_match = re.search(r'"style_name"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
        style_name = style_match.group(1) if style_match else default_styles[vid - 1]["name"]

        stage_match = re.search(r'"funnel_stage"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
        funnel_stage = stage_match.group(1) if stage_match else default_styles[vid - 1]["stage"]

        hook_match = re.search(r'"hook"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
        hook = hook_match.group(1) if hook_match else default_styles[vid - 1]["hook"]

        algo_match = re.search(r'"algo_advantage"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
        algo_advantage = algo_match.group(1) if algo_match else ""

        # 提取 content
        content = ""
        c_m = re.search(r'"content"\s*:\s*"([\s\S]*?)"(?=\s*,\s*"(?:tags|char_count|algo_advantage)"|\s*\})', block)
        if not c_m:
            c_m = re.search(r'"content"\s*:\s*"([\s\S]*?)"', block)
        if c_m:
            content = c_m.group(1).replace('\\n', '\n').replace('\\"', '"').replace('\\\\', '\\')

        # 提取 tags
        tags = []
        tags_m = re.search(r'"tags"\s*:\s*(\[[^\]]*\])', block)
        if tags_m:
            try:
                tags = json.loads(tags_m.group(1))
            except Exception:
                tags = re.findall(r'#[\w\u4e00-\u9fa5]+', tags_m.group(1))

        if content or style_name:
            salvaged.append({
                "id": vid,
                "style_name": style_name,
                "funnel_stage": funnel_stage,
                "hook": hook,
                "algo_advantage": algo_advantage,
                "content": content,
                "tags": tags
            })

    if len(salvaged) >= 2:
        return salvaged

    # 3. 纯文本方案切分 (Fallback by text headers)
    split_pattern = r'(?:(?:\n|\A)(?:方案|版本|Version)\s*[1-5一二三四五]|【[🛠️💡📌🧵🤔][^】]+】|【(?:方案|版本|Version)\s*[1-5一二三四五][^】]*】)'
    text_blocks = re.split(split_pattern, clean, flags=re.IGNORECASE)
    headers = re.findall(split_pattern, clean, flags=re.IGNORECASE)
    if len(text_blocks) > 1 and len(headers) >= 1:
        text_vers = []
        for i, b in enumerate(text_blocks[1:]):
            b_str = b.strip()
            if not b_str:
                continue
            hdr = headers[i].strip() if i < len(headers) else f"方案{i+1}"
            text_vers.append({
                "id": i + 1,
                "style_name": hdr.strip('【】').strip(),
                "content": b_str,
                "tags": []
            })
        if len(text_vers) >= 2:
            return text_vers

    return salvaged if salvaged else []


def _resolve_length_target(target_len_str: str, is_premium: bool = True, custom_instruction: str = "") -> dict:
    raw = str(target_len_str or "").strip().lower()
    if raw in ["280", "short", "短推", "短"]:
        tier = "280"
        zh_rule = "【字数要求】：所有方案推文正文严格控制在 280 字符以内（<= 280 字符，绝对不得超过 280 字符，短小精练，零废话）。"
        en_rule = "【LENGTH LIMIT】：Every post must strictly stay within 280 characters total (<= 280 chars, zero filler)."
        is_long = False
    elif raw in ["1000", "long", "长帖"]:
        tier = "1000"
        zh_rule = "【字数要求】：所有方案推文正文控制在 1000 字以内（<= 1000 字，根据素材事实自然阐述，讲透即止，无需刻意硬凑写满，但最高绝对不可超 1000 字）。"
        en_rule = "【LENGTH LIMIT】：Every post must stay within 1000 words maximum (<= 1000 words, natural pacing, no artificial fluff)."
        is_long = True
    elif raw in ["1500", "column", "专栏"]:
        tier = "1500"
        zh_rule = "【字数要求】：所有方案推文正文控制在 1500 字以内（<= 1500 字，根据素材事实自然阐述，讲透即止，无需刻意硬凑写满，但最高绝对不可超 1500 字）。"
        en_rule = "【LENGTH LIMIT】：Every post must stay within 1500 words maximum (<= 1500 words, no artificial fluff)."
        is_long = True
    elif raw in [">=1500", ">1500", "1500+", "2000", "超长", "mega"]:
        tier = ">=1500"
        zh_rule = "【字数要求】：所有方案推文正文展开为 1500 字以上的超长深度长文（>= 1500 字，充实展开事实细节与深度推演）。"
        en_rule = "【LENGTH REQUIREMENT】：Every post should be an in-depth breakdown reaching 1500+ words."
        is_long = True
    else:  # "500" 默认
        tier = "500"
        zh_rule = "【字数要求】：所有方案推文正文控制在 500 字以内（<= 500 字，根据素材事实自然阐述，讲透即止，无需刻意硬凑写满，但最高绝对不可超 500 字）。"
        en_rule = "【LENGTH LIMIT】：Every post must stay within 500 words maximum (<= 500 words, natural pacing, no artificial fluff)."
        is_long = True

    timeout_pass1 = 65 if tier in ["1000", "1500", ">=1500"] else 45
    timeout_pass2 = 50 if tier in ["1000", "1500", ">=1500"] else 35

    return {
        "tier": tier,
        "is_long": is_long,
        "zh_rule": zh_rule,
        "en_rule": en_rule,
        "timeout_pass1": timeout_pass1,
        "timeout_pass2": timeout_pass2,
    }


def _humanize_rewrite_versions(
    versions: list,
    original_text: str,
    lang: str,
    include_tags: bool,
    include_emojis: bool,
    style: str,
    custom_instruction: str = "",
    is_premium: bool = False,
    target_length: str = "500",
) -> tuple:
    """
    嵌入式 Humanizer 二次去味润色 Pass（严格对应 humanizer SKILL.md 四步审稿法）：
    统一批量审查 5 套改写初稿中的 §1-§22 AI 写作破绽并改写为自然人话，保留核心事实与各自视角，绝不编造信息。
    返回 (polished_versions, pass2_applied)。
    """
    if not versions:
        return versions, False

    draft_items = [
        {
            "id": v.get("id", idx + 1),
            "style_name": v.get("style_name", ""),
            "content": v.get("content", ""),
        }
        for idx, v in enumerate(versions)
    ]

    target = str(target_length or "500").strip().lower()
    if target in ["280", "short", "短", "短推"]:
        is_long_mode = False
    elif target in ["500", "1000", "1500", ">=1500", ">1500", "1500+"]:
        is_long_mode = True
    else:
        has_long_drafts = any(len(str(v.get("content", ""))) > 260 for v in versions)
        long_kw = ["长", "字", "篇", "详细", "展开", "深度", "拆解", "多写", "long", "expand", "detail"]
        user_wants_long = bool(custom_instruction and any(k in custom_instruction.lower() for k in long_kw))
        is_long_mode = bool(is_premium and (has_long_drafts or user_wants_long))

    if lang == "en":
        if is_long_mode:
            len_rule = f"Account is X Premium long-form mode (target length tier: {target} words, NO 280-char limit): keep detailed breakdowns, facts, reasoning, and substantial length intact{f' satisfying user direction: {custom_instruction}' if custom_instruction else ''}; do NOT compress or trim down long-form posts."
            para_rule = "Maintain clean, readable multi-paragraph structure (at least 1 blank line \\n\\n between beats); do NOT collapse or cut paragraphs."
        elif is_premium:
            len_rule = "Account is X Premium (NO 280-char limit): keep every fact and concrete reasoning intact without squeezing into 280 chars, while cutting filler."
            para_rule = "Keep clean paragraph spacing (at least 1 blank line \\n\\n between beats)."
        else:
            len_rule = "Keep each post <= 260 chars total." if style != "thread" else "Keep concise punchy X pacing."
            para_rule = "Keep clean paragraph spacing (at least 1 blank line \\n\\n between beats)."
        emoji_rule = "Keep at most 1-2 natural emojis only if helpful." if include_emojis else "Zero emojis."
        tag_rule = "Do NOT add #hashtags inside 'content' (tags are attached separately)."
        custom_line = f"\nAdditional direction (HIGHEST PRIORITY): {custom_instruction}" if custom_instruction else ""
        humanizer_sys = f"""You are a senior Humanizer editor reviewing 5 draft X/Twitter posts.
Rewrite every draft so it passes strict AI-pattern inspection without losing any real facts, numbers, quotes, or the draft's distinct angle.

Eliminate ALL of these AI writing tells on sight:
- §1 Not X but Y (ALL forms): cut "not X but Y", "not just X, it's Y", "X, not Y" / "a taunt, not a trial" / "the funnel, not the customer", AND split-sentence contrasts ("didn't happen by accident. It got priced."). Just state what happened directly.
- §2 One-line closers & fragments: cut dramatic punchline fragments like "Bold business model.", "Let that sink in.", "Read that again.", "That distinction matters.". End naturally on a concrete detail or direct question.
- §3 Deep-sounding clichés: cut "at its core", "what really matters", "X becomes a trap".
- §4 Staged run-ups: cut "Honestly?", "Here's the thing:", "Real talk:", "Let's break this down", "Look,". Start straight with the observation or number.
- §5 Strawman defenses: cut "I'm not saying...", "To be clear...", "Don't get me wrong".
- §6 Forced triads: collapse gratuitous 3-item lists / 3 parallel sentences into uneven natural phrasing.
- §8 Universal dashes: ZERO em dashes (—), en dashes (–), or `--`. Use periods, commas, or parentheses instead.
- §12-§18 AI words & inflation: cut "delve", "crucial", "pivotal", "testament", "landscape", "showcase", "underscore", "game-changer", "boasts", "serves as", "unlock the power".
- §19-§20 Bold labels & decoration: zero markdown `**bold**` labels or `🚀 **Label:**` lists.
- §21 Forced interaction closers: STRICTLY cut "What do you think?", "Have you experienced this?", "Agree or disagree?", "Are you seeing this in your team?". Stop cleanly on the punchline or concrete fact.
- §22 Chatbot wrappers & fabricated scenes: zero greetings; do NOT invent fake specific weekdays/times (like "Tuesday at 9am") not in the source.
- §23 Corporate categorizations: cut forced parallel categories ("Security: ... Maintenance: ..."). Use natural flowing narrative prose.

Constraints:
- English only. {para_rule} Zero http/https URLs.
- {len_rule} {emoji_rule} {tag_rule}{custom_line}
- Preserve exact IDs. Output strictly valid JSON: {{"versions": [{{"id": 1, "content": "..."}}, ...]}}"""
        user_extra = f"【CRITICAL USER DIRECTION (preserve full depth & length, zero compression)】: {custom_instruction}\n\n" if custom_instruction else ""
        humanizer_user = (
            f"{user_extra}Source facts (do not invent unstated timestamps or fictional details):\n{original_text[:2500]}\n\n"
            f"Draft posts to humanize:\n{json.dumps(draft_items, ensure_ascii=False)}"
        )
    else:
        if is_long_mode:
            len_rule = f"当前账号为 X Premium 会员长推/深度模式（已明确设定目标篇幅为【{target}】字档位）：严格保留长文事实、深度推演与充分篇幅{f'，切实执行用户要求：{custom_instruction}' if custom_instruction else ''}，各版本均须保留应有体量，严禁大幅精简压缩回短推！"
            para_rule = "保持层次分明、呼吸感良好的自然段落（用 \\n\\n 空行分隔），切忌强行删减压缩篇幅"
        elif is_premium:
            len_rule = "当前账号为 X Premium 会员（无 280 字符限制）：保留充分的真实细节、逻辑与自然节奏，无需硬压到 280 字内，但也严禁凑字数说废话。"
            para_rule = "保留自然短段落并用 \\n\\n 空行分隔，不要挤成一整块"
        else:
            len_rule = "单条正文不超过 240 字（受 280 字符物理上限约束）。" if style != "thread" else "保持简短有力的 X 节奏。"
            para_rule = "必须保留 2-3 个短段落并用 \\n\\n 空行分隔，不要挤成一整块"
        emoji_rule = "最多自然保留 1-2 个应景 Emoji，禁止滥用符号。" if include_emojis else "不使用任何 Emoji。"
        custom_line = f"\n额外核心约束（最高优先级）：{custom_instruction}" if custom_instruction else ""
        humanizer_sys = f"""你是遵循 Humanizer 审稿标准的资深中文 X(Twitter) 人类编辑。请逐条检查这 5 篇推文初稿，去掉全部 AI 写作痕迹与虚假摆拍感，改写成真实博主随手敲出来的高质量口吻。严格基于原素材事实、数字创作，禁止虚构“隔壁老王/小张/保温杯枸杞”等模板人设，也禁止使用烂大街的网络俗套梗。

必须当场清除以下全部 AI 破绽：
- §1 对比套句：删掉一切“不是…而是…”、“不只是…更是…”、“与其说…不如说…”、反问对比“这叫X还是叫Y”，直接把观点和事实说出来。
- §2 装深沉金句与俗套收尾：删掉“时代变了”、“这才是关键”、“值得深思”、“算盘打得响”、“反转来得太快就像龙卷风”、“感动到哭”等 AI 结尾口号，就在最后一个具体事实或自然提问处收住。
- §4 刻意铺垫起手：删掉开头的“说实话，/讲真，/老实说，/试想一下，/有一说一，/不吹不黑，”，直接用具体数字、规则变化或当场吐槽开句。
- §5 虚空反驳：删掉“我不是说…但…”、“先别急着…”等自问自答废话。
- §6 强行三连排比：把工整对称的三段式排比、三要点清单改回长短交错的自然口语。
- §8 滥用破折号：绝对禁止出现 `——`、`—` 或 `--`，改用逗号或句号断句。
- §12-§18 AI 腔与公文宣发词：清除“赋能、重塑、印证了、标志着、本质上、归根结底、耐人寻味、在当今数字化时代、综上所述、不仅如此”。
- §19-§20 格式化装饰：绝对禁止 `**加粗**`、禁止 `- **标签：**` 列表格式。
- §21 机械互动提问：坚决删掉末尾一切“你怎么看？”、“你踩过坑吗？”、“你感受到了吗？”、“你的选择是什么？”、“你们团队开始用了吗？”，交代完事实或观点干净利落收尾。
- §22 客服废话：禁止任何寒暄或解释性外围文本。
- §23 教科书分点：坚决清除“在版权上... 在安全上... 在维护性上...”等公文八股分类，改用自然连贯的真人一线叙事讲述。

约束要求：
- 全程简体中文；{para_rule}；禁止正文放 http/https 外链，不要在正文里重复附带 #标签。
- {len_rule} {emoji_rule}{custom_line}
- 严格保留每个 id，只输出合法 JSON：{{"versions": [{{"id": 1, "content": "..."}}, ...]}}"""
        user_extra = f"【用户核心补充要求（最高优先级，去味时务必保留字数与深度，严禁精简压缩缩水）】：\n{custom_instruction}\n\n" if custom_instruction else ""
        humanizer_user = (
            f"{user_extra}原始参考事实（严格围绕这些真实信息创作，不要杜撰“老王/小张”等假角色）：\n{original_text[:2500]}\n\n"
            f"待去味润色的 5 条初稿：\n{json.dumps(draft_items, ensure_ascii=False)}"
        )

    pass2_timeout = 50 if is_long_mode else 35
    raw_polished, err_msg = _invoke_llm(humanizer_sys, humanizer_user, temperature=0.72, timeout=pass2_timeout)
    if err_msg or not raw_polished:
        return versions, False

    polished_list = _extract_versions_json(raw_polished, lang=lang)
    if not polished_list:
        return versions, False

    by_id = {}
    for idx, item in enumerate(polished_list):
        if isinstance(item, dict) and item.get("content"):
            key = item.get("id", idx + 1)
            by_id[key] = str(item.get("content")).strip()

    if not by_id:
        return versions, False

    updated = []
    for idx, v in enumerate(versions):
        v_copy = dict(v)
        vid = v_copy.get("id", idx + 1)
        new_content = by_id.get(vid) or (str(polished_list[idx].get("content")).strip() if idx < len(polished_list) and isinstance(polished_list[idx], dict) else "")
        if new_content:
            v_copy["content"] = new_content
        updated.append(v_copy)
    return updated, True


def rewrite_tweet(
    original_text: str,
    style: str = "all",
    include_tags: bool = True,
    include_emojis: bool = True,
    include_cta: bool = True,
    custom_instruction: str = "",
    language: str = "zh",
    is_premium: bool = None,
    target_length: str = "500",
) -> dict:
    """
    智能推特爆款改写引擎 (Humanizer 双轮去味版)：
    Pass 1 按 5 种差异化人类创作者视角生成初稿；
    Pass 2 内置 Humanizer §1-§22 审稿润色 + 本地硬规则清洗，确保达到真人水准。
    自动依据账号是否为 X Premium 会员与目标篇幅（280, 500, 1000, 1500, >=1500）动态调整字数要求与深度。
    支持输出语言选择：'zh'（默认中文） / 'en'（英文）。
    """
    has_custom_key = config.LLM_API_KEY and config.LLM_API_KEY != "your_api_key_here" and not config.LLM_API_KEY.startswith("sk-xxxx")
    if not has_custom_key:
        return {"success": False, "error": "未配置有效的 API Key，请在【参数设置】中配置 LLM API"}

    if is_premium is None:
        is_premium = bool(getattr(config, "TWITTER_IS_PREMIUM", False))
    lang = _normalize_rewrite_language(language, original_text=original_text)

    len_info = _resolve_length_target(target_length, is_premium, custom_instruction)

    if lang == "en":
        style_desc_map = {
            "all": "Output 5 authentically human X posts written like a real builder telling a concrete story (zero PR fluff & zero AI clichés):\n1. [🛠️ The Trench Story] (1st-person narrative from the codebase/office. What actually broke, real mechanics, and the unvarnished reality behind the numbers)\n2. [💡 The Reality Check] (Sober insider piercing the hype. No buzzwords. Calling out the hidden trade-offs that management overlooks)\n3. [📌 No-Fluff Briefing] (3-4 punchy lines delivering the exact facts and what it changes right now. Zero fluff, preamble, or throat-clearing)\n4. [🧵 War Story & Gotchas] (Pure practitioner venting and post-mortem. The exact traps, silent runtime bugs, and review headaches this creates)\n5. [🤔 Uncomfortable Future] (A vivid, plausible scenario 3-5 years out that reveals the systemic cost. Leaves the reader with chills)",
            "viral": "Focus on [🛠️ The Trench Story]: 1st-person practitioner narrative, solving real bottlenecks, high bookmark value.",
            "humor": "Focus on [💡 The Reality Check]: sober skepticism poking holes in industry hype and groupthink.",
            "insight": "Focus on [🛠️ The Trench Story]: unpack underlying mechanics and trade-offs in conversational prose.",
            "curiosity": "Focus on [🧵 War Story & Gotchas]: practical traps, edge cases, and actionable advice.",
            "thread": "Focus on [🤔 Uncomfortable Future]: a genuine trade-off question that demands a thoughtful stance."
        }
        style_guide = style_desc_map.get(style, style_desc_map["all"])

        elements = []
        if include_emojis:
            elements.append("Use 1-2 restrained emojis naturally where fitting (never decorative bullet lists).")
        else:
            elements.append("Do NOT use emojis; keep clean plain text.")
        if include_tags:
            elements.append("Include 1-3 relevant English X hashtags in JSON 'tags' (e.g., #Tech, #BuildInPublic, #Dev).")
        else:
            elements.append("Do NOT include any #hashtags anywhere in 'content', and set JSON 'tags' to [].")
        if include_cta:
            elements.append("End naturally on an intriguing technical observation or wry thought (STRICT BAN on generic questions like 'What do you think?').")
        else:
            elements.append("Stop cleanly on the final concrete detail or punchline without tacking on questions or slogans.")

        elements.append(len_info["en_rule"])
        if custom_instruction:
            elements.append(f"Additional user direction (execute entirely in English, HIGHEST PRIORITY): {custom_instruction}")

        elements_text = "\n".join([f"- {e}" for e in elements])
        en_tags_1 = json.dumps(["#Tech", "#Tools"] if include_tags else [])
        en_tags_2 = json.dumps(["#Insights", "#Thinking"] if include_tags else [])
        en_tags_3 = json.dumps(["#TLDR", "#News"] if include_tags else [])
        en_tags_4 = json.dumps(["#Dev", "#BestPractices"] if include_tags else [])
        en_tags_5 = json.dumps(["#Discussion", "#X"] if include_tags else [])

        system_prompt = f"""You are an authentic, influential software engineer and builder posting on Twitter (X). Your followers love you because you sound like an actual human in the trenches sharing real experiences, observations, and war stories—never like a corporate marketer, PR spokesperson, or AI bot.

[CORE OBJECTIVE: WRITE LIKE A REAL HUMAN TELLING A STORY]
Transform the source material into 5 distinct, high-signal, deeply human Twitter posts:
1. [🛠️ The Trench Story]: 1st-person narrative from the codebase/office. Real mechanics, what actually broke, what nobody mentions about the numbers.
2. [💡 The Reality Check]: Sober insider piercing the hype. No buzzwords. Calling out the hidden trade-offs that management overlooks.
3. [📌 No-Fluff Briefing]: 3-4 punchy lines delivering the exact facts and what it changes right now. Zero fluff or preamble.
4. [🧵 War Story & Gotchas]: Pure practitioner venting and post-mortem. The exact traps, silent runtime bugs, and review headaches this creates.
5. [🤔 Uncomfortable Future]: A vivid, plausible scenario 3-5 years out that reveals the systemic cost. Leaves the reader with chills.

[CRITICAL IRON RULES (ZERO AI WRITING TELLS)]:
1. STRICT BAN ON CHEAP CLOSING QUESTIONS: NEVER end with "What do you think?", "Have you experienced this?", "Agree or disagree?", "Are you seeing this in your team?". Stop cleanly on the punchline, cold fact, or dark irony.
2. ZERO corporate bulleted breakdowns (e.g. "Security: ... Maintenance: ..."). State things as natural flowing sentences.
3. ZERO staged openers ("Honestly?", "Here's the thing:", "Real talk:", "Let's unpack this").
4. NEVER use "Not X but Y" structures ("it's not X, it's Y", "not just X, but Y", "X rather than Y").
5. ZERO em-dashes (—), en-dashes (–), or `--`, and ZERO `**bold**` markdown formatting.
6. Visual Rhythm: short natural sentences separated by blank lines (\\n\\n), readable on mobile. Never place http/https URLs inside "content".

[Rewrite Style Focus]:
{style_guide}

[Format & Element Requirements]:
{elements_text}

Output STRICTLY valid JSON matching this schema (no commentary outside JSON):
{{
  "versions": [
    {{
      "id": 1,
      "style_name": "🛠️ The Trench Story",
      "funnel_stage": "Practitioner Narrative",
      "hook": "1st-person codebase perspective on the real mechanics and friction",
      "algo_advantage": "High Bookmark rate & technical credibility",
      "content": "Conversational 1st-person narrative from the trenches explaining the real mechanics",
      "tags": {en_tags_1}
    }},
    {{
      "id": 2,
      "style_name": "💡 The Reality Check",
      "funnel_stage": "Piercing the Hype",
      "hook": "Sober insider tearing down PR fluff and management illusions",
      "algo_advantage": "High Quote Tweet rate & authoritative reach",
      "content": "Sharp, rational critique of industry narratives with zero PR fluff",
      "tags": {en_tags_2}
    }},
    {{
      "id": 3,
      "style_name": "📌 No-Fluff Briefing",
      "funnel_stage": "Punchy Briefing",
      "hook": "3-4 lines delivering the raw numbers and immediate change cleanly",
      "algo_advantage": "Top completion rate & low-friction reads",
      "content": "Punchy, scannable briefing with zero filler or throat-clearing",
      "tags": {en_tags_3}
    }},
    {{
      "id": 4,
      "style_name": "🧵 War Story & Gotchas",
      "funnel_stage": "War Stories & Post-Mortem",
      "hook": "Hard-won practitioner post-mortem on hidden traps and silent bugs",
      "algo_advantage": "Peer discussion magnet",
      "content": "Builder-to-builder war story and hard-won gotchas worth knowing",
      "tags": {en_tags_4}
    }},
    {{
      "id": 5,
      "style_name": "🤔 Uncomfortable Future",
      "funnel_stage": "Systemic Consequence",
      "hook": "Chilling 3-5 year projection of the unstated systemic costs",
      "algo_advantage": "Deep nested reply trees",
      "content": "Clean framing of systemic trade-offs leaving the reader with a stark realization",
      "tags": {en_tags_5}
    }}
  ]
}}"""
        en_user_extra = f"【CRITICAL USER DIRECTION (HIGHEST PRIORITY - MUST EXECUTE STRICTLY)】:\n{custom_instruction}\n\n" if custom_instruction else ""
        user_prompt = f"{en_user_extra}Rewrite the following source material into 5 distinct, genuinely human English X posts (narrative storytelling, zero corporate/AI tone):\n\n{original_text}"
    else:
        style_desc_map = {
            "all": "请把素材转化为 5 套真正像活人在信息流里讲述真实事情的中文推特帖（彻底摒弃自媒体公文与AI客服腔）：\n1. 【🛠️ 现场讲述版】（像工位亲历一样，用第一人称把真实场景、底层机制与痛点细节讲透）\n2. 【💡 戳破幻觉版】（老油条视角，冷静撕下营销公关外衣，把台面下的骨感现实抖出来）\n3. 【📌 人话省流版】（3~5 句话直陈最关键数据与根本变化，交代完结论就走，干净利落）\n4. 【🧵 踩坑实录版】（同行吐槽复盘口吻，直接点出生产环境里最容易踩雷暴雷的具体暗坑）\n5. 【🤔 细思极恐版】（把事实推演到一个具体的现实冲突困境中，呈现系统性代价，留白引人深思）",
            "viral": "主打【🛠️ 现场讲述版】：第一人称一线视角，讲透真实机制与痛点，高书签收藏率",
            "humor": "主打【💡 戳破幻觉版】：老手视角冷眼撕碎狂欢，逻辑严密言辞犀利",
            "insight": "主打【🛠️ 现场讲述版】：内行大白话拆透底层门道，充实展开真实细节",
            "curiosity": "主打【🧵 踩坑实录版】：从真实踩雷细节切入，给出不可替代的实战反思",
            "thread": "主打【🤔 细思极恐版】：抛出具体的场景现实困境，激发高质量同行深思"
        }
        style_guide = style_desc_map.get(style, style_desc_map["all"])

        elements = [
            "【输出语言铁律】：每一版正文(\"content\")与标签(\"tags\")必须 100% 使用地道自然的简体中文；外文素材请消化事实后用中文重新创作"
        ]
        if include_emojis:
            elements.append("克制使用 1-2 个自然 Emoji 点缀分段即可，严禁把 Emoji 当项目符号排成列表")
        else:
            elements.append("不使用 Emoji，保持干净纯文本质感")
        if include_tags:
            elements.append("在 JSON 'tags' 中给出 1-3 个精准中文话题标签（如 #科技 #开发 #独立开发），不要强行堆砌")
        else:
            elements.append("严禁在正文或 tags 中附带任何 #话题标签，JSON 中 tags 返回空数组 []")
        if include_cta:
            elements.append("结尾自然留一句耐人寻味的技术留白或幽默调侃（绝对禁止机械提问）")
        else:
            elements.append("讲完最后一个关键细节或反讽就干脆收手，绝对不硬憋提问或喊口号")

        elements.append(len_info["zh_rule"])
        if custom_instruction:
            elements.append(f"用户额外指令约束（最高优先级）：{custom_instruction}")

        elements_text = "\n".join([f"- {e}" for e in elements])
        zh_tags_1 = json.dumps(["#科技", "#工具"] if include_tags else [], ensure_ascii=False)
        zh_tags_2 = json.dumps(["#思考", "#行业"] if include_tags else [], ensure_ascii=False)
        zh_tags_3 = json.dumps(["#速报", "#热点"] if include_tags else [], ensure_ascii=False)
        zh_tags_4 = json.dumps(["#避坑", "#实战"] if include_tags else [], ensure_ascii=False)
        zh_tags_5 = json.dumps(["#探讨", "#未来"] if include_tags else [], ensure_ascii=False)

        zh_len_rule = len_info["zh_rule"]

        system_prompt = f"""你是一个常年在 Twitter/X 活跃的高粉科技博主兼资深工程师。推友关注你是因为你说话像个活人，像在推特信息流里跟朋友聊天讲述，极度反感自媒体公文套话和 AI 客服腔。

【最核心要求：像一个活人在讲一件具体的事（亲历叙事感 + 局内人视角）】
请把素材改写为 5 套风格迥异、有极强活人讲述感的推特帖：
1. 【🛠️ 现场讲述版】：像你在工位或项目一线亲历一样，用第一人称把真实场景、底层机制与痛点细节讲出来。
2. 【💡 戳破幻觉版】：老油条视角，冷静撕下外行公关炒作的外衣，把台面下的骨感现实或反直觉真相抖出来。
3. 【📌 人话省流版】：3~5 句话。交代清最关键的数字与事实，没有一句废话铺垫，交代完直接收手。
4. 【🧵 踩坑实录版】：同行交流吐槽口吻，直接点出真实场景里最恶心、最容易暴雷的几个具体暗坑。
5. 【🤔 细思极恐版】：把这个事实推演到一个具体的现实困境中，呈现真实冲突，留白引发深思。

【死命令（绝对禁止以下行为）】：
1. 【绝对禁止任何自媒体客服提问结尾】：绝对不准在末尾写“你怎么看？”、“你踩过坑吗？”、“你感受到了吗？”、“你的选择是什么？”、“你们团队开始用了吗？”！讲完最后一个事实或嘲讽，直接收尾！
2. 【绝对禁止公文分点排比】：严禁“在版权上...在安全上...在维护性上...”这种教科书八股文排比句！真人发推都是长短句错落的自然讲述。
3. 【绝对禁止 AI 装深沉套词】：严禁“先冷静”、“综上所述”、“本质上”、“不得不说”、“值得深思”、“让我们拭目以待”。
4. 【绝对禁止 `**加粗**` 标签】：推特正文严禁 Markdown `**加粗**`，保持手机手打纯文本质感。
5. 【外链与字数】：正文绝不放 http/https 链接（如需指路只写“链接放评论区”）；{zh_len_rule}。

【5 套方案风格定位】：
{style_guide}

【格式与元素要求】：
{elements_text}

请严格输出合法 JSON（不要在 JSON 外输出任何闲聊）：
{{
  "versions": [
    {{
      "id": 1,
      "style_name": "🛠️ 现场讲述版",
      "funnel_stage": "亲历叙事 · 现场还原",
      "hook": "工位一线亲历视角，拆解真实机制与痛点细节",
      "algo_advantage": "极高书签收藏率与内行真实感",
      "content": "第一人称现场讲述，拆解底层逻辑与具体机制，自然有力",
      "tags": {zh_tags_1}
    }},
    {{
      "id": 2,
      "style_name": "💡 戳破幻觉版",
      "funnel_stage": "局内视角 · 撕碎泡沫",
      "hook": "老油条视角戳破表面炒作，直陈台面下的骨感真相",
      "algo_advantage": "高引用转发与权威博主背书",
      "content": "冷静内行、撕碎公关包装，直切利益点与反直觉事实，收尾利落",
      "tags": {zh_tags_2}
    }},
    {{
      "id": 3,
      "style_name": "📌 人话省流版",
      "funnel_stage": "核心事实 · 高效速览",
      "hook": "3~5 句话直陈最关键数据与根本变化，说完即止",
      "algo_advantage": "极高完读率，冷启动最快",
      "content": "短狠利落，交代清关键数字、事实与影响，说完就走",
      "tags": {zh_tags_3}
    }},
    {{
      "id": 4,
      "style_name": "🧵 踩坑实录版",
      "funnel_stage": "翻车复盘 · 避坑指南",
      "hook": "同行实操吐槽，直击最容易暴雷的暗坑与细节",
      "algo_advantage": "高收藏率与技术实战追问",
      "content": "同行吐槽口吻，直戳真实场景最容易翻车的几个暗坑与注意事项",
      "tags": {zh_tags_4}
    }},
    {{
      "id": 5,
      "style_name": "🤔 细思极恐版",
      "funnel_stage": "现实困境 · 深度推演",
      "hook": "推演具体冲突场景与系统性代价，留白引人深思",
      "algo_advantage": "激发高质量多层级二级讨论链",
      "content": "具体冲突场景推演，呈现深层代价，留白发人深省",
      "tags": {zh_tags_5}
    }}
  ]
}}"""
        zh_user_extra = f"【特别强调：用户核心补充要求（最高优先级，必须严格贯彻执行）】：\n{custom_instruction}\n\n" if custom_instruction else ""
        user_prompt = f"{zh_user_extra}请将以下原始素材改写为 5 套像真人手打、有极强活人讲述感且完全杜绝 AI 味的中文推特帖（绝无客服提问结尾）：\n\n{original_text}"

    try:
        model_name = config.LLM_MODEL if config.LLM_MODEL else "deepseek-chat"
        raw_output, err_msg = _invoke_llm(system_prompt, user_prompt, temperature=0.85, timeout=len_info["timeout_pass1"])
        if err_msg:
            return {"success": False, "error": f"模型接口响应异常: {err_msg}"}

        versions = _extract_versions_json(raw_output, lang=lang)

        if not versions and raw_output:
            blocks = re.split(r'(?:版本\s*[1-5一二三四五]|Version\s*[1-5]|方案\s*[1-5]|###|\n---\n)', raw_output, flags=re.IGNORECASE)
            vid = 1
            default_tags = (["#Trending", "#X"] if lang == "en" else ["#热点", "#推特"]) if include_tags else []
            for b in blocks:
                b_clean = b.strip()
                if len(b_clean) > 20:
                    lines = b_clean.split("\n")
                    first_line = lines[0].strip()
                    body = "\n".join(lines[1:]).strip() if len(lines) > 1 else b_clean
                    default_title = f"Version {vid}" if lang == "en" else f"方案{vid} · 活人版"
                    style_title = first_line if len(first_line) < 35 else default_title
                    versions.append({
                        "id": vid,
                        "style_name": style_title,
                        "funnel_stage": "",
                        "hook": "Viral X Post Rewrite" if lang == "en" else "高完读率活人口吻",
                        "algo_advantage": "",
                        "content": body or b_clean,
                        "tags": list(default_tags),
                        "char_count": len(body or b_clean)
                    })
                    vid += 1

        if not versions:
            return {"success": False, "error": "模型未返回可识别的改写推文，请稍后重试"}

        # Pass 2: 嵌入式 Humanizer 批量审稿洗稿（移除残留 AI 破绽，按篇幅档位保护深度）
        versions, pass2_applied = _humanize_rewrite_versions(
            versions=versions,
            original_text=original_text,
            lang=lang,
            include_tags=include_tags,
            include_emojis=include_emojis,
            style=style,
            custom_instruction=custom_instruction,
            is_premium=is_premium,
            target_length=len_info["tier"],
        )

        zh_standard_defs = [
            {"id": 1, "name": "🛠️ 现场讲述版", "stage": "亲历叙事 · 现场还原", "hook": "工位一线亲历视角，拆解真实机制与痛点细节", "advantage": "极高书签收藏率与内行真实感"},
            {"id": 2, "name": "💡 戳破幻觉版", "stage": "局内视角 · 撕碎泡沫", "hook": "老油条视角戳破表面炒作，直陈台面下的骨感真相", "advantage": "高引用转发与权威博主背书"},
            {"id": 3, "name": "📌 人话省流版", "stage": "核心事实 · 高效速览", "hook": "3~5 句话直陈最关键数据与根本变化，说完即止", "advantage": "极高完读率，冷启动最快"},
            {"id": 4, "name": "🧵 踩坑实录版", "stage": "翻车复盘 · 避坑指南", "hook": "同行实操吐槽，直击最容易暴雷的暗坑与细节", "advantage": "高收藏率与技术实战追问"},
            {"id": 5, "name": "🤔 细思极恐版", "stage": "现实困境 · 深度推演", "hook": "推演具体冲突场景与系统性代价，留白引人深思", "advantage": "激发高质量多层级二级讨论链"},
        ]
        en_standard_defs = [
            {"id": 1, "name": "🛠️ The Trench Story", "stage": "Practitioner Narrative", "hook": "1st-person codebase perspective on the real mechanics and friction", "advantage": "High Bookmark rate & technical credibility"},
            {"id": 2, "name": "💡 The Reality Check", "stage": "Piercing the Hype", "hook": "Sober insider tearing down PR fluff and management illusions", "advantage": "High Quote Tweet rate & authoritative reach"},
            {"id": 3, "name": "📌 No-Fluff Briefing", "stage": "Punchy Briefing", "hook": "3-4 lines delivering the raw numbers and immediate change cleanly", "advantage": "High completion rate & rapid discovery"},
            {"id": 4, "name": "🧵 War Story & Gotchas", "stage": "War Stories & Post-Mortem", "hook": "Hard-won practitioner post-mortem on hidden traps and silent bugs", "advantage": "Peer discussion magnet"},
            {"id": 5, "name": "🤔 Uncomfortable Future", "stage": "Systemic Consequence", "hook": "Chilling 3-5 year projection of the unstated systemic costs", "advantage": "Deep nested reply trees"},
        ]
        standard_defs = en_standard_defs if lang == "en" else zh_standard_defs

        clean_versions = []
        for idx, v in enumerate(versions):
            raw_content = v.get("content", "").strip()
            # 确定性后置去味清洗（清除残余加粗、破折号、AI 对话头尾、弯引号等）
            content = sanitize_human_text(raw_content, is_multiline=True, lang=lang)
            tags = v.get("tags", []) if include_tags else []
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split() if t.strip()]
            norm_tags = [t if t.startswith("#") else f"#{t}" for t in tags] if (include_tags and tags) else []
            missing_tags = [t for t in norm_tags if t.lower() not in content.lower()]
            if missing_tags:
                content = f"{content}\n\n{' '.join(missing_tags)}"

            def_meta = standard_defs[idx] if idx < len(standard_defs) else {}
            style_name = v.get("style_name", "").strip()
            if not style_name or style_name in [f"方案{idx + 1}", f"Version {idx + 1}"]:
                style_name = def_meta.get("name", f"方案{idx + 1}")

            clean_versions.append({
                "id": v.get("id", idx + 1),
                "style_name": style_name,
                "funnel_stage": v.get("funnel_stage") or def_meta.get("stage", ""),
                "hook": v.get("hook") or def_meta.get("hook", "高完读率排版与黄金钩子"),
                "algo_advantage": v.get("algo_advantage") or def_meta.get("advantage", ""),
                "content": content,
                "tags": norm_tags,
                "char_count": len(content)
            })

        # 铁律兜底保护：确保 clean_versions 始终完整包含 5 套方案
        while len(clean_versions) < 5:
            missing_idx = len(clean_versions)
            def_meta = standard_defs[missing_idx]
            base_content = clean_versions[0]["content"] if clean_versions else original_text
            clean_versions.append({
                "id": missing_idx + 1,
                "style_name": def_meta["name"],
                "funnel_stage": def_meta["stage"],
                "hook": def_meta["hook"],
                "algo_advantage": def_meta.get("advantage", ""),
                "content": base_content,
                "tags": clean_versions[0]["tags"] if clean_versions else [],
                "char_count": len(base_content)
            })

        return {
            "success": True,
            "target_length": len_info["tier"],
            "language": lang,
            "humanized": pass2_applied,
            "is_premium": bool(is_premium),
            "versions": clean_versions,
            "model": model_name
        }

    except requests.exceptions.Timeout:
        return {"success": False, "error": f"改写请求超时（模型响应超过 {len_info['timeout_pass1']} 秒），请检查网络或模型服务状态"}
    except requests.exceptions.ConnectionError:
        return {"success": False, "error": f"无法连接到模型服务: {config.LLM_BASE_URL}"}
    except Exception as e:
        return {"success": False, "error": f"改写异常: {str(e)}"}


if __name__ == "__main__":
    tests = [
        "OpenAI releases GPT-5 with full autonomous coding capabilities!",
        "今天周一，一大早被闹钟吵醒，只想继续躺平...",
        "对于那些说中国什么都不发明、只会抄袭的人。这是中国的一些发明: ...",
        "Speech Engine 为何向聊天代理添加自然语音层 - 无需重建..."
    ]
    for t in tests:
        res = generate_reply(t)
        print(f"[{len(res)}字] 推文: {t[:25]}... -> 回复: {res} (错误: {get_last_error()})")
