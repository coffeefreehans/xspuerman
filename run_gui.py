"""
Twitter AI 自动化运营 - 可视化界面一键启动器
-------------------------------------------
启动本地 Web 服务并弹出专属控制台窗口或浏览器界面。
"""

import sys
import os
import io
import time
import threading
import webbrowser
import uvicorn
import config

# 当使用 --noconsole / --windowed 打包时彻底静默输出并转储至 app.log
if getattr(sys, 'frozen', False):
    try:
        log_file = os.path.join(config.BASE_DIR, "app.log")
        log_fp = open(log_file, "a", encoding="utf-8", buffering=1)
        sys.stdout = log_fp
        sys.stderr = log_fp
    except Exception:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
else:
    if sys.platform.startswith("win"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

PORT = 8765
HOST = "127.0.0.1"
URL = f"http://{HOST}:{PORT}"

def find_available_port(host="127.0.0.1", start_port=8765):
    import socket
    for port in range(start_port, start_port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex((host, port)) != 0:
                return port
    return start_port

def start_server():
    from server import app
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")

_tray_icon = None
_tray_lock = threading.Lock()

def create_tray_image():
    from PIL import Image
    for icon_name in ["app.png", "app.ico"]:
        for root in [config.RESOURCE_DIR, config.BASE_DIR]:
            p = os.path.join(root, icon_name)
            if os.path.exists(p):
                try:
                    img = Image.open(p)
                    return img.resize((64, 64))
                except Exception:
                    pass

    # 回退备用绘制
    from PIL import ImageDraw
    img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([2, 2, 62, 62], radius=14, fill=(15, 23, 42, 255), outline=(56, 189, 248, 255), width=3)
    draw.line([18, 16, 46, 48], fill=(255, 255, 255, 255), width=5)
    draw.line([46, 16, 18, 48], fill=(56, 189, 248, 255), width=5)
    return img

def ensure_tray_icon(window):
    global _tray_icon
    with _tray_lock:
        if _tray_icon is not None and getattr(_tray_icon, "visible", False):
            return _tray_icon
        try:
            import pystray

            def on_show(icon, item):
                try:
                    window.show()
                    window.restore()
                except Exception as e:
                    print(f"恢复窗口异常: {e}")

            def on_exit(icon, item):
                try:
                    from bot_service import bot_service
                    bot_service.stop()
                except Exception:
                    pass
                if icon:
                    try:
                        icon.stop()
                    except Exception:
                        pass
                os._exit(0)

            menu = pystray.Menu(
                pystray.MenuItem("打开控制台", on_show, default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("彻底退出程序", on_exit)
            )

            _tray_icon = pystray.Icon(
                "TwitterAutoBot",
                create_tray_image(),
                "Twitter AI 自动化运营中枢 (后台运行中)",
                menu=menu
            )
            _tray_icon.run_detached()
            return _tray_icon
        except Exception as e:
            print(f"启动系统托盘图标异常: {e}")
            return None

def stop_tray_icon():
    global _tray_icon
    with _tray_lock:
        if _tray_icon is not None:
            try:
                _tray_icon.stop()
            except Exception:
                pass
            _tray_icon = None

def launch():
    try:
        import updater
        updater.cleanup_old_update_artifacts()
    except Exception:
        pass

    # 命令行快速授权模式
    if "--login" in sys.argv:
        from login_helper import run_login
        run_login()
        sys.exit(0)

    global PORT, URL
    PORT = find_available_port(HOST, 8765)
    URL = f"http://{HOST}:{PORT}"

    print("=" * 60)
    print(" 正在启动 Twitter AI 自动化运营工作台...")
    print(f" 本地控制台地址: {URL}")
    print("=" * 60)

    # 启动后台 Uvicorn 服务
    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()

    # 等待服务就绪
    time.sleep(1.5)

    opened_native = False
    # 若无 --browser-only 参数，优先尝试弹出原生桌面控制台窗口
    if "--browser-only" not in sys.argv:
        try:
            import webview
            print("[+] 正在唤起桌面原生窗口...")
            window = webview.create_window(
                "Twitter (X) AI 自动化运营中枢",
                URL,
                width=1280,
                height=850,
                min_size=(960, 650)
            )
            opened_native = True

            def on_closing():
                close_to_tray = getattr(config, "CLOSE_TO_TRAY", True)
                if close_to_tray:
                    # 是：关闭界面时不退出，隐藏窗口并在右下角显示系统托盘图标
                    try:
                        window.hide()
                        ensure_tray_icon(window)
                    except Exception as e:
                        print(f"最小化到托盘异常: {e}")
                    return False
                else:
                    # 否：没有右下角图标，关闭即完全结束退出
                    stop_tray_icon()
                    try:
                        from bot_service import bot_service
                        bot_service.stop()
                    except Exception:
                        pass
                    threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0))).start()
                    return True

            window.events.closing += on_closing

            webview.start()
            return
        except Exception as e:
            print(f"[*] 切换为系统浏览器模式 ({e})")

    # 若未唤起原生窗口，使用默认浏览器打开
    if not opened_native:
        try:
            webbrowser.open(URL)
            print(f"[+] 已在默认浏览器打开: {URL}")
        except Exception as e:
            print(f"[!] 浏览器自动打开失败: {e}")

        # 保持主线程存活
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n[*] 控制台已退出。")

if __name__ == "__main__":
    launch()
