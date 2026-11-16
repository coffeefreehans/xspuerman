import urllib.request
import urllib.parse
import re
import json
import html
import time
import threading
from typing import Dict, Any, Optional, List, Tuple
from bs4 import BeautifulSoup
import config

CHALLENGE_KEYWORDS = [
    "系统正在检测当前网络环境",
    "为保障您的访问安全",
    "请耐心等待",
    "Just a moment",
    "Checking your browser",
    "Enable JavaScript",
    "Please enable cookies",
    "__cf_chl_",
    "Access denied",
    "安全验证",
]

def _clean_image_url(base_url: str, img_src: str) -> Optional[str]:
    if not img_src:
        return None
    img_src = img_src.strip()
    if img_src.startswith("data:") or len(img_src) < 8:
        return None
    lower = img_src.lower()
    # 过滤常见微型图标、头像、追踪像素、占位图
    if any(k in lower for k in [".ico", "avatar", "spacer", "pixel", "1x1", "tracking", "emoji", "favicon", "site_icon", "logo_"]):
        return None
    full_url = urllib.parse.urljoin(base_url, img_src)
    if not (full_url.startswith("http://") or full_url.startswith("https://")):
        return None
    return full_url

def _clean_video_url(base_url: str, vid_src: str) -> Optional[str]:
    if not vid_src:
        return None
    vid_src = vid_src.strip()
    if vid_src.startswith("data:") or len(vid_src) < 8:
        return None
    full_url = urllib.parse.urljoin(base_url, vid_src)
    if not (full_url.startswith("http://") or full_url.startswith("https://")):
        return None
    return full_url

def _is_challenge_page(text: str) -> bool:
    if not text:
        return False
    hits = sum(1 for kw in CHALLENGE_KEYWORDS if kw.lower() in text.lower())
    return hits >= 1

def _fetch_html_via_playwright(url: str, timeout: int = 25) -> Tuple[Optional[str], Optional[str]]:
    """
    使用无头 Chrome 浏览器抓取网页（专治 36氪、知乎、Cloudflare JS 防护与 SPA 动态渲染网站）。
    在独立线程中运行 Playwright Sync API，彻底避免与 FastAPI / asyncio 事件循环冲突。
    """
    result = {"html": None, "error": None}

    def _worker():
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = config.launch_browser_with_fallback(
                    p,
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled", "--no-sandbox"]
                )

                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                    viewport={"width": 1280, "height": 900}
                )
                page = context.new_page()
                page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

                page.goto(url, timeout=timeout * 1000)

                # 等待 JS 反爬跳转/验证通过（如 36Kr CDN 检测页、Cloudflare 5秒盾）
                for _ in range(15):
                    time.sleep(1.0)
                    try:
                        cur_html = page.content()
                        if _is_challenge_page(cur_html):
                            continue
                        if len(cur_html) > 6000:
                            break
                    except Exception:
                        # 页面正在重定向导航时 page.content() 会抛异常，继续等待
                        continue

                try:
                    page.wait_for_load_state("domcontentloaded", timeout=8000)
                except Exception:
                    pass
                time.sleep(1.2)

                # 轻度向下滚动一次，触发图片懒加载 (data-src -> src)
                try:
                    page.mouse.wheel(0, 800)
                    time.sleep(0.5)
                except Exception:
                    pass

                result["html"] = page.content()
                browser.close()
        except Exception as e:
            result["error"] = str(e)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=timeout + 10)
    return result["html"], result["error"]

