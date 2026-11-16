"""
在线版本检测与自动升级模块 (自建更新服务器 + Windows EXE 无感自替换)
--------------------------------------------------------------------
安全设计：
1. 更新清单地址 (config.UPDATE_MANIFEST_URL) 与安装包下载地址均严格仅保存在后端，
   不通过前端 API、错误提示或 .env 向用户展示或暴露任何服务器 URL。
2. 支持相对路径解析：version.json 中的 download_url 可填完整 URL 或相对清单的路径。
3. 支持流式下载进度跟踪、可选 SHA256 校验、ZIP 安全解压 / PE MZ 头校验、
   Windows 批处理自动替换并重启，保留全部本地配置与历史数据。
"""

import os
import sys
import re
import time
import shutil
import hashlib
import zipfile
import threading
import subprocess
import urllib.parse
import requests

import config


_state_lock = threading.Lock()
update_state = {
    "status": "idle",        # idle | downloading | extracting | applying | error
    "progress": 0,
    "downloaded_bytes": 0,
    "total_bytes": 0,
    "message": "",
    "error": "",
}
_cached_package = {
    "version": "",
    "download_url": "",
    "sha256": "",
}


def get_update_state() -> dict:
    with _state_lock:
        return dict(update_state)


def _set_state(**kwargs):
    with _state_lock:
        update_state.update(kwargs)


def _sanitize_error_text(raw_text: str) -> str:
    """移除任何可能泄露更新服务器域名、完整 URL、IP 或端口的敏感信息"""
    text = str(raw_text or "").strip()
    if not text:
        return "未知网络错误"

    # 移除显式配置与缓存过的更新源域名
    sensitive_hosts = set()
    for candidate_url in (
        getattr(config, "UPDATE_MANIFEST_URL", ""),
        _cached_package.get("download_url", ""),
    ):
        if candidate_url:
            try:
                host = (urllib.parse.urlparse(candidate_url).hostname or "").strip()
                if host:
                    sensitive_hosts.add(host)
            except Exception:
                pass

    for host in sensitive_hosts:
        text = re.sub(re.escape(host), "[更新服务器]", text, flags=re.IGNORECASE)

    text = re.sub(r"https?://[^\s'\"<>]+", "[更新地址]", text, flags=re.IGNORECASE)
    text = re.sub(r"host\s*=\s*['\"][^'\"]+['\"]", "host='[更新服务器]'", text, flags=re.IGNORECASE)
    text = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b", "[服务器节点]", text)
    return text


def _format_user_error(err: Exception, fallback_prefix: str = "操作失败") -> str:
    """将底层异常转换为对用户友好且不泄露更新源地址的提示"""
    if isinstance(err, requests.exceptions.ProxyError):
        return "本地代理连接更新服务异常且直连未成功，请检查代理软件或网络状态后重试。"
    if isinstance(err, requests.exceptions.SSLError):
        return "与更新服务建立安全连接失败，请检查系统时间或网络环境后重试。"
    if isinstance(err, (requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout, requests.exceptions.Timeout)):
        return "连接更新服务或下载数据包超时，请稍后重试。"
    if isinstance(err, (requests.exceptions.ChunkedEncodingError, requests.exceptions.ConnectionError)):
        return "下载过程中网络连接中断，请检查网络稳定性后重试。"

    clean = _sanitize_error_text(str(err))
    if any(k in clean for k in ("HTTPSConnectionPool", "HTTPConnectionPool", "Max retries exceeded", "Read timed out")):
        return "连接更新服务超时或网络波动，请稍后重试。"
    if clean.startswith(fallback_prefix):
        return clean
    return f"{fallback_prefix}: {clean}"


def parse_version_tuple(ver_str: str) -> tuple:
    """将 'v1.7.0' / '1.7.0-beta' 解析为可比较的数字元组 (1, 7, 0)"""
    raw = (ver_str or "").strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", raw)[:4]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def is_newer_version(remote_ver: str, current_ver: str) -> bool:
    if not remote_ver:
        return False
    return parse_version_tuple(remote_ver) > parse_version_tuple(current_ver)


