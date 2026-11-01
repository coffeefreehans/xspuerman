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
    """清理和规范化评论文本，保证句子完整闭合，严禁截断成半句话"""
    if not text:
        return ""
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 25)

    # 1. 彻底过滤思考模型（如 DeepSeek-R1 等）可能带有的 <think>...</think> 思考内容
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.DOTALL)

    # 2. 去除外部包裹的引号、括号和无用符号
    cleaned = text.strip().strip('"\'“”‘’`*#（）()【】[]')

    # 3. 去除开头的“回复:”、“AI评论:”、编号等
    cleaned = re.sub(r"^(回复|评论|推评|神评|短评)[:：\s]+", "", cleaned)
    cleaned = re.sub(r"^\d+[\.、\s]+", "", cleaned)
    cleaned = cleaned.strip()

    # 如果小于等于安全上限，直接返回完整句子
    if len(cleaned) <= max_chars:
        return cleaned

    # 如果超长，优先在逗号、句号、感叹号、问号处做自然截断，保留前半句完整语义
    puncts = ["，", "。", "！", "？", "!", "?", "；", ";"]
    best_cut = -1
    for i in range(min(len(cleaned), max_chars), 6, -1):
        if cleaned[i-1] in puncts:
            best_cut = i
            break
    
    if best_cut > 0:
        truncated = cleaned[:best_cut].strip()
        # 将结尾的逗号或分号转为句号，使语义完整闭合
        truncated = re.sub(r"[，；,;]+$", "。", truncated)
        return truncated

    # 若未找到标点且长度超标，截取前 max_chars 个字，并检查末尾是否为未闭合的虚词
    truncated = cleaned[:max_chars].strip()
    truncated = re.sub(r"[和与及或但而的的在由对于把被保]$", "", truncated)
    return truncated

def is_english(text: str) -> bool:
    """粗略判断推文是否主要为英文"""
    ascii_chars = sum(1 for c in text if ord(c) < 128 and c.isalpha())
    total_alpha = sum(1 for c in text if c.isalpha())
    return (ascii_chars / total_alpha) > 0.6 if total_alpha > 0 else True

def call_gemini(tweet_text: str, max_chars: int = None) -> str:
    """调用 Google Gemini 官方 API 生成简短神评"""
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 25)
    model_name = config.LLM_MODEL if config.LLM_MODEL else "gemini-1.5-flash"
    if not model_name.startswith("models/"):
        model_path = f"models/{model_name}"
    else:
        model_path = model_name
    url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:generateContent?key={config.LLM_API_KEY}"
    headers = {"Content-Type": "application/json"}
    prompt = (
        "你是一个推特(X)高网感运营专家。你的首要任务是严格把关推文的话题领域：\n\n"
        "【第一步：话题属性研判（坚决不碰建政）】：\n"
        "请首先审查目标推文的话题。如果该推文属于任何形式的【建政、政治辩论、时政争议、体制批判、高层人事、党政公报、阵营对立谩骂、涉华/涉外政治敏感争论】：\n"
        "👉 必须绝对拒绝参与评论，直接回复单词：SKIP_POLITICS，严禁输出任何评论、解释或反驳！\n\n"
        "【第二步：非政治泛娱乐推文即兴神评】：\n"
        "只有当确认推文属于【科技、数码、AI、商业经济、生活趣闻、职场、搞笑、情感、设计、美食、萌宠】等健康的非政治泛话题时，才为它即兴输出一条幽默、犀利、有网感的短评。\n\n"
        "【核心要求】：\n"
        "1. 若话题涉及建政/政治：只回复 SKIP_POLITICS。\n"
        f"2. 若为正常话题短评：严格控制在 {max_chars} 个字以内，必须是一句完整收尾的话，不留半截。\n"
        "3. 底线红线：绝不输出反华或诋毁中国的内容。\n"
        "4. 纯净输出：只输出评论纯文本本身，严禁带任何引号、前后缀或标签说明。\n\n"
        f"目标推文: {tweet_text}"
    )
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

def generate_reply(tweet_text: str, max_chars: int = None) -> str:
    """
    统一生成入口：
    调用大模型进行针对性语义分析与短评生成。
    支持普通模型与思考模型 (DeepSeek-R1, o1, etc.)，自动分配充足 tokens 避免思考截断。
    【死命令】：若模型响应超时、接口报错或无有效生成内容，直接返回空字符串，绝不进行任何模板套话兜底！
    """
    global _last_error
    _last_error = ""

    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 25)

    has_custom_key = config.LLM_API_KEY and config.LLM_API_KEY != "your_api_key_here" and not config.LLM_API_KEY.startswith("sk-xxxx")

    if not has_custom_key:
        _set_last_error("未配置有效的 API Key")
        print("[LLM跳过] 未配置有效的模型服务通道，放弃本次发评（不兜底）")
        return ""

    try:
        raw_content = ""
        if config.LLM_PROVIDER == "gemini":
            raw_content = call_gemini(tweet_text, max_chars=max_chars)
        else:
            url = f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {config.LLM_API_KEY}"
            }
            persona = getattr(config, "ACCOUNT_PERSONA", "").strip() or "中文泛互联网综合账号，聚焦科技数码、互联网商业、社会现实梗、生活趣闻、硬核幽默神评"
            system_prompt = (
                f"你是一个推特(X)高网感运营专家。你代表一个具有明确人群画像与调性的账号：\n"
                f"【我的账号人群画像与赛道定位】：{persona}\n\n"
                "你的首要任务是严格审查推文的话题领域与赛道匹配度：\n\n"
                "【第一步：赛道与话题属性审查（坚决不碰建政，严格契合画像）】：\n"
                "1. 如果该推文属于任何形式的【建政、政治辩论、时政争议、体制批判、高层人事、党政公报、阵营对立谩骂、涉华/涉外政治敏感争论】：\n"
                "   👉 必须绝对拒绝参与评论，直接回复单词：SKIP_POLITICS，严禁输出任何评论、解释或反驳！\n"
                "2. 如果该推文属于【女性美妆护肤、化妆品推销、女性穿搭包包、日韩外语异国广告营销、带货刷量】，或与本账号画像定位严重不符：\n"
                "   👉 必须绝对拒绝发评，直接回复单词：SKIP_NICHE，严禁无脑参与！\n\n"
                "【第二步：契合画像的即兴高赞神评】：\n"
                "只有当确认推文属于与账号画像契合的健康话题时，才为它即兴输出一条幽默、犀利、有网感、符合本账号调性的神评。\n\n"
                "【核心要求】：\n"
                "1. 若话题涉及建政/政治：只回复 SKIP_POLITICS。\n"
                "2. 若话题属于女性美妆/外语广告/不相关赛道：只回复 SKIP_NICHE。\n"
                f"3. 若为正常话题短评：严格控制在 {max_chars} 个字以内，必须是一句完整收尾的话，不留半截。\n"
                "4. 底线红线：绝不输出反华或诋毁中国的内容。\n"
                "5. 纯净输出：只输出评论纯文本本身，严禁带任何引号、前后缀或标签说明。"
            )
            # 彻底取消任何人为的 max_tokens 限制！由模型在提示词引导下自然结束，彻底杜绝任何思考模型因 token 上限被中断
            payload = {
                "model": config.LLM_MODEL,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": tweet_text}
                ],
                "temperature": 0.8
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
        if not cleaned:
            _set_last_error("模型生成结果为空或清洗后无文本")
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
