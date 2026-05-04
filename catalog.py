from __future__ import annotations

import calendar
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Any


RARITY_ORDER = ["普通", "稀有", "史诗", "传说"]
RARITY_MULTIPLIERS = {
    "普通": 1.00,
    "稀有": 1.08,
    "史诗": 1.18,
    "传说": 1.32,
}
CARD_RARITY_WEIGHTS = {
    "普通": 55,
    "稀有": 28,
    "史诗": 12,
    "传说": 5,
}
EQUIPMENT_RARITY_WEIGHTS = {
    "普通": 60,
    "稀有": 27,
    "史诗": 10,
    "传说": 3,
}

JOB_DEFS: dict[str, dict[str, Any]] = {
    "狂战": {"hp": 280, "atk": 88, "def": 58, "spd": 62, "passive": "berserker"},
    "速攻": {"hp": 240, "atk": 78, "def": 54, "spd": 84, "passive": "speedster"},
    "控场": {"hp": 250, "atk": 70, "def": 62, "spd": 76, "passive": "controller"},
    "肉盾": {"hp": 320, "atk": 58, "def": 88, "spd": 48, "passive": "tank"},
    "反击": {"hp": 280, "atk": 72, "def": 74, "spd": 60, "passive": "counter"},
    "诡术": {"hp": 230, "atk": 82, "def": 50, "spd": 80, "passive": "trickster"}
}

PASSIVE_TEXT = {
    "berserker": "半血以下攻击力提高18%",
    "speedster": "首击伤害提高25%",
    "controller": "前两回合令敌方伤害降低12%",
    "tank": "开场获得12%最大生命值护盾",
    "counter": "受击时有25%概率反弹18%最终伤害",
    "trickster": "每战一次22%闪避并令下次攻击暴击",
}

DEFAULT_TAGS_BY_JOB = {
    "狂战": ["高频王", "问号王", "夜猫子"],
    "速攻": ["夜猫子", "艾特狂魔", "表情包"],
    "控场": ["问号王", "省略号大师", "艾特狂魔"],
    "肉盾": ["潜水人机", "省略号大师", "表情包"],
    "反击": ["复读怪", "问号王", "高频王"],
    "诡术": ["表情包", "夜猫子", "复读怪"],
}

BOND_DEFS = [
    {
        "key": "night_repeat",
        "name": "熬夜复读",
        "description": "拥有 夜猫子 + 复读怪 时，首回合追加一次攻击",
    },
    {
        "key": "high_at",
        "name": "高频点名",
        "description": "拥有 高频王 + 艾特狂魔 时，无视12%防御",
    },
    {
        "key": "emoji_trick",
        "name": "抽象表情学",
        "description": "拥有 表情包 且主卡职业为诡术时，首回合额外18%闪避",
    },
    {
        "key": "question_control",
        "name": "连环追问",
        "description": "拥有 问号王 且主卡职业为控场时，前两回合压低敌方速度",
    },
    {
        "key": "ellipsis_guard",
        "name": "省略号护体",
        "description": "拥有 省略号大师 且主卡职业为肉盾时，每回合回复4%生命",
    },
    {
        "key": "same_source",
        "name": "同源双子",
        "description": "队伍中有两张来自同一群友的卡时，全属性提高6%",
    },
]

CAPTURE_HEADLINES = [
    "牢笼门开了，你一把就把人抓了回来。",
    "一阵赛博火花过后，新卡已经上桌。",
    "今天群里最倒霉的人，被你抽中了。",
]

BATTLE_WIN_LINES = [
    "一顿输出打得对面连群头像都快掉了。",
    "这把纯靠正面碾过去，对面完全没脾气。",
    "打完以后对面像刚被凌晨三点的废话洗过脑。",
]

BATTLE_LOSE_LINES = [
    "这把被对面按着揍，节奏一点没拿到。",
    "开局像样，中途直接塌房。",
    "对面手感发烫，你这边像网卡了一拍。",
]

DRAW_LINES = [
    "手一抖，装备就滚出来了。",
    "箱子一开，里面全是赛博废料和少量惊喜。",
    "这波抽卡，有点像在垃圾堆里翻黄金。",
]

BOSS_LINES = [
    "斗兽场深处的机械巨像又醒了。",
    "Boss 抬手就是压迫感，像管理员带着业绩来了。",
    "今天的神殿又在收人头，不过你也不是空手来的。",
]

