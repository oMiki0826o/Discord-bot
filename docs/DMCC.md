# DMCC / Minecraft Bridge

`dmcc` connects Discord to Minecraft **1.21.8 or 1.21.9** Fabric servers through a localhost-only Protocol v1 gateway. Obtain the matching *CI-built* Bridge JAR from the Actions artifact or release ZIP and put it in the server `mods/` directory, then configure a matching `server_id`, port, and secret environment variable in `settings/dmcc.json`.

The gateway only listens on `127.0.0.1`; keep bridge secrets in `.env`, never in JSON. Protocol frames are limited to 262144 bytes on both sides. `local_tmux`, Pterodactyl, and MCSManager controls are configured as control providers; use the least privileged panel credential possible.

Java Bridge 的 `read_timeout_millis` 應至少設為 Python Gateway
`heartbeat_interval_seconds × 3000`，保留兩個 heartbeat interval 的延遲裕度。
`/dmcc server-info` 會顯示 required/event queue 深度、容量、丟棄事件與最後傳送錯誤。

Before production, validate HMAC authentication, relay, console requests, and each power action against a non-critical server.

## 最小 Linux 範例

`.env`：

```env
DMCC_SURVIVAL_SECRET=請換成一段長且隨機的密碼
```

`settings/dmcc.json`：

```json
{
  "gateway": {"host": "127.0.0.1", "port": 8765},
  "mode": "standalone",
  "providers": {
    "control": [{
      "provider_id": "survival-local",
      "type": "local_tmux",
      "options": {
        "server_dir": "/srv/minecraft/survival",
        "session_name": "mc-survival",
        "start_argv": ["java", "-Xms2G", "-Xmx4G", "-jar", "server.jar", "nogui"]
      }
    }],
    "backup": []
  },
  "servers": [{
    "server_id": "survival",
    "bridge": {"enabled": true, "secret_env": "DMCC_SURVIVAL_SECRET"},
    "control_provider": "survival-local",
    "control_target": "mc-survival",
    "identity_enabled": true,
    "allow_kill": false
  }],
  "permissions": {"user_mappings": [], "role_mappings": []}
}
```

Bridge 需要 Fabric API，設定位置為 `<Minecraft資料夾>/config/minecraft-bridge.properties`；`server_id`、port 和 `authentication_secret` 必須與上方設定一致。啟動後可用 `$dmcc server-status survival` 查詢，並由 Owner 使用 `$dmcc power survival start|stop|restart` 控制。不同主機請勿把 gateway 改成公開 IP。

Bridge 將必要請求回覆與一般玩家事件分開排隊。一般事件滿載時可以丟棄並累計診斷數字，必要回覆保有獨立容量；關服時會在有限期限內送出 `server_stopping`，不會無期限阻塞 Minecraft 關閉流程。`latest.log` 僅在背景讀取有限檔尾。

## 從舊 Discord-MC-Chat 遷移三服共用頻道

在 **Bot 副本** 執行下列指令；它只讀取舊 JSON，將結果印到標準輸出，不會讀取或改寫 Discord、Minecraft、Velocity 或任何 token：

```bash
python3 tools/import_legacy_dmcc.py \
  --server survival:生存服:/path/to/survival/config.json \
  --server creative:創造服:/path/to/creative/config.json \
  --server mirror:鏡像服:/path/to/mirror/config.json
```

輸出的 JSON 有兩個根欄位，須各自合併，**不能直接覆蓋完整設定檔**：

- `dmcc`：合併到 Bot 的 `settings/dmcc.json` 既有物件。它保留頻道、訊息模板、監控與頭像開關；私訊固定輸出為 `{"enabled": false}`。
- `state`：先備份 Bot 的 `data/dmcc/state.json`，再以輸出的 `channel_mappings` 和 `channel_groups` **替換 state 內同名的兩個欄位**，不要與舊映射逐筆混合。同一個舊 `channelId` 的生存、創造與鏡像服會成為一個 `channel_groups`，因此 Discord 訊息會送到三服，而各服事件仍回報到同一個 Discord 頻道。這能避免同一服同時存在舊一對一映射與新群組而被 Bot 拒絕啟動。

轉換器刻意不輸出 Bot token、Webhook URL、管理員 ID、Bridge secret 或控制面板憑證。保留既有的 `servers`／`bridge.secret_env` 設定，並為三個 Fabric bridge 指派不同 `server_id`。群組預設會同步一般訊息、回覆、附件（`<image>` 標示）、貼圖和自訂 emoji；編輯、刪除、反應、Embed、投票與元件預設關閉，可在 `state.channel_groups.<頻道 ID>` 個別改為 `true`。

若使用 Velocity，依 [Velocity companion 說明](DMCC-VELOCITY-BRIDGE.md) 新增 `proxy` peer 並設定 `peer_kind: "velocity"`；後端三台仍使用 Fabric bridge 傳遞聊天與事件。頭像來源則只選擇其一：一般環境為 `fabric`，代理環境為 `velocity`。


## Discord 訊息呈現：Bot / Webhook

Bridge 以 `settings/dmcc.json` 的 `presentation` 區塊控制輸出。沒有設定時維持原有 Bot 訊息與 `$dmcc map` 頻道對應，不需要遷移資料；以下為單台伺服器的**示意設定片段**，需合併進既有 JSON 物件，而非直接取代完整檔案：