def _build_route_plan(url: str) -> list:
    """
    构建请求路由优先级列表：
    - 若用户在软件中显式配置了本地代理端口：优先走配置代理，失败则回退直连（禁用系统环境变量代理）。
    - 若用户未配置本地代理端口（默认直连模式）：优先严格直连（绕过 Windows 系统代理，避免大文件经分流节点卡死），失败再尝试系统代理。
    """
    configured_proxies = config.get_requests_proxies(url)
    if configured_proxies:
        return [("configured", configured_proxies), ("direct", {})]
    return [("direct", {}), ("system", None)]


def _create_session(route_name: str, route_proxies) -> requests.Session:
    sess = requests.Session()
    if route_name == "system":
        sess.trust_env = True
    elif route_name == "direct":
        sess.trust_env = False
        sess.proxies = {}
    else:
        sess.trust_env = False
        sess.proxies = dict(route_proxies or {})
    return sess


def _request_with_proxy_fallback(method: str, url: str, **kwargs):
    """按智能路由策略发起请求，在超时或连接异常时自动切换备用链路"""
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault("User-Agent", f"TwitterAutoBot-Updater/{getattr(config, 'APP_VERSION', '1.7.0')}")
    timeout = kwargs.pop("timeout", (10, 15))
    routes = _build_route_plan(url)

    last_err = None
    for route_name, route_proxies in routes:
        sess = _create_session(route_name, route_proxies)
        try:
            return sess.request(method, url, headers=headers, timeout=timeout, **kwargs)
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as err:
            last_err = err
            try:
                sess.close()
            except Exception:
                pass
            continue
    if last_err:
        raise last_err
    raise RuntimeError("无法建立网络请求")


def check_for_updates() -> dict:
    """从后端内置的私有更新源检测最新版本，返回脱敏后的结果（绝不返回服务器 URL）"""
    current_version = getattr(config, "APP_VERSION", "1.7.0")
    manifest_url = (getattr(config, "UPDATE_MANIFEST_URL", "") or "").strip()
    is_frozen = bool(getattr(sys, "frozen", False))

    if not manifest_url:
        return {
            "success": False,
            "current_version": current_version,
            "has_update": False,
            "has_package": False,
            "is_frozen": is_frozen,
            "error": "在线更新服务尚未配置服务器地址，请联系管理员获取最新版本。",
        }

    try:
        headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
        resp = _request_with_proxy_fallback("GET", manifest_url, headers=headers, timeout=(10, 12))
        try:
            if resp.status_code >= 400:
                return {
                    "success": False,
                    "current_version": current_version,
                    "has_update": False,
                    "has_package": False,
                    "is_frozen": is_frozen,
                    "error": f"检测更新失败（更新服务返回 HTTP {resp.status_code}），请稍后重试。",
                }

            data = resp.json()
        finally:
            try:
                resp.close()
            except Exception:
                pass

        if not isinstance(data, dict):
            return {
                "success": False,
                "current_version": current_version,
                "has_update": False,
                "has_package": False,
                "is_frozen": is_frozen,
                "error": "更新服务响应格式无效，请稍后重试。",
            }

        remote_ver = str(data.get("version") or data.get("tag") or data.get("tag_name") or "").strip().lstrip("vV")
        changelog = str(data.get("changelog") or data.get("notes") or data.get("body") or "").strip()
        published_at = str(data.get("published_at") or data.get("date") or "")[:10]
        raw_dl = str(data.get("download_url") or data.get("url") or "").strip()
        dl_url = urllib.parse.urljoin(manifest_url, raw_dl) if raw_dl else ""
        sha256 = str(data.get("sha256") or "").strip()

        if not remote_ver:
            return {
                "success": False,
                "current_version": current_version,
                "has_update": False,
                "has_package": False,
                "is_frozen": is_frozen,
                "error": "更新清单中未包含有效版本号。",
            }

        has_update = is_newer_version(remote_ver, current_version)
        with _state_lock:
            _cached_package["version"] = remote_ver
            _cached_package["download_url"] = dl_url
            _cached_package["sha256"] = sha256

        return {
            "success": True,
            "current_version": current_version,
            "latest_version": remote_ver,
            "has_update": has_update,
            "has_package": bool(dl_url),
            "is_frozen": is_frozen,
            "changelog": changelog or "常规性能优化与体验改进",
            "published_at": published_at,
            "message": f"发现新版本 v{remote_ver}！" if has_update else f"当前已是最新版本 (v{current_version})",
        }
    except requests.exceptions.Timeout:
        return {
            "success": False,
            "current_version": current_version,
            "has_update": False,
            "has_package": False,
            "is_frozen": is_frozen,
            "error": "连接更新服务器超时，请检查本地网络连接后重试。",
        }
    except Exception as err:
        return {
            "success": False,
            "current_version": current_version,
            "has_update": False,
            "has_package": False,
            "is_frozen": is_frozen,
            "error": _format_user_error(err, "暂时无法连接更新服务器"),
        }