WEAPON_NAMES = {
    "普通": ["塑料球棒", "裂纹键盘", "二手扳手", "电量见底的激光笔"],
    "稀有": ["赛博甩棍", "镀铬键盘", "回声链锤", "连麦短炮"],
    "史诗": ["霓虹大锤", "失真长刃", "裂屏战矛", "夜巡电磁炮"],
    "传说": ["群主审判锤", "午夜斩频刀", "赛博神罚枪", "高压审讯棍"],
}

ARMOR_NAMES = {
    "普通": ["旧工装", "泡沫护胸", "低配护肩", "磨损风衣"],
    "稀有": ["抗压胸甲", "夜班战衣", "隔音护甲", "频闪外骨骼"],
    "史诗": ["重构装甲", "霓虹守卫甲", "神殿抗震甲", "暗潮力场衣"],
    "传说": ["群规不坏身", "王座堡垒甲", "断网庇护甲", "赛博圣殿甲"],
}

ACCESSORY_NAMES = {
    "普通": ["掉漆耳机", "旧工牌", "摇晃护符", "弯折徽章"],
    "稀有": ["加速芯片", "怒气徽记", "噪声滤镜", "信号护符"],
    "史诗": ["命中棱镜", "血怒核心", "反击徽章", "先手注射器"],
    "传说": ["凌晨三点的嘴", "全群聚焦镜", "战神回路", "王者语音芯片"],
}

BOSS_TEMPLATES = [
    {"key": "titan", "name": "断网巨像", "hp": 34000, "atk": 132, "def": 72},
    {"key": "warden", "name": "神殿审判机", "hp": 36000, "atk": 138, "def": 68},
    {"key": "matrix", "name": "赛博回声主脑", "hp": 38000, "atk": 128, "def": 76},
]

TOWER_TEMPLATES = [
    {"key": "spire", "name": "霓虹斗兽塔", "hp": 4200, "atk": 96, "def": 44},
    {"key": "core", "name": "回声核心塔", "hp": 5200, "atk": 108, "def": 50},
    {"key": "keep", "name": "审判者高塔", "hp": 6400, "atk": 118, "def": 58},
]

AFFIX_POOL = [
    {"key": "hp_flat", "label": "生命", "kind": "flat", "values": {"普通": 24, "稀有": 36, "史诗": 54, "传说": 78}},
    {"key": "atk_flat", "label": "攻击", "kind": "flat", "values": {"普通": 7, "稀有": 11, "史诗": 16, "传说": 24}},
    {"key": "def_flat", "label": "防御", "kind": "flat", "values": {"普通": 6, "稀有": 9, "史诗": 14, "传说": 20}},
    {"key": "spd_flat", "label": "速度", "kind": "flat", "values": {"普通": 5, "稀有": 7, "史诗": 10, "传说": 14}},
    {"key": "crit_rate", "label": "暴击率", "kind": "ratio", "values": {"普通": 0.03, "稀有": 0.05, "史诗": 0.08, "传说": 0.12}},
    {"key": "ignore_def", "label": "破防", "kind": "ratio", "values": {"普通": 0.03, "稀有": 0.05, "史诗": 0.08, "传说": 0.10}},
    {"key": "regen", "label": "续航", "kind": "ratio", "values": {"普通": 0.02, "稀有": 0.03, "史诗": 0.04, "传说": 0.05}},
]

SLOT_MAIN_STATS = {
    "武器": [("atk_flat", 0.74), ("spd_flat", 0.26)],
    "护甲": [("hp_flat", 0.65), ("def_flat", 0.35)],
    "饰品": [("spd_flat", 0.45), ("crit_rate", 0.30), ("ignore_def", 0.25)],
}

RARITY_AFFIX_COUNT = {
    "普通": (0, 1),
    "稀有": (1, 2),
    "史诗": (2, 3),
    "传说": (3, 3),
}

PASSIVE_NAME_MAP = {
    "berserker": "狂战本能",
    "speedster": "先手压制",
    "controller": "节奏控制",
    "tank": "壁垒开场",
    "counter": "反击回路",
    "trickster": "诡步假身",
}


@dataclass(frozen=True)
class SeasonInfo:
    season_id: str
    label: str
    started_at: int
    ended_at: int


def weighted_choice(rng: random.Random, weights: dict[str, int]) -> str:
    total = sum(max(0, value) for value in weights.values())
    pick = rng.uniform(0, total)
    cursor = 0.0
    for key, weight in weights.items():
        cursor += max(0, weight)
        if pick <= cursor:
            return key
    return next(iter(weights))


def roll_card_rarity(rng: random.Random) -> str:
    return weighted_choice(rng, CARD_RARITY_WEIGHTS)