```json
{
  "presentation": {
    "servers": {
      "survival": {
        "label": "生存服",
        "chat": {
          "mode": "webhook",
          "webhook_url_env": "DMCC_CHAT_WEBHOOK",
          "username": "[{server}] {player}"
        },
        "events": {
          "mode": "webhook",
          "webhook_url_env": "DMCC_EVENTS_WEBHOOK",
          "username": "KunlunSMP🌸"
        },
        "templates": {
          "player_join": "**{player} 加入了 {server}**",
          "player_quit": "**{player} 離開了 {server}**"
        },
        "event_routes": {
          "player_death": {"mode": "bot", "channel_id": "123456789012345678"}
        },
        "disabled_events": []
      }
    }
  }
}
```

請在啟動 Bot 的環境中設定 `DMCC_CHAT_WEBHOOK` 與 `DMCC_EVENTS_WEBHOOK`，值為 Discord 實際產生的 HTTPS Webhook URL。**URL 包含私密 Token，不可提交至 GitHub，也不要直接填在 JSON 設定中。** 請先在 Discord 頻道建立對應 Webhook 並確認權限。

- `chat` 處理玩家聊天；`events` 處理加入、退出、死亡、進度、模式切換和伺服器啟停。各自可設 `mode: "bot"` 或 `mode: "webhook"`，這就是混合模式。
- `chat.username` 和 `events.username` 僅對 Webhook 模式有效，支援 `{server}`、`{player}` 等安全佔位符；玩家頭像會根據 Minecraft UUID 組成公開頭像服務 URL，沒有 UUID 時使用 Discord 預設頭像。
- `templates` 以事件名稱為鍵，自訂內容；支援 `{server}`、`{player}`、`{message}`、`{death_message}`、`{game_mode}`、`{title}`、`{label}`。可使用 `player_chat` 自訂聊天文字。
- `event_channels` 可覆寫 Bot 事件頻道；Webhook 依自己的 URL 決定實際投遞頻道。若需要某個事件使用不同 Webhook，應在 `event_routes` 為該事件設定獨立 `mode`、`webhook_url_env` 和 `channel_id`。不可用 `event_channels` 重新導向 Webhook。
- `chat.channel_id`、`events.channel_id`、`event_routes.*.channel_id` 可以覆寫預設輸出頻道。Discord → Minecraft 仍透過現有 `$dmcc map` 映射，不會因單向輸出改動而無意重新路由。
- Webhook API 失敗時，會改由 Bot 發送且保留玩家名稱；訊息的 Mention 皆停用自動通知。這種備援只在 Bot 有該頻道權限並能取得頻道物件時生效。

### Deployment notes (English)

Presentation is opt-in under `settings/dmcc.json → presentation.servers.<server_id>`. The existing Bot channel mapping remains unchanged if no profile is configured. Each of `chat`, `events`, and optional `event_routes` supports independent Bot or Webhook delivery. Provide Webhook URLs only through the environment variables named by `webhook_url_env`, never through committed JSON. A Webhook URL controls its destination channel; changing `channel_id` alone cannot redirect it. Failed Webhook sends fall back to the Bot with player attribution preserved, and all automatic mentions are disabled. CI builds separately for Fabric Minecraft 1.21.8 and 1.21.9; neither build implies NeoForge compatibility.

## 監控與模組更新（選用）

新版 Bridge 每 300 個伺服器 Tick 傳送一次 `server_metrics`（MSPT、估算 TPS、在線玩家與玩家上限）。Python Gateway 在**驗證 HMAC 後**才會接受，並在 180 秒沒有新資料時將指標視為不可用，而非假裝伺服器正常。

在既有 `settings/dmcc.json` 最外層合併下列區塊（只是一部分，**不要覆蓋既有伺服器與管理員設定**）：

```json
{
  "monitoring": {
    "enabled": true,
    "presence": false,
    "interval_seconds": 60,
    "alert_duration_seconds": 60,
    "alert_cooldown_seconds": 600,
    "channel_cooldown_seconds": 600,
    "servers": {
      "survival": {
        "label": "生存服",
        "alert_channel_id": "123456789012345678",
        "topic_channel_id": "123456789012345679",
        "status_voice_channel_id": "123456789012345680",
        "mspt_threshold": 45,
        "mspt_recovery": 40
      }
    }
  },
  "mod_updates": {
    "enabled": true,
    "interval_seconds": 3600,
    "servers": {
      "survival": {
        "channel_id": "123456789012345678",
        "minecraft_version": "1.21.8",
        "projects": {"lithium": "gvQqBUqZ"}
      }
    }
  }
}
```

- **監控**：指標連續高於門檻至少 60 秒才發警告；回復到較低門檻後才發復原通知。Discord 通知發送失敗不會阻塞 Minecraft Tick。指標逾時不會錯誤地推斷「已復原」。
- **頻道狀態**：`topic_channel_id` 編輯文字頻道 Topic，`status_voice_channel_id` 編輯語音頻道名稱（**不會連接語音通話**）。Bot 需有「管理頻道」權限；為遵守 Discord API 使用速率限制，變更至少間隔 600 秒。
- **Presence**：`presence: false` 預設不覆寫全站 Bot 狀態。啟用後可顯示 Minecraft 在線人數；停用 DMCC 時解除自身狀態覆寫，並尊重其他模組持有的狀態控制權。若顯示 `metrics unavailable`，代表未收到新資料。
- **Modrinth 更新通知**：只查詢明確填入 `projects` 的 Fabric 模組 ID → Modrinth Project ID，不會自動上傳模組檔案或安裝更新。實際已安裝版本來自 Bridge 啟動時回報的 Fabric Loader 清單；只有在 Modrinth 明確列出此版本、且新版本也支援所設定 Minecraft 版本與 Fabric Loader，才會提示新版本。未知版本與手動魔改版不冒然判定「可更新」。請依實際 Modrinth 專案填入 ID。
- **權限與風險**：此功能不授予遊戲操作權限；請勿把內網 Gateway 改為公開監聽。Topic／頻道名稱／Presence 均由 Bot 修改，請避免同時讓其他機器人頻繁管理相同頻道，以免互相覆寫。
- **多伺服器**：每個 `server_id` 可獨立配置監控與更新；每台 Java Bridge 使用該版本相符的 Fabric Mod JAR。

