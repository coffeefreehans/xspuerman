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

def clean_comment(text: str, max_chars: int = None) -> str:
    """清理和规范化评论文本，保证句子完整闭合，严禁截断成半句话"""
    if not text:
        return ""
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 25)
    # 去除外部包裹的引号和无用符号
    cleaned = text.strip().strip('"\'“”‘’`*#')
    # 去除开头的“回复:”、“AI评论:”、编号等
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
        "你是一个推特(X)高网感神评专家。请针对以下推文发表一条幽默、犀利或一针见血的即兴评论。\n"
        "【核心要求】：\n"
        "1. 必须是语意完整、闭合的一句话，绝对禁止半截话、断句！\n"
        f"2. 字数严格控制在 {max_chars} 个字以内（宁短勿长，确保表达完整闭合）。\n"
        "3. 只输出纯文本内容，严禁带引号、前缀说明或标签。\n\n"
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
        "generationConfig": {"maxOutputTokens": 120, "temperature": 0.8}
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=15)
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
            "generationConfig": {"maxOutputTokens": 15}
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=12)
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
            return {"success": False, "error": "请求超时（超过 12 秒），请检查网络连接或代理环境"}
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
        payload = {
            "model": model_name,
            "messages": [
                {"role": "user", "content": "请只回复两个字: '正常'"}
            ],
            "max_tokens": 15
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=12)
            elapsed = round((time.time() - start_time) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                reply = data["choices"][0]["message"]["content"].strip()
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
            return {"success": False, "error": f"请求超时（超过 12 秒），请检查 Base URL: {base_url} 是否能正常访问"}
        except requests.exceptions.ConnectionError:
            return {"success": False, "error": f"无法建立连接，请检查 Base URL: {base_url} 地址是否正确"}
        except Exception as e:
            return {"success": False, "error": f"测试异常: {e}"}

def generate_reply(tweet_text: str, max_chars: int = None) -> str:
    """
    统一生成入口：
    调用大模型进行针对性语义分析与短评生成。
    【死命令】：若模型响应超时、接口报错或无有效生成内容，直接返回空字符串，绝不进行任何模板套话兜底！
    没生成就不发，宁缺毋滥！
    """
    if max_chars is None:
        max_chars = getattr(config, "MAX_COMMENT_LENGTH", 25)

    # 检查是否有显式有效的第三方 API Key 或本地模型服务
    has_custom_key = config.LLM_API_KEY and config.LLM_API_KEY != "your_api_key_here" and not config.LLM_API_KEY.startswith("sk-xxxx")

    if not has_custom_key:
        print("[LLM跳过] 未配置有效的模型服务通道，放弃本次发评（不兜底）")
        return ""

    # 调用配置的 API
    try:
        if config.LLM_PROVIDER == "gemini":
            return clean_comment(call_gemini(tweet_text, max_chars=max_chars), max_chars=max_chars)
        else:
            url = f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {config.LLM_API_KEY}"
            }
            system_prompt = (
                "你是一个极具推特(X)网感的评论大师。请针对用户推文输出一条一针见血、幽默犀利的即兴短评。\n"
                "【严苛要求】：\n"
                "1. 必须是一句语义完整、结尾闭合的短句，绝对严禁出现断句、未说完的半截话！\n"
                f"2. 篇幅精炼，字数严格控制在 {max_chars} 个字以内（宁短勿长，若过长请自行浓缩为一句完整短语）。\n"
                "3. 只输出纯文本评论内容，严禁带任何引号、前后缀、标签或解释说明。"
            )
            payload = {
                "model": config.LLM_MODEL,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": tweet_text}
                ],
                "max_tokens": 120,
                "temperature": 0.8
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=12)
            data = resp.json()
            choices = data.get("choices", [])
            if not choices:
                print(f"[LLM异常] 模型未返回 choices: {data}，放弃发评")
                return ""
            raw_content = choices[0].get("message", {}).get("content") or ""
            return clean_comment(raw_content, max_chars=max_chars)
    except Exception as e:
        # 严格遵守：报错/超时绝不使用任何套话兜底，没发就没发！
        print(f"[LLM调用失败/超时] {e}，放弃本次评论，跳过该推文（绝不兜底）")
        return ""

if __name__ == "__main__":
    tests = [
        "OpenAI releases GPT-5 with full autonomous coding capabilities!",
        "今天周一，一大早被闹钟吵醒，只想继续躺平...",
        "你觉得五年后最吃香的行业会是什么？",
        "英伟达市值突破 4 万亿美元，黄仁勋发表演讲。"
    ]
    for t in tests:
        res = generate_reply(t)
        print(f"[{len(res)}字] 推文: {t[:25]}... -> 回复: {res}")
