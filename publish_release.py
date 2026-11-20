"""
一键打包并发布更新包至自建服务器 (45.205.28.210)
-------------------------------------------------
语义化版本规范 (MAJOR.MINOR.PATCH)：
  - patch (X.Y.Z+1): Bug 修复、性能优化、文案或界面细节微调
  - minor (X.Y+1.0): 新增核心功能或跨平台能力扩展（向后兼容）
  - major (X+1.0.0): 重大架构升级或不兼容变更

用法：
  python publish_release.py --bump patch               # 修复版本 +0.0.1 并打包发布
  python publish_release.py --bump minor               # 功能版本 +0.1.0（末位清零）并打包发布
  python publish_release.py --bump major               # 主版本 +1.0.0（次位末位清零）并打包发布
  python publish_release.py --set-version 1.8.0        # 指定精确版本号写入 config.py 并发布
  python publish_release.py --skip-build               # 跳过 PyInstaller 打包，直接压缩并上传现有 EXE
  python publish_release.py --changelog "..."          # 自定义本次更新说明
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime

import build_exe
import config

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.py")
DIST_DIR = os.path.join(BASE_DIR, "dist")
REMOTE_HOST = "root@45.205.28.210"
REMOTE_PORT = "2223"
REMOTE_SITE_DIR = "/opt/xspuerman-updates/site"
SSH_KEY = os.path.expanduser("~/.ssh/frd-deploy")
REMOTE_KEEP_RELEASES = 5


def _parse_semver(ver_str: str) -> tuple[int, int, int]:
    parts = [int(x) for x in re.findall(r"\d+", str(ver_str or "1.7.0"))[:3]]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def _compute_bumped_version(current_ver: str, bump_kind: str) -> str:
    major, minor, patch = _parse_semver(current_ver)
    kind = (bump_kind or "").strip().lower()
    if kind == "major":
        return f"{major + 1}.0.0"
    if kind == "minor":
        if minor >= 9:
            return f"{major + 1}.0.0"
        return f"{major}.{minor + 1}.0"
    if kind == "patch":
        # 末位版本号严格保持在 0-9 范围（逢 9 自动进位到次版本，绝不出现 .10 或 10 以上递增）
        if patch >= 9:
            new_minor = minor + 1
            if new_minor >= 10:
                return f"{major + 1}.0.0"
            return f"{major}.{new_minor}.0"
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"不支持的 bump 类型: {bump_kind}")


def _write_app_version_to_config(new_ver: str) -> None:
    clean_ver = str(new_ver).strip().lstrip("vV")
    if not re.match(r"^\d+\.\d+\.\d+$", clean_ver):
        raise ValueError(f"版本号必须为 X.Y.Z 格式，收到: {new_ver}")
    major, minor, patch = _parse_semver(clean_ver)
    if patch >= 10:
        raise ValueError(f"版本号末位不允许大于等于 10 (收到 {clean_ver})，请进位到次版本 (如 1.9.0)")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        text = f.read()
    new_text, n = re.subn(
        r'^(APP_VERSION\s*=\s*["\'])([^"\']+)(["\'])',
        rf'\g<1>{clean_ver}\g<3>',
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if n == 0:
        raise RuntimeError("未在 config.py 中找到 APP_VERSION 定义")
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(new_text)
    config.APP_VERSION = clean_ver


def _is_file_locked(path: str) -> bool:
    """检查 EXE 是否正被运行中的桌面客户端占用锁定"""
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r+b"):
            return False
    except OSError:
        return True


def prune_old_remote_releases(keep: int = REMOTE_KEEP_RELEASES):
    """线上最多保留最近 keep 个安装包，自动删除更早的冗余历史压缩包"""
    keep = max(1, int(keep))
    tail_start = keep + 1
    remote_cmd = (
        f"cd {REMOTE_SITE_DIR} && "
        f"ls -1t TwitterAutoBot_v*_Release.zip 2>/dev/null | tail -n +{tail_start} | xargs -r rm -fv"
    )
    res = subprocess.run(
        ["ssh", "-i", SSH_KEY, "-p", REMOTE_PORT, REMOTE_HOST, remote_cmd],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        print(f"[!] 清理线上历史包告警: {res.stderr.strip()}")
    elif res.stdout.strip():
        print(f"[*] 已自动清理超出 {keep} 个的线上历史包:\n{res.stdout.strip()}")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description="Build & publish TwitterAutoBot release to server 45")
    parser.add_argument("--skip-build", action="store_true", help="跳过 build_exe.py 直接使用现有 EXE")
    parser.add_argument(
        "--changelog",
        default="1. 新增 Chrome / Microsoft Edge 自动回退机制（未装 Chrome 自动切换 Edge）\n"
        "2. 新增独立的「网络与代理」设置，支持本地分流代理端口与一键测速\n"
        "3. 新增独立的「检查更新与升级」面板，支持后台静默检测与一键自动升级重启",
        help="更新说明文本",
    )
    parser.add_argument(
        "--bump",
        choices=["patch", "minor", "major"],
        default="",
        help="按语义化规范自动升级版本 (patch: +0.0.1 / minor: +0.1.0 / major: +1.0.0) 并写回 config.py",
    )
    parser.add_argument(
        "--set-version",
        default="",
        help="显式指定发布版本号 (例如 1.8.0)，自动写回 config.py",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=REMOTE_KEEP_RELEASES,
        help=f"线上最多保留的 Release 压缩包数量（默认 {REMOTE_KEEP_RELEASES} 个）",
    )
    args = parser.parse_args()

    cur_ver = getattr(config, "APP_VERSION", "1.7.0").strip().lstrip("vV")
    if args.set_version:
        target_ver = args.set_version.strip().lstrip("vV")
        _write_app_version_to_config(target_ver)
        print(f"[*] 版本号已更新: {cur_ver} -> {target_ver} (manual)")
    elif args.bump:
        target_ver = _compute_bumped_version(cur_ver, args.bump)
        _write_app_version_to_config(target_ver)
        print(f"[*] 版本号已升级: {cur_ver} -> {target_ver} ({args.bump})")
    else:
        print(f"[*] 使用当前 config.py 版本号: {cur_ver}")

    if not args.skip_build:
        default_exe = os.path.join(DIST_DIR, "TwitterAutoBot.exe")
        if _is_file_locked(default_exe):
            stage_dir = os.path.join(BASE_DIR, "_dist_stage")
            shutil.rmtree(stage_dir, ignore_errors=True)
            print("[*] 检测到本地 dist/TwitterAutoBot.exe 正在运行，改用隔离目录 _dist_stage 安全打包...")
            rc = build_exe.build(dist_dir=stage_dir)
            if rc != 0:
                raise SystemExit("build_exe.py 打包失败")
            exe_path = os.path.join(stage_dir, "TwitterAutoBot.exe")
            cleanup_stage_dir = stage_dir
        else:
            rc = build_exe.build(dist_dir=DIST_DIR)
            if rc != 0:
                raise SystemExit("build_exe.py 打包失败")
            exe_path = default_exe
            cleanup_stage_dir = None
    else:
        exe_path = os.path.join(DIST_DIR, "TwitterAutoBot.exe")
        cleanup_stage_dir = None

    if not os.path.exists(exe_path):
        raise SystemExit(f"未找到打包产物: {exe_path}")

    os.makedirs(DIST_DIR, exist_ok=True)
    ver = getattr(config, "APP_VERSION", "1.7.0").strip().lstrip("vV")
    zip_name = f"TwitterAutoBot_v{ver}_Release.zip"
    zip_path = os.path.join(DIST_DIR, zip_name)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(exe_path, "TwitterAutoBot.exe")
        for fn in (".env.example", "blocked_keywords.json", "rest_periods.json", "targets.json"):
            fp = os.path.join(BASE_DIR, fn)
            if os.path.exists(fp):
                zf.write(fp, fn)

    if cleanup_stage_dir:
        shutil.rmtree(cleanup_stage_dir, ignore_errors=True)

    digest = sha256_file(zip_path)
    manifest = {
        "version": ver,
        "download_url": f"{zip_name}?v={digest[:8]}",
        "changelog": args.changelog,
        "published_at": datetime.now().strftime("%Y-%m-%d"),
        "sha256": digest,
    }
    manifest_path = os.path.join(DIST_DIR, "version.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print(f"[*] 准备上传 {zip_name} ({round(os.path.getsize(zip_path) / 1048576, 2)} MB) 与 version.json 至 {REMOTE_HOST}...")
    subprocess.run(
        ["scp", "-i", SSH_KEY, "-P", REMOTE_PORT, zip_path, manifest_path, f"{REMOTE_HOST}:{REMOTE_SITE_DIR}/"],
        check=True,
    )
    prune_old_remote_releases(keep=args.keep)
    print(f"[√] 发布成功！v{ver} 已部署至服务端。")


if __name__ == "__main__":
    main()