## Monitoring and mod updates (English)

Monitoring is **disabled by default** and receives authenticated Bridge telemetry. Optional settings update a text-channel topic and a voice-channel name, alert only on sustained MSPT degradation, and (when explicitly enabled) set a reversible Minecraft Presence override. Permissions to manage channels are required. Monitoring edits are rate-limited to one change per 600 seconds per field, with stale metrics treated as unknown. `mod_updates` is also opt-in; it consults Modrinth only for explicitly mapped Fabric mods and announces *known compatible* updates, without downloading or installing anything. Match the server's exact Minecraft version to its CI-built JAR (1.21.8 or 1.21.9). Full end-to-end verification on your deployed Discord and Minecraft servers must be performed before production rollout.

## DMCC v3 額外訊息功能（開發分支）

在原有 Discord → Minecraft 文字轉送外，新增以下安全的**純文字摘要**能力：Discord 自訂表情 `<:name:id>` 轉成 `:name:`，用事件內的名稱解析 Discord 使用者／身分組／頻道提及，將 Discord 時間戳轉為 UTC 日期，將 `@everyone`、`@here` 轉成不會觸發提醒的字樣。附件最多五個、貼圖最多三個、嵌入資訊最多三項，投票會轉成題目及選項摘要。已成功轉送的訊息才會在收到 Discord Reaction 時轉送對應表情；編輯與刪除仍沿用原本的受限追蹤表。此功能目前以 Minecraft **純文字**呈現，並未聲稱有原版 DMCC 的完整 Markdown / ClickEvent / HoverEvent / Title 渲染能力。

新版 Fabric Bridge 使用 Fabric API 的公開 `COMMAND_MESSAGE` 事件接收指令造成的**公開廣播**（如 `/say`、`/me`），不監聽發送給私人收件者的 `/msg`；同時抑制事件系統產生的重複聊天回顯。在 Discord 呈現中可用 `server_broadcast` 自訂模板，或將該事件加入 `cross_server_events`，避免將未授權的私聊傳至其它伺服器。對 `/tellraw @a` 的完整結構化解析尚未保證。

### 跨服事件（預設啟用）

新安裝或未設定此欄位時，`cross_server_relay` 預設為 `true`。同一個 Discord 共享群組內已驗證且已連線的 Minecraft Bridge 會同步**聊天、玩家加入、玩家退出及死亡**。來源伺服器不會收到自己的回送事件，且公開訊息會以系統訊息形式傳到其他伺服器，避免無限循環。

若需要轉送更多公開事件，可在 Bot 的 `settings/dmcc.json` **最外層**自訂允許清單（以下為含公開廣播的示例）：

```json
{
  "cross_server_relay": true,
  "cross_server_events": [
    "player_chat",
    "player_join",
    "player_quit",
    "player_death",
    "server_broadcast"
  ]
}
```

此欄位為嚴格允許清單，還可選進度、遊戲模式及伺服器啟停；**帳號綁定、私有資訊、指令請求及伺服器指標不會跨服廣播**。Discord 事件公告仍由 `presentation` 等事件路由設定個別控制。

**升級注意：** Bot 的 Settings Manager 會保留部署機上既有的設定值。如果舊的 `settings/dmcc.json` 已存有 `"cross_server_relay": false` 或舊的 `"cross_server_events": ["player_chat"]`，更新程式**不會覆寫這兩個欄位**。請手動改成所需值，然後在 Discord 透過 Owner 的 `$dmcc reload` 重載模組，或重新啟動 Bot。需要關閉時仍可明確設為 `false`。

Java Bridge 使用 `config/minecraft-bridge.properties` 保存**各台 Minecraft 主機自己的** Gateway 地址、Port、身分 ID 與驗證密鑰；跨服允許清單則存放在**中央 Python Bot 的** `settings/dmcc.json`。兩份設定用途不同，無須把同一個路由清單複製到三台 Minecraft 伺服器。

### 私密控制台日誌（選用）

若管理員確實需要連續觀看 `latest.log`，可在最外層加入：

```json
{
  "console_stream": {
    "enabled": true,
    "poll_seconds": 5,
    "servers": {
      "survival": {"channel_id": "123456789012345678"}
    }
  },
  "account_linking": {"max_accounts": 1}
}
```

- `console_stream` **預設關閉**。啟用後由 Python 透過原有 HMAC 認證的 Bridge `log_request` 輪詢有限大小的日誌尾部；不會在第一次啟用時倒灌舊有歷史。每次最多轉送八十行，截斷過長訊息，並預設遮蔽 IP、IPv6、常見 Secret／Token／Bearer 憑證、`@everyone` 等。
- 請將日誌頻道設為**只有可信任管理員可見**。正則遮蔽不能保證識別所有敏感資訊，因此不要把控制台日誌轉至公開頻道。**此功能只顯示日誌，不開放頻道內任意使用者執行控制台指令。** 需要操作請使用受權限控制的 `/console` 指令。
- `account_linking.max_accounts` 以 Discord ID 設定一個使用者可連結幾個 Minecraft 帳號。數值 `0` 表示沿用既有無上限行為；設定為 `1` 可比照 DMCC 的單一綁定策略，不會自動刪除舊綁定。仍使用 Minecraft 端啟動、一次性驗證碼完成綁定。

