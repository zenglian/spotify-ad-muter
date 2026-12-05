# Spotify 广告静音（Windows 托盘常驻程序）

> 本文档整理自需求对话与分享页《用python监测spotify广告静音》：https://www.workbuddy.link/p/CvMX1erOh4qH2SjvcLpFdM?shareId=fe5fd908-9c3a-43bf-9880-c946df1570e5&ext2=browser_icon

一个常驻任务栏通知区的 Python 小程序：监测 Spotify 播放状态，广告开始时只把 Spotify 静音，广告结束后自动恢复到原来的音量。系统声音和其他程序的声音不受影响。

## 需求与实现思路

- **需求**：用 Python 开发一个常驻任务栏的程序，每当 Spotify 开始播放广告就静音，广告结束时恢复原来音量。
- **静音方式**：通过 WASAPI 的 `ISimpleAudioVolume.SetMute()` 只操作 Spotify 的音频会话。使用静音标志位而不是改音量数值，因此恢复后音量与用户原本设置的值完全一致（实测 100% → 100%）。
- **广告识别**：双检测模式，默认 `auto`。
  1. **窗口标题模式（免配置）**：读取 Spotify 主窗口（`Chrome_WidgetWin_` 类）标题判断状态。实测标题格式为「歌手 — 歌名」，用分隔符区分歌曲；含 `advertisement` / `spotify ad` / `广告` 等关键词，或无分隔符的陌生短语，判为广告。Spotify 最小化到托盘时窗口不可见，但标题仍随播放更新，因此不能按窗口可见性过滤。
  2. **Spotify Web API 模式（精确）**：调用 `/v1/me/player/currently_playing`，按 `currently_playing_type == "ad"` 判断广告；用 PKCE 授权，只需 Client ID，不需要 Client Secret。API 连续失败时自动降级到标题检测。

## 功能

- 托盘常驻，图标颜色反映状态：绿色 = 正常播放，红色 = 广告静音中，灰色 = 功能已暂停；悬停显示当前检测到的曲目/状态。
- 托盘菜单：启用/暂停静音、检测模式切换、Spotify API 授权、打开配置文件、测试静音 5 秒、开机自启动、退出。
- 具名互斥锁防止重复启动；广告卡住超过 `stuck_mute_timeout`（默认 180 秒）会强制恢复音量，避免一直静音。
- 日志写入 `spotify_ad_muter.log`（自动轮转，最多 3 个备份）。

## 目录结构

```text
spotify-ad-muter/
├── spotify_ad_muter.py   # 主程序：检测、静音状态机、托盘界面
├── start.bat             # 双击启动（pythonw，无控制台窗口）
├── config.json           # 配置（首次运行自动生成）
├── requirements.txt      # 依赖清单
├── test_muter.py         # 离线自测脚本
└── spotify_ad_muter.log  # 运行日志（自动生成）
```

## 安装与运行

环境：Windows 10/11、Python 3.8+（本项目使用 3.13，venv 已建好）。

```bat
:: 若需要重建环境
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

:: 日常启动：双击 start.bat；或命令行运行
.venv\Scripts\pythonw.exe spotify_ad_muter.py
```

依赖：`pystray`、`pillow`、`pycaw`、`psutil`、`requests`。

## 使用说明

1. 双击 `start.bat`，任务栏通知区出现绿色图标即开始工作。
2. 默认「自动」模式：如果配置了 API 就用 API 精确识别，否则用窗口标题识别；API 不可用时自动回退到标题识别。
3. 想验证静音是否生效，点托盘菜单的「测试静音 5 秒」；图标变红、Spotify 无声，5 秒后自动恢复。
4. 点击「开机自启动」可创建启动文件夹快捷方式（`pythonw.exe` 无控制台），以后登录 Windows 自动常驻；再次点击可取消。
5. 退出托盘菜单时，如果当前处于广告静音状态，程序会先恢复音量再退出。

### 启用精确 API 模式（可选）

1. 打开 [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)，创建应用。
2. 在应用设置里添加 Redirect URI：`http://127.0.0.1:8888/callback`。
3. 把 Client ID 填入 `config.json` 的 `client_id`（无需 Client Secret）。
4. 右键托盘图标 → 「Spotify API 授权…」，浏览器会打开授权页；登录并同意后回调到本地 8888 端口，refresh token 自动写入 `config.json`。
5. 也可把检测模式切到「仅 Spotify API」。需要重新授权时再次点该菜单项即可。

## 配置项（`config.json`）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `mode` | `auto` | `auto`（API 优先，标题兜底）/ `title`（仅标题）/ `api`（仅 API） |
| `enabled` | `true` | 是否启用静音，对应托盘菜单的启用开关 |
| `poll_interval` | `1.0` | 标题模式轮询间隔（秒） |
| `api_poll_interval` | `2.0` | API 模式轮询间隔（秒） |
| `client_id` | 空 | Spotify 应用的 Client ID |
| `redirect_uri` | `http://127.0.0.1:8888/callback` | PKCE 回调地址，须与 Dashboard 中一致 |
| `refresh_token` | 空 | 授权成功后自动写入，请勿外泄 |
| `single_phrase_as_ad` | `true` | 无分隔符的陌生标题是否按广告处理；误判时可设为 `false` |
| `ad_keywords` | `advertisement` / `spotify ad` / `广告` | 广告关键词，可自行增补 |
| `stuck_mute_timeout` | `180` | 静音持续超过该秒数未见歌曲时强制恢复（秒） |

## 验证记录

- `test_muter.py`：10 项离线测试全部通过，覆盖歌曲/广告标题解析、静音与恢复状态机、重复静音幂等、未知状态保持、无音频会话、PKCE challenge、图标生成。运行：`.venv\Scripts\python.exe test_muter.py`。
- 真实环境验证：本机 Spotify 正在播放时标题「陳奕迅 — 好久不見」被正确识别为歌曲；两个 Spotify 音频会话的静音标志 `False → True → False`，前后音量均为 100%。
- 托盘程序实际启动无报错；日志见 `spotify_ad_muter.log`。

## 局限与排查

- 标题模式依赖 Spotify 的窗口标题格式；若 Spotify 改版导致识别异常，可在 `config.json` 调整 `ad_keywords` 与 `single_phrase_as_ad`，或改用 API 模式。
- API 模式需要在 Spotify Developer Dashboard 创建应用并完成一次浏览器授权；未配置时程序仍可用标题模式工作。
- 找不到静音效果时：确认使用的是 Spotify 桌面客户端（浏览器网页版不产生 Spotify 音频会话），并在托盘菜单点「测试静音 5 秒」验证；详细原因看日志。