def _parse_html_document(url: str, html_text: str) -> Dict[str, Any]:
    """
    使用 BeautifulSoup + JSON-LD + OpenGraph 深度解析网页正文、标题、作者与高清图片视频
    """
    soup = BeautifulSoup(html_text, "html.parser")

    title = ""
    description = ""
    paragraphs: List[str] = []
    author = ""
    images: List[str] = []
    videos: List[str] = []

    def add_image(img_raw: str):
        c = _clean_image_url(url, img_raw)
        if c and c not in images:
            images.append(c)

    def add_video(vid_raw: str):
        c = _clean_video_url(url, vid_raw)
        if c and c not in videos:
            videos.append(c)

    # 1. 解析 JSON-LD 结构化数据 (NewsArticle, Article, TechArticle, BlogPosting, WebPage)
    for script_tag in soup.find_all("script", type="application/ld+json"):
        try:
            j_str = script_tag.string or script_tag.get_text() or ""
            if not j_str.strip():
                continue
            data = json.loads(j_str.strip())
            items = data if isinstance(data, list) else [data]
            for it in items:
                if not isinstance(it, dict):
                    continue
                graph = it.get("@graph", [])
                sub_items = [it] + (graph if isinstance(graph, list) else [])
                for sub in sub_items:
                    if not isinstance(sub, dict):
                        continue
                    schema_type = str(sub.get("@type", ""))
                    if any(t in schema_type for t in ["Article", "News", "Post", "WebPage"]):
                        if not title and sub.get("headline"):
                            title = str(sub.get("headline"))
                        if not description and sub.get("description"):
                            description = str(sub.get("description"))
                        if not author and sub.get("author"):
                            auth_val = sub.get("author")
                            if isinstance(auth_val, dict):
                                author = auth_val.get("name", "")
                            elif isinstance(auth_val, list) and auth_val and isinstance(auth_val[0], dict):
                                author = auth_val[0].get("name", "")
                            elif isinstance(auth_val, str):
                                author = auth_val
                        if sub.get("articleBody"):
                            body_val = str(sub.get("articleBody")).strip()
                            if body_val and len(body_val) > 50:
                                paragraphs.append(body_val)

                        # 提取 JSON-LD 图片
                        img_val = sub.get("image")
                        if isinstance(img_val, str):
                            add_image(img_val)
                        elif isinstance(img_val, list):
                            for im in img_val:
                                if isinstance(im, str):
                                    add_image(im)
                                elif isinstance(im, dict) and im.get("url"):
                                    add_image(im.get("url"))
                        elif isinstance(img_val, dict) and img_val.get("url"):
                            add_image(img_val.get("url"))

                        # 提取 JSON-LD 视频
                        vid_val = sub.get("video")
                        if isinstance(vid_val, str):
                            add_video(vid_val)
                        elif isinstance(vid_val, dict) and vid_val.get("contentUrl"):
                            add_video(vid_val.get("contentUrl"))
        except Exception:
            pass

    # 2. 解析 OpenGraph / Meta 标签中的标题、摘要、作者、图片、视频
    def _meta(attr_name: str, attr_vals: List[str]) -> str:
        for val in attr_vals:
            tag = soup.find("meta", attrs={attr_name: val})
            if tag and tag.get("content"):
                return str(tag["content"]).strip()
        return ""

    if not title:
        title = _meta("property", ["og:title"]) or _meta("name", ["twitter:title", "title"])
        if not title and soup.title:
            title = re.sub(r'[\r\n\t]+', ' ', soup.title.get_text()).strip()
            title = re.sub(r'\s*[-_|–—]\s*[^-_|–—]{2,15}$', '', title).strip()

    if not description:
        description = _meta("property", ["og:description"]) or _meta("name", ["description", "twitter:description"])

    if not author:
        author = _meta("name", ["author"]) or _meta("property", ["article:author"])

    for prop in ["og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"]:
        for tag in soup.find_all("meta", attrs={"property": prop}) + soup.find_all("meta", attrs={"name": prop}):
            if tag.get("content"):
                add_image(str(tag["content"]))

    for prop in ["og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"]:
        for tag in soup.find_all("meta", attrs={"property": prop}) + soup.find_all("meta", attrs={"name": prop}):
            if tag.get("content"):
                add_video(str(tag["content"]))

    # 3. 精准定位核心文章主体容器 (彻底避免正则截断嵌套 div 的历史 Bug)
    for bad in soup.find_all(["script", "style", "svg", "nav", "header", "footer", "aside", "noscript"]):
        bad.decompose()

    container = None
    selector_priority = [
        "#js_content",                  # 微信公众号文章
        ".kr-rich-text-wrapper",        # 36氪正文容器
        ".article-detail-wrapper",
        ".RichText",                    # 知乎
        ".Post-RichTextContainer",
        "article",                      # HTML5 语义化文章
        "main",
        "[class*='article-body']",
        "[class*='article-content']",
        "[class*='post-content']",
        "[class*='entry-content']",
        "[class*='markdown-body']",
        "[class*='news-content']",
    ]

    for sel in selector_priority:
        found = soup.select_one(sel)
        if found and len(found.get_text(strip=True)) >= 80:
            container = found
            break

    if container is None:
        container = soup.body or soup

    # 提取正文区域内的插图 (高优先级放在前面)
    body_images: List[str] = []
    for img in container.find_all("img"):
        src = img.get("src") or img.get("data-src") or img.get("data-original") or img.get("data-actualsrc") or img.get("data-lazy-src") or ""
        c = _clean_image_url(url, src)
        if c and c not in body_images:
            body_images.append(c)

    # 合并图片（正文插图优先，OG封面兜底）
    merged_images = body_images + [im for im in images if im not in body_images]

    # 提取视频
    for v in container.find_all(["video", "source"]):
        src = v.get("src") or ""
        add_video(src)
    for ifr in container.find_all("iframe"):
        src = ifr.get("src") or ""
        if any(k in src.lower() for k in ["youtube", "bilibili", "vimeo", "player", "video"]):
            add_video(src)

    # 4. 提取纯净正文段落
    extracted_paras: List[str] = []
    if paragraphs:
        extracted_paras.extend(paragraphs)

    for tag in container.find_all(["p", "h2", "h3", "blockquote", "li"]):
        txt = re.sub(r'\s+', ' ', tag.get_text(" ", strip=True)).strip()
        if len(txt) >= 12 and txt not in extracted_paras:
            extracted_paras.append(txt)

    # 如果结构化段落太少，按文本换行兜底拆分
    if len("\n".join(extracted_paras)) < 150:
        raw_lines = container.get_text("\n", strip=True).splitlines()
        for ln in raw_lines:
            ln_clean = re.sub(r'\s+', ' ', ln).strip()
            if len(ln_clean) >= 15 and ln_clean not in extracted_paras:
                extracted_paras.append(ln_clean)

    full_body = "\n\n".join(extracted_paras).strip()
    title = html.unescape(title).strip()
    description = html.unescape(description).strip()

    return {
        "title": title,
        "description": description,
        "author": author,
        "full_body": full_body,
        "paragraph_count": len(extracted_paras),
        "images": merged_images,
        "videos": videos,
    }


