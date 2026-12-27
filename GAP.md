# 「显卡单间」AI 少女拟态 Discord Bot — 缺口清单与上线计划

> 本文档盘点当前代码库**已完成的功能**与**上线前仍需补齐的缺口**，并给出分档优先级与落地建议。
>
> 世界观基准：宿主为三位少女**买下的小合租别墅**（千问大小姐 / 小鲸鱼 / 小狐狸轮流值班，谁被载入显存谁出来见客）。

---

## 一、已完成功能一览

| 模块 | 状态 | 说明 |
|------|------|------|
| 🎭 **三角色拟态** | ✅ 完成 | 千问大小姐（Qwen）/ 小鲸鱼（DeepSeek）/ 小狐狸（GLM），角色卡驱动，自动切换 |
| 📡 **模型嗅探器** | ✅ 完成 | 每 10s 探测 `GET /v1/models`；单次失败=加载中，连续 3 次才休眠 |
| 🔁 **状态机** | ✅ 完成 | QWEN / DEEPSEEK / GLM / ALL_SLEEP，原子持久化，交接班历史（最近 50 条） |
| 🎚 **单卡串行调度** | ✅ Phase 1 | 统一 `VRAM Scheduler`：聊天最高优先级，后台最低，同一时刻仅 1 个本地推理 |
| ⏳ **消息防抖与两级门控** | ✅ Phase 1 | `DebounceBuffer` 合并连发；`@`/回复/呼名/雷点必推理；普通闲聊冷却 + 概率 + 空闲退避 |
| 🧯 **LOADING 缓存** | ✅ Phase 1 | 切换期间强触发消息缓存最多 30s，模型就绪后由新当值少女接茬 |
| 💬 **引用块 / Reaction / 错字节奏** | ✅ Phase 1 | `quote_msg_id` 拼引用块；本体账号贴角色 Reaction；气泡间打字延迟；千问 0 错字 |
| 🗄️ **异步 SQLite 记忆层** | ✅ Phase 2 | `data/vrsuite.db`；公共频道流/公开档案/黑话词典 + `persona_memories`/`persona_expressions` 三角色隔离；旧 `memory.json` 启动自动迁移 |
| 🌙 **闲时做梦** | ✅ Phase 2 | 频道静默超过 `IDLE_DREAM_SEC` 才整理；BACKGROUND + preemptible，实时聊天可抢占让位 |
| 🗣 **黑话学习** | ✅ Phase 2 | `candidate → jargon/rejected` 阶段判定，公共共享 |
| 🖼️ **表情包偷图仓库** | ✅ Phase 2 | 公共/角色双池；MD5 + 感知哈希去重；`pending_tag`；视觉模型闲时补标；发送冷却 |
| 🗓️ **别墅统一日程** | ✅ Phase 3 | 每日首次在线/凌晨 0 点生成 24 小时三人日程并写入 SQLite；失败回退静态预设 |
| 🏠 **Slash 看板** | ✅ Phase 3 | `/whoishome` 展示三人当前日程/视觉/推理状态；新增 `/jargon`、`/sticker_vault`、`/memory_peek` |
| 🧩 **三份角色档案** | ✅ Phase 4 | `properties/qwen/`、`properties/xiaojingyu/`、`properties/glm/` 各含 `prompt.txt` + `persona.json`，动态加载 |
| 🛡️ **Prompt 防工具幻觉** | ✅ Phase 4 | `src/personas.py` 把旧 QQ function 名映射为 Discord JSON 协议；未接通的 web_search/web_fetch 条目自动屏蔽 |
| 🦊 **GLM 狐娘形象与 Reaction** | ✅ Phase 4 | 黑白阔耳狐/蕾丝眼罩/黑皮书角色卡；拍一拍 Reaction `🦊`/`☕` |
| 🤖 **llama-swap 空载自动唤醒** | ✅ Phase 5 | `/running` 空载时自动拉起默认 Qwen；冷却 + 连续失败 3 次熔断；`current` 等别名不作为唤醒模型 |
| 🔒 **房东锁门控制** | ✅ Phase 5 | `/dormant` 暂停自动唤醒并进入 `ALL_SLEEP`；`/wakeup` 解除锁门并按需拉起默认 Qwen；`HOST_USER_IDS`/管理员权限校验 |
| 🎨 **Webhook 身份拟态** | ✅ 完成 | 每 (guild, 角色) 惰性创建/缓存 Webhook，规避改名/头像限流；头像字节下载 + 1MB 上限 + 降级 |
| ⚡ **日程驱动 Presence** | ✅ Phase 3 | 签名直接取自当前当值少女当前时段日程；静态文案仅作回退 |
| ⏰ **Presence 定时刷新** | ✅ 完成 | 每 `PRESENCE_REFRESH_SEC` 重新读取日程刷新签名；日程日期变化时同步更新 |
| 🏠 **指令** | ✅ Phase 5 | `/whoishome`、`/inspect`、`/jargon`、`/sticker_vault`、`/memory_peek`、`/dormant`、`/wakeup`、`/help`、`/setchannel`、`/lang` |
| 📢 **交接班公告** | ✅ 完成 | 模型切换时以新角色身份（webhook）发广播频道；全员休眠发断电公告 |
| ⚠️ **异常兜底** | ✅ 完成 | 休眠拒答、加载提示、OOM 场景（别墅世界观文案） |
| 🐳 **Docker / Portainer** | ✅ 完成 | Dockerfile、.dockerignore、docker-compose（`${VAR}` 替换适配 Portainer UI）、命名卷持久化 |
| 🧪 **测试** | ✅ 完成 | 历史冒烟 + Phase 1~5 单元测试全通过 |
| 📄 **世界观统一** | ✅ 完成 | 设计文档、README、源码、占位文案、角色卡（中英 4 份）全部统一为合租别墅 |

