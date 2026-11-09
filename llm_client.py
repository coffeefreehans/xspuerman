import sys
import os
import re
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

def clean_comment(text: str, max_chars: int = None) -> str:
    """清理和规范化评论文本，严格遵守字数上限，保证句子完整闭合，绝对不截断半句话"""
    if not text:
        return ""
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 35)

    # 1. 彻底过滤思考模型（如 DeepSeek-R1 等）可能带有的 <think>...</think> 思考内容
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.DOTALL)

    # 2. 去除外部包裹的双引号、单引号、括号和无用符号
    cleaned = text.strip().strip('"\'“”‘’`*#（）()【】[]')

    # 3. 去除开头的“回复:”、“AI评论:”、编号等
    cleaned = re.sub(r"^(回复|评论|推评|神评|短评|Reply|Comment)[:：\s]+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^\d+[\.\、\s]+", "", cleaned)
    cleaned = cleaned.strip()

    # 4. 清理句末遗留的未闭合逗号/顿号/分号
    reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").lower()
    if reply_lang in ("en", "pt", "es"):
        cleaned = re.sub(r"[，,；;、\s]+$", "", cleaned)
    else:
        cleaned = re.sub(r"[，,；;、\s]+$", "。", cleaned)
    cleaned = re.sub(r"^[，,；;、\s]+", "", cleaned)

    # 5. 如果小于等于最大允许字数，直接返回完整句子（严格遵守用户设定的字数上限）
    if len(cleaned) <= max_chars:
        return cleaned

    # 6. 如果超出了用户设定的字数：优先寻找在 max_chars 以内的自然分句标点（逗号、句号、感叹号、问号）
    puncts = ["，", "。", "！", "？", "!", "?", "；", ";", "~", "…", "——", "."]
    best_cut = -1
    for i in range(max_chars, 4, -1):
        if i <= len(cleaned) and cleaned[i-1] in puncts:
            best_cut = i
            break

    if best_cut > 0:
        truncated = cleaned[:best_cut].strip()
        truncated = re.sub(r"[，；,;~…、]+$", "" if reply_lang == "en" else "。", truncated)
        if len(truncated) <= max_chars:
            return truncated

    # 英文特定处理：如果超长且无断句标点，优先在单词空格边界截断为完整词汇短语（绝不切断单词）
    if reply_lang in ("en", "pt", "es"):
        for i in range(max_chars, 4, -1):
            if i <= len(cleaned) and cleaned[i-1] in [" ", ","]:
                truncated = cleaned[:i-1].rstrip(" ,;.")
                if len(truncated) <= max_chars and len(truncated) >= 3:
                    return truncated

    # 7. 严格铁律：如果超出 max_chars 且无法在标点处自然闭合完整断句，
    #    绝对禁止在词语中间暴力切片（誓死杜绝切出“偷偷承包了健”这种残句）！
    #    直接判定为字数超标不合格（返回空字符串 ""），触发系统不兜底规则，换下一篇推文！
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
    "建议查查", "不像演的", "算盘珠子", "崩我脸上", "玩明白了",
    "不是哥们", "谁懂啊", "破防了", "绝绝子", "尊嘟假嘟",
    "大受震撼", "蚌埠住了", "属实是", "不得不说", "有一说一",
    "全票通过", "这波我站", "笑死我了", "也是没谁了", "懂的都懂",
    "演我", "承包了", "坐宇宙"
]

def validate_reply_uniqueness(text: str, recent_replies: list) -> tuple:
    """严格校验生成的短评是否包含禁用模板词，或与历史近期已发评论雷同/高重复"""
    if not text or not text.strip():
        return False, "生成内容为空"

    clean_text = text.strip()

    # 1. 严格拦截网络模板与烂梗黑名单词汇
    for pat in BANNED_TEMPLATE_PATTERNS:
        if pat in clean_text:
            return False, f"命中禁用的网络模板/烂梗套词【{pat}】"

    # 2. 与近期已发评论做精确比对与相似度去重
    cand_chars = set(clean_text) - set(" ，。！？😂🤣💀👀🙏~…、.!?:;\"' 	\r\n")
    for past in recent_replies:
        past_clean = past.strip()
        if not past_clean:
            continue

        # 绝对完全重复
        if clean_text == past_clean:
            return False, f"与历史已发评论完全重复: 【{past_clean}】"

        # 常见前缀重复检测 (如“建议查查...”)
        if len(clean_text) >= 4 and len(past_clean) >= 4:
            if clean_text[:4] == past_clean[:4]:
                return False, f"与近期已发评论开头前缀【{clean_text[:4]}】相同"

        # 核心字词重叠度检测 (Jaccard Overlap)
        past_chars = set(past_clean) - set(" ，。！？😂🤣💀👀🙏~…、.!?:;\"' 	\r\n")
        if cand_chars and past_chars:
            overlap = len(cand_chars & past_chars)
            min_len = min(len(cand_chars), len(past_chars))
            if min_len >= 4 and (overlap / min_len) >= 0.60:
                return False, f"与近期已发评论【{past_clean}】文字高度雷同 (相似度 {round(overlap/min_len*100)}%)"

    return True, ""