def roll_equipment_rarity(rng: random.Random) -> str:
    return weighted_choice(rng, EQUIPMENT_RARITY_WEIGHTS)


def pick_job(rng: random.Random) -> str:
    return rng.choice(list(JOB_DEFS.keys()))


def default_tags_for_job(job: str) -> list[str]:
    return list(DEFAULT_TAGS_BY_JOB.get(job, ["高频王", "复读怪", "夜猫子"]))


def passive_name(passive_key: str) -> str:
    return PASSIVE_NAME_MAP.get(passive_key, passive_key)


def passive_text(passive_key: str) -> str:
    return PASSIVE_TEXT.get(passive_key, "")


def summarize_affix(affix: dict[str, Any]) -> str:
    label = affix.get("label") or "词条"
    value = affix.get("value") or 0
    if affix.get("kind") == "ratio":
        return f"{label}+{int(round(float(value) * 100))}%"
    return f"{label}+{int(value)}"


def generate_equipment(rng: random.Random, group_id: str, owner_user_id: str, *, guarantee_epic: bool = False) -> dict[str, Any]:
    rarity = roll_equipment_rarity(rng)
    if guarantee_epic and RARITY_ORDER.index(rarity) < RARITY_ORDER.index("史诗"):
        rarity = "史诗"
    slot = rng.choice(["武器", "护甲", "饰品"])
    name = generate_equipment_name(rng, slot, rarity)
    main_key = choose_main_stat_key(rng, slot)
    main_affix = affix_by_key(main_key, rarity)
    affix_low, affix_high = RARITY_AFFIX_COUNT[rarity]
    affix_count = rng.randint(affix_low, affix_high)
    affixes: list[dict[str, Any]] = []
    pool = [item for item in AFFIX_POOL if item["key"] != main_key]
    rng.shuffle(pool)
    for item in pool[:affix_count]:
        affixes.append(affix_by_key(item["key"], rarity))
    return {
        "group_id": group_id,
        "owner_user_id": owner_user_id,
        "slot": slot,
        "rarity": rarity,
        "name": name,
        "main_stat_type": main_affix["key"],
        "main_stat_value": main_affix["value"],
        "main_stat_label": main_affix["label"],
        "affixes": affixes,
        "level": 0,
        "equipped_card_id": None,
    }


def choose_main_stat_key(rng: random.Random, slot: str) -> str:
    options = SLOT_MAIN_STATS[slot]
    pick = rng.random()
    cursor = 0.0
    for key, ratio in options:
        cursor += ratio
        if pick <= cursor:
            return key
    return options[-1][0]


def affix_by_key(key: str, rarity: str) -> dict[str, Any]:
    for item in AFFIX_POOL:
        if item["key"] == key:
            return {
                "key": key,
                "label": item["label"],
                "kind": item["kind"],
                "value": item["values"][rarity],
            }
    raise KeyError(key)


def generate_equipment_name(rng: random.Random, slot: str, rarity: str) -> str:
    if slot == "武器":
        return rng.choice(WEAPON_NAMES[rarity])
    if slot == "护甲":
        return rng.choice(ARMOR_NAMES[rarity])
    return rng.choice(ACCESSORY_NAMES[rarity])


def boss_for_day(day_key: str) -> dict[str, Any]:
    try:
        day_number = int(day_key[-2:])
    except (TypeError, ValueError):
        day_number = 1
    template = BOSS_TEMPLATES[(day_number - 1) % len(BOSS_TEMPLATES)]
    return dict(template)


def tower_for_floor(floor: int) -> dict[str, Any]:
    floor = max(1, int(floor))
    template = TOWER_TEMPLATES[(floor - 1) % len(TOWER_TEMPLATES)]
    boost = floor - 1
    return {
        "key": f"{template['key']}-{floor}",
        "name": template["name"],
        "hp": int(template["hp"] * (1 + boost * 0.16)),
        "atk": int(template["atk"] * (1 + boost * 0.12)),
        "def": int(template["def"] * (1 + boost * 0.10)),
    }


def current_season(now: datetime | None = None) -> SeasonInfo:
    now = now or datetime.now()
    season_id = now.strftime("%Y-%m")
    started = datetime(now.year, now.month, 1, 4, 0, 0)
    last_day = calendar.monthrange(now.year, now.month)[1]
    ended = datetime(now.year, now.month, last_day, 23, 59, 59)
    label = f"{now.year}年{now.month}月赛季"
    return SeasonInfo(season_id, label, int(started.timestamp()), int(ended.timestamp()))
