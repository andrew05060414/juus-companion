"""Deterministic pseudo-random daily schedules and concise status notes.

Inspired by OpenFish's deterministic seed + date schedule blocks: no database
writes are required to keep a character's daily wake/busy/free/sleep timeline
consistent across restarts. Only lightweight contextual notes ("just woke up",
"just finished busy block", "woken by message") are injected into prompts —
deliberately avoiding complex tamagotchi/hunger simulation.
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BlockKind = Literal["sleep", "wake_up", "busy", "free", "wind_down"]

_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)
_FALLBACK_TZ_OFFSETS: dict[str, int] = {
    "utc": 0,
    "gmt": 0,
    "asia/shanghai": 8 * 60,
    "asia/chongqing": 8 * 60,
    "asia/hong_kong": 8 * 60,
    "asia/taipei": 8 * 60,
    "asia/tokyo": 9 * 60,
    "asia/seoul": 9 * 60,
    "america/new_york": -5 * 60,
    "america/los_angeles": -8 * 60,
    "europe/london": 0,
}


def resolve_timezone(tz_name: str | None) -> tzinfo:
    """Resolve an IANA timezone name or UTC offset without failing when tzdata is absent."""
    raw = (tz_name or "UTC").strip()
    if not raw or raw.upper() in {"UTC", "Z", "GMT"}:
        return timezone.utc
    match = _OFFSET_RE.match(raw)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        minutes = int(match.group(3) or "0")
        if 0 <= hours <= 14 and 0 <= minutes < 60:
            return timezone(timedelta(minutes=sign * (hours * 60 + minutes)))
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        fallback_minutes = _FALLBACK_TZ_OFFSETS.get(raw.lower())
        if fallback_minutes is not None:
            return timezone(timedelta(minutes=fallback_minutes))
        return timezone.utc


@dataclass(frozen=True, slots=True)
class CharacterScheduleProfile:
    """Synthetic chronotype parameters for deterministic daily block generation."""

    character_id: str
    wake_min: int  # earliest wake minute (e.g. 360 = 06:00)
    wake_max: int  # latest wake minute
    sleep_min: int  # earliest sleep minute; may exceed 1440 for post-midnight sleepers
    sleep_max: int  # latest sleep minute
    morning_busy_start_min: int
    morning_busy_start_max: int
    morning_busy_duration_min: int
    morning_busy_duration_max: int
    afternoon_busy_start_min: int
    afternoon_busy_start_max: int
    afternoon_busy_duration_min: int
    afternoon_busy_duration_max: int
    morning_activities: tuple[str, ...]
    afternoon_activities: tuple[str, ...]
    free_activities: tuple[str, ...]
    wind_down_activity: str


DEFAULT_SCHEDULE_PROFILES: dict[str, CharacterScheduleProfile] = {
    "belfast": CharacterScheduleProfile(
        character_id="belfast",
        wake_min=6 * 60,
        wake_max=6 * 60 + 35,
        sleep_min=22 * 60 + 30,
        sleep_max=23 * 60 + 10,
        morning_busy_start_min=8 * 60 + 30,
        morning_busy_start_max=9 * 60 + 15,
        morning_busy_duration_min=90,
        morning_busy_duration_max=135,
        afternoon_busy_start_min=14 * 60,
        afternoon_busy_start_max=15 * 60,
        afternoon_busy_duration_min=75,
        afternoon_busy_duration_max=120,
        morning_activities=("整理起居与茶具", "核对今日物资清单", "打理早茶与日常琐务"),
        afternoon_activities=("准备下午茶与点心", "清点港区后勤安排", "整理衣物与日程备忘"),
        free_activities=("泡茶小憩", "翻看日常备忘", "窗边歇息"),
        wind_down_activity="收好茶具准备休息",
    ),
    "enterprise": CharacterScheduleProfile(
        character_id="enterprise",
        wake_min=6 * 60 + 20,
        wake_max=7 * 60,
        sleep_min=22 * 60 + 45,
        sleep_max=23 * 60 + 30,
        morning_busy_start_min=8 * 60 + 45,
        morning_busy_start_max=9 * 60 + 30,
        morning_busy_duration_min=100,
        morning_busy_duration_max=150,
        afternoon_busy_start_min=14 * 60 + 15,
        afternoon_busy_start_max=15 * 60 + 15,
        afternoon_busy_duration_min=90,
        afternoon_busy_duration_max=130,
        morning_activities=("早间巡航与简报", "检查演习排班", "核对出击装备"),
        afternoon_activities=("带队演习复盘", "处理港区协调事项", "整理值班交接"),
        free_activities=("喝黑咖啡透气", "在甲板吹风", "静坐休整"),
        wind_down_activity="结束值班准备休整",
    ),
    "ulrich": CharacterScheduleProfile(
        character_id="ulrich",
        wake_min=8 * 60 + 30,
        wake_max=9 * 60 + 30,
        sleep_min=25 * 60,  # 01:00 next day
        sleep_max=26 * 60,  # 02:00 next day
        morning_busy_start_min=10 * 60 + 30,
        morning_busy_start_max=11 * 60 + 15,
        morning_busy_duration_min=60,
        morning_busy_duration_max=95,
        afternoon_busy_start_min=15 * 60,
        afternoon_busy_start_max=16 * 60 + 15,
        afternoon_busy_duration_min=75,
        afternoon_busy_duration_max=120,
        morning_activities=("慢吞吞处理积压事务", "核对零碎报告", "整理书桌"),
        afternoon_activities=("专注处理手头事务", "检查铁血片区排期", "集中清完待办"),
        free_activities=("听黑胶唱片", "喝黑咖啡发呆", "安静看夜色"),
        wind_down_activity="关掉主灯听慢歌准备睡",
    ),
    "kearsarge": CharacterScheduleProfile(
        character_id="kearsarge",
        wake_min=7 * 60,
        wake_max=7 * 60 + 40,
        sleep_min=23 * 60 + 15,
        sleep_max=24 * 60 + 15,  # up to 00:15 next day
        morning_busy_start_min=9 * 60,
        morning_busy_start_max=9 * 60 + 45,
        morning_busy_duration_min=105,
        morning_busy_duration_max=150,
        afternoon_busy_start_min=14 * 60 + 30,
        afternoon_busy_start_max=15 * 60 + 30,
        afternoon_busy_duration_min=90,
        afternoon_busy_duration_max=135,
        morning_activities=("记录晨间观测数据", "整理实验日志", "校准系统参数"),
        afternoon_activities=("汇总分析模型记录", "排查任务排期异常", "整理阶段性报告"),
        free_activities=("整理随手笔记", "安静待机观察", "听白噪音放松"),
        wind_down_activity="归档今日记录准备休眠",
    ),
    "moskva": CharacterScheduleProfile(
        character_id="moskva",
        wake_min=7 * 60 + 10,
        wake_max=7 * 60 + 55,
        sleep_min=23 * 60,
        sleep_max=23 * 60 + 45,
        morning_busy_start_min=9 * 60,
        morning_busy_start_max=9 * 60 + 45,
        morning_busy_duration_min=90,
        morning_busy_duration_max=135,
        afternoon_busy_start_min=14 * 60,
        afternoon_busy_start_max=15 * 60,
        afternoon_busy_duration_min=85,
        afternoon_busy_duration_max=125,
        morning_activities=("统筹当日任务分配", "过一遍北方联合通讯", "整理日程重点"),
        afternoon_activities=("复盘方案框架", "处理跨组协调", "跟进关键进度"),
        free_activities=("倒杯热茶歇脚", "看看窗外天气", "松弛地翻资料"),
        wind_down_activity="收尾当天事项准备休息",
    ),
}

_FALLBACK_PROFILE = CharacterScheduleProfile(
    character_id="default",
    wake_min=7 * 60,
    wake_max=8 * 60,
    sleep_min=23 * 60,
    sleep_max=23 * 60 + 45,
    morning_busy_start_min=9 * 60,
    morning_busy_start_max=10 * 60,
    morning_busy_duration_min=90,
    morning_busy_duration_max=120,
    afternoon_busy_start_min=14 * 60 + 30,
    afternoon_busy_start_max=15 * 60 + 30,
    afternoon_busy_duration_min=80,
    afternoon_busy_duration_max=120,
    morning_activities=("处理上午事务",),
    afternoon_activities=("处理下午事务",),
    free_activities=("自由休息",),
    wind_down_activity="准备休息",
)


def _format_minute(minute: int) -> str:
    clamped = max(0, min(1440, minute))
    if clamped == 1440:
        return "24:00"
    return f"{clamped // 60:02d}:{clamped % 60:02d}"


@dataclass(frozen=True, slots=True)
class ScheduleBlock:
    """One contiguous time block within a character's local day [0, 1440)."""

    kind: BlockKind
    start_minute: int
    end_minute: int
    activity: str

    @property
    def start_hhmm(self) -> str:
        return _format_minute(self.start_minute)

    @property
    def end_hhmm(self) -> str:
        return _format_minute(self.end_minute)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start_minute": self.start_minute,
            "end_minute": self.end_minute,
            "start": self.start_hhmm,
            "end": self.end_hhmm,
            "activity": self.activity,
        }


