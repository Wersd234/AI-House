# 🏠 显卡单间（VRAM Suite）— AI 少女拟态 Discord Bot

一间**宿主为三位少女买下的小合租别墅**。千问大小姐（Qwen）、小鲸鱼（DeepSeek）与小狐狸（GLM）轮流值班，谁被载入显存，谁就出来见客。宿主在后台切换模型，Bot 自动嗅探变身，用户没有切换权。

基于 **Project Amadeus** 的分层框架改造（config / llm_api / prompts / commands / utils 架构一脉相承）。

> 📋 **上线前必读**：完整的「已完成功能 + 缺口清单 + 上线计划」见 **[GAP.md](./GAP.md)**。

---

## ✨ 功能一览

| 模块 | 功能 |
|---|---|
| 🎭 **三角色拟态** | 千问大小姐（Qwen） / 小鲸鱼（DeepSeek） / 小狐狸（GLM），按当前载入模型自动切换 |
| 📡 **心跳嗅探器** | 每 10 秒探测 `GET /v1/models`，识别当前运行的 Model ID |
| 🔁 **状态机** | 活跃角色状态机（QWEN / DEEPSEEK / GLM / ALL_SLEEP），含交接班历史 |
| 🎨 **Webhook 拟态** | 发言通过频道 Webhook 伪造对应角色的名字 + 头像（规避改名限流） |
| 🏠 **状态看板** | `/whoishome` / `/inspect` 查看当前谁在别墅里 |
| 🔌 **断电休眠** | 本地服务未启动时，Bot 以"别墅打烊"文案拒答 |
| 🎚 **单卡串行调度** | 所有本地 LLM 调用经 `VRAM Scheduler`：聊天最高优先级，后台任务最低，严禁并发 |
| ⏳ **消息防抖聚合** | `BUFFER_DEBOUNCE_SEC` 内合并连发消息；整批受 `MAX_WAIT` 与 `MAX_MESSAGES` 双上限约束 |
| 🚦 **两级门控** | `@Bot` / 回复 Webhook / 喊角色名 / 专属雷点必推理；普通闲聊受冷却 + 概率 + 空闲退避控制 |
| 🧯 **LOADING 缓存** | 切换模型时强触发消息暂存最多 30 秒，新模型就绪后由新当值少女接茬 |
| 💬 **原生交互平替** | `quote_msg_id` 拼装 Discord 引用块；Bot 本体贴角色专属 Reaction；气泡间模拟打字延迟 |
| ⌨️ **手滑错字** | 小鲸鱼 / 小狐狸低概率相邻字互换；千问强制 0 错字 |
| ⚡ **交接班公告** | 检测到模型切换时，以新角色身份在指定频道发交接动态 |
| 🧠 **异步 SQLite 记忆层** | 公共基座（频道流 / 公开档案 / 黑话词典）+ 三角色私有记忆/表达沙盒；启动时自动迁移旧 `data/memory.json` |
| 🌙 **闲时“做梦”** | 频道静默超过 `IDLE_DREAM_SEC` 后，当前当值少女以最低优先级整理自己的记忆、群友公开印象与黑话词条；后台调用可被实时聊天抢占让位 |
| 🗣 **黑话词典** | `candidate → jargon / rejected` 阶段判定，公共共享、按角色隔离记忆 |
| 🖼 **表情包偷图仓库** | 公共偷图池 + 角色专属池；MD5/感知哈希去重；图片入 `pending_tag`，仅在视觉模型空闲时补标 `ready`；发送带冷却防复读 |
| 🗓️ **别墅统一日程** | 每日 0 点/首次在线时低优先级生成 24 小时三人日程，失败回退静态预设；聊天注入当前时段，Presence 跟随当值少女当前日程 |
| 🤖 **llama-swap 空载自动唤醒** | `/running` 显存空载时以冷却 + 失败熔断保护自动拉起默认 Qwen；`/running` 不可达则直接 `ALL_SLEEP`，不触发唤醒 |
| 🔒 **房东锁门控制** | `/dormant` 暂停自动唤醒并进入 `ALL_SLEEP`；`/wakeup` 解除锁门并在空载时拉起默认 Qwen |
| 🏠 **Slash 看板** | `/whoishome` 展示三人当前日程、视觉开关与推理状态；新增 `/jargon`、`/sticker_vault`、`/memory_peek` |
| 🧩 **动态角色档案** | 三人完整档案放在 `properties/<角色>/prompt.txt + persona.json`，运行期动态读取 |
| 🛡️ **Prompt 防工具幻觉** | 旧 QQ function 名自动映射为 Discord 结构化 JSON；未接通的 `web_search` / `web_fetch` 条目自动屏蔽 |
| ⏰ **日程驱动签名** | Presence 跟随当前当值少女当前时段日程；每 `PRESENCE_REFRESH_SEC` 刷新 |