def cleanup_old_update_artifacts():
    """在应用启动时清理上次在线升级残留的 .bak / .old_* 与临时解包目录"""
    try:
        base_dir = getattr(config, "BASE_DIR", os.path.dirname(os.path.abspath(__file__)))
        staging_dir = os.path.join(base_dir, "_update_staging")
        if os.path.exists(staging_dir):
            shutil.rmtree(staging_dir, ignore_errors=True)
        if getattr(sys, "frozen", False):
            exe_dir = os.path.dirname(os.path.abspath(sys.executable))
            exe_base = os.path.basename(sys.executable)
            for fname in os.listdir(exe_dir):
                if fname.startswith(exe_base) and (fname.endswith(".bak") or ".old_" in fname):
                    try:
                        os.remove(os.path.join(exe_dir, fname))
                    except Exception:
                        pass
    except Exception:
        pass


def _is_valid_pe_exe(file_path: str) -> bool:
    try:
        if not os.path.isfile(file_path) or os.path.getsize(file_path) < 5 * 1024 * 1024:
            return False
        with open(file_path, "rb") as f:
            return f.read(2) == b"MZ"
    except Exception:
        return False


def _sha256_file(file_path: str) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            buf = f.read(1048576)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def _parse_content_range(header_val: str):
    """解析 Content-Range: bytes start-end/total"""
    m = re.match(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", str(header_val or ""), re.IGNORECASE)
    if not m:
        return None, None, None
    start = int(m.group(1))
    end = int(m.group(2))
    total = int(m.group(3)) if m.group(3).isdigit() else None
    return start, end, total


class _IncompleteStreamError(Exception):
    pass


class _RetryableHttpError(Exception):
    def __init__(self, status_code: int):
        super().__init__(f"更新服务返回 HTTP {status_code}")
        self.status_code = status_code


def _download_package_with_resume(dl_url: str, pkg_path: str):
    """
    带智能路由切换与 HTTP Range 断点续传的流式下载器：
    - 默认未填软件内代理端口时优先直连（绕过易断流的系统分流代理），超时/失败时自动切备用链路；
    - 下载途中若发生读超时或连接中断，自动保留已下载分片并按 Range 断点续传（最多尝试 6 次）。
    """
    routes = _build_route_plan(dl_url)
    max_attempts = 6
    route_idx = 0
    total = 0
    etag = ""
    last_err = None

    for attempt in range(1, max_attempts + 1):
        route_name, route_proxies = routes[route_idx % len(routes)]
        downloaded = os.path.getsize(pkg_path) if os.path.exists(pkg_path) else 0
        if total > 0 and downloaded >= total:
            return

        req_headers = {
            "User-Agent": f"TwitterAutoBot-Updater/{getattr(config, 'APP_VERSION', '1.7.0')}",
            "Accept-Encoding": "identity",
        }
        if downloaded > 0:
            req_headers["Range"] = f"bytes={downloaded}-"
            if etag:
                req_headers["If-Range"] = etag

        sess = _create_session(route_name, route_proxies)
        resp = None
        try:
            resp = sess.get(dl_url, headers=req_headers, stream=True, timeout=(12, 45))

            if resp.status_code == 416:
                if total > 0 and downloaded >= total:
                    return
                if os.path.exists(pkg_path):
                    try:
                        os.remove(pkg_path)
                    except Exception:
                        pass
                total = 0
                etag = ""
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                raise _RetryableHttpError(resp.status_code)

            if resp.status_code >= 400:
                raise RuntimeError(f"下载失败：更新服务返回 HTTP {resp.status_code}")

            resp_etag = (resp.headers.get("ETag") or "").strip()
            if resp_etag:
                etag = resp_etag

            if resp.status_code == 206:
                cr_start, _, cr_total = _parse_content_range(resp.headers.get("Content-Range", ""))
                if cr_total:
                    total = cr_total
                elif total <= 0:
                    cl = int(resp.headers.get("Content-Length") or 0)
                    if cl > 0:
                        total = downloaded + cl
                if cr_start is not None and cr_start != downloaded:
                    # 偏移不一致，清空重新完整下载
                    if os.path.exists(pkg_path):
                        os.remove(pkg_path)
                    downloaded = 0
                    raise _IncompleteStreamError("分片偏移不一致，准备重新校验下载")
                file_mode = "ab"
            else:
                file_mode = "wb"
                downloaded = 0
                cl = int(resp.headers.get("Content-Length") or 0)
                if cl > 0:
                    total = cl

            with open(pkg_path, file_mode) as f:
                for chunk in resp.iter_content(chunk_size=131072):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    pct = min(99, int((downloaded / total) * 100)) if total > 0 else 0
                    _set_state(
                        status="downloading",
                        progress=pct,
                        downloaded_bytes=downloaded,
                        total_bytes=total,
                        message=f"正在下载更新包 ({round(downloaded / 1048576, 1)} MB"
                        + (f" / {round(total / 1048576, 1)} MB)" if total > 0 else ")"),
                    )

            if total > 0 and downloaded < total:
                raise _IncompleteStreamError(f"连接提前结束 ({downloaded}/{total})")
            return
        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            _IncompleteStreamError,
            _RetryableHttpError,
        ) as err:
            last_err = err
            route_idx += 1
            if attempt >= max_attempts:
                break
            cur_bytes = os.path.getsize(pkg_path) if os.path.exists(pkg_path) else 0
            cur_pct = min(99, int((cur_bytes / total) * 100)) if total > 0 else 0
            _set_state(
                status="downloading",
                progress=cur_pct,
                downloaded_bytes=cur_bytes,
                total_bytes=total,
                message=f"网络波动，正在自动切换链路并断点续传 ({attempt}/{max_attempts - 1})...",
            )
            time.sleep(min(4.0, 1.2 * attempt))
        finally:
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass
            try:
                sess.close()
            except Exception:
                pass

    if last_err:
        raise last_err
    raise RuntimeError("下载更新包失败，请稍后重试")