def extract_content_from_url(url: str, timeout: int = 15) -> Dict[str, Any]:
    """
    智能提取网页文章、新闻资讯或社交推文的真实正文内容及多媒体素材（图片、视频）。
    两级降级架构：
    1. 极速通道：HTTP 请求 + BeautifulSoup 解析 (适用于绝大多数新闻站)；
    2. 浏览器渲染通道：当遇到 JS 反爬拦截 (如 36氪检测页/Cloudflare) 或动态 SPA 渲染导致内容过短时，自动唤起无头 Chrome 突破防线并抓取完整 DOM！
    """
    url = url.strip()
    if not url.startswith("http://") and not url.startswith("https://"):
        return {"success": False, "error": "无效的网址协议，必须以 http:// 或 https:// 开头"}

    # 特殊处理：如果是 Twitter / X 链接
    twitter_match = re.search(r'(?:twitter\.com|x\.com)/([^/]+)/status/(\d+)', url)
    if twitter_match:
        username = twitter_match.group(1)
        tweet_id = twitter_match.group(2)
        tweet_res = _extract_twitter_content(username, tweet_id, url, timeout)
        if tweet_res.get("success"):
            return tweet_res

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    parsed = None
    http_error = None
    need_browser = False

    # === 阶段一：极速 HTTP 抓取 ===
    try:
        req = urllib.request.Request(url, headers=headers)
        proxies = config.get_requests_proxies(url)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies)) if proxies else urllib.request.build_opener()
        with opener.open(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "")
            raw_data = resp.read()

            charset = "utf-8"
            match = re.search(r'charset=([a-zA-Z0-9_\-]+)', content_type)
            if match:
                charset = match.group(1).lower()
            else:
                head_preview = raw_data[:2048].decode("ascii", errors="ignore")
                meta_match = re.search(r'<meta[^>]+charset=[\"\']?([a-zA-Z0-9_\-]+)', head_preview, re.I)
                if meta_match:
                    charset = meta_match.group(1).lower()
            if charset in ["gb2312", "gbk"]:
                charset = "gb18030"

            try:
                html_text = raw_data.decode(charset, errors="replace")
            except Exception:
                html_text = raw_data.decode("utf-8", errors="replace")

            if _is_challenge_page(html_text):
                need_browser = True
            else:
                parsed = _parse_html_document(url, html_text)
                if len(parsed.get("full_body", "")) < 120 or _is_challenge_page(parsed.get("full_body", "")):
                    need_browser = True
    except Exception as e:
        http_error = str(e)
        need_browser = True

    # === 阶段二：无头 Chrome 浏览器兜底（自动突破 JS 反爬与动态渲染） ===
    if need_browser:
        pw_html, pw_err = _fetch_html_via_playwright(url, timeout=25)
        if pw_html and not _is_challenge_page(pw_html):
            pw_parsed = _parse_html_document(url, pw_html)
            # 只要浏览器渲染抓到了更多内容，则采用浏览器结果
            if len(pw_parsed.get("full_body", "")) > len((parsed or {}).get("full_body", "")):
                parsed = pw_parsed
                http_error = None
        elif pw_html and not parsed:
            parsed = _parse_html_document(url, pw_html)

    if not parsed:
        return {
            "success": False,
            "error": f"无法抓取该网页: {http_error or '请求失败或被安全拦截'}",
            "url": url
        }

    title = parsed["title"]
    description = parsed["description"]
    author = parsed["author"]
    full_body = parsed["full_body"]
    images = parsed["images"]
    videos = parsed["videos"]

    # 最后检查：如果依然只有反爬提示
    if _is_challenge_page(full_body) and len(full_body) < 150:
        return {
            "success": False,
            "error": "该网站触发了强人机验证防护，无法自动穿透提取正文。请直接打开网页复制文章内容粘贴进行改写。",
            "url": url
        }

    # 截取过长内容保护大模型上下文窗口（最多保留 3500 字精华）
    if len(full_body) > 3500:
        full_body = full_body[:3500] + "\n...(后文省略)..."

    # 组织适合 AI 改写的结构化提示素材
    prompt_lines = []
    if title:
        prompt_lines.append(f"【新闻/文章标题】：{title}")
    if author:
        prompt_lines.append(f"【作者/来源】：{author}")
    if description and description not in full_body:
        prompt_lines.append(f"【核心摘要】：{description}")
    if full_body:
        prompt_lines.append(f"【正文详情】：\n{full_body}")
    elif description:
        prompt_lines.append(f"【正文详情】：\n{description}")

    media_notes = []
    if images:
        media_notes.append(f"附带 {len(images)} 张新闻高清配图")
    if videos:
        media_notes.append(f"附带 {len(videos)} 个视频素材")
    if media_notes:
        prompt_lines.append(f"【多媒体附带素材】：{', '.join(media_notes)}（可结合推文自然引导读者看图或观看视频）")

    assembled_content = "\n\n".join(prompt_lines).strip()

    if not assembled_content:
        return {
            "success": False,
            "error": "该网页未能提取到有效的文章标题或正文内容，请直接复制正文文本粘贴进行改写。",
            "url": url
        }

    return {
        "success": True,
        "url": url,
        "title": title or "未命名网络文章",
        "description": description,
        "author": author,
        "paragraph_count": parsed["paragraph_count"],
        "content_length": len(assembled_content),
        "content": assembled_content,
        "images": images[:8],
        "videos": videos[:4],
    }