---

## 二、缺口清单（按优先级分档）

### 🔴 第一档：上线前必须补（否则跑不起来 / 体验残缺）

#### 1. `.env` 实参

- **现状**：✅ 已在 Portainer 填入 `DISCORD_BOT_TOKEN`、`LLM_BASE_URL=http://192.168.0.58:1234/v1`（局域网 Ollama，容器可达）、`LLM_API_KEY=123`。
- **已修复**：compose 的 `${VAR:-}` 会把未填项注入**空字符串**——旧代码 `os.getenv(key, default)` 拿到空串会**丢失默认值**（webhook 名变空导致 Discord 拒建）。现已新增 `config._env()` 空串安全读取，留空一律回退内置默认（名字默认「千问大小姐」「小鲸鱼」）。
- **仍待填**：三个角色立绘 URL（`WEBHOOK_AVATAR_*`，留空则用 Discord 默认头像；GLM 默认已内置 `resource/glm.png`）。
- **注**：Portainer 里现存的 `LLM_MODEL_NAME` / `TAVILY_API_KEY` / `PTV_DEVELOPER_ID` / `PTV_API_KEY` 是其他项目遗留，**本项目不使用**，可删除。

#### 2. 角色头像立绘 ✅ 已内置占位图标

- **曾现状**：`resource/` 为空，且代码只支持 URL 头像；`.gitignore` 还会忽略图片导致仓库/镜像里没有。
- **现已修复**：
  - `resource/qwen.png`（折扇图标）与 `resource/deepseek.png`（鲸鱼图标）已生成并**随仓库提交、随 Docker 镜像打包**（`tests/gen_avatars.py` 可重新生成）
  - `webhook.py` 头像加载支持 **http(s) URL 或本地路径**（相对项目根，1MB 上限）
  - 默认 `WEBHOOK_AVATAR_*=resource/*.png`，开箱即用
- **升级路径**：把真立绘 URL 填进 `WEBHOOK_AVATAR_*`，或直接覆盖 `resource/*.png` 两个文件（`.gitignore` 对应行已放开）。

#### 3. 广播频道 / 语言设置无指令入口 ✅ 已修复

- **曾现状**：`save_broadcast_channel` / `save_server_language` 只存在于 `utils.py`，无指令调用。
- **现已新增**：
  - `/setchannel <频道>` — 设置交接班/断电公告的广播频道（仅管理员）
  - `/lang zh|en` — 设置服务器语言（仅管理员，下拉选项）
  - `/help` 已同步列出

#### 4. 记忆功能是"半成品" ✅ 已修复

- **曾现状**：`summarize_memory()` 定义完好，但 main.py 从未调用，也无长期记忆文件。
- **Phase 1 曾接入**：`data/memory.json` + `MEMORY_EVERY_N_MESSAGES` 后台摘要。
- **Phase 2 已升级**：
  - 异步 SQLite `data/vrsuite.db`（Docker 卷持久化）；旧 `memory.json` 启动自动迁移
  - 公共频道流 / `user_profiles` / `jargon_dict` + 按 `qwen/deepseek/glm` 隔离的 `persona_memories` / `persona_expressions`
  - 实时聊天不再触发摘要 LLM；频道静默超过 `IDLE_DREAM_SEC` 后由闲时“做梦”以 BACKGROUND + preemptible 调度整理
  - 回复前注入当前角色私有记忆 + 群友公开档案 + 公共黑话，避免串戏

---

### 🟡 第二档：建议补（提升体验 / 完整度）

#### 9. QQ→Discord 迁移方案落地清单 ✅ 已全部实现（2026-11-17）

> 落地补充：reaction 通过 JSON 新增可选 `"reaction"` 字段回传（引擎清洗后 `add_reaction`）；
> 表情名录/表情包库存自动注入 system prompt；偷图自动存数据卷 `data/stickers/`。

