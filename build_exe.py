import os
import sys
import subprocess
import shutil

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def build(dist_dir: str = None) -> int:
    print("[*] 开始打包 Twitter AI 自动运营工作台为 EXE...")

    # 确保依赖已准备
    target_dist = dist_dir or os.path.join(BASE_DIR, "dist")
    static_dir = os.path.join(BASE_DIR, "static")
    targets_file = os.path.join(BASE_DIR, "targets.json")
    blocked_keywords_file = os.path.join(BASE_DIR, "blocked_keywords.json")
    rest_periods_file = os.path.join(BASE_DIR, "rest_periods.json")
    app_ico = os.path.join(BASE_DIR, "app.ico")
    app_png = os.path.join(BASE_DIR, "app.png")
    env_example = os.path.join(BASE_DIR, ".env.example")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--name=TwitterAutoBot",
        f"--icon={app_ico}",
        f"--distpath={target_dist}",
        "--onefile",
        "--windowed",  # 彻底隐藏 CMD 黑框，作为纯原生桌面 GUI 应用运行
        "--clean",
        "--noconfirm",
        f"--add-data={static_dir};static",
        f"--add-data={targets_file};.",
        f"--add-data={blocked_keywords_file};.",
        f"--add-data={rest_periods_file};.",
        f"--add-data={app_ico};.",
        f"--add-data={app_png};.",
        f"--add-data={env_example};.",
        "--collect-all=playwright",
        "--collect-all=uvicorn",
        "--collect-all=webview",
        "--collect-all=pystray",
        "--collect-all=PIL",
        "--collect-all=bs4",
        "--collect-all=yt_dlp",
        "--hidden-import=bs4",
        "--hidden-import=yt_dlp",
        "--hidden-import=corpus_sources",
        "--hidden-import=uvicorn.protocols.http.auto",
        "--hidden-import=uvicorn.protocols.http.h11_impl",
        "--hidden-import=uvicorn.protocols.http.httptools_impl",
        "--hidden-import=uvicorn.protocols.websockets.auto",
        "--hidden-import=uvicorn.protocols.websockets.websockets_impl",
        "--hidden-import=uvicorn.lifespan.on",
        "--hidden-import=uvicorn.lifespan.off",
        "--hidden-import=fastapi",
        "--hidden-import=starlette",
        "--hidden-import=playwright.sync_api",
        "--hidden-import=clr_loader",
        "--hidden-import=pythonnet",
        "--hidden-import=article_extractor",
        "--hidden-import=updater",
        "--hidden-import=topics_service",
        "--hidden-import=win32clipboard",
        os.path.join(BASE_DIR, "run_gui.py")
    ]

    print(f"[*] 执行命令: {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=BASE_DIR)

    if result.returncode == 0:
        exe_path = os.path.join(target_dist, "TwitterAutoBot.exe")
        print("\n" + "=" * 60)
        print(f"[√] 打包成功！EXE 文件位置:")
        print(f"    {exe_path}")
        print("=" * 60)
    else:
        print("\n[!] 打包失败，请检查上方日志。")
    return result.returncode

if __name__ == "__main__":
    raise SystemExit(build())