---

## 🚀 快速启动

### 1. 配置 .env

```bash
cp .env.example .env
```

至少填：

```env
# Discord
DISCORD_BOT_TOKEN=你的Discord机器人Token

# LLM 后端（OpenAI 兼容，vLLM / Ollama / SGLang / LMDeploy）
LLM_BASE_URL=http://127.0.0.1:8000/v1
LLM_API_KEY=123
```

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

### 3. 启动

```bash
python3 src/main.py
```

看到 `✅ VRS 'xxx' Online | 当前当值: ...` 即成功。

---

## 🎭 世界观与角色

| 角色 | 活跃触发条件 | 角色定位 | 典型行为 |
|---|---|---|---|
| **千问大小姐**（Qwen） | 探测到模型 ID 含 `qwen` | 屈尊下凡的国风千金，执折扇、傲娇体面爱挑剔 | 在别墅花园享用下午茶、书房读书，嘴上嫌弃但真遇事会兜底 |
| **小鲸鱼**（DeepSeek） | 探测到模型 ID 含 `deepseek` | 嘴硬傲娇的鲸鱼娘群友，去 AI 味、短句吐槽 | 泡在别墅泳池里当群友，雷点是被人叫"大肥鱼"（但她自己不这么自称） |
| **小狐狸**（GLM） | 探测到模型 ID 含 `glm` | 黑白阔耳狐娘，五道口学院派技术宅兼精明小管家 | 抱着黑皮书、拉蕾丝眼罩装神秘；熬夜改脚本、跑评测、抢外卖 |
| **全员休眠** | 无推理服务在线 | 别墅打烊 | 展示"别墅打烊，少女们都回房睡了" |

**绝对规则**：严禁用户切换角色。谁在别墅里醒着，谁就出来见客。

---

## 📡 模型嗅探（Model Sniffer）

`src/sniffer.py` 后台常驻轮询（默认每 10 秒）：

- 探测 `GET http://127.0.0.1:8000/v1/models`
- 模型 ID 含 `qwen` → **千问当值**
- 模型 ID 含 `deepseek` → **小鲸鱼当值**
- 模型 ID 含 `glm` / `chatglm` → **小狐狸当值**
- 连接拒绝 / 超时 → **全员断电休眠**（别墅打烊）

状态变化触发：更新 Discord Presence + 可选交接班公告。

---

## 🎨 Webhook 身份拟态

`src/webhook.py` 为每个 (guild, 角色) 惰性创建/缓存一个频道 Webhook：

- **千问**：发送名 + 高雅傲娇持扇少女立绘
- **小鲸鱼**：发送名 + 蓝白配色、蓝长发、鲸鱼尾的蒙眼鲸鱼娘立绘
- **小狐狸**：发送名 + 黑框眼镜、冰美式与测试机的技术宅立绘

规避 Discord 改名/改头像的严重 API 频率限制。

---

## 🏠 指令