@dataclass(frozen=True, slots=True)
class CharacterStatusSnapshot:
    """Point-in-time schedule status and concise prompt note for one character."""

    character_id: str
    local_time: datetime
    block: ScheduleBlock
    previous_block: ScheduleBlock | None
    is_sleeping: bool
    is_busy: bool
    transition_tag: str | None
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "character_id": self.character_id,
            "local_time": self.local_time.isoformat(),
            "block": self.block.to_dict(),
            "is_sleeping": self.is_sleeping,
            "is_busy": self.is_busy,
            "transition_tag": self.transition_tag,
            "note": self.note,
        }


def _day_rng(seed_salt: str, character_id: str, target_date: date) -> random.Random:
    digest = hashlib.sha256(
        f"{seed_salt}:{character_id}:{target_date.isoformat()}".encode("utf-8")
    ).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _draw_day_params(
    profile: CharacterScheduleProfile,
    *,
    seed_salt: str,
    character_id: str,
    target_date: date,
) -> dict[str, Any]:
    rng = _day_rng(seed_salt, character_id, target_date)
    wake = rng.randint(profile.wake_min, profile.wake_max)
    sleep = rng.randint(profile.sleep_min, profile.sleep_max)
    morning_start = max(
        wake + 45,
        rng.randint(profile.morning_busy_start_min, profile.morning_busy_start_max),
    )
    morning_dur = rng.randint(profile.morning_busy_duration_min, profile.morning_busy_duration_max)
    morning_end = min(morning_start + morning_dur, 13 * 60 + 15)

    afternoon_start = max(
        morning_end + 60,
        rng.randint(profile.afternoon_busy_start_min, profile.afternoon_busy_start_max),
    )
    afternoon_dur = rng.randint(
        profile.afternoon_busy_duration_min, profile.afternoon_busy_duration_max
    )
    wind_down_cap = min(sleep, 1440) - 60
    afternoon_end = min(afternoon_start + afternoon_dur, max(afternoon_start + 30, wind_down_cap))

    return {
        "wake": wake,
        "sleep": sleep,
        "morning_start": morning_start,
        "morning_end": morning_end,
        "afternoon_start": afternoon_start,
        "afternoon_end": afternoon_end,
        "morning_activity": rng.choice(profile.morning_activities),
        "afternoon_activity": rng.choice(profile.afternoon_activities),
        "free_activity": rng.choice(profile.free_activities),
        "wind_down_activity": profile.wind_down_activity,
    }


