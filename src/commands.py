"""
Slash command kanban for the VRAM Suite (显卡单间).

Commands:
  /whoishome   — current on-duty girl + the whole villa schedule snapshot
  /inspect     — alias for /whoishome
  /jargon      — public jargon dictionary (optional keyword filter)
  /sticker_vault — public/persona sticker pools + pending_tag backlog
  /memory_peek — the caller's public profile + current persona's private
                 impression only (offline personas are never read)
  /help        — command reference
  /setchannel  — set the handover-announcement channel (admin)
  /lang        — set the server language zh/en (admin)

There is intentionally NO command that switches the on-duty persona.
"""

from typing import Optional

import discord
from discord import app_commands

from config import (
    AUTO_WAKEUP_QWEN, HOST_USER_IDS, PERSONA_DISPLAY_NAMES,
    PERSONA_KEYS, VISION_CAPABILITY, WAKEUP_COOLDOWN_SEC, logger,
)
from db import database, persona_key
from schedule import schedule_manager
from state import get_character, get_dormant_mode
from utils import now_local, save_broadcast_channel, save_server_language


def _display_name(character: str) -> str:
    persona = persona_key(character)
    if persona:
        return PERSONA_DISPLAY_NAMES.get(persona, character)
    return "全员休眠" if character == "ALL_SLEEP" else character


def _schedule_for(bot):
    return getattr(bot, "_schedule", schedule_manager)


def _runtime_state(bot) -> str:
    fn = getattr(bot, "_runtime_state", None)
    return fn() if callable(fn) else get_character()


def _inference_label(state: str) -> str:
    if state == "ALL_SLEEP":
        return "🔌 断电休眠（别墅打烊）"
    if state == "LOADING":
        return "⏳ 模型加载中（LOADING）"
    persona = persona_key(state)
    if persona:
        return f"🟢 在线（{PERSONA_DISPLAY_NAMES.get(persona, state)}）"
    return f"🟢 在线（{state}）"


def _vision_label(character: str) -> str:
    enabled = bool(VISION_CAPABILITY.get(character, False))
    return "👁 视觉开启（可看图/补标）" if enabled else "🙈 无视觉（禁止编造图片内容）"


def _guild_id(interaction: discord.Interaction) -> str:
    return (
        str(interaction.guild.id) if interaction.guild
        else str(interaction.user.id)
    )


def _is_privileged(interaction: discord.Interaction) -> bool:
    """Host user IDs or server admins may control dormant/wakeup."""
    if HOST_USER_IDS and str(interaction.user.id) in HOST_USER_IDS:
        return True
    permissions = getattr(interaction.user, "guild_permissions", None)
    return bool(permissions and permissions.manage_guild)


async def _build_whoishome_embed(bot) -> discord.Embed:
    """Build the Rich Embed for /whoishome and /inspect."""
    char = get_character()
    state = _runtime_state(bot)
    schedule = await _schedule_for(bot).get_schedule()
    hour = now_local().hour
    snapshot = schedule.snapshot(hour)
    persona = persona_key(char)

    embed = discord.Embed(
        title="🏠 合租别墅 · 视察报告",
        description="谁在别墅里醒着，谁就出来见客；其余少女的动向来自今日日程表。",
        color=discord.Color.purple(),
    )
    current_label = _display_name(char)
    current_activity = snapshot.get(persona, "") if persona else ""
    embed.add_field(
        name="当值少女",
        value=(
            f"**{current_label}**\n"
            f"当前日程：{current_activity or '别墅打烊/暂无日程'}\n"
            f"推理状态：{_inference_label(state)}\n"
            f"视觉模块：{_vision_label(char)}"
        ),
        inline=False,
    )

    schedule_lines = []
    for key in PERSONA_KEYS:
        display = PERSONA_DISPLAY_NAMES.get(key, key)
        duty = (
            "当值" if persona == key and state not in ("ALL_SLEEP", "LOADING")
            else "离线/休息"
        )
        schedule_lines.append(
            f"**{display}**（{duty}）：{snapshot.get(key) or '暂无日程'}"
        )
    embed.add_field(
        name="别墅当前时段日程",
        value="\n".join(schedule_lines),
        inline=False,
    )
    embed.add_field(
        name="日程来源",
        value=(
            f"`{schedule.source}` / {schedule.date} / "
            f"{hour:02d}:00 时段"
        ),
        inline=False,
    )
    dormant = get_dormant_mode()
    embed.add_field(
        name="房东锁门 / 自动唤醒",
        value=(
            f"{'🔒 dormant 锁门休眠' if dormant else '🔓 未锁门'}\n"
            f"自动唤醒 Qwen：{'开启' if AUTO_WAKEUP_QWEN else '关闭'}\n"
            f"唤醒冷却：{WAKEUP_COOLDOWN_SEC}s"
        ),
        inline=False,
    )
    embed.set_footer(text="别墅只有一张床，谁醒着谁当值；严禁指令切换角色。")
    return embed