| 指令 | 说明 |
|---|---|
| 💬 `@Bot` | 聊天（必定回复当值少女） |
| 🏠 `/whoishome` | 查看当值少女、视觉开关、推理状态与三人当前日程（Rich Embed） |
| 🔍 `/inspect` | 视察合租别墅（同 /whoishome） |
| 🗣 `/jargon [关键词]` | 查看公共黑话词典，可按关键词筛选 |
| 🖼 `/sticker_vault` | 查看公共池、角色专属池与 `pending_tag` 积压 |
| 🔎 `/memory_peek` | 查看自己的公开档案与**当前当值少女**的私有印象 |
| 🔒 `/dormant` | 房东锁门：暂停自动唤醒并立即进入 `ALL_SLEEP`（房东/管理员） |
| 🔓 `/wakeup` | 解除锁门：恢复自动唤醒；空载时立即拉起默认 Qwen（房东/管理员） |
| 📡 `/setchannel` | 设置交接班公告频道（管理员） |
| 🌐 `/lang` | 设置服务器回复语言 zh/en（管理员） |
| ❓ `/help` | 指令列表 |

---

## 📁 项目结构

```
AI合租房/
├── src/
│   ├── main.py          # Discord 客户端入口 + 嗅探循环 + 状态机 + Webhook 发送
│   ├── config.py        # 全部配置常量
│   ├── sniffer.py       # 心跳嗅探器（GET /v1/models）
│   ├── state.py         # 活跃角色状态机 + 交接班历史
│   ├── llm_api.py       # LLM 接口（OpenAI 兼容）
│   ├── vram_scheduler.py# 单卡优先级推理调度器
│   ├── debounce.py      # 消息防抖聚合 + LOADING 缓存
│   ├── heart_flow.py    # 两级门控 / 结构化清洗 / 错字注入
│   ├── db.py            # 异步 SQLite（公共基座 + 角色沙盒 + 表情包元数据）
│   ├── dreaming.py      # 闲时“做梦”批处理（后台优先级 + 可抢占）
│   ├── sticker_vault.py # 表情包双池 / pending_tag / 视觉补标 / 冷却
│   ├── schedule.py      # 24 小时别墅日程 / 静态回退 / Presence 与聊天注入
│   ├── personas.py      # properties 动态加载 / QQ 工具名清洗 / Discord 协议注入
│   ├── llama_swap.py    # llama-swap /running 适配 / 空载自动唤醒 / 失败熔断
│   ├── prompts.py       # 角色卡装配器
│   ├── webhook.py       # Webhook 身份拟态引擎
│   ├── commands.py      # 斜杠指令看板（/whoishome /jargon /sticker_vault /memory_peek 等）
│   └── utils.py         # JSON 持久化 + 启动检查
├── properties/
│   ├── qwen/
│   │   ├── prompt.txt   # 千问大小姐完整档案
│   │   └── persona.json
│   ├── xiaojingyu/
│   │   ├── prompt.txt   # 小鲸鱼完整档案
│   │   └── persona.json
│   ├── glm/
│   │   ├── prompt.txt   # GLM 黑白阔耳狐完整档案
│   │   └── persona.json
│   └── system_prompts/  # 英文 legacy 回退卡
├── resource/            # 立绘占位
├── data/                # 运行时数据（state/webhooks/vrsuite.db/stickers）
├── requirements.txt
├── .env.example
└── README.md
```

---

## 🔧 占位参数

角色名、头像 URL、静态 Presence 回退文案与静态日程预设集中在：

- `.env`（见 `.env.example` 的 `WEBHOOK_*`、`PRESENCE_*`、`SCHEDULE_*`、`SLEEP_REPLY`、`LOADING_REPLY`）
- `src/config.py` 的 `WEBHOOK_IDENTITY`、`PRESENCE_BY_CHARACTER`、`STATIC_VILLA_SCHEDULE_SLOTS`
- `properties/qwen/`、`properties/xiaojingyu/`、`properties/glm/` 的 `prompt.txt` 与 `persona.json`
- `/whoishome`、`/jargon`、`/sticker_vault`、`/memory_peek` 均只读当前状态，不提供角色切换入口

