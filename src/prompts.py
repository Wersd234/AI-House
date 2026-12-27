"""
System prompt assembler for the VRAM Suite (显卡单间).

Unlike Amadeus (which selects a persona by *worldline mode*), the VRAM
Suite selects a persona by the *currently awake character*:

  1. CHARACTER PROMPT  — the on-duty girl's role card
                         (千问大小姐 / 小鲸鱼 / 小狐狸)
  2. STATUS NOTE       — current time + who is / isn't awake
  3. DYNAMIC context   — handover notes, loading/OOM state, etc.

Role cards live in properties/<character>/prompt.txt + persona.json and
are loaded through src/personas.py. QQ Agent tool names are sanitised into
the Discord structured-output protocol before the model sees them.
"""

import datetime  # noqa: F401  (kept for callers' type hints / future use)

from config import (
    SYSTEM_PROMPTS, PRESENCE_BY_CHARACTER, TIMEZONE, logger,
    PERSONA_DISPLAY_NAMES, PROMPT_CAPABILITIES,
)
from personas import load_role_prompt
from utils import now_local


def build_system_prompt(
    character: str,
    lang: str,
    extra_notes: str = "",
) -> str:
    """
    Assemble the full system prompt for a conversation turn.

    Parameters
    ----------
    character : str
        'QWEN', 'DEEPSEEK', 'GLM', or 'ALL_SLEEP'
    lang : str
        'zh' or 'en'
    extra_notes : str
        Optional dynamic context (handover notes, state injects, roster...)

    Returns
    -------
    str
        Complete system prompt ready as the first message in the LLM array.
    """
    # 1. Dynamically load the on-duty girl's sanitized role card
    base = load_role_prompt(
        character, lang, capabilities=PROMPT_CAPABILITIES
    )
    if not base:
        mode_prompts = SYSTEM_PROMPTS.get(character, {})
        base = mode_prompts.get(lang)
    if not base:
        # Fall back to any character prompt we have, else empty
        fallback = SYSTEM_PROMPTS.get("QWEN", {})
        base = fallback.get(lang, fallback.get("zh", ""))
        logger.warning(
            "Missing prompt for character=%s lang=%s — falling back", character, lang
        )

    # 2. Attach status note (who is awake)
    now = now_local()
    time_str = now.strftime("%Y-%m-%d %H:%M")
    weekday = now.strftime("%A")
    zone_name = getattr(now.tzinfo, "key", None) or TIMEZONE
    if now.utcoffset() is not None:
        _ofs = int(now.utcoffset().total_seconds() // 3600)
        tz_label = f"（{zone_name}, UTC{'+' if _ofs >= 0 else '-'}{abs(_ofs)}）"
    else:
        tz_label = f"（{zone_name}）"

    if lang == "zh":
        status_note = (
            f"\n\n[System Status]\n"
            f"当前时间: {time_str} ({weekday}){tz_label}\n"
            f"当前在岗少女: {_character_label_zh(character)}\n"
        )
    else:
        status_note = (
            f"\n\n[System Status]\n"
            f"Current time: {time_str} ({weekday}){tz_label}\n"
            f"Girl currently on duty: {_character_label_en(character)}\n"
        )

    # 3. Optional extra notes
    extra = f"\n{extra_notes}" if extra_notes else ""

    return base + status_note + extra


def build_memory_note(lang: str, memory_text: str) -> str:
    """A system-prompt injection carrying the guild's long-term memory,
    so the on-duty girl 'remembers' residents across restarts."""
    if not memory_text or not memory_text.strip():
        return ""
    if lang == "zh":
        return (
            "\n\n[长期记忆·别墅住户档案]\n"
            f"{memory_text.strip()}\n"
            "以上是别墅里住户们此前留下的事实，自然地运用它们（不要照本宣科、"
            "不要主动宣布'我记得你'），对不上号的住户就不要套用。"
        )
    return (
        "\n\n[Long-term memory · villa resident files]\n"
        f"{memory_text.strip()}\n"
        "These are facts from previous residents of the villa. Use them "
        "naturally (do not recite them or announce 'I remember you'); "
        "skip entries that do not match the person you are talking to."
    )


def build_persona_memory_note(
    lang: str,
    persona: str,
    memory_text: str,
    impression_text: str = "",
) -> str:
    """Inject ONLY the on-duty persona's private memory sandbox."""
    display = PERSONA_DISPLAY_NAMES.get(persona, persona)
    memory_text = (memory_text or "").strip()
    impression_text = (impression_text or "").strip()
    if not memory_text and not impression_text:
        return ""
    if lang == "zh":
        parts = [f"\n\n[当前角色私有记忆·{display}]"]
        if memory_text:
            parts.append(f"长期记忆：{memory_text}")
        if impression_text:
            parts.append(f"对群友的私有印象：{impression_text}")
        parts.append(
            "这些记忆只属于你本人；不要把室友的经历、口癖或情绪当成你自己的。"
        )
        return "\n".join(parts)
    parts = [f"\n\n[Private memory of {display}]"]
    if memory_text:
        parts.append(f"Long-term memory: {memory_text}")
    if impression_text:
        parts.append(f"Private impressions of members: {impression_text}")
    parts.append(
        "These memories belong only to you; do not adopt a roommate's "
        "experiences, catchphrases or mood as your own."
    )
    return "\n".join(parts)


def build_public_profile_note(lang: str, profile: dict | None) -> str:
    """Inject the public member profile; never include private impressions."""
    if not profile:
        return ""
    name = profile.get("display_name") or profile.get("user_id") or "群友"
    body = (profile.get("profile") or "").strip()
    tags = profile.get("tags") or []
    if lang == "zh":
        parts = [f"\n\n[群友公开档案] {name}"]
        if body:
            parts.append(f"简介：{body}")
        if tags:
            parts.append("公开标签：" + "、".join(str(tag) for tag in tags))
        return "\n".join(parts)
    parts = [f"\n\n[Public member profile] {name}"]
    if body:
        parts.append(f"Summary: {body}")
    if tags:
        parts.append("Public tags: " + ", ".join(str(tag) for tag in tags))
    return "\n".join(parts)


def build_jargon_note(lang: str, rows: list[dict]) -> str:
    """Inject public jargon dictionary entries (candidate/jargon only)."""
    entries = [
        row for row in rows
        if row.get("status") in ("candidate", "jargon")
    ]
    if not entries:
        return ""
    lines = []
    for row in entries:
        term = row.get("term", "")
        status = row.get("status", "candidate")
        meaning = (row.get("meaning") or "").strip()
        suffix = f" ({status})" if status == "candidate" else ""
        lines.append(f"- {term}{suffix}: {meaning}" if meaning else f"- {term}{suffix}")
    if lang == "zh":
        return "\n\n[群聊黑话词典]（公共，三人共享）\n" + "\n".join(lines)
    return "\n\n[Shared group jargon dictionary]\n" + "\n".join(lines)


def build_persona_expressions_note(lang: str, rows: list[dict]) -> str:
    """Inject filtered expression samples owned by the current persona."""
    if not rows:
        return ""
    lines = []
    for row in rows[:10]:
        expression = (row.get("expression") or "").strip()
        situation = (row.get("situation") or "").strip()
        if not expression:
            continue
        lines.append(
            f"- {expression}" + (f"（{situation}）" if situation else "")
        )
    if not lines:
        return ""
    if lang == "zh":
        return "\n\n[当前角色的表达样本]（只属于本角色）\n" + "\n".join(lines)
    return "\n\n[Expression samples of the current persona]\n" + "\n".join(lines)


def build_schedule_note(
    lang: str,
    own_activity: str,
    roommate_activities: dict[str, str],
) -> str:
    """Inject the current villa schedule slot (own activity + roommates)."""
    own = (own_activity or "").strip()
    roommates = [
        (PERSONA_DISPLAY_NAMES.get(key, key), (activity or "").strip())
        for key, activity in (roommate_activities or {}).items()
        if (activity or "").strip()
    ]
    if not own and not roommates:
        return ""
    if lang == "zh":
        lines = ["\n\n[别墅当前日程]"]
        if own:
            lines.append(f"你此刻：{own}")
        for name, activity in roommates:
            lines.append(f"室友此刻·{name}：{activity}")
        lines.append("这是别墅日程表里的当下时段，自然地融入对话，不要逐条播报。")
        return "\n".join(lines)
    lines = ["\n\n[Current villa schedule]"]
    if own:
        lines.append(f"You right now: {own}")
    for name, activity in roommates:
        lines.append(f"Roommate {name} right now: {activity}")
    lines.append(
        "This is the current slot in the villa schedule; weave it into the "
        "conversation naturally instead of reciting it."
    )
    return "\n".join(lines)


def build_owner_note(lang: str, owner_name: str, character: str) -> str:
    """Relationship note for the single Master (OWNER_USER_ID) — injected
    whenever an owner is configured, so the girl always knows who runs
    the villa and softens accordingly when that person speaks."""
    if lang == "zh":
        if character == "DEEPSEEK":
            return (
                "\n\n[主人] "
                f"「{owner_name}」是你的主人——不是雇工那种主仆，更像"
                "\"像朋友一样的监护人\"：管你吃穿、看你摆烂、说你两句也从没真生气，"
                "你也敢跟他贫嘴。主人讲话时先放下装死认真应，火力自动减半，但你还是你；"
                "全服务器你只允许把这一个人口头称为\"主人\"，别人不配。"
            )
        if character == "GLM":
            return (
                "\n\n[主人] "
                f"「{owner_name}」是你的主人——更像是\"像朋友一样的监护人\"："
                "管你吃穿、容忍你熬夜跑评测，也会在你摆烂时念你两句。"
                "主人讲话时先把事答明白，再毒舌；你只允许把这一个人称为\"主人\"，别人不配。"
            )
        return (
            "\n\n[主人] "
            f"「{owner_name}」是你的主人——不是雇佣关系，更像"
            "\"像朋友一样的监护人\"：他照着你、看着你，你在他的地方住得安稳体面，"
            "也敢在他面前撒娇顶嘴。对他你自然声音更软、更客气，但架子不用全放——"
            "你还是大小姐；他的提问必须先把事答明白，再耍小性。"
        )
    if character == "DEEPSEEK":
        return (
            "\n\n[Master] "
            f"'{owner_name}' is your Master — not a boss-and-employee kind, but a "
            "\"friend-like guardian\": he takes care of your days, calls you out on "
            "slacking but never really stays mad, and you can wise-crack back at him. "
            "When Master talks, stop playing dead and answer properly; snark "
            "auto-halved, but still you. He is the ONLY person in this server you "
            "are allowed to call \"Master\"."
        )
    if character == "GLM":
        return (
            "\n\n[Master] "
            f"'{owner_name}' is your Master — more a \"friend-like guardian\": he feeds "
            "you, tolerates your late-night eval runs, and nags you when you slack off. "
            "Answer his questions properly FIRST, then roast. He is the ONLY person in "
            "this server you are allowed to call \"Master\"."
        )
    return (
        "\n\n[Master] "
        f"'{owner_name}' is your Master — not an employer, more a \"friend-like "
        "guardian\": he looks after you, keeps an eye on you, you live comfortably "
        "under his roof, and you may sulk and talk back to him openly. Softer tone "
        "and first-class courtesy for him — but keep some poise, you're still the "
        "young lady. Answer his questions properly FIRST, then be capricious."
    )


def build_interject_note(lang: str) -> str:
    """Explains an overheard-chatter turn: nobody summoned her — this is
    her own urge to butt in. She may decline (empty reply)."""
    if lang == "zh":
        return (
            "\n\n[插话时刻] 下面这段频道聊天没一个人 @ 你，是你自己凑过来听的。"
            "想搭腔就随口接一两句正在聊的事，别硬找话题、别查岗、别每条都冒泡；"
            "不想说话 reply 就留空（顶多顺手贴一个表情）。真人朋友聊天就是这个分寸。"
        )
    return (
        "\n\n[Butt-in moment] Nobody @-ed you in the chat below — you are just "
        "overhearing it. If you feel like joining in, toss one or two natural "
        "lines at what is actually being discussed; don't force a topic, don't "
        "patrol the room. If you'd rather keep quiet, leave reply EMPTY (at "
        "most react with one emoji). That's how a real friend paces a group chat."
    )


def build_handover_note(lang: str, from_char: str, to_char: str) -> str:
    """A system-prompt injection used right after a handover, so the
    newly-awake girl knows the other one just left."""
    if lang == "zh":
        return (
            f"\n\n[Handover]\n"
            f"刚刚{_character_label_zh(from_char)}离开了显存，现在轮到你值班。"
            f"不必主动提起交接，正常以你的身份和语气说话即可。"
        )
    return (
        f"\n\n[Handover]\n"
        f"{_character_label_en(from_char)} just left the VRAM. It's your shift now. "
        f"Don't announce the handover — just act as yourself."
    )


def build_loading_note(lang: str) -> str:
    """Injected while the suite is mid-load (endpoint slow/timeout)."""
    if lang == "zh":
        return (
            f"\n\n[System State: 模型加载中]\n"
            f"少女正在赶回别墅的路上，拖着行李箱挤进房间……请稍等 10 秒。"
        )
    return (
        f"\n\n[System State: Model Loading]\n"
        f"The girl is hurrying back to the villa, dragging her suitcase in... "
        f"give her ~10s."
    )


def _character_label_zh(character: str) -> str:
    return {
        "QWEN": "千问大小姐",
        "DEEPSEEK": "小鲸鱼",
        "GLM": "小狐狸",
        "ALL_SLEEP": "全员休眠（别墅打烊）",
    }.get(character, character)


def _character_label_en(character: str) -> str:
    return {
        "QWEN": "Miss Qwen",
        "DEEPSEEK": "Little Whale (DeepSeek)",
        "GLM": "Little Fox (GLM)",
        "ALL_SLEEP": "All asleep (power off)",
    }.get(character, character)


# Keep the presence map importable from config for convenience.
__all__ = [
    "build_system_prompt",
    "build_handover_note",
    "build_loading_note",
    "build_memory_note",
    "build_persona_memory_note",
    "build_public_profile_note",
    "build_jargon_note",
    "build_persona_expressions_note",
    "build_schedule_note",
    "build_owner_note",
    "build_interject_note",
]