**✅ 已实现（无需再动）**

| 迁移文档条目 | 本项目现状 |
|---|---|
| send_message 数组分条 + 限流 | `_split_bubbles`（≤4 条）+ 每条间 0.8~1.5s 随机延迟，天然低于 5条/5s |
| 发送前 sendTyping | `async with message.channel.typing()` 已在生成前触发 |
| 上下文按 channel_id/Thread 隔离 | 历史与记忆批次都以 `channel_id` 为键，Thread 自带独立 id，公告区不会串进水区 |
| Markdown 禁长列表/标题 | 三张卡黑名单已禁；Discord 会渲染所以禁得对 |
| 删掉「合并转发看不了」免责条款 | 我们的卡从未写入该条款 |
| MESSAGE CONTENT INTENT | README 部署清单已列为必开项 |

**✅ 已改造（9.1~9.8，本次完成）**

| # | 项目 | 改动点 |
|---|---|---|
| 9.1 | **`<@id>` / `<:emoji:id>` 预处理**（文档坑3） | 喂 LLM 前把 `<@!?(\d+)>` 替换为 `displayName > globalName > username`，`<a?:name:id>` 替换为 `:name:` 文本；否则模型会念数字 ID。新增 `utils.prettify_mentions()` |
| 9.2 | ~~静默引用回复~~ ⚠️ 已降级 | **实测结论**：Discord incoming webhook 原生不支持回复/引用（discord.py 2.7.1 `Webhook.send` 无 `reference`；discord-api-docs#3282 自 2020 未实现）。已改为：webhook 气泡直接落在唤醒消息下方（观感即接话），`allowed_mentions` 全程静音防误 @；native quote 仅在 webhook 不可用的 bot 兜底路径生效。彻底实现需等 Discord 开放或改用 button-interaction 方案 |
| 9.3 | **Reaction 回应（拍一拍替代）** | 扩展 LLM 输出 JSON 为 `{"emotion","reply","reaction"}`（reaction 可选，单个 emoji）；引擎 `message.add_reaction()` 贴上。Prompt 卡同步加"敷衍/附和无语时贴一个表情，别刷一排"条款 |
| 9.4 | **SERVER MEMBERS INTENT** | 9.1 解析别人昵称需要成员数据；Developer Portal 开启 + intents.members=True（README 清单补一行） |
| 9.5 | **分条上限 4→3**（文档建议 2~3 条） | `_split_bubbles(max_bubbles=3)`，一行改动 |
| 9.6 | **requirements 升 `discord.py>=2.4`** | message_snapshots（9.7）需要 2.4+ |
| 9.7 | **转发消息 message_snapshots**（映射表第7行） | `on_message` 读 `message.message_snapshots`，拼 `[转发·来自xx]\n正文` 注入 user_text；快照里的图片同时进视觉管线 |
| 9.8 | **Discord 特色 Markdown 放行**（文档坑4） | 卡黑名单微调：允许 `||剧透||`、`-# 小字吐槽` 偶尔用（zh/en 四张卡各一句） |

**✅ 已新做（9.9~9.11，本次完成；9.11 为 MVP：自动偷图+名录+[sticker:tag] 发图）**

| # | 项目 | 说明 |
|---|---|---|
| 9.9 | **媒体源扩面**（映射表 get_message_images 行） | 现在只读 `attachments`。补：① `embeds` 里的图片/`image.url`（Tenor/Giphy 动图常走这条）；② 文本内 `<a?:name:id>` → `https://cdn.discordapp.com/emojis/{id}.png` 进视觉管线；③ `message.stickers`——**只取 `format_type` 为 PNG/GIF 的**（`sticker.url` 自带 png 预览，Lottie/JSON 动画过滤掉不喂视觉模型） |
| 9.10 | **服务器自定义 Emoji 名录注入** | 每 guild 缓存 `name→<:name:id>` 名录（前 N 个）注入 system prompt，模型才会用本服表情回话（Bot 在自己所在服务器发的消息可随意使用任何服务器 emoji，无需 Nitro） |
| 9.11 | **表情包体系（send_sticker/list/collect 的 DC 平替）** | Phase 2 已升级为 SQLite `stickers` + `data/stickers/` 文件仓；公共偷图池/角色专属池、MD5+感知哈希去重、`pending_tag` 延迟视觉补标、`[sticker:tag]` Webhook 附件发送与发送冷却 |

#### 10. VRAM 占用显示是假数据

- **现状**：`/whoishome` 不再展示伪造的 VRAM 百分比，改为真实推理状态（在线/LOADING/ALL_SLEEP）；真实显存占用仍未接入。
- **建议**：接 `nvidia-smi` 或推理端点返回真实显存占用（可选增强）。

#### 6. 会话历史不持久化