async def _build_jargon_embed(guild_id: str, keyword: Optional[str]) -> discord.Embed:
    rows = await database.list_jargon(
        guild_id, statuses=("candidate", "jargon"), limit=100
    )
    if keyword:
        lowered = keyword.strip().lower()
        rows = [
            row for row in rows
            if lowered in str(row.get("term", "")).lower()
            or lowered in str(row.get("meaning", "")).lower()
        ]
    embed = discord.Embed(
        title="🗣 群聊黑话词典",
        description="公共词典，三位少女共享释义。",
        color=discord.Color.blurple(),
    )
    if not rows:
        embed.description = "还没有学到符合条件的黑话词条。"
        return embed
    lines = []
    for row in rows[:20]:
        status = "黑话" if row.get("status") == "jargon" else "积累中"
        meaning = (row.get("meaning") or "").strip()
        lines.append(
            f"• **{row.get('term', '')}**（{status}）：{meaning or '释义待补充'}"
        )
    embed.add_field(name="词条", value="\n".join(lines), inline=False)
    if len(rows) > 20:
        embed.set_footer(text="仅展示前 20 条；可用 /jargon <关键词> 精确筛选。")
    return embed


async def _build_sticker_vault_embed(guild_id: str) -> discord.Embed:
    summary = await database.sticker_vault_summary(guild_id)
    public_ready = 0
    public_pending = 0
    persona_ready = {key: 0 for key in PERSONA_KEYS}
    persona_pending = {key: 0 for key in PERSONA_KEYS}
    for row in summary:
        pool = row.get("pool")
        persona = row.get("persona") or ""
        status = row.get("status")
        count = int(row.get("count") or 0)
        if pool == "public":
            if status == "ready":
                public_ready += count
            elif status == "pending_tag":
                public_pending += count
        elif pool == "persona" and persona in persona_ready:
            if status == "ready":
                persona_ready[persona] += count
            elif status == "pending_tag":
                persona_pending[persona] += count

    embed = discord.Embed(
        title="🖼 表情包仓库",
        description="公共偷图池与各角色专属池；`pending_tag` 只在视觉模型闲时补标。",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="公共偷图池",
        value=f"可用 **{public_ready}** 张；待标 **{public_pending}** 张",
        inline=False,
    )
    persona_lines = []
    for key in PERSONA_KEYS:
        display = PERSONA_DISPLAY_NAMES.get(key, key)
        persona_lines.append(
            f"**{display}**：可用 {persona_ready[key]} 张；待标 {persona_pending[key]} 张"
        )
    embed.add_field(
        name="角色专属池",
        value="\n".join(persona_lines),
        inline=False,
    )
    total_pending = public_pending + sum(persona_pending.values())
    embed.add_field(
        name="积压待标队列",
        value=f"`pending_tag` 合计 **{total_pending}** 张",
        inline=False,
    )
    return embed