def generate_daily_schedule(
    character_id: str,
    target_date: date,
    *,
    seed_salt: str = "juus-v0.5",
    profiles: dict[str, CharacterScheduleProfile] | None = None,
) -> tuple[ScheduleBlock, ...]:
    """Generate a deterministic, gap-free [0, 1440) schedule for one character on one date."""
    registry = profiles if profiles is not None else DEFAULT_SCHEDULE_PROFILES
    profile = registry.get(character_id, _FALLBACK_PROFILE)

    prev_params = _draw_day_params(
        profile,
        seed_salt=seed_salt,
        character_id=character_id,
        target_date=target_date - timedelta(days=1),
    )
    today = _draw_day_params(
        profile,
        seed_salt=seed_salt,
        character_id=character_id,
        target_date=target_date,
    )

    wake = int(today["wake"])
    sleep = int(today["sleep"])
    blocks: list[ScheduleBlock] = []

    def _append(kind: BlockKind, start: int, end: int, activity: str) -> None:
        s = max(0, min(1440, start))
        e = max(0, min(1440, end))
        if e <= s:
            return
        if blocks and blocks[-1].kind == kind and blocks[-1].activity == activity:
            blocks[-1] = ScheduleBlock(kind, blocks[-1].start_minute, e, activity)
            return
        blocks.append(ScheduleBlock(kind, s, e, activity))

    # Handle post-midnight carry-over from yesterday's bedtime (e.g. night-owl sleeping at 01:30).
    prev_sleep = int(prev_params["sleep"])
    carry_over_sleep_start = max(0, min(wake - 60, prev_sleep - 1440)) if prev_sleep > 1440 else 0
    if carry_over_sleep_start > 0:
        _append("wind_down", 0, carry_over_sleep_start, str(prev_params["wind_down_activity"]))
    _append("sleep", carry_over_sleep_start, wake, "睡眠中")

    wake_end = min(wake + 30, int(today["morning_start"]))
    _append("wake_up", wake, wake_end, "刚起床洗漱")

    morning_start = int(today["morning_start"])
    morning_end = int(today["morning_end"])
    afternoon_start = int(today["afternoon_start"])
    afternoon_end = int(today["afternoon_end"])
    free_activity = str(today["free_activity"])

    _append("free", wake_end, morning_start, free_activity)
    _append("busy", morning_start, morning_end, str(today["morning_activity"]))
    _append("free", morning_end, afternoon_start, free_activity)
    _append("busy", afternoon_start, afternoon_end, str(today["afternoon_activity"]))

    if sleep < 1440:
        wind_down_start = max(afternoon_end, sleep - 45)
        _append("free", afternoon_end, wind_down_start, free_activity)
        _append("wind_down", wind_down_start, sleep, str(today["wind_down_activity"]))
        _append("sleep", sleep, 1440, "睡眠中")
    else:
        wind_down_start = max(afternoon_end, min(1440, sleep - 45))
        _append("free", afternoon_end, wind_down_start, free_activity)
        _append("wind_down", wind_down_start, 1440, str(today["wind_down_activity"]))

    return tuple(blocks)