### 頭像及看板擴充

若使用 Webhook，`presentation.servers.<id>.chat.avatar_url` 及 `.events.avatar_url` 可指定 HTTPS 頭像來源或 `{player}`、`{minecraft_uuid}` 模板。只允許 `mc-heads.net`、`crafatar.com` 與 Discord CDN。預設沿用舊 DMCC 的 MC Heads 玩家名稱網址，有效名稱缺失時才用 UUID。頭像探測在背景執行，暫時失敗時沿用上次成功的快取。

`avatar_refresh` 啟用後可選 `provider: "namemc"`。在 Fabric 登入或配置的 Velocity 登入時預載，每則 Minecraft 聊天觸發背景查詢。同一玩家有查詢正在進行時會共用該次結果。聊天使用最近一次驗證過的頭像，NameMC 查詢失敗時保留原快取，尚無快取則使用預設頭像來源。明確設定的 `chat.avatar_url` 優先。

`monitoring.servers.<id>.player_count_voice_channel_id` 可指定另一個語音頻道呈現 `Players: X/Y`；原來的 `status_voice_channel_id` 繼續只顯示 Online / Offline。Bot Presence 支援三態：有在線玩家顯示 Online；有伺服器連線但無玩家時 Idle；全部離線 DND。

### Scope statement (English)

The added Discord rich-message bridge produces **readable bounded text**, not fully styled Minecraft chat components. Public-command broadcasts are subscribed through Fabric's broadcast event rather than a raw command interceptor; private DMCC link packets and server statistics remain outside cross-server relays. Optional console log polling masks common secrets but must only be sent to administrator-only Discord channels. `account_linking.max_accounts=0` retains the prior unlimited-link behavior; set it explicitly to `1` to enforce a single link. The monitoring extension adds a separate player-count voice channel and an online/idle/DND Presence policy. Upstream DMCC v3 features not explicitly implemented and verified here — notably NeoForge, styled Minecraft chat, full mention alerts, command filter controls, forced account linking, automatic OP synchronization and dynamic internationalization — are **not** claimed as reproduced.

## 帳號暱稱同步、更新通知與提及提醒（選用）

這三項功能皆**預設關閉**，可在既有 `settings/dmcc.json` 的最外層新增：

```json
{
  "nickname_sync": {
    "enabled": true,
    "guild_id": "123456789012345678",
    "template": "[MC] {player_name}",
    "reset_unlinked": false,
    "sweep_interval_seconds": 3600,
    "max_sweep_per_cycle": 100
  },
  "release_check": {
    "enabled": true,
    "channel_id": "123456789012345679",
    "interval_seconds": 21600
  },
  "mentions": {
    "enabled": true,
    "style": "title",
    "sound": true,
    "role_mentions": false,
    "max_targets": 8,
    "cooldown_seconds": 15
  }
}
```

- **暱稱同步**：若要接收成員加入與暱稱變更事件，須在 Discord Developer Portal 啟用 **Server Members Intent**，並在 Bot 的 `bot.intents.members` 設定中啟用；未啟用時只會作用於可取得的快取成員，無法保證完整同步。
- **暱稱同步**：僅在指定 Discord `guild_id` 中，對已完成 Minecraft 帳號綁定、可被 Bot 管理的成員套用模板。Bot 需有「管理暱稱」權限，且角色必須高於目標成員；不會更動 Bot 帳號或伺服器擁有者。支援 `{player_name}`、`{discord_name}`；最多 32 字元。定期掃描限定數量，另於成員加入、暱稱變更以及連結／解除連結時檢查。**解除連結不會自動清除他人設定的暱稱**；僅在明確設定 `reset_unlinked: true` 後才會清除，啟用前請先評估此破壞性操作。
- **發布版本檢查**：僅查詢本專案 `oMiki0826o/Discord-bot` 的 GitHub Releases，定期通知穩定且較新的版本，僅允許官方 GitHub 連結。**不下載、不執行、不自動升級**，也不能代替 Minecraft／Fabric 版本相容性驗證。此功能與 Modrinth 的遊戲模組更新檢查相互獨立。
- **玩家提及通知**：Discord 映射頻道中的明確使用者提及（`<@user_id>`）可通知該使用者已綁定的 Minecraft UUID。只對在線玩家發送，不將整則 Discord 訊息重複廣播；可用 `style: "actionbar"`、`"chat"` 或 `"title"`，搭配 `sound: true/false` 控制提示音，並限制每次人數及每名玩家冷卻時間。**不支援角色提及、`@everyone` 或 `@here` 的大量通知**，以避免洗版。Minecraft 端需安裝此分支重新編譯的 Bridge JAR，否則新封包可能無法顯示。

### Optional account nickname, release and mention settings (English)

All three settings default to disabled. Nickname sync is scoped to one Discord guild and checks **Manage Nicknames**, role hierarchy, guild ownership, and whether the member is a bot before issuing an edit. It never clears unlinked nicknames unless `reset_unlinked` is explicitly enabled. Release checks query only the official GitHub Releases endpoint, notify newer stable tags and never install anything. Discord user mentions are resolved through verified account links and delivered by UUID to online Minecraft players using an authenticated Bridge message; no role-wide or everyone mentions are sent, and per-player cooldown/recipient limits apply. Live Discord permissions, actual Minecraft client UI and server deployment must still be verified by operators.

