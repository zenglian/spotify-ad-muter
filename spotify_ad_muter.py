#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Spotify 广告静音（Windows 托盘常驻）。

- 检测：窗口标题（免配置）/ Spotify Web API（PKCE 授权，精确识别 currently_playing_type=ad）
- 静音：只操作 Spotify 的 WASAPI 音频会话，不影响系统及其他程序声音
- 使用静音标志位而非改音量，因此恢复后音量与原值完全一致
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import logging
import logging.handlers
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

import psutil
import pystray
import requests
from PIL import Image, ImageDraw
from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

APP_NAME = "Spotify 广告静音"
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "spotify_ad_muter.log"

AD, MUSIC, UNKNOWN = "ad", "music", "unknown"

DEFAULT_CONFIG = {
    "mode": "auto",                 # auto / title / api
    "enabled": True,
    "poll_interval": 1.0,
    "api_poll_interval": 2.0,
    "client_id": "",
    "redirect_uri": "http://127.0.0.1:8888/callback",
    "refresh_token": "",
    "single_phrase_as_ad": True,    # 无分隔符的陌生标题按广告处理
    "ad_keywords": ["advertisement", "spotify ad", "广告"],
    "stuck_mute_timeout": 180,      # 静音超过该秒数未见歌曲则强制恢复，防止卡住
}

TOKEN_URL = "https://accounts.spotify.com/api/token"
AUTH_URL = "https://accounts.spotify.com/authorize"
PLAYER_URL = "https://api.spotify.com/v1/me/player/currently_playing"
SCOPES = "user-read-playback-state user-read-currently-playing"


# --------------------------------------------------------------------------- #
# 配置与日志
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as exc:  # 配置损坏时不要丢失程序可用性
            print(f"配置文件读取失败，使用默认值: {exc}", file=sys.stderr)
    else:
        save_config(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("spotify_ad_muter")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    rotating = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"
    )
    rotating.setFormatter(fmt)
    logger.addHandler(rotating)
    if sys.stdout:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(fmt)
        logger.addHandler(stream)
    return logger


log = setup_logging()


# --------------------------------------------------------------------------- #
# 窗口标题检测
# --------------------------------------------------------------------------- #
class TitleDetector:
    """读取 Spotify 主窗口标题并推断播放状态。

    Spotify 最小化到托盘时窗口不可见但标题仍随播放更新，因此不能按可见性过滤。
    """

    MAIN_WINDOW_CLASS = "Chrome_WidgetWin_"

    def __init__(self) -> None:
        self._cached_window: Optional[tuple[int, int]] = None
        self._user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None

    @staticmethod
    def parse_title(title: str, cfg: dict) -> tuple[str, str]:
        """返回 (状态, 说明)。"""
        text = title.strip()
        lowered = text.lower()

        # 去掉常见的应用名后缀
        for suffix in (" - spotify", " • spotify", " – spotify", " — spotify"):
            if lowered.endswith(suffix):
                text = text[: -len(suffix)].strip()
                lowered = text.lower()

        keywords = [str(k).lower() for k in cfg.get("ad_keywords", [])]
        if lowered in {"spotify", "spotify free", "spotify premium", "-", "–", "—", ""}:
            return UNKNOWN, "待机/暂停"
        if "advertisement" in lowered or "广告" in lowered:
            return AD, text or "广告"
        # 单词 ad 只在独立成词时命中，避免误伤 Madonna 之类歌名
        if re.search(r"(?:^|\s)(?:ad|ads|advert|spotify\s+ad)(?:\s|$|\W)", lowered):
            return AD, text or "广告"
        if any(k and k in lowered for k in keywords):
            return AD, text or "广告"

        for sep in (" • ", " - ", " – ", " — "):
            if sep in text:
                left, right = text.split(sep, 1)
                if left.strip() and right.strip():
                    return MUSIC, f"{left.strip()} — {right.strip()}"

        # 未知短语：Spotify 的广告经常只显示广告主名称，默认按广告处理
        if cfg.get("single_phrase_as_ad", True) and text:
            return AD, text
        return UNKNOWN, text or "未知"

    def _read_text(self, hwnd: int) -> Optional[str]:
        length = self._user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return None
        buf = ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip() or None

    @staticmethod
    def _spotify_pids() -> set[int]:
        pids: set[int] = set()
        for proc in psutil.process_iter(["pid", "name"]):
            name = (proc.info.get("name") or "").lower()
            if name == "spotify.exe" and proc.info.get("pid"):
                pids.add(int(proc.info["pid"]))
        return pids

    def _from_cache(self) -> Optional[str]:
        if self._cached_window is None:
            return None
        hwnd, pid = self._cached_window
        if not self._user32.IsWindow(hwnd):
            self._cached_window = None
            return None
        current = wintypes.DWORD()
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(current))
        if current.value != pid:  # 句柄被系统复用
            self._cached_window = None
            return None
        return self._read_text(hwnd)

    def _discover(self) -> Optional[str]:
        pids = self._spotify_pids()
        if not pids:
            return None
        found: Optional[str] = None
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd: int, _: int) -> bool:
            nonlocal found
            pid = wintypes.DWORD()
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in pids:
                return True
            cls = ctypes.create_unicode_buffer(256)
            self._user32.GetClassNameW(hwnd, cls, 256)
            if not cls.value.startswith(self.MAIN_WINDOW_CLASS):
                return True
            title = self._read_text(hwnd)
            if title:
                self._cached_window = (hwnd, pid.value)
                found = title
                return False
            return True

        self._user32.EnumWindows(proc_type(callback), 0)
        return found

    def read(self, cfg: dict) -> Optional[tuple[str, str]]:
        if self._user32 is None:
            return None
        title = self._from_cache() or self._discover()
        if not title:
            return None
        state, detail = self.parse_title(title, cfg)
        return state, detail