def start_upgrade() -> dict:
    """使用后端缓存的最新版本包地址在后台下载、校验并自动替换重启（不在前端传任何 URL）"""
    with _state_lock:
        dl_url = (_cached_package.get("download_url") or "").strip()
        expected_sha256 = (_cached_package.get("sha256") or "").strip()
        cur_status = update_state["status"]

    if not dl_url or not (dl_url.startswith("http://") or dl_url.startswith("https://")):
        # 兜底：若还没缓存过，先同步拉一次检查
        chk = check_for_updates()
        if not chk.get("success") or not chk.get("has_update"):
            return {"started": False, "error": chk.get("error") or "暂无可升级的新版本"}
        with _state_lock:
            dl_url = (_cached_package.get("download_url") or "").strip()
            expected_sha256 = (_cached_package.get("sha256") or "").strip()
        if not dl_url:
            return {"started": False, "error": "服务端暂未提供有效的更新安装包"}

    if not getattr(sys, "frozen", False):
        return {
            "started": False,
            "error": "当前为源码运行模式，请通过开发方式更新或运行打包版 EXE 执行在线升级。",
        }

    if cur_status in ("downloading", "extracting", "applying"):
        return {"started": False, "error": "更新任务正在进行中，请勿重复点击"}

    _set_state(
        status="downloading",
        progress=0,
        downloaded_bytes=0,
        total_bytes=0,
        message="正在连接更新服务器...",
        error="",
    )

    def _worker():
        base_dir = getattr(config, "BASE_DIR", os.path.dirname(os.path.abspath(sys.executable)))
        staging_dir = os.path.join(base_dir, "_update_staging")
        try:
            if os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            os.makedirs(staging_dir, exist_ok=True)

            clean_name = os.path.basename(dl_url.split("?")[0]) or "update_pkg.bin"
            pkg_path = os.path.join(staging_dir, clean_name)

            _download_package_with_resume(dl_url, pkg_path)

            _set_state(status="extracting", progress=99, message="正在校验安装包完整性...")
            if expected_sha256:
                actual_sha = _sha256_file(pkg_path)
                if actual_sha != expected_sha256.lower():
                    raise RuntimeError("更新包完整性校验失败 (SHA256 不匹配)，已取消升级")

            _set_state(status="extracting", progress=99, message="正在校验并解压新版程序...")
            new_exe_path = os.path.join(staging_dir, "TwitterAutoBot.exe.new")

            is_zip = pkg_path.lower().endswith(".zip")
            if not is_zip:
                with open(pkg_path, "rb") as tf:
                    is_zip = tf.read(4) == b"PK\x03\x04"

            if is_zip:
                found_exe = False
                with zipfile.ZipFile(pkg_path, "r") as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        norm_name = info.filename.replace("\\", "/")
                        if ".." in norm_name.split("/"):
                            continue
                        if norm_name.lower().endswith(".exe"):
                            with zf.open(info, "r") as src, open(new_exe_path, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            found_exe = True
                            break
                if not found_exe:
                    raise RuntimeError("更新包内未包含有效可执行程序")
            else:
                shutil.move(pkg_path, new_exe_path)

            if not _is_valid_pe_exe(new_exe_path):
                raise RuntimeError("下载的安装包无效或已损坏，请稍后重试")

            cur_exe = os.path.abspath(sys.executable)
            bak_exe = cur_exe + ".bak"
            pid = os.getpid()
            bat_path = os.path.join(staging_dir, "apply_update.bat")
            log_path = os.path.join(staging_dir, "apply_update.log")

            bat_content = (
                "@echo off\r\n"
                "chcp 65001 >nul\r\n"
                "setlocal enabledelayedexpansion\r\n"
                "set \"_MEIPASS=\"\r\n"
                "set \"_MEIPASS2=\"\r\n"
                "set \"_PYI_ARCHIVE_FILE=\"\r\n"
                "set \"_PYI_SPLASH_IPC=\"\r\n"
                f'set "LOG_FILE={log_path}"\r\n'
                'echo [%date% %time%] 开始执行版本热更新替换... > "%LOG_FILE%"\r\n'
                "set /a tries=0\r\n"
                ":wait_exit\r\n"
                f'tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul\r\n'
                "if not errorlevel 1 (\r\n"
                "    set /a tries+=1\r\n"
                "    if !tries! GEQ 15 goto force_kill\r\n"
                "    timeout /t 1 /nobreak >nul\r\n"
                "    goto wait_exit\r\n"
                ")\r\n"
                ":force_kill\r\n"
                'echo [%date% %time%] 正在终止旧版本残留进程... >> "%LOG_FILE%"\r\n'
                'taskkill /F /IM TwitterAutoBot.exe >> "%LOG_FILE%" 2>&1\r\n'
                "timeout /t 1 /nobreak >nul\r\n"
                ":do_replace\r\n"
                "set /a mv_tries=0\r\n"
                ":retry_move\r\n"
                f'if exist "{bak_exe}" del /F /Q "{bak_exe}" >> "%LOG_FILE%" 2>&1\r\n'
                f'set "TARGET_BAK={bak_exe}"\r\n'
                f'if exist "{bak_exe}" (\r\n'
                f'    set "TARGET_BAK={cur_exe}.old_!random!"\r\n'
                ")\r\n"
                'echo [%date% %time%] 备份当前可执行文件至 !TARGET_BAK!... >> "%LOG_FILE%"\r\n'
                f'move /Y "{cur_exe}" "!TARGET_BAK!" >> "%LOG_FILE%" 2>&1\r\n'
                "if errorlevel 1 (\r\n"
                "    set /a mv_tries+=1\r\n"
                "    if !mv_tries! GEQ 10 (\r\n"
                '        echo [%date% %time%] 无法移动原 EXE 文件，更新失败。 >> "%LOG_FILE%"\r\n'
                "        exit /b 1\r\n"
                "    )\r\n"
                '    taskkill /F /IM TwitterAutoBot.exe >nul 2>&1\r\n'
                "    timeout /t 1 /nobreak >nul\r\n"
                "    goto retry_move\r\n"
                ")\r\n"
                'echo [%date% %time%] 正在将新版本 EXE 写入目标路径... >> "%LOG_FILE%"\r\n'
                f'move /Y "{new_exe_path}" "{cur_exe}" >> "%LOG_FILE%" 2>&1\r\n'
                "if errorlevel 1 (\r\n"
                '    echo [%date% %time%] 写入新版本失败，正在回滚... >> "%LOG_FILE%"\r\n'
                f'    if exist "!TARGET_BAK!" if not exist "{cur_exe}" move /Y "!TARGET_BAK!" "{cur_exe}" >> "%LOG_FILE%" 2>&1\r\n'
                "    exit /b 1\r\n"
                ")\r\n"
                'echo [%date% %time%] 更新成功完成，正在启动新版本... >> "%LOG_FILE%"\r\n'
                f'start "" "{cur_exe}"\r\n'
            )
            with open(bat_path, "w", encoding="utf-8") as bf:
                bf.write(bat_content)

            _set_state(
                status="applying",
                progress=100,
                message="更新包校验通过，即将自动关闭并重启至新版本...",
            )

            def _do_restart():
                time.sleep(0.9)
                try:
                    from bot_service import bot_service
                    bot_service.stop()
                except Exception:
                    pass
                try:
                    import run_gui
                    run_gui.stop_tray_icon()
                except Exception:
                    pass
                clean_env = {
                    k: v
                    for k, v in os.environ.items()
                    if not k.startswith("_MEI") and not k.startswith("_PYI_")
                }
                creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen(
                    ["cmd.exe", "/c", bat_path],
                    cwd=base_dir,
                    env=clean_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creation_flags,
                )
                time.sleep(0.3)
                os._exit(0)

            threading.Thread(target=_do_restart, daemon=True).start()
        except Exception as e:
            safe_err = _format_user_error(e, "升级失败")
            msg = safe_err if safe_err.startswith("升级失败") else f"升级失败: {safe_err}"
            _set_state(status="error", error=safe_err, message=msg)

    threading.Thread(target=_worker, daemon=True).start()
    return {"started": True}