## Discord → Minecraft 富文字（安全子集）

`rich_chat` 預設為 `false`，可以在 `settings/dmcc.json` 最外層設定 `"rich_chat": true`。啟用後，Discord 文字會先轉換為最多 128 個、總長度受限的**樣式片段**，透過已驗證的 Gateway 傳給 Java Bridge，再轉成原生 Minecraft `Component`。目前可保留一般 Markdown 的粗體、斜體、底線、刪除線與程式碼灰色顯示；新版亦會在 Discord 成員有有效身分組顏色時，僅將驗證過的 `#RRGGBB` 套用到訊息作者前綴（文字內容不繼承），不支援任意 JSON、執行指令或可點擊的 ClickEvent，避免 Discord 訊息直接觸發遊戲管理操作。若維持預設關閉，繼續使用舊版純文字封包，保障對老舊 Bridge 的相容。

**注意：啟用前必須部署與此分支相同提交所編譯的 Minecraft Bridge JAR**。與原版 DMCC 完整 Discord Markdown / Hover / Click、附件貼圖完整渲染相比，這仍是明確限定的安全子集，尚未做到 100% 功能對等。

### Rich text (English)

The opt-in `rich_chat: true` setting sends validated, bounded style-only segments (bold, italic, underline, strike-through and code gray) over the authenticated Gateway to the Fabric Bridge. It does not serialize executable Minecraft JSON, ClickEvent, arbitrary URL actions or commands. Deploy a Bridge JAR built from the same source revision before enabling it. Other upstream DMCC rendering features remain unverified or unsupported.


## 本分支的語言設定、手動更新與日誌重連

- Discord 事件訊息的語言可在 `presentation.servers.<server_id>.locale` 設為 `zh_TW`（預設）或 `en_US`。此為本地固定模板，不會下載外部語言包；各事件的 `templates` 設定仍優先於語言預設。遊戲伺服器自行產生的死亡原文或進度標題**不會自動翻譯**，也尚未達到 DMCC v3 的動態 i18n 下載能力。
- Bot 的自動更新通知由 `release_check.enabled` 控制。Minecraft 端可用 `/dmcc update` 查詢新版本。
- 在 `console_stream.enabled` 的日誌尾部輪詢中，若偵測到輪替或原始資料不連續，系統會建立新的基線、略過不能確認為新資料的片段，而不是將舊日誌重新發到 Discord。Bridge 斷線重連同樣不重播舊紀錄。這種保守策略可能略過斷線期間的訊息，尚非具備位移游標與補送機制的完整持久化串流。

### Compatibility notes (English)

Set `presentation.servers.<server_id>.locale` to `zh_TW` (default) or `en_US`. Custom templates override the locale defaults. Minecraft-generated advancement and death text uses the Bridge's translation settings. Use the Minecraft-side `/dmcc update` command to check releases. Console polling follows a byte cursor, and an authenticated Fabric Bridge can send a bounded shutdown tail.

## Cursor-based console log streaming (opt-in)

首次啟用若要補送目前 `latest.log` 的開服紀錄，可設定 `console_stream.read_file_history: true`。一旦已有已儲存的游標，仍會從該游標續讀。請將這個選項用於指定的管理員控制台頻道。

With `console_stream.enabled: true`, the Bot uses an authenticated byte-offset cursor for `latest.log`. The first poll starts at the end by default, or at the beginning with `read_file_history: true`. The Fabric Bridge returns **only newline-terminated records**, limited to 1 KiB per poll, with a file identity and the next byte offset. The Bot atomically checkpoints each server's cursor in its ignored runtime directory (`data/dmcc/console_cursors.json`, or the directory of the configured DMCC state file).

- A disconnected Minecraft Bridge does not erase the cursor. On reconnect or Bot restart, logs are read from the last committed byte offset; a Discord API error prevents cursor advancement, so the batch is retried. This provides **at-least-once delivery**; if Discord accepted a message but the cursor file could not be saved, duplicates are still possible.
- Fabric currently closes the Bridge during `SERVER_STOPPING`, before world storage has finished closing. The console feed therefore cannot guarantee delivery of the final world-save lines.
- Rotation is detected using the local log file identity and resumes at the start of the new file. If a single log line is longer than the read limit, the reader skips that unbounded fragment rather than leaking a partial secret or allocating an unlimited buffer; this can drop some backlog.
- Sensitive log content remains restricted to administrator-only channels, with IP/token redaction. Common private commands recorded as console lines (such as `/msg`, `/tell`, `/login`, `/register`, and `/dmcc link`) have their arguments redacted before Discord delivery. Automated redaction is best-effort, not a guarantee that every credential is hidden. Revoke leaked credentials if they appear in logs.
- Deploy the matching Fabric Bridge JAR and Python Bot to use cursor streaming.
- **NeoForge, full upstream command interception, exact OP synchronization and login freeze are not part of this addition.** Do not consider this implementation full DMCC v3 parity.

### Console cursor streaming (English)

With the optional console stream enabled, each authenticated Fabric server produces bounded complete-line log chunks with file identity and byte offsets. Per-server cursors are atomically saved under the ignored runtime data directory and survive reconnect/restart. Offsets advance only after a successful Discord delivery attempt. Delivery is *at least once*, not exactly once, because a crash between Discord acceptance and checkpoint persistence can repeat an entry. Oversized lines are dropped to prevent partial-credential leakage. Operators must restrict the target channel to trusted administrators. Build and deploy matching Python/Java revisions.

