import urllib.request
import urllib.parse
import re
import json
import html
from typing import Dict, Any, Optional, List

def _clean_image_url(base_url: str, img_src: str) -> Optional[str]:
    if not img_src:
        return None
    img_src = img_src.strip()
    if img_src.startswith("data:") or len(img_src) < 8:
        return None
    lower = img_src.lower()
    # 过滤常见微型图标、头像、追踪像素、占位图
    if any(k in lower for k in [".ico", "avatar", "spacer", "pixel", "1x1", "tracking", "emoji", "favicon", "site_icon"]):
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

def extract_content_from_url(url: str, timeout: int = 15) -> Dict[str, Any]:
    """
    智能提取网页文章、新闻资讯或社交推文的真实正文内容及多媒体素材（图片、视频）。
    支持 JSON-LD Schema、OpenGraph、HTML5 Semantic Article 标签以及推特推文解析。
    """
    url = url.strip()
    if not url.startswith("http://") and not url.startswith("https://"):
        return {"success": False, "error": "无效的网址协议，必须以 http:// 或 https:// 开头"}

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    # 特殊处理：如果是 Twitter / X 链接
    twitter_match = re.search(r'(?:twitter\.com|x\.com)/([^/]+)/status/(\d+)', url)
    if twitter_match:
        username = twitter_match.group(1)
        tweet_id = twitter_match.group(2)
        tweet_res = _extract_twitter_content(username, tweet_id, url, timeout)
        if tweet_res.get("success"):
            return tweet_res
        # 若专用通道失败，继续使用通用网页解析兜底

    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "")
            raw_data = resp.read()

            # 检测网页编码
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

    except Exception as e:
        return {
            "success": False,
            "error": f"无法抓取该网页: {str(e)}",
            "url": url
        }

    title = ""
    description = ""
    paragraphs = []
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
    json_ld_blocks = re.findall(r'<script[^>]*type=[\"\']application/ld\+json[\"\'][^>]*>(.*?)</script>', html_text, re.DOTALL | re.IGNORECASE)
    for j_str in json_ld_blocks:
        try:
            data = json.loads(j_str.strip())
            items = data if isinstance(data, list) else [data]
            for it in items:
                if not isinstance(it, dict):
                    continue
                # 处理 @graph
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

                        # 提取 JSON-LD 中的图片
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

                        # 提取 JSON-LD 中的视频
                        vid_val = sub.get("video")
                        if isinstance(vid_val, str):
                            add_video(vid_val)
                        elif isinstance(vid_val, dict) and vid_val.get("contentUrl"):
                            add_video(vid_val.get("contentUrl"))
        except Exception:
            pass

    # 2. 解析 OpenGraph / Meta 标签中的标题、摘要、图片、视频
    if not title:
        og_t = re.search(r'<meta[^>]*property=[\"\']og:title[\"\'][^>]*content=[\"\'](.*?)[\"\']', html_text, re.I) or \
               re.search(r'<meta[^>]*content=[\"\'](.*?)[\"\'][^>]*property=[\"\']og:title[\"\']', html_text, re.I) or \
               re.search(r'<meta[^>]*name=[\"\']twitter:title[\"\'][^>]*content=[\"\'](.*?)[\"\']', html_text, re.I)
        if og_t:
            title = og_t.group(1)
        else:
            t_match = re.search(r'<title[^>]*>(.*?)</title>', html_text, re.DOTALL | re.I)
            if t_match:
                title = re.sub(r'[\r\n\t]+', ' ', t_match.group(1)).strip()
                title = re.sub(r' - [^-]+$', '', title).strip()

    if not description:
        og_d = re.search(r'<meta[^>]*property=[\"\']og:description[\"\'][^>]*content=[\"\'](.*?)[\"\']', html_text, re.I) or \
               re.search(r'<meta[^>]*content=[\"\'](.*?)[\"\'][^>]*property=[\"\']og:description[\"\']', html_text, re.I) or \
               re.search(r'<meta[^>]*name=[\"\']description[\"\'][^>]*content=[\"\'](.*?)[\"\']', html_text, re.I) or \
               re.search(r'<meta[^>]*name=[\"\']twitter:description[\"\'][^>]*content=[\"\'](.*?)[\"\']', html_text, re.I)
        if og_d:
            description = og_d.group(1)

    # OpenGraph / Twitter 配图
    og_imgs = re.findall(r'<meta[^>]+(?:property|name)=[\"\'](?:og:image|og:image:url|og:image:secure_url|twitter:image|twitter:image:src)[\"\'][^>]+content=[\"\'](.*?)[\"\']', html_text, re.I)
    og_imgs += re.findall(r'<meta[^>]+content=[\"\'](.*?)[\"\'][^>]+(?:property|name)=[\"\'](?:og:image|og:image:url|og:image:secure_url|twitter:image|twitter:image:src)[\"\']', html_text, re.I)
    for oi in og_imgs:
        add_image(oi)

    # OpenGraph / Twitter 视频
    og_vids = re.findall(r'<meta[^>]+(?:property|name)=[\"\'](?:og:video|og:video:url|og:video:secure_url|twitter:player:stream)[\"\'][^>]+content=[\"\'](.*?)[\"\']', html_text, re.I)
    og_vids += re.findall(r'<meta[^>]+content=[\"\'](.*?)[\"\'][^>]+(?:property|name)=[\"\'](?:og:video|og:video:url|og:video:secure_url|twitter:player:stream)[\"\']', html_text, re.I)
    for ov in og_vids:
        add_video(ov)

    # 3. 提取 HTML 正文内容（智能清洗去除脚本、导航、页脚、广告）
    clean_html = re.sub(r'<(script|style|svg|nav|header|footer|aside|noscript)[^>]*>.*?</\1>', '', html_text, flags=re.DOTALL | re.IGNORECASE)

    # 优先在 <article> 或 <main> 或具有正文类名的容器内抓取
    article_html = ""
    art_m = re.search(r'<article[^>]*>(.*?)</article>', clean_html, re.DOTALL | re.IGNORECASE)
    if art_m:
        article_html = art_m.group(1)
    else:
        main_m = re.search(r'<main[^>]*>(.*?)</main>', clean_html, re.DOTALL | re.IGNORECASE)
        if main_m:
            article_html = main_m.group(1)
        else:
            # 常见文章容器类
            content_m = re.search(r'<div[^>]+class=[\"\'][^\"\']*(?:article-body|post-content|entry-content|content|markdown)[^\"\']*[\"\'][^>]*>(.*?)</div>', clean_html, re.DOTALL | re.IGNORECASE)
            if content_m:
                article_html = content_m.group(1)
            else:
                article_html = clean_html

    # 提取文章正文区域内的 <img> 标签（优先正文中的插图）
    body_imgs = re.findall(r'<img[^>]+(?:src|data-src|data-original|data-actualsrc|data-lazy-src)=[\"\'](.*?)[\"\']', article_html, re.I)
    for bi in body_imgs:
        add_image(bi)

    # 提取文章正文区域内的 <video> 与 <source> 标签
    body_vids = re.findall(r'<(?:video|source)[^>]+src=[\"\'](.*?)[\"\']', article_html, re.I)
    for bv in body_vids:
        add_video(bv)

    # 提取视频 iframe（例如 YouTube, B站 等内嵌视频）
    iframe_vids = re.findall(r'<iframe[^>]+src=[\"\'](.*?(?:youtube|bilibili|vimeo|player)[^\"\']*)[\"\']', article_html, re.I)
    for iv in iframe_vids:
        add_video(iv)

    # 提取所有段落 <p>...</p>
    p_tags = re.findall(r'<p[^>]*>(.*?)</p>', article_html, re.DOTALL | re.IGNORECASE)
    extracted_paras = []
    for p in p_tags:
        # 去掉内部标签
        text = re.sub(r'<[^>]+>', ' ', p)
        text = html.unescape(text).strip()
        text = re.sub(r'\s+', ' ', text)
        if len(text) >= 15:  # 忽略太短的杂质段落
            if text not in extracted_paras:
                extracted_paras.append(text)

    # 如果 <p> 标签提取为空，尝试按换行和 <div> 清洗
    if not extracted_paras:
        clean_text = re.sub(r'<[^>]+>', '\n', article_html)
        clean_text = html.unescape(clean_text)
        for line in clean_text.splitlines():
            line = line.strip()
            if len(line) >= 20 and line not in extracted_paras:
                extracted_paras.append(line)

    # 整合所有段落
    full_body = "\n\n".join(extracted_paras)
    title = html.unescape(title).strip()
    description = html.unescape(description).strip()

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

    # 如果抓取到了媒体，在素材提示中明确标注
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
            "error": "该网页未能提取到有效的文章标题或正文内容，可能是纯动态渲染或存在反爬拦截。请直接复制文章正文粘贴进行改写。",
            "url": url
        }

    return {
        "success": True,
        "url": url,
        "title": title or "未命名网络文章",
        "description": description,
        "author": author,
        "paragraph_count": len(extracted_paras),
        "content_length": len(assembled_content),
        "content": assembled_content,
        "images": images[:8],   # 最多返回前 8 张核心配图
        "videos": videos[:4],   # 最多返回前 4 个视频
    }