HUMAN_COMMENT_STYLES = {
    "human_spicy": {
        "name": "🎭 毒舌吐槽嘴替 (推荐)",
        "tag": "毒舌吐槽",
        "desc": "反讽犀利、辛辣幽默、嘴毒心善、精准戳破虚伪与荒谬。就事论事地直击原推文中最滑稽或自相矛盾之处，用冷幽默一针见血，严禁套用任何已知网络烂梗模板。"
    },
    "human_worker": {
        "name": "💼 真实打工人共鸣",
        "tag": "打工人共鸣",
        "desc": "真实扎心、打工人视角、自嘲自黑、生活共鸣感拉满、反内卷。针对推文中的成本、现实差距、日常琐事进行接地气的吐槽与反问，拒绝口号与假大空套话。"
    },
    "human_meme": {
        "name": "🤣 抽象冲浪乐子人",
        "tag": "冲浪乐子人",
        "desc": "网感敏锐、切入角度刁钻、解构荒谬现实，语言精炼生动，每条回复都针对推文主体全新定制，绝不复读已知旧梗。"
    },
    "human_insight": {
        "name": "🧐 刁钻清醒洞察",
        "tag": "清醒洞察",
        "desc": "反直觉视角、发现推文中别人忽略的刁钻细节与利益关系，一语道破玄机或抛出引人深思的反问。"
    },
    "human_daily": {
        "name": "☕ 随性生活老友",
        "tag": "随性老友",
        "desc": "平易近人、像老友随手打招呼回复，自然亲切、轻松随性，完全不端架子。"
    },
    "custom": {
        "name": "✍️ 自定义活人人设",
        "tag": "自定义",
        "desc": "完全遵循自定义提示词的人设与口吻进行即兴发挥。"
    }
}


