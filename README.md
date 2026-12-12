# 🎶 NetEase Music Studio

把网易云账号接入支持 MCP 的 AI 客户端。ChatGPT、Codex、Claude、Cherry Studio 和其他 MCP Agent 可通过同一个 `/mcp` 端点点歌、整理歌单、发现新音乐、查歌词、生成听歌报告和管理周期任务。点歌可使用服务主机播放器、交给同一台 Mac 上的官方客户端，或返回歌曲链接让你在 iPhone 上打开。

项目基于 [Vael-KY/netease-music-mcp](https://github.com/Vael-KY/netease-music-mcp) 二次开发，OAuth 2.1/PKCE 层借鉴了 [Rainlxyl/netease-music-mcp-safe](https://github.com/Rainlxyl/netease-music-mcp-safe)。

> 本项目是非官方实现，使用网易云网页端接口。接口可能变化；账号能否播放某首歌取决于登录状态、VIP 和版权。

---

## 功能

**83 个核心工具**，另有可选的「一起听」和「歌曲速写」扩展。

| 类别 | 工具 |
|---|---|
| 播放 | `search_song`、`play_song`、`get_app_playback_link`、`pause_song`、`resume_song`、`next_song`、`previous_song`、`stop_song`、`seek_song`、`set_volume`、`get_playback_state`、`get_playback_queue`、`queue_songs`、`set_playback_mode`、`play_music`、`get_song_url` |
| 歌单 | `list_my_playlists`、`get_playlist_songs`、`create_playlist`、`add_to_playlist`、`remove_from_playlist`、`update_playlist_description`、`update_playlist_cover`、`update_playlist_privacy`、`reorder_playlist_tracks`、`rename_playlist`、`delete_playlist`、`dedupe_playlist`、`move_playlist_tracks`、`sort_playlist_tracks`、`merge_playlists` |
| 推荐与决策证据 | `daily_recommend`、`recommend_music`、`record_recommendation_feedback`、`get_taste_memory`、`get_candidate_evidence`、`get_listening_evidence`、`get_recommendation_history`、`get_feedback_history`、`get_listening_sessions`、`get_candidate_relations`、`get_user_taste_profile`、`save_recommendations`、`get_personal_fm`、`get_private_radar`、`get_similar_songs` |
| 歌手和专辑 | `search_artist`、`get_artist_hot_songs`、`get_artist_details`、`get_artist_albums`、`get_album_details`、`get_album_songs`、`get_artist_similar`、`get_song_details` |
| 歌词 | `get_song_lyrics`、`get_timed_lyrics`、`get_current_lyrics`、`search_lyrics`、`find_lyrics_by_theme` |
| 听歌数据 | `get_play_history`、`get_recent_plays`、`get_listening_profile`、`get_listening_report`、`get_liked_songs`、`account_status` |
| 社交 | `search_users`、`search_playlists`、`get_user_public_playlists`、`follow_user`、`follow_artist`、`subscribe_playlist`、`share_music`、`post_comment`、`get_song_comments`、`like_song`、`get_private_messages`、`send_private_message` |
| 自动化 | `run_music_workflow`、`build_music_playlist`、`create_music_schedule`、`list_music_schedules`、`get_music_schedule`、`manage_music_schedule` |

几个关键点：

- **红心歌单**：`get_liked_songs` 默认返回歌曲名、歌手、专辑，支持 `offset` / `limit` 分页。
- **私人雷达**：`get_private_radar` 读取网易云私人雷达歌单（默认 ID `3136952023`，可用 `NETEASE_PRIVATE_RADAR_ID` 覆盖）。
- `get_artist_similar` 需要网易云登录。其余歌手和专辑探索工具可查公开曲库。
- **面向大模型的音乐推荐决策基础设施（`v5.3.0` / `adaptive-mmr-bandit-v4.4`）**：`recommend_music` 升级为结构化证据引擎，为每首候选提供完整 `candidate_evidence`（统一歌曲实体 `canonical_id`/版本/诚实 `isrc`、逐通道 `retrieval_evidence` 含原始排名/分数/种子歌与真实歌单 ID/共现次数、8 态可解释 `listening_evidence`、带 `value/source/confidence/updated_at` 溯源的 `music_features`、`preference_evidence`、`exposure_history`、MMR 重排轨迹）以及 `decision_context` 简报、Top-K 候选关系与会话上下文；内置多波次并发召回与 SQLite L2 曲风百科持久化缓存、统一语种归一化（`中文`/`国语`→`华语`、`欧美`→`英语` 等）、全歌手硬上限（非聚焦优先 1 首/人、聚焦与兜底封顶 2 首/人）、显式负反馈单曲硬排除（不误伤 `scope="song"` 艺人/流派，改评或 `unblock` 即解除）、显式种子上下文隔离与种子感知探索类目轮换，支持 `evidence_level`（`compact/standard/verbose`）按需控制 Token 开销、`styles`/`tempo_range`/`exclude_recent_exposures`/`exclude_song_ids` 约束，以及 7 个只读按需查询工具（`get_candidate_evidence`、`get_listening_evidence`、`get_recommendation_history`、`get_feedback_history`、`get_listening_sessions`、`get_candidate_relations`、`get_user_taste_profile`）。
- **多 Agent 反馈统一共享（`v5.3.0`）**：所有接入同一云端 `/mcp` 的 AI 客户端（ChatGPT、Claude、Codex、Gemini、Dot、Muse、Cherry Studio 等）共享同一份按网易云账号隔离的品味记忆与反馈台账。服务端自动从 `X-MCP-Agent`、MCP `initialize` 的 `clientInfo.name` 与 OAuth `client_name` 归一化归因 `source_agent`（显式传参优先）；跨 Agent 重复回写同一批次或 24h 同结论评分自动去重并无损合并 `reason_tags`/`note`；`get_taste_memory` 与 `recommend_music` 的 `decision_context.shared_memory_sync` 实时暴露记忆水位（`last_feedback_id`、`last_updated_at`）、各 Agent 贡献统计（`agent_contributions`）、其他 Agent 最新备注与待评价批次；`get_feedback_history` 支持 `since_feedback_id` 与修订感知 `since_updated_at` 增量游标同步及 `exclude_source_agent` 过滤，并自动附带缓存曲名。
- **全链路曝光反馈台账与离线评估**：记录 `request_id`/`recommendation_batch_id`/`impression_id` 与 6 阶段生命周期（`candidate→generated→delivered→impression→played→feedback`），区分显式反馈与隐式播放（歌单移除与未播放曝光永不伪造负向偏好），支持历史反馈纠错与 Bandit 重建，并提供 11 项离线指标（Precision@10、NDCG@10、Recall@K、Novelty、Coverage、ILD、重复/跳过/收藏率等）及 `mcp_raw` vs `llm_reranked` vs `llm_curated` 对照分析。
- 推荐默认跳过已知播放过、已红心或已屏蔽的歌曲。`history_sources` 和 `host_history` 表示实际使用的记录。`history_status` 分为 `matched`、`not_found` 和 `unavailable`，分别对应命中、在所查范围未找到和缺少可用记录。
- 歌单重排、去重、批量移动、排序和合并会复核完整曲目。删除前可用 `delete_playlist` 预览，用户确认后传 `confirm: true`。`update_playlist_cover` 接受 700 KiB 以内的 JPEG／PNG Base64，或网易云封面 CDN 的 HTTPS 链接。
- OAuth 写操作使用 `netease.write`。`MCP_READ_ONLY=true` 会隐藏并拒绝写工具，同时停用主机播放器与周期任务。

---

## 快速开始

### 1. 准备

- Python 3.10+
- 一个已登录的网易云账号

```bash
git clone https://github.com/hiSlowMo/netease-music-studio.git
cd netease-music-studio
cp .env.example .env
```

编辑 `.env`，至少填：

```dotenv
NETEASE_COOKIE=MUSIC_U=你的值; __csrf=你的值
MCP_AUTH_TOKEN=换成一串很长的随机字符串
```

获取完整 Cookie 有两种方式：

- **扫码登录（推荐，自动拿完整 `MUSIC_U` + `__csrf`）**：
  - 命令行：`python3 server/mcp-server/server.py --qr-login`，手机网易云 App 扫终端二维码确认后自动写入 `.env`（`0600` 权限）；用 `--env /path/to/.env` 可指定读取和写入的目标文件；
  - 网页端：服务启动且配置了 `MCP_OAUTH_PASSWORD` 或 `MCP_AUTH_TOKEN` 后，浏览器打开 `/login` 验证部署密码即可扫码热更新 Cookie（无需重启服务）；
  - 续期：可运行 `python3 server/mcp-server/server.py --refresh-cookie`（同样支持 `--env`），在 `/login` 页点刷新，或开启 `NETEASE_AUTO_REFRESH=true` 定期续期。
- **手动复制**：打开 `music.163.com` 并登录，F12 → Network → 刷新 → 点任意 `music.163.com` 请求 → 复制 Request Headers 里的整串 `Cookie`。只填 `MUSIC_U` 通常也能读，但创建/修改歌单更容易遇到 `403 illegal request`。

### 2. 启动

```bash
python3 server/mcp-server/server.py
```

默认监听 `0.0.0.0:3456`，启动时需要静态 Bearer token 或 OAuth。仅在本机直接使用时，可以设置 `MCP_HOST=127.0.0.1`。MCP 端点为：

```
http://127.0.0.1:3456/mcp
```

健康检查：

```bash
curl http://127.0.0.1:3456/health
```

### 3. 接入本地 MCP 客户端

支持 Streamable HTTP 的客户端（Cherry Studio、Claude Desktop 的远程 MCP、自建 Agent 等）填：

```json
{
  "mcpServers": {
    "netease-music-studio": {
      "type": "http",
      "url": "http://127.0.0.1:3456/mcp",
      "headers": {
        "Authorization": "Bearer 你的 MCP_AUTH_TOKEN"
      }
    }
  }
}
```

旧的 `GET /sse` + `POST /message` 传输也保留着，老客户端可以继续用。

---

## 给 ChatGPT 网页版用：OAuth 2.1

ChatGPT 的自定义 Connector 需要一个公网 HTTPS 地址，并通过 OAuth 授权。这个项目内置了完整的授权服务器，不需要额外的 OAuth 服务。

### 1. 准备公网 HTTPS

用 Cloudflare Tunnel、frp、Caddy、Nginx 等把本地 `3456` 端口暴露成 HTTPS origin，例如：

```
https://music.example.com
```

OAuth 的 `MCP_PUBLIC_URL` 必须是**纯 origin**，不能带 userinfo、路径、查询参数或 fragment。反向代理需要把 `/mcp`、`/authorize`、`/token`、`/register`、`/.well-known/*`、`/stream/*`、`/player`、`/login` 都转发到同一个后端。如果反向代理会设置 `X-Forwarded-For` / `X-Forwarded-Proto`，同时配置 `MCP_TRUST_PROXY=true`，让授权限流按真实客户端 IP 计数并正确标记 `Secure` Cookie。

### 2. 配置 OAuth

在 `.env` 里同时设置：

```dotenv
MCP_AUTH_TOKEN=一串至少 24 位的随机字符串
MCP_PUBLIC_URL=https://music.example.com
MCP_OAUTH_PASSWORD=至少 16 位的部署密码
```

- OAuth 需要至少 24 位的签名密钥：优先用 `MCP_OAUTH_SIGNING_KEY`，否则用 `MCP_AUTH_TOKEN`。
- `MCP_OAUTH_PASSWORD` 是你在授权页面输入的密码，不是网易云密码，也不会被当作签名密钥。
- 密码与 `MCP_AUTH_TOKEN` 必须不同。

重启服务。检查发现端点：

```bash
curl https://music.example.com/.well-known/oauth-protected-resource
curl https://music.example.com/.well-known/oauth-authorization-server
```

### 3. 在 ChatGPT 里添加 Connector

在 ChatGPT 的 Connectors / 自定义 MCP 设置里填：

```
https://music.example.com/mcp
```

ChatGPT 会自动完成：

1. 读取 `/.well-known/oauth-protected-resource`
2. 动态注册客户端（`POST /register`）
3. 打开 `/authorize` 让你输入部署密码
4. 用 PKCE 换 token（`POST /token`）
5. 带 `Authorization: Bearer ...` 调用 `/mcp`

授权页会显示请求的 scope。只读请求只需要 `netease.read`；需要写歌单时勾选写入确认，才会拿到 `netease.write`。
已有连接如果使用缓存的工具列表，可以在客户端重新发现工具。

### OAuth 端点

| 端点 | 作用 |
|---|---|
| `GET /.well-known/oauth-protected-resource` | 资源元数据（含 `resource_metadata` 指向） |
| `GET /.well-known/oauth-authorization-server` | 授权服务器元数据 |
| `POST /register` | 动态客户端注册 |
| `GET /authorize` | 授权页面 |
| `POST /authorize` | 校验部署密码，返回 302 + code |
| `POST /token` | 授权码 / refresh token 换 access token |
| `GET /stream/<song_id>?token=...` | 带签名的音频代理，支持 Range |
| `GET /player?song_id=...&token=...` | 极简网页播放器 |
| `GET /login` / `POST /login/*` | 受部署密码或静态令牌保护的网易云扫码登录与 Cookie 热更新页 |

令牌是 HMAC 签名的无状态令牌：access token 1 小时，refresh token 30 天，授权码 5 分钟且单次使用。每次刷新都会轮换 refresh token，旧 token 再次使用会被拒绝（重用记录保存在内存中，重启后丢失）。只要签名密钥不变，未使用的 refresh token 在重启后仍然有效。要撤销所有已发出的令牌，修改 `MCP_OAUTH_SIGNING_KEY`（或作为回退的 `MCP_AUTH_TOKEN`）并重启。

---

## 播放是怎么工作的

### 使用官方网易云 App（默认）与 mpv 兜底

- **Mac（默认）**：在安装官方网易云 App 的 Mac 上，以登录的桌面用户运行 MCP，配置 `MCP_PLAYER_MAC_ENABLED=true` 并启用 Bearer 或 OAuth 鉴权。未显式传 `target` 时，`play_song` 及后续控制（暂停、继续、切歌、跳转、音量、状态、实时歌词）**默认优先使用本机或配对 Mac 的官方网易云 App**；若同时启用了 `MCP_PLAYER_ENABLED=true`，当网易云 App 不可用（或点播使用了仅 mpv 支持的 `queue_song_ids`、非 `standard` 音质、`start_paused`、`queue_songs`）时会自动回退到 **mpv（`mcp_host`）** 兜底，并在返回结果中标注 `target: "mcp_host"` 与 `fallback_from: "macos"`。后续未传 `target` 的控制指令会自动跟随当前活跃的播放器；若需强制锁定某一方、不做跨端回退，可显式传 `target: "macos"` 或 `target: "mcp_host"`。此模式不需要辅助功能授权、模拟点击或全局媒体键。
- **Mac 状态和限制**：可读取网易云上报的当前曲目与进度、对应歌词和客户端队列快照。队列按 App 显示顺序分页，不代表随机播放的实际顺序；无法唯一匹配曲目时，不猜歌曲 ID 或实时歌词。「停止」是暂停并回到开头，不卸载曲目。网易云的随机、单曲循环、列表循环和顺序播放互斥；当前音量和模式无法从 App 回读，返回 `dispatched` 只表示已提交指令。还不支持修改 App 队列、预载到暂停状态或通过 MCP 指定 App 音质（不指定 `target` 且启用了 mpv 时会自动回退至 mpv 处理）。
- **iPhone**：对 Agent 说「用网易云插件给我一张在 iPhone 打开的 Locked Out 卡片，不要在 Mac 放」。支持 MCP Apps 的客户端会用只读工具 `get_app_playback_link` 显示带官方封面的插件卡片。点卡片里的「在网易云音乐中打开」，由客户端通过官方接口交给系统；是否显示安全确认、是否进 App 及自动播放仍由 ChatGPT、iOS 和网易云决定。已连接的 ChatGPT 插件在网页版刷新后，再开新对话试用。
- **iPhone 回退**：如果客户端没有渲染卡片，`get_app_playback_link` 仍返回原始 `url`；`play_song` 的 `target: "ios"` 继续返回纯链接。如果确认后仍没打开，复制 `url` 到 iPhone「备忘录」，长按链接并选择「在网易云音乐中打开」（若系统提供）。`web_url` 只是普通歌曲网页；`app_url` 仅供「快捷指令」等支持自定义协议的本机工具使用。MCP 不会自动跳转、远程开播或确认实机播放。
- 不按设备提示在 Mac 与 iPhone 之间自动猜设备。点播、切歌和读取状态时，可用的官方专辑信息在 `track.album_id`、`track.cover_url` 等字段，MCP 也会尽力附带缩略图；聊天客户端是否把图片直接显示出来由客户端决定。封面下载失败仍会返回可用的封面 URL。

### 使用主机播放器（mpv 兜底 / Linux 主机）

在有音频设备的 macOS 或 Linux 主机安装 `mpv`，并在服务配置中设置 `MCP_PLAYER_ENABLED=true`。在仅启用 `MCP_PLAYER_ENABLED=true` 的主机上它作为默认播放器；与 `MCP_PLAYER_MAC_ENABLED=true` 同时启用时，它作为 Mac 网易云客户端的自动兜底播放器（也可通过 `target: "mcp_host"` 显式指定）。`play_song` 接受 `song_id` 或搜索词 `query`，可用 `queue_song_ids` 接上后续歌曲，或传 `start_paused: true` 只加载不播放。`queue_songs` 追加队列。`set_playback_mode` 用 `shuffle` 开关随机播放，用 `repeat` 选择 `off`、`song` 或 `queue`。

`get_playback_state` 返回 mpv 的实际状态和进度（`backend: "mpv"`），`get_current_lyrics` 据此返回当前行及可用的逐字时点。账号 Cookie 热更新会清空主机队列。即使 Agent 在远端，声音也从运行 MCP 服务的主机输出。要从自己的电脑听歌，可在该电脑运行服务，再让 Agent 连接它。

### 云端 MCP 配对 Mac

可将账号操作、报告和 iPhone 卡片部署到 Linux，同时保留 Mac 上运行的 MCP 与播放器。Mac 在回环地址运行 `playback_bridge.py --listen-port 13457 --token-file <path>`，通过 SSH 把云服务器的 `127.0.0.1:13457` 转发到 Mac 的 `127.0.0.1:13457`。两边使用同一份只用于桥接的随机令牌文件（权限 `0600`），不要复用任一 MCP 的鉴权令牌。云端设置 `MCP_PLAYBACK_BRIDGE_PORT` 和 `MCP_PLAYBACK_BRIDGE_TOKEN_FILE`，不启用云服务器自己的播放器。

这种模式下未指定 `target` 时会透传到配对 Mac，由 Mac 默认走官方网易云 App、必要时自动回退到 Mac 上的 mpv；显式传 `target: "macos"` 或 `target: "mcp_host"` 则严格操作配对 Mac 对应播放器，返回 `playback_host: "paired_mac"`。Mac 离线或未登录桌面时，云端仍能提供账号和 iPhone 工具，播放不会自动改到云服务器。Mac 与云端各有自己的收听日志和任务库，历史快照不会实时同步；不要在两边同时运行同一份周期任务。

如果云端查歌成功但提示配对 Mac 未响应，先调用 `get_playback_state` 确认播放链路，再决定是否重试点播。使用 SSH 反向转发时，若日志提示 `remote port forwarding failed`，先确认云端回环端口是否仍被失效的旧转发会话占用。

`play_music` 和 `get_song_url` 会：

1. 调用网易云播放地址接口（`/api/song/enhance/player/url/v1`，失败时回退旧接口）；
2. 返回临时 CDN `url`；
3. 生成 1 小时有效的 `/stream/<id>?token=...` 签名地址；
4. 生成 `/player?song_id=...&token=...` 网页播放器地址。

`/stream` 只接受签名 token，不接受任意 URL，避免变成开放代理。它会把浏览器的 `Range` 请求转发给 CDN，并原样返回 `206` / `Content-Range`。如果歌曲因 VIP、版权或登录状态返回空地址，工具会返回明确错误，而不是一个坏链接。若网易云只返回 VIP 试听片段，结果会带 `free_trial: true` 和 `trial_info`，便于调用方提示用户。

> `get_song_url` 需要登录 Cookie。匿名请求通常会得到 `code: -110` 和空 URL。

---

## 音乐工作流与周期任务

| 直接对 Agent 说 | MCP 调用 |
|---|---|
| 给我找十首已查记录里没听过的爵士乐 | `run_music_workflow` 使用 `discover`，设置 `genre` 为 `爵士`、`limit` 为 `10` |
| 找类似《Medicine》的歌 | `run_music_workflow` 使用 `discover`，设置 `seed_query`。已知歌曲 ID 时可用 `seed_song_id` |
| 最近听腻了，换个口味 | `run_music_workflow` 使用 `discover`，设置 `mode` 为 `explore` |
| 把最近的红心按歌手分组 | `run_music_workflow` 使用 `organize_likes`，设置 `group_by` 为 `artist` |
| 把推荐结果存成私密歌单 | `save_recommendations` 保存选中的 ID，或 `build_music_playlist` 直接生成并保存 |
| 给我看上个月的听歌时段和偏好变化 | `get_listening_report` 或 `listening_report` 工作流，提供年月 |

月报和年报分别呈现网易云近期快照与本机播放日志。网易云快照最多读取 300 条并标明时间覆盖，收听时长来自主机播放器的实际进度采样。报告会保留未分类和缺失数据。指定 `NETEASE_TZ_OFFSET` 可调整统计边界和小时区间。

设置 `MCP_AUTOMATION_ENABLED=true` 后，Agent 可创建、列出、查看、暂停、恢复、立即执行或移除周期任务。`cadence` 支持 `daily`、`weekly` 和 `monthly`，`start_at` 可指定带偏移量的 ISO 8601 首次运行时间。发现任务可追加到已指定的自有歌单，自动过滤已在歌单里的歌曲。报告任务省略 `date` 时使用最近一个完整周期。

任务和最近一次结果保存在 `MCP_MUSIC_DB`，重启会继续处理到期任务，停机期间的多次到期合并为一次。中途退出的任务在运行租约到期后显示 `interrupted`，后续周期照常执行。`get_music_schedule` 可查看状态、下次运行时间和最近结果。

---

## 配置项

| 变量 | 默认 | 说明 |
|---|---|---|
| `NETEASE_COOKIE` | 空 | 完整 Cookie，必须含 `MUSIC_U`；写操作最好也含 `__csrf` |
| `NETEASE_CSRF` | 空 | 单独提供 csrf，会自动补进 Cookie |
| `NETEASE_UID` | 自动查询 | 指定账号 UID，省一次查询；必须与当前 `NETEASE_COOKIE` 属于同一账号，否则会读到错误账号的数据 |
| `NETEASE_PRIVATE_RADAR_ID` | `3136952023` | 私人雷达歌单 ID |
| `NETEASE_AUTO_REFRESH` | `false` | `true` 时后台定期调用 `/weapi/login/token/refresh` 续期 Cookie 并写回 `.env` |
| `NETEASE_AUTO_REFRESH_HOURS` | `24` | 自动续期间隔（小时，1-168） |
| `MCP_HOST` | `0.0.0.0` | 监听地址。本机直连可设 `127.0.0.1` |
| `MCP_PORT` | `3456` | 端口 |
| `MCP_AUTH_TOKEN` / `MCP_ACCESS_TOKEN` | 空 | 静态 Bearer token；`MCP_ACCESS_TOKEN` 是兼容别名 |
| `MCP_ALLOW_UNAUTHENTICATED` | `false` | 显式允许在非回环地址以开放模式启动。仅用于隔离网络或已有可信网关鉴权的环境 |
| `MCP_ALLOWED_ORIGINS` | 空 | 允许的浏览器 Origin，逗号分隔；localhost 始终允许 |
| `MCP_READ_ONLY` | `false` | `true` 时隐藏并拒绝所有写工具 |
| `MCP_PLAYER_ENABLED` | `false` | 启用服务主机上的 `mpv` 播放 |
| `MCP_PLAYER_MPV` | `mpv` | mpv 程序名或绝对路径 |
| `MCP_PLAYER_AUDIO_OUTPUT` | 由 mpv 选择 | 指定 mpv 的音频输出驱动 |
| `MCP_PLAYER_LOG_HISTORY` | `true` | 主机播放启用后为可验证的网易云账号记录收听 |
| `MCP_PLAYER_MAC_ENABLED` | `false` | 允许调用服务所在 Mac 的官方网易云 App，要求已鉴权 |
| `MCP_PLAYBACK_BRIDGE_PORT` / `MCP_PLAYBACK_BRIDGE_TOKEN_FILE` | 空 | 配对 Mac 的私有回环端口及独立令牌文件；两项同时配置 |
| `MCP_AUTOMATION_ENABLED` | `false` | 启用周期工作流及其 MCP 管理工具 |
| `MCP_MUSIC_DB` | `data/music-agent.sqlite` | 收听日志、周期任务及最近一次结果的 SQLite 文件 |
| `MCP_PUBLIC_URL` | 空 | OAuth 公网 HTTPS origin |
| `MCP_OAUTH_PASSWORD` | 空 | OAuth 授权页密码 |
| `MCP_OAUTH_SIGNING_KEY` | 空 | OAuth/播放令牌签名密钥（≥24 位）；默认用 `MCP_AUTH_TOKEN` |
| `MCP_TRUST_PROXY` | `false` | 位于可信反向代理后时设为 `true`，`/authorize` 限流改用 `X-Forwarded-For` |
| `NETEASE_TZ_OFFSET` | `0` | 工具输出时间戳的时区偏移（北京 = 8） |
| `LOG_LEVEL` | `INFO` | 日志级别 |

---

## 安全说明

- `.env` 含账号 Cookie，不要提交。项目 `.gitignore` 已忽略。
- 对外部署配置静态 Bearer token 或 OAuth，包括通过反向代理暴露回环地址的场景。
- OAuth 模式下，`/mcp` 未授权会返回 `401` 和 `WWW-Authenticate: Bearer resource_metadata=...`，客户端据此发现授权服务器。
- 静态 Bearer token 拥有完整权限（受 `MCP_READ_ONLY` 限制）；OAuth token 受 scope 限制。
- `/authorize` 按最近 15 分钟的失败次数限流。单个 IP 累计 5 次后返回 `429`。全服务累计 50 次后，所有未达单 IP 上限的请求共享一个额度，每 60 秒最多校验一次密码。全局失败次数降至 50 以下时恢复常速。部署在可信反向代理后时可设置 `MCP_TRUST_PROXY=true`，使用该代理追加到 `X-Forwarded-For` 最右侧的地址计数。
- `/stream` 的 token 是能力凭证，不要转发给不可信的人；1 小时后自动失效。
- 建议放在 HTTPS 反向代理后面，并把 `MCP_HOST` 限制在内网地址。
- 本地数据库按网易云 UID 存储主机收听观测、周期任务与最近结果。Cookie 和 OAuth 令牌仍由服务配置管理。见 [SECURITY.md](SECURITY.md)。

---

## 测试

不连接真实账号：

```bash
python3 -m unittest discover -s tests -v
```

覆盖 MCP 传输、OAuth、权限、歌单与推荐、歌词、报告、社交请求及周期任务恢复。安装 `mpv` 后会额外用本地 WAV 验证播放器进程、进度、队列和收听日志。歌单与社交写入使用模拟网易云响应。

有 Node.js 时，可额外运行 `node --test tests/playback_widget.test.cjs`，检验卡片桥接、链接限制及回退逻辑。

---

## 目录结构

```text
server/mcp-server/
├── server.py           # MCP 传输、工具、播放代理、HTTP 路由
├── recommender.py      # 多通道召回、MMR 重排、Bandit 与决策证据编排
├── music_evidence.py   # 统一歌曲实体、8 态听歌证据、溯源特征、关系与会话分析
├── music_eval.py       # 11 项离线指标、策略对照与四臂实验评估
├── music_state.py      # SQLite (WAL) 曝光/反馈台账、Bandit 与多账号状态存储
├── music_metadata.py   # 音乐百科与偏好画像缓存
├── music_automation.py # 周期工作流调度器
├── listening.py        # 日历周期和听歌统计
├── playback.py         # mpv 控制、队列与播放进度采样
├── native_playback.py  # macOS 官方网易云接力
├── playback_bridge.py  # 云端 MCP 到配对 Mac 的播放桥
├── playback_widget.py  # iPhone 播放卡片资源
├── playlist_cover.py   # 封面读取和网易云上传
├── oauth.py            # OAuth 2.1 / PKCE / 签名令牌
├── qrlogin.py          # 纯 Python 二维码编码、网易云扫码登录、Cookie 续期与 /login 页面
├── together/           # 可选：一起听扩展
└── sketch/             # 可选：歌曲速写扩展
tests/
├── test_audit_fixes.py
├── test_core.py
├── test_decision_infra.py
├── test_host_playback.py
├── test_multi_agent_sync.py
├── test_multi_user_isolation.py
├── test_music_agent.py
├── test_music_automation.py
├── test_native_playback.py
├── test_oauth.py
├── test_oauth_transport.py
├── test_permissions.py
├── test_playback_bridge.py
├── test_playback_widget.py
├── test_qrlogin.py
├── test_recommender.py
├── test_sketch.py
├── test_stream.py
├── test_together.py
├── test_transport.py
└── playback_widget.test.cjs
```

---

## 来源与许可

- 基础项目：[Vael-KY/netease-music-mcp](https://github.com/Vael-KY/netease-music-mcp)（MIT）
- OAuth 设计参考：[Rainlxyl/netease-music-mcp-safe](https://github.com/Rainlxyl/netease-music-mcp-safe)（MIT）
- 更早的起点：[Cheiineeey/netease-music-mcp](https://github.com/Cheiineeey/netease-music-mcp)

本项目以 MIT 许可发布。第三方归属见 [NOTICE.md](NOTICE.md)。