# --------------------------------------------------------------------------- #
# Spotify Web API 检测（PKCE，无需 Client Secret）
# --------------------------------------------------------------------------- #
class ApiDetector:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self._access_token: Optional[str] = None
        self._expire_at = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.cfg.get("client_id") and self.cfg.get("refresh_token"))

    def _b64url(self, raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def authorize(self) -> bool:
        """弹出浏览器完成 PKCE 授权，成功后把 refresh_token 写入配置。"""
        client_id = self.cfg.get("client_id", "").strip()
        if not client_id:
            log.error("请先在 config.json 中填写 client_id")
            return False
        redirect = self.cfg.get("redirect_uri", "http://127.0.0.1:8888/callback")
        parsed = urlparse(redirect)
        if parsed.hostname not in ("127.0.0.1", "localhost"):
            log.error("redirect_uri 必须是本机回环地址")
            return False

        verifier = self._b64url(secrets.token_bytes(48))
        challenge = self._b64url(hashlib.sha256(verifier.encode()).digest())
        state = secrets.token_urlsafe(24)

        result: dict = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_GET(self) -> None:
                query = parse_qs(urlparse(self.path).query)
                result.update({k: v[0] for k, v in query.items()})
                page = ("广告静音授权成功，可以关闭此页面。" if query.get("code")
                        else "授权失败，请重试。")
                body = f"<!doctype html><meta charset='utf-8'><h2>{page}</h2>".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        try:
            server = HTTPServer((parsed.hostname, parsed.port or 80), Handler)
            server.timeout = 180
        except OSError as exc:
            log.error("本地回调端口占用: %s", exc)
            return False

        auth = (f"{AUTH_URL}?response_type=code&client_id={client_id}"
                f"&scope={requests.utils.quote(SCOPES)}&redirect_uri={requests.utils.quote(redirect, safe='')}"
                f"&code_challenge_method=S256&code_challenge={challenge}&state={state}")
        webbrowser.open(auth)
        log.info("已在浏览器打开 Spotify 授权页，等待回调（最多 180 秒）…")
        server.handle_request()
        server.server_close()

        if result.get("state") != state or not result.get("code"):
            log.error("授权回调无效或超时")
            return False
        data = {
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": redirect,
            "client_id": client_id,
            "code_verifier": verifier,
        }
        try:
            resp = requests.post(TOKEN_URL, data=data, timeout=10)
            resp.raise_for_status()
            tokens = resp.json()
        except Exception as exc:
            log.error("换取 token 失败: %s", exc)
            return False
        refresh = tokens.get("refresh_token")
        if not refresh:
            log.error("响应中没有 refresh_token")
            return False
        self.cfg["refresh_token"] = refresh
        self._access_token = tokens.get("access_token")
        self._expire_at = time.time() + int(tokens.get("expires_in", 3600)) - 60
        save_config(self.cfg)
        log.info("Spotify API 授权成功，refresh_token 已保存")
        return True

    def _refresh(self) -> bool:
        if not self.cfg.get("refresh_token") or not self.cfg.get("client_id"):
            return False
        try:
            resp = requests.post(TOKEN_URL, data={
                "grant_type": "refresh_token",
                "refresh_token": self.cfg["refresh_token"],
                "client_id": self.cfg["client_id"],
            }, timeout=10)
            if resp.status_code >= 400:
                log.warning("刷新 token 失败: %s %s", resp.status_code, resp.text[:120])
                return False
            tokens = resp.json()
            self._access_token = tokens["access_token"]
            self._expire_at = time.time() + int(tokens.get("expires_in", 3600)) - 60
            if tokens.get("refresh_token"):
                self.cfg["refresh_token"] = tokens["refresh_token"]
                save_config(self.cfg)
            return True
        except Exception as exc:
            log.warning("刷新 token 异常: %s", exc)
            return False

    def read(self) -> tuple[Optional[str], str]:
        """返回 (状态, 说明)。状态 None 表示 API 调用失败，交给上层降级。"""
        if not self.configured:
            return None, "未配置 API"
        if not self._access_token or time.time() >= self._expire_at:
            if not self._refresh():
                return None, "API 未授权"
        for attempt in range(2):
            try:
                resp = requests.get(
                    PLAYER_URL,
                    headers={"Authorization": f"Bearer {self._access_token}"},
                    timeout=5,
                )
                if resp.status_code == 401 and attempt == 0:
                    if not self._refresh():
                        return None, "API token 失效"
                    continue
                if resp.status_code == 204:
                    return UNKNOWN, "未播放"
                resp.raise_for_status()
                data = resp.json()
                kind = data.get("currently_playing_type")
                if not data.get("is_playing"):
                    return UNKNOWN, "已暂停"
                if kind == "ad":
                    return AD, "Spotify API: 广告"
                if kind in ("track", "episode"):
                    return MUSIC, "Spotify API: 正常播放"
                return UNKNOWN, "未知播放类型"
            except Exception as exc:
                log.debug("API 查询失败: %s", exc)
                return None, "API 不可用"
        return None, "API 不可用"


# --------------------------------------------------------------------------- #
# 音频控制（只针对 Spotify 会话）
# --------------------------------------------------------------------------- #
class SpotifyAudio:
    @staticmethod
    def _is_spotify(session) -> bool:
        try:
            proc = session.Process
            if proc and (proc.name() or "").lower().startswith("spotify"):
                return True
        except Exception:
            pass
        try:
            if "spotify" in (session._ctl.GetDisplayName() or "").lower():
                return True
            if "spotify" in (session.InstanceIdentifier or "").lower():
                return True
        except Exception:
            pass
        return False

    def _controllers(self) -> list[ISimpleAudioVolume]:
        result = []
        for session in AudioUtilities.GetAllSessions():
            if self._is_spotify(session):
                try:
                    result.append(session._ctl.QueryInterface(ISimpleAudioVolume))
                except Exception:
                    continue
        return result

    def mute(self) -> bool:
        """返回是否真的把至少一个原本未静音的 Spotify 会话静音了。"""
        changed = False
        for ctl in self._controllers():
            try:
                if not ctl.GetMute():
                    ctl.SetMute(1, None)
                    changed = True
            except Exception as exc:
                log.debug("设置静音失败: %s", exc)
        return changed

    def unmute(self) -> bool:
        ok = False
        for ctl in self._controllers():
            try:
                ctl.SetMute(0, None)
                ok = True
            except Exception as exc:
                log.debug("取消静音失败: %s", exc)
        return ok

    def volume_percent(self) -> Optional[int]:
        values = []
        for ctl in self._controllers():
            try:
                values.append(round(ctl.GetMasterVolume() * 100))
            except Exception:
                continue
        return max(values) if values else None


# --------------------------------------------------------------------------- #
# 状态机 + 托盘
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.audio = SpotifyAudio()
        self.title = TitleDetector()
        self.api = ApiDetector(cfg)
        self.stop_event = threading.Event()
        self.muted = False
        self.mute_since = 0.0
        self.detail = "等待 Spotify…"
        self.mode_used = "—"
        self.icon: Optional[pystray.Icon] = None
        self._lock = threading.RLock()

    # ---------- 状态切换 ----------
    def _apply(self, state: str) -> None:
        with self._lock:
            if state == AD:
                if not self.muted:
                    if self.audio.mute():
                        self.muted = True
                        self.mute_since = time.time()
                        self.detail = "广告中 · 已静音 Spotify"
                        log.info("检测到广告 → 静音 Spotify（音量数值保持不变）")
                    else:
                        self.detail = "检测到广告，但未找到可静音的会话"
            elif state == MUSIC:
                if self.muted:
                    if self.audio.unmute():
                        self.muted = False
                        log.info("广告结束 → 恢复 Spotify 音量")
                self.detail = "正常播放 · 未静音"
            if self.muted and time.time() - self.mute_since > float(
                self.cfg.get("stuck_mute_timeout", 180)
            ):
                self.audio.unmute()
                self.muted = False
                log.warning("静音超时，强制恢复音量")
        self._refresh_ui()

    def _refresh_ui(self) -> None:
        if self.icon is None:
            return
        try:
            self.icon.icon = make_icon(
                "muted" if self.muted else ("off" if not self.cfg.get("enabled", True) else "on")
            )
            self.icon.title = f"{APP_NAME} | {self.detail}"
            self.icon.update_menu()
        except Exception:
            pass

    def worker(self) -> None:
        failures = 0
        while not self.stop_event.is_set():
            if not self.cfg.get("enabled", True):
                self.stop_event.wait(1.0)
                continue
            mode = self.cfg.get("mode", "auto")
            state, detail = UNKNOWN, "等待 Spotify…"
            source = "—"
            if mode in ("auto", "api"):
                if self.api.configured:
                    api_state, api_detail = self.api.read()
                    if api_state is not None:
                        state, detail, source = api_state, api_detail, "API"
                        failures = 0
                    else:
                        failures += 1
                        detail = api_detail
                else:
                    detail = "API 未配置，请点击托盘菜单授权"
            if state is UNKNOWN and mode in ("auto", "title"):
                title_result = self.title.read(self.cfg)
                if title_result:
                    state, detail = title_result
                    source = "标题"
                elif failures == 0:
                    detail = "Spotify 未运行"
            with self._lock:
                self.detail = f"{detail} [{source}]"
                self.mode_used = source
            if failures >= 3 and mode == "auto":
                # API 连续失败时不反复请求，暂时退到标题检测
                self.api._expire_at = time.time() + 30
                failures = 0
            self._apply(state)
            interval = self.cfg.get("api_poll_interval", 2.0) if source == "API" else self.cfg.get(
                "poll_interval", 1.0
            )
            self.stop_event.wait(max(0.5, float(interval)))

    # ---------- 托盘菜单动作 ----------
    def quit(self, _icon=None, _item=None) -> None:
        if self.muted:
            self.audio.unmute()
        self.stop_event.set()
        if self.icon:
            self.icon.stop()

    def toggle_enabled(self, _icon=None, item=None) -> None:
        self.cfg["enabled"] = not self.cfg.get("enabled", True)
        save_config(self.cfg)
        if not self.cfg["enabled"] and self.muted:
            self.audio.unmute()
            self.muted = False
        log.info("静音功能已%s", "启用" if self.cfg["enabled"] else "暂停")
        self._refresh_ui()

    def set_mode(self, mode: str):
        def handler(_icon=None, _item=None) -> None:
            self.cfg["mode"] = mode
            save_config(self.cfg)
            log.info("检测模式切换为 %s", mode)
            self._refresh_ui()
        return handler

    def authorize(self, _icon=None, _item=None) -> None:
        threading.Thread(target=self._authorize_async, daemon=True).start()

    def _authorize_async(self) -> None:
        self.detail = "等待浏览器授权…"
        self._refresh_ui()
        ok = self.api.authorize()
        self.detail = "API 授权成功" if ok else "API 授权失败，请查看日志"
        self._refresh_ui()

    def open_config(self, _icon=None, _item=None) -> None:
        try:
            subprocess.Popen(["notepad.exe", str(CONFIG_PATH)])
        except Exception as exc:
            log.error("打开配置失败: %s", exc)

    def test_mute(self, _icon=None, _item=None) -> None:
        threading.Thread(target=self._test_mute_async, daemon=True).start()

    def _test_mute_async(self) -> None:
        with self._lock:
            was_muted = self.muted
        self.audio.mute()
        self.muted = True
        self.detail = "测试静音中（5 秒）"
        self._refresh_ui()
        log.info("测试：静音 5 秒")
        self.stop_event.wait(5)
        if not was_muted:
            self.audio.unmute()
            self.muted = False
        self.detail = "测试结束"
        self._refresh_ui()

    def menu(self) -> pystray.Menu:
        cfg = self.cfg
        return pystray.Menu(
            pystray.MenuItem(lambda _item: f"{'⏸' if not cfg.get('enabled', True) else '▶'} {self.detail}",
                             lambda _i, _m: None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("启用静音", self.toggle_enabled,
                             checked=lambda _item: bool(cfg.get("enabled", True))),
            pystray.MenuItem("检测模式", pystray.Menu(
                pystray.MenuItem("自动（API 优先，标题兜底）", self.set_mode("auto"),
                                 checked=lambda _i: cfg.get("mode") == "auto"),
                pystray.MenuItem("仅窗口标题（免配置）", self.set_mode("title"),
                                 checked=lambda _i: cfg.get("mode") == "title"),
                pystray.MenuItem("仅 Spotify API", self.set_mode("api"),
                                 checked=lambda _i: cfg.get("mode") == "api"),
            )),
            pystray.MenuItem("Spotify API 授权…", self.authorize),
            pystray.MenuItem("打开配置文件", self.open_config),
            pystray.MenuItem("测试静音 5 秒", self.test_mute),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("开机自启动", lambda _i, _m: toggle_autostart(),
                             checked=lambda _item: is_autostart()),
            pystray.MenuItem("退出", self.quit),
        )


# --------------------------------------------------------------------------- #
# 图标 / 自启动 / 单实例
# --------------------------------------------------------------------------- #
def make_icon(kind: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    bg = {"on": (22, 137, 106, 255), "muted": (200, 52, 52, 255), "off": (110, 118, 129, 255)}[kind]
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=bg)
    speaker = [(14, 27), (22, 27), (33, 18), (33, 46), (22, 37), (14, 37)]
    d.polygon(speaker, fill=(255, 255, 255, 255))
    if kind == "muted":
        d.line((36, 22, 52, 42), fill=(255, 255, 255, 255), width=5)
        d.line((52, 22, 36, 42), fill=(255, 255, 255, 255), width=5)
    else:
        for r in (6, 12):
            d.arc((30 + r, 26 - r, 46 + r, 38 + r), start=-60, end=60,
                  fill=(255, 255, 255, 255), width=3)
    return img


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def autostart_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return BASE_DIR / "Startup"
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "SpotifyAdMuter.lnk"


def is_autostart() -> bool:
    return autostart_path().exists()


def toggle_autostart() -> None:
    link = autostart_path()
    if link.exists():
        link.unlink()
        log.info("已关闭开机自启动")
        return
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        log.error("找不到 pythonw.exe: %s", pythonw)
        return
    script = Path(__file__).resolve()
    ps = (
        "$ws = New-Object -ComObject WScript.Shell\n"
        f"$s = $ws.CreateShortcut({_ps_quote(str(link))})\n"
        f"$s.TargetPath = {_ps_quote(str(pythonw))}\n"
        f"$s.Arguments = {_ps_quote('"' + str(script) + '"')}\n"
        f"$s.WorkingDirectory = {_ps_quote(str(BASE_DIR))}\n"
        f"$s.IconLocation = {_ps_quote(str(pythonw) + ',0')}\n"
        "$s.Save()\n"
    )
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                       check=True, capture_output=True, timeout=20)
        log.info("已开启开机自启动: %s", link)
    except Exception as exc:
        log.error("创建自启动快捷方式失败: %s", exc)


def acquire_single_instance() -> bool:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, "Local\\SpotifyAdMuter_Leon")
    return bool(handle) and ctypes.get_last_error() != 183


def main() -> None:
    if not acquire_single_instance():
        log.warning("已有实例在运行，退出")
        return
    cfg = load_config()
    app = App(cfg)
    icon = pystray.Icon(APP_NAME, make_icon("on"), APP_NAME, app.menu())
    app.icon = icon
    threading.Thread(target=app.worker, name="ad-monitor", daemon=True).start()
    log.info("%s 启动。模式=%s，日志=%s", APP_NAME, cfg.get("mode"), LOG_PATH)
    icon.run()


if __name__ == "__main__":
    main()