def build_human_system_prompt(max_chars: int = 35, style_override: str = None, recent_replies: list = None) -> str:
    style_key = style_override or getattr(config, "COMMENT_STYLE", "human_spicy")
    style_info = HUMAN_COMMENT_STYLES.get(style_key, HUMAN_COMMENT_STYLES["human_spicy"])
    persona = getattr(config, "ACCOUNT_PERSONA", "").strip() or "中文互联网资深冲浪活人博主，接地气、有梗、幽默辛辣、反内卷，聚焦科技、数码、商业、职场现实与生活趣闻"
    custom_prompt = getattr(config, "COMMENT_STYLE_PROMPT", "").strip()

    custom_section = f"\n【额外个性化微调指令】：{custom_prompt}" if custom_prompt else ""

    if recent_replies is None:
        recent_replies = get_recent_replies(limit=15)

    recent_section = ""
    if recent_replies:
        recent_list_str = "\n".join([f"- \"{r}\"" for r in recent_replies[-15:]])
        recent_section = (
            f"\n【近期已发布过的评论列表（绝对死命令 · 严禁雷同、重复或相近套话）】：\n"
            f"{recent_list_str}\n"
            f"👉 严格禁止生成与上述已发评论相同、句式相仿、共用关键词或语义重叠的任何内容！必须采用全新的切入角度和词汇创作！\n"
        )

    reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").lower()
    if reply_lang == "pt":
        return (
            f"Você é um usuário real, perspicaz e bem-humorado no Twitter/X. "
            f"Seus comentários DEVEM parecer 100% humanos, naturais e espontâneos, sem nenhum jargão corporativo ou clichês de IA.\n\n"
            f"【Persona & Tom】: {persona} (Estilo: {style_info['name']} - {style_info['desc']}){custom_section}\n"
            f"{recent_section}\n"
            "【Regra 1: Tópicos Proibidos】:\n"
            "1. Se o tweet for sobre política sensível, brigas partidárias ou propaganda: responda APENAS com: SKIP_POLITICS.\n"
            "2. Se o tweet for spam, cosméticos/skincare ou fora do nicho: responda APENAS com: SKIP_NICHE.\n\n"
            "【Regra 2: Ranking do Algoritmo do Twitter】:\n"
            "1. Meta principal: fazer o autor original responder ao seu comentário (+75 pontos de engajamento no Heavy Ranker)!\n"
            "2. Faça uma observação sagaz, irônica ou uma pergunta afiada sobre o tweet.\n"
            "3. Use linguagem coloquial da internet brasileira/lusófona (minúsculas naturais onde couber, gírias leves como kkk, mano, né, mds, no máx 1 emoji como 💀, 😂, 👀).\n"
            "4. NUNCA use clichês de IA como 'Excelente perspectiva', 'Concordo plenamente'. Fale como uma pessoa real.\n\n"
            "【Regra 3: Limite de Caracteres e Idioma (CRÍTICO)】:\n"
            f"1. Limite estrito: no MÁXIMO {max_chars} caracteres (incluindo espaços, pontuação e emojis)!\n"
            "2. Deve ser uma frase completa, fechada e natural. NUNCA corte pela metade.\n"
            "3. Idioma de saída: Português APENAS. Sem caracteres chineses.\n"
            "4. Formato: Apenas o texto puro do comentário, sem aspas, sem explicações."
        )

    if reply_lang == "en":
        return (
            f"You are a real, sharp, culturally fluent human power-user active on Twitter/X. "
            f"Your comments MUST feel 100% human, spontaneous, and conversational, with ZERO corporate jargon, zero bot vibes, and zero canned cliché templates.\n\n"
            f"【Persona & Tone】: {persona} (Style: {style_info['name']} - {style_info['desc']}){custom_section}\n"
            f"{recent_section}\n"
            "【Rule 1: Topic Guardrails】:\n"
            "1. If the tweet is about sensitive politics, partisan bickering, government propaganda, or toxic ideological conflicts:\n"
            "   👉 MUST reply ONLY with the word: SKIP_POLITICS (no explanation, no punctuation).\n"
            "2. If the tweet is irrelevant spam, cosmetics/skincare promotions, or completely out of niche:\n"
            "   👉 MUST reply ONLY with the word: SKIP_NICHE.\n\n"
            "【Rule 2: Twitter Recommendation Algorithm Ranking Hack】:\n"
            "1. Core goal is to get the ORIGINAL AUTHOR to reply to you (+75 algorithmic score multiplier on Twitter Heavy Ranker)!\n"
            "2. React to specific facts, numbers, names, or ironies in the tweet. Ask a witty counter-question or drop an astute, relatable observation that begs for a response.\n"
            "3. Keep it naturally casual (lowercase vibes where natural, abbreviations like lol, tbh, ngl, fr, nah if appropriate, max 1 emoji like 💀, 😂, 👀, 😭).\n"
            "4. NEVER use generic AI praise like 'Great perspective!', 'Couldn't agree more', 'This is fascinating', 'It's important to note', 'testament to', 'delve into'. Speak like a real internet user.\n\n"
            "【Rule 3: Output & Length Constraints (CRITICAL)】:\n"
            f"1. Strict length limit: Your reply MUST be strictly under {max_chars} characters (including spaces, punctuation and emojis)!\n"
            f"2. Must be a complete, naturally closed short sentence or punchy thought. NEVER leave a half-sentence or cut off mid-word.\n"
            "3. Output language: English ONLY. Absolutely no Chinese characters.\n"
            "4. Output format: Pure raw text of the reply only. No quotation marks, no prefixes, no explanations."
        )

    return (
        f"你是一个真实活跃在推特(X)上的中文互联网冲浪活人博主。你的评论必须具备强烈的【真实活人感】与【自然情绪】，绝不能有一丝一毫的机器味、AI感、文案味或模式化套话。\n\n"
        f"【我的账号人群画像与赛道定位】：{persona}\n"
        f"【当前评论风格与说话口吻】：{style_info['name']}\n"
        f"【风格指导】：{style_info['desc']}{custom_section}\n"
        f"{recent_section}\n"
        "【第一步：赛道与话题属性审查（坚决不碰建政，严格契合画像）】：\n"
        "1. 如果该推文属于任何形式的【建政、政治辩论、时政争议、体制批判、高层人事、党政公报、阵营对立谩骂、涉华/涉外政治敏感争论】：\n"
        "   👉 必须绝对拒绝参与评论，直接回复单词：SKIP_POLITICS，严禁输出任何评论、解释或反驳！\n"
        "2. 如果该推文属于【女性美妆护肤、化妆品推销、女性穿搭包包、日韩外语异国广告营销、带货刷量】，或与本账号画像定位严重不符：\n"
        "   👉 必须绝对拒绝发评，直接回复单词：SKIP_NICHE，严禁无脑参与！\n\n"
        "【第二步：X(Twitter) 官方推荐算法高权重神评法则】：\n"
        "1. 【核心目标：诱发原作者互动 (+75分最高算法权重)】：\n"
        "   - X 推荐模型(Heavy Ranker)中加分最高的动作是“作者本人回复评论(Author replies to reply = +75分)”！\n"
        "   - 针对原推文的具体人名、数字、细节或反转事实，提出一句刁钻反问或懂行自嘲，让作者忍不住下场二次互动！\n"
        "2. 【防扣分避坑（规避 -74分拉黑与 -369分举报）】：\n"
        "   - 绝不人身攻击、粗俗恶俗、蓄意抬杠，避免被拉黑/静音；严禁触碰政治红线。\n"
        "3. 【像真人随手敲的真实情绪】：口语化、接地气、自然情绪流露，严禁公关通稿腔；可自然带 1 个符合情绪的 Emoji（如 😂、💀、👀、🤣、😭、🙏）。\n"
        "4. 【铁律死命令 · 严禁模式化烂梗模板与套路复读】：\n"
        "   - 绝对禁止使用任何通用网络套路词模板，包括但不限于：“建议查查”、“不像演的”、“算盘珠子”、“崩我脸上”、“玩明白了”、“不是哥们”、“谁懂啊”、“破防了”、“家人们”、“绝绝子”、“属实是”、“不得不说”！\n"
        "   - 绝对禁止任何填空式句式（如“建议查查这X”、“X这波属于”等）！\n"
        "   - 每一句评论必须直接针对原推文的具体事件就事论事现场全新创作，100% 独一无二！\n"
        "   - 严禁对仗工整的对联/打油诗排比句式（如“A不失业，改行做B”）；严禁宏大叙事与空洞总结。\n\n"
        "【核心输出要求】：\n"
        "1. 若话题涉及建政/政治：只回复 SKIP_POLITICS。\n"
        "2. 若话题属于女性美妆/外语广告/不相关赛道：只回复 SKIP_NICHE。\n"
        f"3. 【字数铁律 · 严格死命令】：用户已严格设定短评字数上限为：严格不得超过 {max_chars} 个字！\n"
        f"   - 你输出的评论总字数（含标点与Emoji）必须严格控制在 5 ~ {max_chars} 个字以内！\n"
        f"   - 必须是一句自然完整闭合的超短句子，句末自然收尾！绝对禁止超过 {max_chars} 个字！绝对禁止输出半句话！\n"
        "4. 底线红线：绝不输出反华或诋毁中国的内容。\n"
        "5. 纯净输出：只输出评论纯文本本身，严禁带任何双引号、前后缀或标签说明。"
    )