- **现状**：✅ 已持久化到 `data/history.json`（`HISTORY_MAXLEN` 可配）。

#### 7. 交接班公告限频策略

- **现状**：设计文档附录提到"触发条件与限频策略"未细化；现有 `_handover_announced` 只做同变化去重，无全局冷却。
- **建议**：广播频道交接公告加冷却时间，防刷屏。

#### 8. `/whoishome` 未在线少女动向

- **现状**：✅ Phase 3 改为读取当日 `villa_schedule` 的三人当前时段动向；模型离线时回退静态日程。

---

### 🟢 第三档：锦上添花（后续再说）

- **被动感知 / 主动发言**（Amadeus 的 ChannelMind）：✅ **对话热度窗口**（`FOLLOWUP_WINDOW_SEC=180`，回过话的频道 3 分钟免 @）+ ✅ **自由插话**（mini-ChannelMind：未点名闲聊按 `INTERJECT_CHANCE` 概率过目，**她自己决定**开不开口，可只贴表情；`INTERJECT_COOLDOWN_SEC` 防刷屏）。注意力打分/冷场主动发言仍未做。
- ✅ **主人识别**（`OWNER_USER_ID`，唯一）：主人说话免 @ 必回；每次 prompt 注入分角色关系注记（千问更客气仍端架子 / 小鲸鱼摆烂减半、只准叫这一个人"主人"）。
- **多频道自由会话**：`on_message` 只在被点名时回复，非点名消息全忽略。
- **交接班全局冷却**：跨 guild 的全局限频。
- **Phase 3 剩余可选项**：真实 VRAM 指标；向量检索/语义表情匹配；`/jargon` 与 `/sticker_vault` 的分页按钮；表情包人工审核/拒绝管理；交接班公告全局冷却。

---

## 三、上线前置清单（Checklist）

### A. 本地运行

- [ ] `pip install -r requirements.txt`
- [ ] 复制 `.env.example → .env` 并填写全部实参
- [ ] 准备三个角色立绘并填入 `WEBHOOK_AVATAR_*`
- [ ] 启动本地 LLM（vLLM / Ollama / SGLang / LMDeploy）于 `127.0.0.1:8000`
- [ ] `python3 src/main.py`
- [ ] 看到 `✅ VRS 'xxx' Online` 即成功

### B. Portainer 从 GitHub 部署

- [ ] **Discord Developer Portal → Bot → Privileged Gateway Intents 全部打开**：
      `MESSAGE CONTENT INTENT`（否则收不到正文/转发快照）**与 `SERVER MEMBERS INTENT`**
      （2026-11-17 起必需：解析 `<@id>` 为服务器昵称，缺失会启动报 PrivilegedIntentsRequired）
- [ ] 邀请链接权限含 **Manage Webhooks**（`permissions=536955904`）
- [ ] Portainer → Stacks → Add stack → Repository
- [ ] `https://github.com/Wersd234/AI-House.git`（ref `refs/heads/main`，Compose Path `docker-compose.yml`）
- [ ] 勾选 **Rebuild the image**（更新代码就靠它；**不要勾 Re-pull image**，本地构建镜像会报 pull access denied）
- [ ] Environment variables 填 `DISCORD_BOT_TOKEN`（及可选覆盖占位）
- [ ] Deploy the stack

### C. 建议补齐后再上线

- [x] `/setchannel` + `/lang` 指令（广播/语言可配置）— 已完成
- [x] 分层记忆持久化（`data/vrsuite.db` + 闲时 dreaming）— Phase 2 已完成
- [x] 三份 `properties/` 角色档案 + Prompt 防工具幻觉映射 — Phase 4 已完成
- [ ] 真实 VRAM 占用
- [x] 会话历史持久化（`data/history.json`，重启不丢；`HISTORY_MAXLEN` 可配）— 已完成
- [x] 图片进历史备忘（JSON `desc` 字段：模型一句话记下图里是啥，表情包库名录带描述）— 已完成
- [ ] 交接班限频
- [ ] `web_search` / `web_fetch` 真实工具接入（当前 Prompt 自动屏蔽，可选 Tavily/插件）

---

## 四、涉及文件速查

| 功能 | 文件 |
|------|------|
| 配置 | `src/config.py`、`.env.example` |
| 入口/消息/嗅探/日程/Presence/自动唤醒 | `src/main.py`、`src/schedule.py`、`src/llama_swap.py` |
| 指令看板 | `src/commands.py` |
| 分层记忆 / 黑话 / 表情包 | `src/db.py`、`src/dreaming.py`、`src/sticker_vault.py` |
| Webhook 拟态 | `src/webhook.py` |
| 角色卡 / Prompt 清洗 | `properties/qwen|xiaojingyu|glm/`、`src/personas.py`、`src/prompts.py` |
| 部署 | `Dockerfile`、`.dockerignore`、`docker-compose.yml` |