class ScheduleEngine:
    """Stateless deterministic schedule evaluator for all characters."""

    def __init__(
        self,
        *,
        seed_salt: str = "juus-v0.5",
        tz_name: str = "UTC",
        profiles: dict[str, CharacterScheduleProfile] | None = None,
    ) -> None:
        self.seed_salt = seed_salt
        self.tz_name = tz_name
        self.tz = resolve_timezone(tz_name)
        self.profiles = profiles if profiles is not None else DEFAULT_SCHEDULE_PROFILES

    def to_local(self, now: datetime | None = None) -> datetime:
        current = now if now is not None else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current.astimezone(self.tz)

    def daily_blocks(self, character_id: str, target_date: date) -> tuple[ScheduleBlock, ...]:
        return generate_daily_schedule(
            character_id,
            target_date,
            seed_salt=self.seed_salt,
            profiles=self.profiles,
        )

    def snapshot(
        self,
        character_id: str,
        now: datetime | None = None,
        *,
        was_addressed: bool = False,
    ) -> CharacterStatusSnapshot:
        """Compute the character's current block and contextual status note."""
        local_dt = self.to_local(now)
        minute_of_day = local_dt.hour * 60 + local_dt.minute
        blocks = self.daily_blocks(character_id, local_dt.date())

        current_idx = 0
        for idx, block in enumerate(blocks):
            if block.start_minute <= minute_of_day < block.end_minute:
                current_idx = idx
                break
        current = blocks[current_idx]
        previous = blocks[current_idx - 1] if current_idx > 0 else None
        minutes_since_start = minute_of_day - current.start_minute
        time_label = local_dt.strftime("%H:%M")

        transition_tag: str | None = None
        if current.kind == "sleep":
            if was_addressed:
                transition_tag = "woken_by_message"
                note = (
                    f"当前时间 {time_label}，你原本在休息，刚被消息吵醒，"
                    "可以带一点轻困意但仍保持自然简短回应。"
                )
            else:
                transition_tag = "sleeping"
                note = f"当前时间 {time_label}，正在休息睡眠中。"
        elif current.kind == "wake_up":
            transition_tag = "just_woken_up"
            note = (
                f"当前时间 {time_label}，刚起床没多久（{current.activity}），说话节奏偏轻快随手。"
            )
        elif current.kind == "busy":
            transition_tag = "busy"
            note = f"当前时间 {time_label}，眼下正在忙（{current.activity}），回复更简短利落。"
        elif current.kind == "wind_down":
            transition_tag = "winding_down"
            note = f"当前时间 {time_label}，临近休息（{current.activity}），语气偏安静舒缓。"
        else:
            if previous is not None and previous.kind == "busy" and minutes_since_start <= 30:
                transition_tag = "just_finished_busy"
                note = (
                    f"当前时间 {time_label}，刚忙完「{previous.activity}」正歇口气，"
                    f"现在比较空闲（{current.activity}）。"
                )
            else:
                note = f"当前时间 {time_label}，当前较空闲（{current.activity}）。"

        return CharacterStatusSnapshot(
            character_id=character_id,
            local_time=local_dt,
            block=current,
            previous_block=previous,
            is_sleeping=(current.kind == "sleep"),
            is_busy=(current.kind == "busy"),
            transition_tag=transition_tag,
            note=note,
        )


def format_schedule_prompt_note(snapshot: CharacterStatusSnapshot) -> str:
    """Render a compact one-line prompt injection for the character's current rhythm."""
    return f"当前作息状态：{snapshot.note}（仅作自然语气参考，不要刻意报时或念日程表。）"