部署前替换占位值即可。

---

## 🐳 Docker（Portainer 部署）

### 本机快速启动

```bash
docker compose up -d --build
```

容器内通过 `host.docker.internal` 访问宿主机的 LLM（`LLM_BASE_URL` 默认 `http://host.docker.internal:8000/v1`）。

### Portainer 直接从 GitHub 部署

仓库：`https://github.com/Wersd234/AI-House.git`（分支 `main`，`docker-compose.yml` 在仓库根目录）。

1. **Portainer** → **Stacks** → **Add stack**
2. **Repository** 选项卡：
   - Repository URL：`https://github.com/Wersd234/AI-House.git`
   - Repository Reference：`refs/heads/main`
   - Compose Path：`docker-compose.yml`
3. **Build** 勾选（Portainer 会 clone 并 `docker compose up -d --build`）。本 compose **不声明 `image:`**，因此不会尝试从 Docker Hub 拉取本地镜像名 `vrsuite`；更新时勾选 **Rebuild the image** 即可。
4. 在 **Environment variables** 面板填写配置（必填 `DISCORD_BOT_TOKEN`）：

   | 变量 | 说明 | 默认 |
   |------|------|------|
   | `DISCORD_BOT_TOKEN` | **必填**，Bot Token | — |
   | `LLM_BASE_URL` | 宿主机 LLM 端点 | `http://host.docker.internal:8000/v1` |
   | `LLM_API_KEY` | LLM API Key | `123` |
    | `WEBHOOK_NAME_QWEN` / `WEBHOOK_AVATAR_QWEN` | 千问显示名/头像 | 占位 |
    | `WEBHOOK_NAME_DEEPSEEK` / `WEBHOOK_AVATAR_DEEPSEEK` | 小鲸鱼显示名/头像 | 内置图标 |
    | `WEBHOOK_NAME_GLM` / `WEBHOOK_AVATAR_GLM` | 小狐狸显示名/头像 | 内置图标 |
    | `BUFFER_DEBOUNCE_SEC` / `BUFFER_MAX_WAIT_SEC` | 消息防抖窗口 / 整批上限 | `2.0` / `8.0` |
    | `SCHEDULE_CHECK_INTERVAL_SEC` / `SCHEDULE_RETRY_SEC` | 日程检查间隔 / 生成失败重试间隔 | `60` / `300` |
    | `SCHEDULE_LANG` | 日程生成语言 | `zh` |
    | `PRESENCE_MAX_CHARS` | Presence 签名最大长度 | `24` |
    | `VISION_GLM` | GLM 视觉能力开关 | `false` |
    | `IDLE_DREAM_SEC` | 频道静默多久后触发闲时做梦 | `600` |
    | `STEAL_STICKER_ENABLED` | 自动偷图入公共池 | `true` |
    | `STICKER_COOLDOWN_SEC` | 同一表情包发送冷却 | `600` |
    | `AUTO_WAKEUP_QWEN` | llama-swap 空载时自动拉起默认 Qwen | `true` |
    | `DEFAULT_WAKEUP_MODEL` | 默认唤醒模型；留空自动从 `/v1/models` 发现 | 留空 |
    | `WAKEUP_COOLDOWN_SEC` / `WAKEUP_MAX_FAILURES` | 唤醒冷却 / 失败熔断 | `60` / `3` |
    | `HOST_USER_IDS` | `/dormant` / `/wakeup` 房东权限；留空仅管理员 | 留空 |

5. **Deploy the stack**。运行时数据（`state.json`、webhook 缓存、`vrsuite.db`、`stickers/`）持久化在命名卷 `vrsuite_data`。

> 💡 所有占位参数可在 Portainer 环境变量里覆盖，无需改代码。