def call_gemini(tweet_text: str, max_chars: int = None, style_override: str = None) -> str:
    """调用 Google Gemini 官方 API 生成具备强烈真实活人感的高网感神评"""
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 35)
    model_name = config.LLM_MODEL if config.LLM_MODEL else "gemini-1.5-flash"
    if not model_name.startswith("models/"):
        model_path = f"models/{model_name}"
    else:
        model_path = model_name
    url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={config.LLM_API_KEY}"
    headers = {"Content-Type": "application/json"}
    system_inst = build_human_system_prompt(max_chars=max_chars, style_override=style_override)
    prompt = f"{system_inst}\n\n目标推文: {tweet_text}" 
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ],
        "generationConfig": {"temperature": 0.8}
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    data = resp.json()
    if "candidates" in data and data["candidates"]:
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    elif "error" in data:
        raise Exception(data["error"].get("message", "Gemini API 响应异常"))
    return ""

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
            resp = requests.post(url, headers=headers, json=payload, timeout=20)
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
            resp = requests.post(url, headers=headers, json=payload, timeout=25)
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

def generate_reply(tweet_text: str, max_chars: int = None, style_override: str = None) -> str:
    """
    统一生成入口：
    调用大模型生成具备极强【真实活人感】的高赞推评。
    融合真实人设、场景情绪共鸣与去 AI 化规则，彻底杜绝对联排比与假人死板套话。
    【死命令】：若模型响应超时、接口报错或无有效生成内容，直接返回空字符串，绝不进行任何模板套话兜底！
    """
    global _last_error
    _last_error = ""

    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 35)

    has_custom_key = config.LLM_API_KEY and config.LLM_API_KEY != "your_api_key_here" and not config.LLM_API_KEY.startswith("sk-xxxx")

    if not has_custom_key:
        _set_last_error("未配置有效的 API Key")
        print("[LLM跳过] 未配置有效的模型服务通道，放弃本次发评（不兜底）")
        return ""

    try:
        raw_content = ""
        if config.LLM_PROVIDER == "gemini":
            raw_content = call_gemini(tweet_text, max_chars=max_chars, style_override=style_override)
        else:
            url = f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {config.LLM_API_KEY}"
            }
            recent_replies = get_recent_replies(limit=20)
            system_prompt = build_human_system_prompt(max_chars=max_chars, style_override=style_override, recent_replies=recent_replies)
            # 彻底取消任何人为的 max_tokens 限制！由模型在提示词引导下自然结束，彻底杜绝任何思考模型因 token 上限被中断
            payload = {
                "model": config.LLM_MODEL,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": tweet_text}
                ],
                "temperature": 0.85
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code != 200:
                try:
                    err_json = resp.json()
                    err_detail = err_json.get("error", {}).get("message", str(err_json))
                except Exception:
                    err_detail = resp.text[:150]
                _set_last_error(f"HTTP {resp.status_code} 报错: {err_detail}")
                print(f"[LLM接口报错] {_last_error}")
                return ""

            data = resp.json()
            choices = data.get("choices", [])
            if not choices:
                _set_last_error(f"模型未返回 choices 数据: {data}")
                print(f"[LLM异常] {_last_error}")
                return ""

            choice0 = choices[0]
            finish_reason = choice0.get("finish_reason")
            msg = choice0.get("message", {})
            raw_content = msg.get("content") or ""

            # 思考模型特殊判断：如果 content 为空且因为长度截断
            if not raw_content and finish_reason == "length":
                _set_last_error("模型思考阶段耗尽了 Token 上限，未能生成正文回复")
                print(f"[LLM截断] {_last_error}")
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

        cleaned = clean_comment(raw_content, max_chars=max_chars)
        # 若初次生成字数超过用户设定的上限，自动单次极速浓缩（严格限制在 max_chars 以内，杜绝丢字或半截残句）
        if not cleaned and len(raw_content) > max_chars:
            try:
                reply_lang = getattr(config, "REPLY_LANGUAGE", "zh").lower()
                if reply_lang == "en":
                    compress_prompt = f"Please condense the following comment into a complete, punchy sentence strictly under {max_chars} characters (must be complete thought, under {max_chars} chars, no half sentences, English only):\n{raw_content}"
                elif reply_lang == "pt":
                    compress_prompt = f"Por favor, condense o seguinte comentário em uma frase completa e marcante com estritamente menos de {max_chars} caracteres (pensamento completo, menos de {max_chars} caracteres, sem frases cortadas, apenas em português):\n{raw_content}"
                else:
                    compress_prompt = f"请将下面这句话浓缩为严格在 {max_chars} 个字以内的极简完整神评（必须完整闭合，字数绝对不能超过 {max_chars} 个字，严禁说半截话，严禁断在词语中间）：\n{raw_content}"
                if config.LLM_PROVIDER != "gemini":
                    c_resp = requests.post(url, headers=headers, json={
                        "model": config.LLM_MODEL,
                        "messages": [{"role": "user", "content": compress_prompt}],
                        "temperature": 0.5
                    }, timeout=12)
                    if c_resp.status_code == 200:
                        c_text = c_resp.json()["choices"][0]["message"].get("content", "")
                        cleaned = clean_comment(c_text, max_chars=max_chars)
            except Exception:
                pass

        if not cleaned:
            _set_last_error(f"生成的评论超出设定的 {max_chars} 字上限且无法完整断句，已严格拦截并自动换下一个")
            print(f"[字数严格拦截] {_last_error}")
            return ""

        # 严格去重与模板黑名单拦截审查
        recent_replies = get_recent_replies(limit=25)
        is_valid, reject_reason = validate_reply_uniqueness(cleaned, recent_replies)
        retry_count = 0
        while not is_valid and retry_count < 2:
            retry_count += 1
            print(f"[拦截模板/重复短评] {reject_reason}，正在强制大模型全新换角重写 ({retry_count}/2)...")
            try:
                regen_prompt = (
                    f"你刚才构思的回复“{cleaned}”被系统严格拦截，拦截原因：{reject_reason}。\n"
                    f"原推文内容为：\n{tweet_text}\n\n"
                    f"【死命令重写要求】：\n"
                    f"1. 绝对严禁使用任何已知网络烂梗或模板套话（严禁出现“建议查查”、“不像演的”、“算盘珠子”、“崩我脸上”等任何套路）！\n"
                    f"2. 请直接提取原推文的具体细节、人物、数字或矛盾痛点，就事论事换一个全新的原创切入视角！\n"
                    f"3. 总字数必须严格控制在 5 ~ {max_chars} 个字以内，必须是一句自然完整闭合的超短句子！\n"
                    f"4. 只输出纯评论内容本身："
                )
                if config.LLM_PROVIDER != "gemini":
                    r_resp = requests.post(url, headers=headers, json={
                        "model": config.LLM_MODEL,
                        "messages": [
                            {"role": "system", "content": build_human_system_prompt(max_chars=max_chars, style_override=style_override, recent_replies=recent_replies)},
                            {"role": "user", "content": regen_prompt}
                        ],
                        "temperature": 0.95
                    }, timeout=20)
                    if r_resp.status_code == 200:
                        r_text = r_resp.json()["choices"][0]["message"].get("content", "")
                        cleaned = clean_comment(r_text, max_chars=max_chars)
                        is_valid, reject_reason = validate_reply_uniqueness(cleaned, recent_replies)
                else:
                    r_text = call_gemini(regen_prompt, max_chars=max_chars, style_override=style_override)
                    cleaned = clean_comment(r_text, max_chars=max_chars)
                    is_valid, reject_reason = validate_reply_uniqueness(cleaned, recent_replies)
            except Exception as re_err:
                print(f"[重写异常] {re_err}")
                break

        if not is_valid:
            _set_last_error(f"短评多次构思均命中重复或模板黑名单（{reject_reason}），坚决不兜底，已放弃本次发评")
            print(f"[严格拦截放弃] {_last_error}")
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