## Fabric v3 Parity Audit (Branch-only)

Scope: Fabric Minecraft **1.21.8 / 1.21.9**, Python Discord Gateway. NeoForge is explicitly out of scope for this milestone. A GitHub Actions build alone is not an actual Minecraft + Discord end-to-end test.

| Feature slice | Branch implementation | Remaining acceptance work |
|---|---|---|
| Discord message relay and media summaries | Implemented with bounded metadata | Live Discord permissions and rate-limit verification |
| Mention notifications | Targeted UUID notification, chat/actionbar/title, optional sound | Role and mass-mention policy, real client display |
| Rich text / role colors | Safe Markdown subset; validated sender-only role color | Links, hover events, ANSI blocks, fuller markdown; client verification |
| Minecraft command sources | Public broadcast and guarded tellraw observation | Exact per-recipient tellraw behavior, configurable command filters, no private leakage |
| Account linking and login policies | Fabric linking; fail-open kick and freeze controls | Real handshake, reconnect and TTL validation |
| Native OP synchronization | Opt-in linked-player updates with stable IDs | Persistent ownership, unlink/restart reconciliation and acknowledgment |
| Localization | zh_TW/en_US event templates | Dynamic advancement/death localization and complete placeholders |
| Multi-server and console | Authenticated routing, bounded log cursor | Stress and disconnect/rotation testing |

**Release gate:** all Python 3.11–3.13 checks, Fabric 1.21.8/1.21.9 Gradle/JUnit/remapJar, release artifact integrity, security review, and a real isolated server end-to-end smoke test must pass before declaring full parity or merging into `main`.


## Fabric v3 功能補完：安全預設與權限管理（2026-11-05）

此階段只驗收 **Fabric Minecraft 1.21.8 / 1.21.9**。NeoForge 暫停新增功能。所有選用能力需同時部署相同開發分支來源的 Python Gateway 與 Fabric JAR。

### 玩家公開指令事件

在 `config/minecraft-bridge.properties` 中明確設定：

```properties
relay_player_commands=true
```

預設為 `false`。僅轉送 `/say`、`/me`、`/list`、無 selector 條件的 `/tellraw @a` 等公開指令輸入；Java 與 Python 皆有獨立白名單。私人 `/msg`／`/tell`、登入／註冊、隊伍私訊、包含換行或控制字元的指令不會轉送。此功能並非全部命令轉送；不保證與 Fabric 的公開廣播事件去重，部署前須進行實機測試。

### Discord 玩家與角色提及

`settings/dmcc.json`：

```json
{
  "mentions": {
    "enabled": true,
    "style": "title",
    "sound": true,
    "role_mentions": false,
    "max_targets": 8,
    "cooldown_seconds": 15
  }
}
```

`role_mentions` 預設 `false`。啟用後仍只會通知已綁定 Minecraft UUID 的使用者；必須由 Discord Server Members Intent 提供**完整成員快取**，並且群組成員數不超出 `max_targets`。若快取不完整或角色對應超限，群組提及直接略過。不支援 `@everyone`／`@here` 自動全員提醒。每台伺服器／玩家仍受冷卻控制。

### OP 權限同步與重啟恢復

Fabric 選用 `op_sync_enabled=true` 搭配 Gateway `op_sync.enabled=true`。當同步開啟時，Fabric 會在設定目錄建立 `minecraft-bridge-managed-ops.properties`，記錄**只有 Bridge 管理的 OP**，並在重啟後重載。該檔案應視為安全敏感的本機資料；不可手動編輯或提交 Git。若檔案損壞，OP 同步停止而非接管既有 Minecraft 管理員的權限。手動新增或修改的 OP 不能被 Bridge 自動覆蓋。

要啟用撤銷，必須明確設定 `op_sync.allow_removals=true` 並提供完整 Discord guild 成員資料。Gateway 提交含 `full_snapshot` 的快照，允許撤銷不再綁定、已離開 Discord guild、或權限降低的 **Bridge 管理項目**。透過 `op_sync_response` 等待 Java 真正套用結果，避免只靠網路寫入成功就宣告已同步。任何失敗需要觀察伺服器日誌，並等待下次週期再次同步。**不保證跨程序的原子交易**，遇到磁碟故障需人工核對原生 `ops.json` 和管理名冊。

### 富文字與互動

在 Gateway `rich_chat=true` 時，額外支援部分 Discord ANSI 色碼區塊，以及經過限制的 HTTP(S) URL 標記／原生 Minecraft OpenUrl + Hover Text。仍會檢查控制字元、總長度及片段數；不接受從 Discord 直接傳入 RunCommand、SuggestCommand、任意 NBT 或 JSON Text Component。這不是無限制 Markdown、ANSI 或上游原版互動元件的完整復刻。

### 驗收門檻

公開功能清單只標記**已實作或部分實作**；完整 DMCC v3 對等需再確認原版全部命令及原生封包特性、動態死亡／進度翻譯、`/tellraw` 的收件者上下文、Discord API 實機互動，以及中斷重連／Minecraft 原生權限與伺服器負載。CI（Python、Fabric Gradle/JUnit/remapJar、啟動 Smoke Test、發行驗證）通過後，仍不得宣稱完成真實 Discord + Minecraft 端對端測試。維持 Draft PR，不合併 main。


## Fabric v3：語言翻譯、原生訊息覆寫與實際 Gateway 測試

### Minecraft 語言翻譯