def _extract_twitter_content(username: str, tweet_id: str, original_url: str, timeout: int = 10) -> Dict[str, Any]:
    """
    专门解析推特 (Twitter/X) 推文内容与多媒体（图片/视频）
    优先调用 fxtwitter API，其次调用 Twitter oEmbed
    """
    images: List[str] = []
    videos: List[str] = []

    # 1. 尝试 fxtwitter API
    try:
        api_url = f"https://api.fxtwitter.com/{username}/status/{tweet_id}"
        req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            tweet = data.get("tweet", {})
            text = tweet.get("text", "")
            author_info = tweet.get("author", {})
            author_name = f"{author_info.get('name', username)} (@{author_info.get('screen_name', username)})"

            # 提取推特多媒体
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

    # 2. 尝试 publish.twitter.com/oembed
    try:
        oembed_url = f"https://publish.twitter.com/oembed?url={urllib.parse.quote(original_url)}"
        req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            html_chunk = data.get("html", "")
            # 从 blockquote 中剥离推文正文
            p_m = re.search(r'<p[^>]*>(.*?)</p>', html_chunk, re.DOTALL | re.I)
            if p_m:
                raw_text = re.sub(r'<[^>]+>', ' ', p_m.group(1))
                raw_text = html.unescape(raw_text).strip()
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