async def _build_memory_peek_embed(
    bot: object,
    guild_id: str,
    user_id: str,
    user_name: str,
) -> discord.Embed:
    """The caller's public profile + CURRENT persona's private impression only."""
    char = get_character()
    persona = persona_key(char)
    profile = await database.get_user_profile(guild_id, user_id)
    embed = discord.Embed(
        title="🔎 你的别墅公开档案",
        description=f"查询对象：{user_name}",
        color=discord.Color.blurple(),
    )
    if profile:
        tags = profile.get("tags") or []
        embed.add_field(
            name="公开档案",
            value=(
                f"昵称：{profile.get('display_name') or user_name}\n"
                f"简介：{profile.get('profile') or '暂无'}\n"
                f"标签：{'、'.join(str(tag) for tag in tags) or '暂无'}"
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="公开档案",
            value="还没有公开档案。",
            inline=False,
        )

    state = _runtime_state(bot)
    if persona and state not in ("ALL_SLEEP", "LOADING"):
        impression = await database.get_persona_memory(
            guild_id, persona, "user", user_id
        )
        display = PERSONA_DISPLAY_NAMES.get(persona, char)
        if impression:
            content = (impression.get("content") or "暂无具体印象").strip()
            affinity = impression.get("affinity")
            affinity_text = (
                f"\n好感/态度：{float(affinity):+.2f}"
                if affinity is not None else ""
            )
            embed.add_field(
                name=f"当前当值少女的私有印象·{display}",
                value=content + affinity_text,
                inline=False,
            )
        else:
            embed.add_field(
                name=f"当前当值少女的私有印象·{display}",
                value="还没有形成对你的私有印象。",
                inline=False,
            )
        embed.set_footer(
            text="只展示当前当值少女的记忆；离线两位少女的私有记忆不会泄露。"
        )
    else:
        embed.add_field(
            name="当前当值少女的私有印象",
            value="别墅打烊或模型加载中，暂无当值少女的私有记忆。",
            inline=False,
        )
    return embed


def setup_commands(bot) -> None:
    """Register all slash commands on the bot's CommandTree."""

    @bot.tree.command(
        name="whoishome",
        description="谁在别墅里？（查看当值少女与今日日程）",
    )
    async def slash_whoishome(interaction: discord.Interaction):
        embed = await _build_whoishome_embed(bot)
        await interaction.response.send_message(embed=embed)
        logger.info(
            "/whoishome by %s → %s", interaction.user.name, get_character()
        )

    @bot.tree.command(
        name="inspect",
        description="视察合租别墅（同 /whoishome）",
    )
    async def slash_inspect(interaction: discord.Interaction):
        embed = await _build_whoishome_embed(bot)
        await interaction.response.send_message(embed=embed)

    @bot.tree.command(
        name="jargon",
        description="查看群聊黑话词典（可按关键词筛选）",
    )
    @app_commands.describe(keyword="可选关键词，匹配词条或释义")
    async def slash_jargon(
        interaction: discord.Interaction,
        keyword: Optional[str] = None,
    ):
        embed = await _build_jargon_embed(
            _guild_id(interaction), keyword
        )
        await interaction.response.send_message(embed=embed)

    @bot.tree.command(
        name="sticker_vault",
        description="查看表情包公共池、角色专属池与 pending_tag 积压",
    )
    async def slash_sticker_vault(interaction: discord.Interaction):
        embed = await _build_sticker_vault_embed(_guild_id(interaction))
        await interaction.response.send_message(embed=embed)

    @bot.tree.command(
        name="memory_peek",
        description="查看你的公开档案与当前当值少女对你的私有印象",
    )
    async def slash_memory_peek(interaction: discord.Interaction):
        embed = await _build_memory_peek_embed(
            bot,
            _guild_id(interaction),
            str(interaction.user.id),
            interaction.user.display_name,
        )
        await interaction.response.send_message(embed=embed)

    @bot.tree.command(
        name="dormant",
        description="房东锁门：暂停自动唤醒并立即进入 ALL_SLEEP 休眠",
    )
    async def slash_dormant(interaction: discord.Interaction):
        if not _is_privileged(interaction):
            await interaction.response.send_message(
                "仅房东（HOST_USER_IDS）或服务器管理员可用。",
                ephemeral=True,
            )
            return
        try:
            message = await bot.enter_dormant()
        except Exception as exc:
            logger.warning("/dormant failed: %s", exc)
            await interaction.response.send_message(
                "锁门休眠失败，请检查日志。", ephemeral=True,
            )
            return
        await interaction.response.send_message(message, ephemeral=True)
        logger.info("/dormant by %s", interaction.user.name)

    @bot.tree.command(
        name="wakeup",
        description="房东解除锁门：恢复自动唤醒，空载时拉起默认 Qwen",
    )
    async def slash_wakeup(interaction: discord.Interaction):
        if not _is_privileged(interaction):
            await interaction.response.send_message(
                "仅房东（HOST_USER_IDS）或服务器管理员可用。",
                ephemeral=True,
            )
            return
        try:
            message = await bot.leave_dormant_and_wakeup()
        except Exception as exc:
            logger.warning("/wakeup failed: %s", exc)
            await interaction.response.send_message(
                "解除休眠失败，请检查日志。", ephemeral=True,
            )
            return
        await interaction.response.send_message(message, ephemeral=True)
        logger.info("/wakeup by %s", interaction.user.name)

    @bot.tree.command(
        name="help",
        description="查看指令列表",
    )
    async def slash_help(interaction: discord.Interaction):
        embed = discord.Embed(
            title="🏠 显卡单间 · 指令列表",
            color=discord.Color.purple(),
        )
        embed.add_field(
            name="💬 聊天",
            value="直接 `@我` 或回复我的消息即可聊天。",
            inline=False,
        )
        embed.add_field(
            name="🏠 `/whoishome`",
            value="查看当前当值少女、视觉/推理状态与三人今日日程。",
            inline=False,
        )
        embed.add_field(
            name="🔍 `/inspect`",
            value="视察合租别墅（同 /whoishome）。",
            inline=False,
        )
        embed.add_field(
            name="🗣 `/jargon [关键词]`",
            value="查看公共黑话词典，可按关键词筛选。",
            inline=False,
        )
        embed.add_field(
            name="🖼 `/sticker_vault`",
            value="查看公共/角色表情包库存与 pending_tag 积压。",
            inline=False,
        )
        embed.add_field(
            name="🔎 `/memory_peek`",
            value="查看自己的公开档案与当前当值少女的私有印象。",
            inline=False,
        )
        embed.add_field(
            name="🔒 `/dormant`",
            value="房东锁门：暂停自动唤醒并立即进入 ALL_SLEEP 休眠（房东/管理员）。",
            inline=False,
        )
        embed.add_field(
            name="🔓 `/wakeup`",
            value="房东解除锁门：恢复自动唤醒，空载时立即拉起默认 Qwen（房东/管理员）。",
            inline=False,
        )
        embed.add_field(
            name="📡 `/setchannel`",
            value="设置交接班公告频道（管理员）。",
            inline=False,
        )
        embed.add_field(
            name="🌐 `/lang`",
            value="设置服务器回复语言 zh/en（管理员）。",
            inline=False,
        )
        embed.set_footer(text="严禁通过指令切换当值少女；谁醒着谁见客。")
        await interaction.response.send_message(embed=embed)

    @bot.tree.command(
        name="setchannel",
        description="设置交接班公告频道（管理员）",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(channel="交接班公告发送到的频道")
    async def slash_setchannel(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "仅服务器可用。", ephemeral=True
            )
            return
        save_broadcast_channel(str(interaction.guild.id), str(channel.id))
        await interaction.response.send_message(
            f"📡 交接班公告频道已设为 {channel.mention}", ephemeral=True,
        )
        logger.info(
            "/setchannel by %s → #%s (%s) in guild %s",
            interaction.user.name, channel.name, channel.id,
            interaction.guild.id,
        )

    @bot.tree.command(
        name="lang",
        description="设置服务器回复语言（管理员）",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(language=[
        app_commands.Choice(name="中文", value="zh"),
        app_commands.Choice(name="English", value="en"),
    ])
    async def slash_lang(
        interaction: discord.Interaction,
        language: app_commands.Choice[str],
    ):
        if not interaction.guild:
            await interaction.response.send_message(
                "仅服务器可用。", ephemeral=True
            )
            return
        save_server_language(str(interaction.guild.id), language.value)
        await interaction.response.send_message(
            f"🌐 服务器语言已设为 {language.name}", ephemeral=True,
        )
        logger.info(
            "/lang by %s → %s in guild %s",
            interaction.user.name, language.value, interaction.guild.id,
        )

    logger.info(
        "Slash commands registered: whoishome, inspect, jargon, "
        "sticker_vault, memory_peek, dormant, wakeup, help, setchannel, lang"
    )