Fabric `config/minecraft-bridge.properties` 新增 `translation_locale=zh_tw`（預設 `en_us`，採語言_地區碼）。

- 將官方或自訂 Minecraft 語言 JSON 放在 `config/minecraft-bridge/lang/zh_tw.json`、`en_us.json`。不會在伺服器主 Tick 下載遠端語言包。
- Bridge 也會讀取已安裝 Fabric Mod 根目錄中的 `assets/<namespace>/lang/<locale>.json`，其中自訂語言檔優先，英文作為備援。此階段**尚未直接讀取已啟用資料包的 Client Resources，也不自動下載 Mojang 官方完整語系**；這兩種來源仍需額外驗收。
- 每五分鐘在背景重新載入不可變語言表；語言檔損毀時保留上一份快照。文字翻譯支持 `%s`、`%1$s`、`%%` 與部分巢狀 Text Component，長度上限 1800 個 UTF-16 單位。
- 事件：死亡訊息、進度標題與說明、遊戲模式，以及公開 `/tellraw @a` 的內容，會先嘗試翻譯並安全截斷。未找到鍵值時保留原翻譯鍵；不是把缺失鍵值虛構成中文。

### 原生聊天覆寫（**明確選用**）

```properties
overwrite_native_messages=false
```

設為 `true` 後，Bridge 透過 Fabric 的 `ALLOW_CHAT_MESSAGE`／`ALLOW_COMMAND_MESSAGE` 事件，在玩家和公開指令的原生廣播位置提供長度受限的本機系統訊息，原生廣播不重複發送；Discord Relay 仍送出已核准的事件。**這會將原生簽章聊天改成系統訊息，失去原本的簽章與檢舉語意**。建議保持關閉，除非伺服器管理者理解此影響。私人指令和登入用指令不應經此管道傳播。

### Minecraft 原生互動提示

玩家連結碼可透過 Minecraft ClickEvent.CopyToClipboard 複製，HoverEvent 顯示提示；`/dmcc unlink` 僅作為受控的 SuggestCommand。外部 Discord 內容不能任意指定 Minecraft RunCommand／任意互動事件，避免把聊天內容提升成伺服器權限。

### CI 真實整合測試邊界

Fabric 1.21.8 與 1.21.9 在 GitHub Actions 啟動真實專用伺服器，Bridge 連接到專案原本的**真正 Python Gateway**，完成 Protocol v1 HMAC 驗證，並要求收到 `server_started`、`server_info_response`、Minecraft `/say` 命令執行回覆與 `server_broadcast`。另以 Python 單元測試驗證 Gateway 協定及模擬 Java Peer。這是**真正的 Fabric Java ↔ TCP Gateway** 驗收，而不是「僅編譯」；仍不等於使用正式 Discord Token 驗證 Webhook 權限、反向貼文或真實 Minecraft 客戶端的顯示效果。僅有外部 Bot 連線後才能對這些邊界做完整端對端驗收。

## Fabric v3 額外強化：官方語言資源與權限／事件防護

### 取得 Mojang 官方語言資源（離線快取）

新增 `tools/fetch_minecraft_languages.py`，透過 Mojang 官方版本資訊與資源索引，按**明確指定的 Minecraft 版本**取得語言檔。工具只接受官方 HTTPS 網域，驗證版本資源索引與語言資源 SHA-1，限制傳輸大小並以原子寫入方式建立快取。下載失敗不會覆寫既有資料。

```bash
python3 -m tools.fetch_minecraft_languages \
  --minecraft-version 1.21.8 \
  --locale zh_tw \
  --directory /path/to/minecraft/config/minecraft-bridge/lang
```

結果放在 `lang/mojang/1.21.8/zh_tw.json`，不覆蓋自訂 `lang/zh_tw.json`。Minecraft Fabric 伺服器會依當前版本載入對應快取。優先順序為：自訂語言檔 → 已安裝 Mod 語言 → 版本相符的 Mojang 官方快取 → 英文備援。沒有對應快取或翻譯鍵時，使用原有後備語言與未翻譯鍵。

**此工具是需由管理員或外部排程啟動的下載命令，不會於 Minecraft 主 Tick 自動連網。** 未驗證的 Java 自動連網更新與所謂「讀取已啟用資料包 Client Resource」不計入功能完成，後者仍需對應伺服器資源管理器及實機驗證。

### 公開指令及 /tellraw 安全性

- 公開 `/say`、`/me` 由 Fabric API 的 `COMMAND_MESSAGE`／`ALLOW_COMMAND_MESSAGE` 廣播專用事件觀察。依官方 Fabric API 定義，這些事件只在廣播給全體玩家時觸發，收件者限定的 `/msg` 不會觸發；避免使用不穩定的匿名 lambda Mixin。
- `/tellraw @a` 只在全部收件者解析後內容一致、且收件人數不超過 64 時才向 Discord 鏡像，避免選擇器／NBT／計分板內容因收件者不同而被誤轉送。原版 Minecraft 命令仍正常執行。
- `overwrite_native_messages=true` 會將 **玩家原生聊天** 與特定公開 `/say` 廣播轉成系統訊息，會改變 Minecraft 簽章／檢舉語意，**預設仍為 false**；沒有聲稱覆寫所有私訊或所有模組自行註冊的命令。

### 模板欄位擴充

Discord 端的事件 `presentation` 模板除 `{player}`、`{server}`、`{message}` 等欄位外，現在也接受 `{description}`、`{advancement_type}`、`{minecraft_uuid}`、`{minecraft_version}`、`{motd}`、`{online_players}`、`{max_players}`。只能使用列出的**純變數名稱**，不接受 Python 物件屬性、索引、格式指定或任意程式碼。