def _extract_twitter_content(username: str, tweet_id: str, original_url: str, timeout: int = 10) -> Dict[str, Any]:
    """
    专门解析推特 (Twitter/X) 推文内容与多媒体（图片/视频）
    优先调用 fxtwitter API，其次调用 Twitter oEmbed
    """
    images: List[str] = []
    videos: List[str] = []

    try:
        api_url = f"https://api.fxtwitter.com/{username}/status/{tweet_id}"
        req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
        proxies = config.get_requests_proxies(api_url)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies)) if proxies else urllib.request.build_opener()
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            tweet = data.get("tweet", {})
            text = tweet.get("text", "")
            author_info = tweet.get("author", {})
            author_name = f"{author_info.get('name', username)} (@{author_info.get('screen_name', username)})"

            media = tweet.get("media", {})
            for p in media.get("photos", []):
                p_url = p.get("url") if isinstance(p, dict) else p
                if p_url and p_url not in images:
                    images.append(p_url)
            for v in media.get("videos", []):
                v_url = v.get("url") if isinstance(v, dict) else v
                if v_url and v_url not in videos:
                    videos.append(v_url)
            for item in media.get("all", []):
                if isinstance(item, dict):
                    t = item.get("type")
                    u = item.get("url")
                    if t == "photo" and u and u not in images:
                        images.append(u)
                    elif t in ["video", "gif"] and u and u not in videos:
                        videos.append(u)

            if text:
                prompt_lines = [
                    f"【原推特作者】：{author_name}",
                    f"【原推文内容】：\n{text}"
                ]
                if images or videos:
                    prompt_lines.append(f"【推特附带媒体】：{len(images)} 张图片 / {len(videos)} 个视频")
                assembled = "\n\n".join(prompt_lines)

                return {
                    "success": True,
                    "url": original_url,
                    "title": f"推特来自 {author_name}",
                    "description": text[:150],
                    "author": author_name,
                    "content": assembled,
                    "images": images[:8],
                    "videos": videos[:4]
                }
    except Exception:
        pass

    try:
        oembed_url = f"https://publish.twitter.com/oembed?url={urllib.parse.quote(original_url)}"
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        proxies = config.get_requests_proxies(oembed_url)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies)) if proxies else urllib.request.build_opener()
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            html_chunk = data.get("html", "")
            soup = BeautifulSoup(html_chunk, "html.parser")
            p_tag = soup.find("p")
            if p_tag:
                raw_text = p_tag.get_text(" ", strip=True)
                author_name = data.get("author_name", username)
                assembled = f"【原推特作者】：{author_name} (@{username})\n【原推文内容】：\n{raw_text}"
                return {
                    "success": True,
                    "url": original_url,
                    "title": f"推特来自 {author_name}",
                    "description": raw_text[:150],
                    "author": author_name,
                    "content": assembled,
                    "images": [],
                    "videos": []
                }
    except Exception:
        pass

    return {"success": False}