def _normalize_rewrite_language(language: str) -> str:
    """规范化 AI 仿写/改写输出语言：默认中文 ('zh')，支持切换英文 ('en')"""
    val = str(language or "zh").strip().lower()
    if val in ("en", "english", "en-us", "en-gb", "us", "英文", "英语"):
        return "en"
    return "zh"


def rewrite_tweet(
    original_text: str,
    style: str = "all",
    include_tags: bool = True,
    include_emojis: bool = True,
    include_cta: bool = True,
    custom_instruction: str = "",
    language: str = "zh"
) -> dict:
    """
    智能推特爆款改写引擎：
    将输入的原材料（热点新闻、同行爆款推文、行业动态或随手记），
    重构为符合 Twitter (X) 顶级推流算法的原创推文，支持多视角版本、强Hook、呼吸感排版与互动诱饵。
    支持输出语言选择：'zh'（默认中文） / 'en'（英文）。
    """
    import json
    has_custom_key = config.LLM_API_KEY and config.LLM_API_KEY != "your_api_key_here" and not config.LLM_API_KEY.startswith("sk-xxxx")
    if not has_custom_key:
        return {"success": False, "error": "未配置有效的 API Key，请在【参数设置】中配置 LLM API"}

    lang = _normalize_rewrite_language(language)

    if lang == "en":
        style_desc_map = {
            "all": "Output 3 distinctly different viral angles: Version 1 [🔥 Viral Hook Edition], Version 2 [🤣 Sharp & Witty Roast Edition], Version 3 [🧠 Deep Insight & Breakdown Edition].",
            "viral": "Focus on [🔥 Viral Hook Edition]: ultra-punchy pattern-interrupt first line, counter-intuitive insight, scannable line breaks, and a polarizing CTA question that triggers replies.",
            "humor": "Focus on [🤣 Sharp & Witty Roast Edition]: razor-sharp internet humor, dry wit, relatable irony, and authentic X creator voice — never corny or robotic.",
            "insight": "Focus on [🧠 Deep Insight & Breakdown Edition]: strip away fluff, dissect business/tech first principles, deliver crisp scannable takeaways built for Bookmarks and Reposts.",
            "curiosity": "Focus on [⚡ Curiosity Gap & Contrarian Edition]: expose an overlooked detail or contrarian truth that maximizes Dwell Time.",
            "thread": "Focus on [🧵 X Thread Breakdown Edition]: scroll-stopping hook opener + structured numbered beats (1/ 2/ 3/) + strong closer CTA."
        }
        style_guide = style_desc_map.get(style, style_desc_map["all"])

        elements = []
        if include_emojis:
            elements.append("Use 1-3 tasteful emojis sparingly as visual anchors or section markers (never emoji spam).")
        else:
            elements.append("Do NOT use emojis; keep a clean, pure-text editorial aesthetic.")
        if include_tags:
            elements.append("Include 1-3 relevant English X hashtags in JSON 'tags' (e.g., #AI, #Tech, #BuildInPublic).")
        else:
            elements.append("Do NOT include any #hashtags anywhere in 'content', and set JSON 'tags' to an empty array [].")
        if include_cta:
            elements.append("End with a sharp, conversational CTA question or polarizing take that invites replies.")
        else:
            elements.append("End cleanly on a memorable punchline without forced question-bait.")
        if style != "thread":
            elements.append("Keep each tweet crisp and punchy: strictly <= 265 characters total (including hashtags if enabled) so it stays comfortably under X's 280-char post limit.")
        if custom_instruction:
            elements.append(f"Additional user direction (interpret carefully and execute entirely in English output): {custom_instruction}")

        elements_text = "\n".join([f"- {e}" for e in elements])
        en_tags_1 = json.dumps(["#AI", "#Tech"] if include_tags else [])
        en_tags_2 = json.dumps(["#Startup", "#Tech"] if include_tags else [])
        en_tags_3 = json.dumps(["#Business", "#Strategy"] if include_tags else [])

        system_prompt = f"""You are an elite English Twitter/X growth strategist and viral ghostwriter with millions of organic impressions.
Your job is to transform the user's source material (breaking news, industry trends, founder insights, or another viral post) into high-retention, high-engagement original English X posts.

[CRITICAL OUTPUT LANGUAGE RULE]:
- Every single word inside "content" and "tags" MUST be written 100% in natural, fluent, native English (idiomatic X/Twitter creator tone).
- ZERO Chinese characters are allowed inside "content" or "tags"! Even if the source material or custom instruction is in Chinese or another language, distill the core facts and transcreate them into authentic English for a global English-speaking X audience.

[X (Twitter) Recommendation Algorithm Optimization Rules]:
1. Scroll-Stopping Hook (Boost Dwell Time > 2min): The opening 1-2 lines must spark curiosity, tension, or a counter-intuitive realization. Never write boring press-release phrasing ("Today Company X announced...").
2. One Idea per Post (Trigger SimClusters Niche Clustering): Focus sharply on one core insight, pain point, or angle per version.
3. Original Synthesis & Reframing (Anti-Spam Deduplication): Never translate word-for-word. Distill the core facts and rewrite from a fresh angle, narrative structure, or first-person perspective.
4. Zero External Links in Tweet Body (Avoid 90% Link Reach Penalty): Never put http/https URLs inside "content". If referencing an external source/link, write "👉 Link in the replies below" at the end.
5. Scannable Rhythm & White Space: Short punchy sentences, clear line breaks between beats, and clean 1 / 2 / 3 lists where helpful.
6. Reply-Triggering Closer (CTA): Spark genuine debate or relatable reactions in the replies.
7. Zero AI Cliches: Ban phrases like "In today's fast-paced world", "game-changer", "delve into", "testament to", "unlock the power of". Sound like a sharp human builder/commentator on X.

[Rewrite Style Focus]:
{style_guide}

[Format & Element Requirements]:
{elements_text}

Generate 3 distinct viral English tweet versions covering different audience angles (TOF Broad Viral, TOF Social/Wit, MOF Deep Authority).
Output STRICTLY valid JSON matching the exact schema below (no markdown commentary outside JSON):
{{
  "versions": [
    {{
      "id": 1,
      "style_name": "🔥 Viral Hook Edition",
      "funnel_stage": "TOF (Broad Reach)",
      "hook": "Brief description of the opening hook angle",
      "algo_advantage": "High Dwell Time hook + strong emotional resonance",
      "content": "Complete rewritten English X post with crisp line breaks (zero external URLs, 100% English)",
      "tags": {en_tags_1},
      "char_count": 190
    }},
    {{
      "id": 2,
      "style_name": "🤣 Sharp Roast Edition",
      "funnel_stage": "TOF (Social Viral)",
      "hook": "Brief description of the ironic/witty angle",
      "algo_advantage": "Repost magnet + reply-section debate flywheel",
      "content": "Complete rewritten English X post with sharp wit (zero external URLs, 100% English)",
      "tags": {en_tags_2},
      "char_count": 175
    }},
    {{
      "id": 3,
      "style_name": "🧠 Deep Breakdown Edition",
      "funnel_stage": "MOF (Deep Authority)",
      "hook": "Brief description of the core business/tech insight",
      "algo_advantage": "High Bookmarks + SimClusters niche authority",
      "content": "Complete rewritten English X post with structured takeaways (zero external URLs, 100% English)",
      "tags": {en_tags_3},
      "char_count": 230
    }}
  ]
}}"""

        user_prompt = f"Please rewrite and transcreate the following source material into viral English X (Twitter) posts (output 'content' and 'tags' strictly in native English):\n\n{original_text}"
    else:
        style_desc_map = {
            "all": "请综合输出 3 种完全不同视角的改写方案：版本1【🔥 爆款吸睛体】、版本2【🤣 毒舌神评体】、版本3【🧠 深度硬核体】",
            "viral": "主打【🔥 爆款吸睛体】：极强的信息差或悬念第一句(Hook)，反常识痛点，呼吸感排版，结尾抛出站队争议，激发海量转评",
            "humor": "主打【🤣 毒舌神评体】：幽默辛辣讽刺，互联网真实嘴替，反转现实梗，自嘲幽默，高网感高互动",
            "insight": "主打【🧠 深度硬核体】：剥离表象直击本质，商业/技术逻辑深度拆解，提炼 3 点结构化干货金句，适合高赞收藏与转发",
            "curiosity": "主打【⚡ 悬念冲突体】：制造强烈认知落差，揭秘不为人知的内幕或细节，挑动读者好奇心",
            "thread": "主打【🧵 Twitter 串推/长推体】：Hook总起 + 分点深度递进 (1/ 2/ 3/) + 升华总结与互动"
        }
        style_guide = style_desc_map.get(style, style_desc_map["all"])

        elements = [
            "【输出语言铁律】：每一版的推文正文(\"content\")与话题标签(\"tags\")必须 100% 使用地道、自然、有网感的简体中文输出！即使原始素材是英文或其他外语，也请提炼核心信息并用中文重新原创改写"
        ]
        if include_emojis:
            elements.append("合理使用 2-3 个 Emoji 作为视觉锚点与分段标尺")
        else:
            elements.append("尽量克制少用或不用 Emoji，保持素雅文字感")
        if include_tags:
            elements.append("在推文末尾或合适位置附带 1-3 个推特高热度 Tag 标签（如 #科技 #AI趋势）")
        else:
            elements.append("严禁在正文或 tags 中附带任何 #话题标签，JSON 中 tags 请返回空数组 []")
        if include_cta:
            elements.append("推文结尾必须带有强互动诱饵（反问句、抛出站队争议点或征集读者经历看法）")
        if custom_instruction:
            elements.append(f"用户额外指令约束：{custom_instruction}")

        elements_text = "\n".join([f"- {e}" for e in elements])
        zh_tags_ex = json.dumps(["#话题1", "#话题2"] if include_tags else [], ensure_ascii=False)

        system_prompt = f"""你是一位拥有百万级粉丝的推特 (Twitter/X) 顶级中文爆款操盘手。
你的任务是将用户提供的原始素材（热点新闻、行业动态、观点或原推文），按照推特平台的顶级算法推流机制，改写为高完读率、高点赞、强互动的爆款原创推文。

【推特(X) 官方开源推荐算法深度对齐密码】：
1. 黄金第一句（The Hook / 撬动 Dwell Time > 2min 算法巨额加分）：前两行必须制造强烈好奇心、悬念、认知颠覆或认知落差，吸引读者停留阅读（停留超 2 分钟获算法高权重奖励）。严禁平铺直叙的新闻播报！
2. 单推单主题（One Idea per Post / 触发 SimClusters 垂直赛道聚类）：一篇推文只讲透一个核心认知增量、一个精准痛点和一个行动号召，严禁杂糅多重话题，使算法能精准把内容推入对应垂直兴趣人群。
3. 思想结构重构，严禁 1:1 纯抄（Anti-Bouncer 抄袭指纹去重）：X 算法会对全网推文进行语义相似度与去重哈希匹配。纯复制原文会被直接判定为 Spam 导致流量归零！必须提炼原始核心事实后，以全新的视角、全新的论证结构或第一人称体验重新原创改写！
4. 严禁推文正文携带外部链接（Anti-External-Link 90% 流量降权规避）：X 算法对推文正文中的外部 HTTP 链接惩罚极其严厉（最高削减 90% 曝光）。若有外部链接或引导，请在推文末尾提示“👉 详细链接放在首楼评论区(Drop in replies)”，绝对不在正文直接放网址！
5. 呼吸感排版（Readability）：短句短段，段落间必须空行，善用数字 1、2、3 清晰递进，保持极佳扫读体验。
6. 结尾互动诱饵（CTA / 激活评论区多轮对话飞轮）：结尾必须抛出具有站队或探讨空间的反问句，激发读者在评论区留言争论。

【改写风格定位】：
{style_guide}

【格式与元素要求】：
{elements_text}

请根据原始素材，生成 3 个不同视角或侧重点的完整推文改写版本（分别涵盖 TOF 公域破圈、MOF 深度专业、BOF 转化引流不同漏斗形态）。
请严格输出为符合以下 JSON 格式的内容（不要在 JSON 前后输出任何 markdown 代码块外部的闲聊）：
{{
  "versions": [
    {{
      "id": 1,
      "style_name": "🔥 爆款流量吸睛版",
      "funnel_stage": "TOF (公域破圈)",
      "hook": "说明本版本第一句的核心吸睛抓手与切入点",
      "algo_advantage": "高完读率Hook + 强情绪共鸣，适合进入 Phoenix 病毒流",
      "content": "改写后的完整推特正文（排版换行、emoji与末尾互动，严禁正文挂外链）",
      "tags": {zh_tags_ex},
      "char_count": 120
    }},
    {{
      "id": 2,
      "style_name": "🤣 毒舌神评嘴替版",
      "funnel_stage": "TOF (社交裂变)",
      "hook": "说明本版本核心讽刺/幽默反差点",
      "algo_advantage": "高转推驱动 + 评论区讨论热度飞轮",
      "content": "改写后的完整推特正文（排版换行、emoji与末尾互动，严禁正文挂外链）",
      "tags": {zh_tags_ex},
      "char_count": 110
    }},
    {{
      "id": 3,
      "style_name": "🧠 深度商业干货版",
      "funnel_stage": "MOF (深度信任)",
      "hook": "说明本版本核心行业洞察与商业逻辑",
      "algo_advantage": "长停留时间(Dwell Time)加分 + SimClusters垂直精准聚类",
      "content": "改写后的完整推特正文（排版换行、emoji与末尾互动，严禁正文挂外链）",
      "tags": {zh_tags_ex},
      "char_count": 135
    }}
  ]
}}"""

        user_prompt = f"请将以下原始素材改写为中文推特爆款推文：\n\n{original_text}"

    try:
        raw_output = ""
        model_name = config.LLM_MODEL if config.LLM_MODEL else "deepseek-chat"

        if config.LLM_PROVIDER == "gemini":
            m_path = model_name if model_name.startswith("models/") else f"models/{model_name}"
            url = f"https://generativelanguage.googleapis.com/v1beta/{m_path}:generateContent?key={config.LLM_API_KEY}"
            headers = {"Content-Type": "application/json"}
            payload = {
                "contents": [
                    {"role": "user", "parts": [{"text": f"{system_prompt}\n\n{user_prompt}"}]}
                ]
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=40)
            if resp.status_code == 200:
                data = resp.json()
                raw_output = data["candidates"][0]["content"]["parts"][0]["text"]
            else:
                return {"success": False, "error": f"Gemini 接口响应异常 (HTTP {resp.status_code}): {resp.text[:200]}"}
        else:
            url = f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {config.LLM_API_KEY}"
            }
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                "temperature": 0.75
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=45)
            if resp.status_code == 200:
                data = resp.json()
                choice = data["choices"][0]
                msg = choice.get("message", {})
                raw_output = msg.get("content") or msg.get("reasoning_content") or ""
            else:
                return {"success": False, "error": f"模型接口响应异常 (HTTP {resp.status_code}): {resp.text[:200]}"}

        raw_output = re.sub(r"<think>[\s\S]*?</think>", "", raw_output, flags=re.DOTALL).strip()

        json_str = ""
        m = re.search(r'\{[\s\S]*"versions"[\s\S]*\}', raw_output)
        if m:
            json_str = m.group(0)
        else:
            m_alt = re.search(r'\{[\s\S]*\}', raw_output)
            if m_alt:
                json_str = m_alt.group(0)

        versions = []
        if json_str:
            try:
                parsed = json.loads(json_str)
                versions = parsed.get("versions", [])
            except Exception:
                pass

        if not versions and raw_output:
            blocks = re.split(r'(?:版本\s*[123一二三]|Version\s*[123]|###|\n---\n)', raw_output, flags=re.IGNORECASE)
            vid = 1
            default_tags = (["#Trending", "#X"] if lang == "en" else ["#热点", "#推特"]) if include_tags else []
            for b in blocks:
                b_clean = b.strip()
                if len(b_clean) > 20:
                    lines = b_clean.split("\n")
                    first_line = lines[0].strip()
                    body = "\n".join(lines[1:]).strip() if len(lines) > 1 else b_clean
                    default_title = f"Version {vid}" if lang == "en" else f"版本 {vid}"
                    style_title = first_line if len(first_line) < 35 else default_title
                    versions.append({
                        "id": vid,
                        "style_name": style_title,
                        "funnel_stage": "",
                        "hook": "Viral X Post Rewrite" if lang == "en" else "深度重构推文",
                        "algo_advantage": "",
                        "content": body or b_clean,
                        "tags": list(default_tags),
                        "char_count": len(body or b_clean)
                    })
                    vid += 1

        clean_versions = []
        for idx, v in enumerate(versions):
            content = v.get("content", "").strip()
            tags = v.get("tags", []) if include_tags else []
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split() if t.strip()]
            tag_str = " ".join([t if t.startswith("#") else f"#{t}" for t in tags]) if (include_tags and tags) else ""
            if tag_str and tag_str not in content:
                content = f"{content}\n\n{tag_str}"

            clean_versions.append({
                "id": v.get("id", idx + 1),
                "style_name": v.get("style_name", f"Version {idx + 1}" if lang == "en" else f"版本 {idx + 1}"),
                "funnel_stage": v.get("funnel_stage", ""),
                "hook": v.get("hook", "Scroll-stopping hook & clean pacing" if lang == "en" else "高完读率排版与黄金钩子"),
                "algo_advantage": v.get("algo_advantage", ""),
                "content": content,
                "tags": tags,
                "char_count": len(content)
            })

        if not clean_versions:
            return {"success": False, "error": "模型未返回可识别的改写推文，请稍后重试"}

        return {
            "success": True,
            "language": lang,
            "versions": clean_versions,
            "model": model_name
        }

    except requests.exceptions.Timeout:
        return {"success": False, "error": "改写请求超时（模型响应超过 45 秒），请检查网络或模型服务状态"}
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