### 整合測試／故障注入

CI Fabric 分支採用實際 `bot.mod.dmcc.gateway.server.Gateway`，與真實 Fabric 專用伺服器進行 HMAC 交換、`server_started`、伺服器資訊、公開 `/say` 執行與 `server_broadcast` 回傳；不再只靠模擬 Gateway。另有 Python 250 則聊天事件突發測試、重複伺服器 ID 拒絕、斷線重連與未完成 Request 取消回歸測試。

**仍需外部設備／服務才能驗證**：真正 Discord API Bot/Webhook 權限與速率限制、真實 Minecraft 客戶端的簽章／Hover／點擊顯示、長時間大流量壓力及跨主機環境。GitHub Actions 通過不能等同完成正式服務端到端驗收。


## Fabric DMCC v3 開發預覽：新功能入口

完整說明與範例請參閱 [DMCC-FABRIC-V3-PREVIEW.md](DMCC-FABRIC-V3-PREVIEW.md) 和 [dmcc-v3-preview.json](examples/dmcc-v3-preview.json)。

Discord 只註冊一個 DMCC Slash 指令 `/dmcc`。送出後即可從操作選單選「伺服器狀態」、「控制台」、「重新載入」或「白名單」。有伺服器選單時，生存服優先列出。狀態卡顯示在線玩家、延遲、Carpet 假人、TPS、MSPT 與 JVM 堆積記憶體，並可重新整理。

若舊版曾在測試群組單獨註冊 `/dmcc`，使用測試 Bot 的 `DMCC_TEST_BOT_TOKEN` 執行 `python tools/cleanup_legacy_dmcc_commands.py --guild <測試群組ID>`。這會移除指定群組裡由該 Bot 註冊的舊 `/dmcc` Slash 群組。新版全域指令由 Bot 正常啟動時同步。

聊天與日誌可以共用同一個頻道。Bot 和 Webhook 發送的內容不會送回 Minecraft；共用頻道的真人訊息視為聊天，控制台操作請從 `/dmcc` 選單進入。Fabric 1.21.8 在世界存檔後會盡力補送剩餘日誌，單次關服補送最多讀取 16 KiB。

在 `permissions.management` 列出可管理的 Discord 成員 ID 與身分組 ID。以下範例給個別成員全域管理權限，並讓指定身分組只管理生存服。請換成實際 ID。

```json
{
  "permissions": {
    "management": {
      "users": ["111111111111111111"],
      "servers": {"survival": {"roles": ["222222222222222222"]}}
    }
  }
}
```

控制台和白名單需要目標服的管理權限。控制台可執行該服的完整控制台指令。重新載入需要全域管理權限。使用代理白名單時依代理伺服器的權限判斷。Bot 擁有者具備完整管理權限。

省略 `permissions.management` 的舊設定仍接受原有的等級 4 成員與角色。低等級的舊授權不會轉成完整控制台權限。

需要 Discord 帳號綁定入口（包括 Minecraft 登入閘門）時，設定 `account_linking.discord_commands: true` 以在 `/dmcc` 選單顯示帳號操作。私訊選項隨 `private_messages.enabled` 啟用，預設關閉。


初版延伸：原生 `/msg`、`/tell`、`/w` 單人私訊透過雙方 Discord 同意才允許跨平台發送，純 `@a` 作為公開 source_msg；支援來源訊息模板、Requester-only Discord 操作面板、外部安全 Link Button、Minecraft Font Glyph Aliases、Hover Spoiler 及反應移除同步。參閱 [Fabric v3 功能說明](DMCC-FABRIC-V3-PREVIEW.md)。

### Minecraft Bridge `/dmcc reload` (OP 4)

`/dmcc reload` re-reads **all** supported values in `config/minecraft-bridge.properties`.
Malformed configuration is rejected without tearing down the previous
connection. Changes to the Gateway address, port, authentication, timeouts,
`server_id`, or `bridge_kind` start an authenticated reconnect on the background
Bridge worker. Display, language, link policy, and OP-sync options are applied
without reconnecting. In-flight requests from the old peer are discarded on
reconnect. The target Gateway must already trust the new ID/secret; a syntactically
valid but wrong secret cannot be authenticated and will continue to retry.

The NeoForge 1.21.8 backend also supports `/dmcc reload` (OP 4) for its
supported properties; `require_linking=true` remains explicitly unsupported.

`/dmcc refresh` remains a Fabric display/language-only update (OP 3).
`$dmcc reload` in Discord restarts the **Bot module**, which is separate.
If the mod JAR itself was replaced, a Minecraft server restart is still needed.

### Minecraft 原生管理與狀態指令

Fabric 和 NeoForge 現提供 `/dmcc help`、`/dmcc info`、`/dmcc stats <type> <stat>`、
`/dmcc update` 與 `/dmcc reload`。其中完整設定重載要求 Minecraft OP 等級 4；
Fabric 的 `/dmcc refresh` 要求等級 3，且只重新載入顯示與語言。

玩家統計在背景工作執行，最多掃描 2,048 個檔案、顯示前 10 筆。更新查詢使用固定
GitHub API 端點，含連線逾時及 16 KiB 回應限制。上述指令不授予遠端 Console 權限。

NeoForge 仍不具備 Fabric 的預登入帳號驗證、所有私訊 Mixins 或完全相同的原生簽章聊天語意。
不能僅因指令名稱相同就宣稱本專案與原版 DMCC v3 具有完整行為等效性。
