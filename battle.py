from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .catalog import BOND_DEFS, PASSIVE_TEXT


@dataclass
class DerivedStats:
    card_id: int
    name: str
    source_name: str
    source_user_id: str
    rarity: str
    job: str
    passive_key: str
    tags: list[str]
    max_hp: int
    atk: int
    defense: int
    speed: int
    current_hp: float
    star: int = 1
    position: int = 0
    shield: float = 0.0
    crit_rate: float = 0.12
    crit_damage: float = 1.55
    ignore_def_pct: float = 0.0
    regen_pct: float = 0.0
    dodge_bonus: float = 0.0
    used_trickster_save: bool = False
    next_attack_force_crit: bool = False
    notes: list[str] = field(default_factory=list)


JOB_AFFINITY: dict[str, set[str]] = {
    "狂战": {"atk_flat", "crit_rate", "ignore_def"},
    "速攻": {"spd_flat", "crit_rate"},
    "控场": {"spd_flat", "ignore_def", "regen"},
    "肉盾": {"hp_flat", "def_flat", "regen"},
    "反击": {"def_flat", "crit_rate", "ignore_def"},
    "诡术": {"spd_flat", "crit_rate", "ignore_def"},
}


PVP_SUDDEN_DEATH_ROUND = 7


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _pvp_damage_scale(round_no: int) -> float:
    if round_no < PVP_SUDDEN_DEATH_ROUND:
        return 1.0
    return 1.0 + (round_no - PVP_SUDDEN_DEATH_ROUND + 1) * 0.18


def _pvp_regen_scale(round_no: int) -> float:
    if round_no < PVP_SUDDEN_DEATH_ROUND:
        return 1.0
    return max(0.15, 1.0 - (round_no - PVP_SUDDEN_DEATH_ROUND + 1) * 0.08)


def summarize_team_bonds(front_card: dict[str, Any], other_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cards = [front_card] + [card for card in other_cards if card]
    tags = {tag for card in cards for tag in card.get("tags", [])}
    jobs = {card.get("job") for card in cards}
    source_counts: Counter[str] = Counter(str(card.get("source_user_id") or "") for card in cards)

    active_keys: set[str] = set()
    near: list[dict[str, Any]] = []

    def activate(key: str) -> None:
        active_keys.add(key)

    def add_near(key: str) -> None:
        if key in active_keys:
            return
        for bond in BOND_DEFS:
            if bond["key"] == key and bond not in near:
                near.append(bond)
                return

    if "夜猫子" in tags and "复读怪" in tags:
        activate("night_repeat")
    elif "夜猫子" in tags or "复读怪" in tags:
        add_near("night_repeat")

    if "高频王" in tags and "艾特狂魔" in tags:
        activate("high_at")
    elif "高频王" in tags or "艾特狂魔" in tags:
        add_near("high_at")

    if "表情包" in tags and "诡术" in jobs:
        activate("emoji_trick")
    elif "表情包" in tags or "诡术" in jobs:
        add_near("emoji_trick")

    if "问号王" in tags and "控场" in jobs:
        activate("question_control")
    elif "问号王" in tags or "控场" in jobs:
        add_near("question_control")

    if "省略号大师" in tags and "肉盾" in jobs:
        activate("ellipsis_guard")
    elif "省略号大师" in tags or "肉盾" in jobs:
        add_near("ellipsis_guard")

    if any(count >= 2 for count in source_counts.values()):
        activate("same_source")
    elif len(source_counts) < len(cards):
        add_near("same_source")

    active = [bond for bond in BOND_DEFS if bond["key"] in active_keys]
    return [{"active": active, "near": near}]


def apply_affix(stats: DerivedStats, affix: dict[str, Any]) -> None:
    key = affix.get("key")
    value = affix.get("value") or 0
    if key == "hp_flat":
        stats.max_hp += int(value)
    elif key == "atk_flat":
        stats.atk += int(value)
    elif key == "def_flat":
        stats.defense += int(value)
    elif key == "spd_flat":
        stats.speed += int(value)
    elif key == "crit_rate":
        stats.crit_rate += float(value)
    elif key == "ignore_def":
        stats.ignore_def_pct += float(value)
    elif key == "regen":
        stats.regen_pct += float(value)


def serialize_derived(stats: DerivedStats) -> dict[str, Any]:
    return {
        "card_id": stats.card_id,
        "name": stats.name,
        "source_name": stats.source_name,
        "source_user_id": stats.source_user_id,
        "rarity": stats.rarity,
        "job": stats.job,
        "passive_key": stats.passive_key,
        "passive_text": PASSIVE_TEXT.get(stats.passive_key, ""),
        "tags": list(stats.tags),
        "max_hp": int(stats.max_hp),
        "atk": int(stats.atk),
        "defense": int(stats.defense),
        "speed": int(stats.speed),
        "star": int(stats.star),
        "position": int(stats.position),
        "current_hp": max(0, int(round(stats.current_hp))),
        "shield": max(0, int(round(stats.shield))),
        "crit_rate": stats.crit_rate,
        "ignore_def_pct": stats.ignore_def_pct,
        "regen_pct": stats.regen_pct,
    }


def simulate_pvp_team(
    attacker_cards: list[dict[str, Any]],
    attacker_equipment: list[dict[str, Any]],
    defender_cards: list[dict[str, Any]],
    defender_equipment: list[dict[str, Any]],
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(seed)
    left_team, left_bonds = build_team_stats(attacker_cards, attacker_equipment)
    right_team, right_bonds = build_team_stats(defender_cards, defender_equipment)
    rounds: list[dict[str, Any]] = []

    round_no = 1
    while team_alive(left_team) and team_alive(right_team):
        events: list[str] = []
        damage_scale = _pvp_damage_scale(round_no)
        regen_scale = _pvp_regen_scale(round_no)
        if round_no == PVP_SUDDEN_DEATH_ROUND:
            events.append("场地电压拉满，后续伤害逐回合升高，回血效果开始衰减。")
        actors = alive_actors(left_team, right_team, rng)
        for side, actor in actors:
            if actor.current_hp <= 0:
                continue
            target_team = right_team if side == "left" else left_team
            swings = 2 if round_no == 1 and "night_repeat" in actor.notes else 1
            for swing_idx in range(swings):
                target = first_alive(target_team)
                if not target:
                    break
                event = do_attack(actor, target, rng, round_no, swing_idx == 0, damage_scale)
                events.append(event)
                if target.current_hp <= 0:
                    events.append(f"{target.name} 倒下了。")

        for card in left_team + right_team:
            if card.current_hp > 0 and card.regen_pct > 0:
                heal = card.max_hp * card.regen_pct * regen_scale
                card.current_hp = min(card.max_hp, card.current_hp + heal)
                events.append(f"{card.name} 回复了 {int(round(heal))} 点生命。")

        rounds.append(
            {
                "round": round_no,
                "events": events,
                "left_hp": sum(max(0, int(round(card.current_hp))) for card in left_team),
                "right_hp": sum(max(0, int(round(card.current_hp))) for card in right_team),
            }
        )
        if not team_alive(left_team) or not team_alive(right_team):
            break
        round_no += 1

    winner = "draw"
    if team_alive(left_team) and not team_alive(right_team):
        winner = "left"
    elif team_alive(right_team) and not team_alive(left_team):
        winner = "right"

    return {
        "seed": seed,
        "winner": winner,
        "rounds": rounds,
        "left": {"cards": [serialize_derived(card) for card in left_team]},
        "right": {"cards": [serialize_derived(card) for card in right_team]},
        "left_bonds": left_bonds,
        "right_bonds": right_bonds,
    }


def simulate_boss_team(
    team_cards: list[dict[str, Any]],
    equipment: list[dict[str, Any]],
    boss_state: dict[str, Any],
    seed: int,
    *,
    max_rounds: int | None = 6,
) -> dict[str, Any]:
    rng = random.Random(seed)
    team, bonds = build_team_stats(team_cards, equipment)
    boss_hp = float(boss_state["current_hp"])
    boss_max = int(boss_state["max_hp"])
    boss_atk = float(boss_state["attack"])
    boss_def = float(boss_state["defense"])
    rounds: list[dict[str, Any]] = []
    total_damage = 0

    round_no = 1
    while boss_hp > 0 and team_alive(team) and (max_rounds is None or round_no <= max_rounds):
        if boss_hp <= 0 or not team_alive(team):
            break

        events: list[str] = []
        pressure = max(0, round_no - 6)
        damage_scale = 1.0 + pressure * 0.18
        incoming_scale = 1.0 + pressure * 0.14
        regen_scale = max(0.12, 1.0 - pressure * 0.08)
        if round_no == 7:
            events.append("塔内电压拉满，后续伤害逐回合升高，回血效果开始衰减。")
        actors = [card for card in team if card.current_hp > 0]
        rng.shuffle(actors)
        actors.sort(key=lambda card: (card.speed, rng.random()), reverse=True)

        for actor in actors:
            if boss_hp <= 0:
                break
            swings = 2 if round_no == 1 and "night_repeat" in actor.notes else 1
            for _ in range(swings):
                damage = max(18.0, actor.atk * 1.14 - boss_def * (1 - min(0.8, actor.ignore_def_pct)) * 0.42)
                if actor.position == 0:
                    damage *= 1.03
                elif actor.position == 1:
                    damage *= 1.04
                elif actor.position == 2:
                    damage *= 1.05
                crit = actor.next_attack_force_crit or rng.random() < actor.crit_rate
                actor.next_attack_force_crit = False
                if actor.passive_key == "speedster" and round_no == 1:
                    damage *= 1.25
                if actor.passive_key == "berserker" and actor.current_hp <= actor.max_hp * 0.5:
                    damage *= 1.18
                if crit:
                    damage *= actor.crit_damage
                damage *= damage_scale
                damage_i = int(round(damage))
                boss_hp = max(0.0, boss_hp - damage_i)
                total_damage += damage_i
                events.append(f"{actor.name} 对 Boss 打出 {damage_i} 伤害。")
                if boss_hp <= 0:
                    events.append("Boss 倒下了。")
                    break

        if boss_hp <= 0:
            rounds.append(
                {
                    "round": round_no,
                    "events": events,
                    "boss_hp": int(boss_hp),
                    "hero_hp": sum(max(0, int(round(card.current_hp))) for card in team),
                }
            )
            break

        target = first_alive(team)
        if not target:
            break
        incoming = max(18.0, boss_atk * 1.12 - target.defense * 0.35)
        if target.passive_key == "controller" and round_no <= 2:
            incoming *= 0.88
        incoming *= incoming_scale
        hurt = apply_damage(target, incoming)
        events.append(f"Boss 反手打了 {target.name} {hurt} 伤害。")

        for card in team:
            if card.current_hp > 0 and card.regen_pct > 0:
                heal = card.max_hp * card.regen_pct * regen_scale
                card.current_hp = min(card.max_hp, card.current_hp + heal)
                events.append(f"{card.name} 回复了 {int(round(heal))} 点生命。")

        rounds.append(
            {
                "round": round_no,
                "events": events,
                "boss_hp": int(boss_hp),
                "hero_hp": sum(max(0, int(round(card.current_hp))) for card in team),
            }
        )
        if not team_alive(team):
            break
        round_no += 1

    return {
        "seed": seed,
        "rounds": rounds,
        "hero": {"cards": [serialize_derived(card) for card in team]},
        "bonds": bonds,
        "damage": total_damage,
        "boss_remaining_hp": int(boss_hp),
        "boss_max_hp": boss_max,
        "killed": boss_hp <= 0,
    }


def build_team_stats(
    team_cards: list[dict[str, Any]],
    equipment: list[dict[str, Any]],
) -> tuple[list[DerivedStats], list[dict[str, Any]]]:
    equip_map: dict[int, list[dict[str, Any]]] = {}
    for item in equipment:
        equip_map.setdefault(int(item.get("equipped_card_id") or 0), []).append(item)

    bond_pack = summarize_team_bonds(team_cards[0], team_cards[1:])[0] if team_cards else {"active": [], "near": []}
    active_keys = {bond["key"] for bond in bond_pack["active"]}
    near_keys = {bond["key"] for bond in bond_pack["near"]}
    source_counts = Counter(str(card.get("source_user_id") or "") for card in team_cards)

    team: list[DerivedStats] = []
    for index, card in enumerate(team_cards):
        level = max(1, int(card.get("level") or 1))
        star = max(1, int(card.get("star") or 1))
        growth_tier = min(3, (level - 1) // 10)
        tier = min(4, star + growth_tier)
        stats = DerivedStats(
            card_id=int(card["id"]),
            name=card["source_name"],
            source_name=card["source_name"],
            source_user_id=card["source_user_id"],
            rarity=card["rarity"],
            job=card["job"],
            passive_key=card["passive_key"],
            tags=list(card.get("tags", [])),
            max_hp=int(card["hp"] + (level - 1) * card["growth_hp"]),
            atk=int(card["atk"] + (level - 1) * card["growth_atk"]),
            defense=int(card["defense"] + (level - 1) * card["growth_defense"]),
            speed=int(card["speed"] + (level - 1) * card["growth_speed"]),
            current_hp=0,
            star=tier,
            position=index,
        )

        for item in equip_map.get(int(card["id"]), []):
            main_key = str(item.get("main_stat_type") or "")
            main_value = item.get("main_stat_value") or 0
            apply_affix(
                stats,
                {
                    "key": main_key,
                    "label": item["main_stat_label"],
                    "kind": "ratio" if main_key in {"crit_rate", "ignore_def", "regen"} else "flat",
                    "value": main_value,
                },
            )
            _apply_job_affinity(stats, card["job"], main_key, main_value)
            for affix in item.get("affixes", []):
                apply_affix(stats, affix)
                _apply_job_affinity(stats, card["job"], str(affix.get("key") or ""), affix.get("value") or 0)

        stat_tier_bonus = 1.0 + 0.03 * (tier - 1)
        stats.max_hp = int(round(stats.max_hp * stat_tier_bonus))
        stats.atk = int(round(stats.atk * stat_tier_bonus))
        stats.defense = int(round(stats.defense * stat_tier_bonus))
        stats.speed = int(round(stats.speed * stat_tier_bonus))

        tag_set = set(stats.tags)
        if "夜猫子" in tag_set:
            stats.speed += 4
            stats.crit_rate += 0.02
        if "高频王" in tag_set:
            stats.atk += 4
        if "复读怪" in tag_set:
            stats.crit_rate += 0.02
        if "表情包" in tag_set:
            stats.dodge_bonus += 0.04
            stats.crit_rate += 0.01
        if "艾特狂魔" in tag_set:
            stats.ignore_def_pct += 0.04
        if "问号王" in tag_set:
            stats.speed += 3
            stats.ignore_def_pct += 0.02
        if "省略号大师" in tag_set:
            stats.regen_pct += 0.03
        if "潜水人机" in tag_set:
            stats.max_hp = int(round(stats.max_hp * 1.04))

        if index == 0:
            stats.max_hp = int(round(stats.max_hp * 1.08))
            stats.defense = int(round(stats.defense * 1.05))
            stats.shield += stats.max_hp * 0.06
        elif index == 1:
            stats.atk = int(round(stats.atk * 1.05))
            stats.crit_rate += 0.03
        elif index == 2:
            stats.speed = int(round(stats.speed * 1.06))
            stats.ignore_def_pct += 0.03

        if "night_repeat" in active_keys or "night_repeat" in near_keys:
            ratio = 1.0 if "night_repeat" in active_keys else 0.5
            stats.speed += int(round(4 * ratio))
            stats.crit_rate += 0.03 * ratio
            if ratio >= 1.0 and (index == 0 or {"夜猫子", "复读怪"}.issubset(tag_set)):
                stats.notes.append("night_repeat")
        if "high_at" in active_keys or "high_at" in near_keys:
            ratio = 1.0 if "high_at" in active_keys else 0.5
            stats.ignore_def_pct += 0.12 * ratio
        if "emoji_trick" in active_keys or "emoji_trick" in near_keys:
            ratio = 1.0 if "emoji_trick" in active_keys else 0.5
            stats.dodge_bonus += 0.18 * ratio
        if "question_control" in active_keys or "question_control" in near_keys:
            ratio = 1.0 if "question_control" in active_keys else 0.5
            if stats.passive_key == "controller":
                stats.speed += int(round(3 * ratio))
                stats.defense += int(round(6 * ratio))
        if "ellipsis_guard" in active_keys or "ellipsis_guard" in near_keys:
            ratio = 1.0 if "ellipsis_guard" in active_keys else 0.5
            if stats.passive_key == "tank":
                stats.regen_pct += 0.04 * ratio
                stats.shield += stats.max_hp * 0.04 * ratio

        source_count = source_counts.get(str(card.get("source_user_id") or ""), 0)
        if source_count >= 2:
            team_bonus = 1.0 + min(0.09, 0.03 * (source_count - 1))
            stats.max_hp = int(round(stats.max_hp * team_bonus))
            stats.atk = int(round(stats.atk * team_bonus))
            stats.defense = int(round(stats.defense * team_bonus))
            stats.speed = int(round(stats.speed * team_bonus))

        if len(equip_map.get(int(card["id"]), [])) >= 2:
            stats.max_hp = int(round(stats.max_hp * 1.02))
            stats.atk = int(round(stats.atk * 1.02))
            stats.defense = int(round(stats.defense * 1.02))
            stats.speed = int(round(stats.speed * 1.02))

        if stats.passive_key == "berserker":
            stats.atk = int(round(stats.atk * (1 + 0.02 * growth_tier)))
            stats.crit_rate += 0.01 * growth_tier
        elif stats.passive_key == "speedster":
            stats.speed = int(round(stats.speed * (1 + 0.02 * growth_tier)))
            stats.crit_rate += 0.01 * growth_tier
        elif stats.passive_key == "controller":
            stats.defense = int(round(stats.defense * (1 + 0.02 * growth_tier)))
            stats.ignore_def_pct += 0.01 * growth_tier
        elif stats.passive_key == "tank":
            stats.max_hp = int(round(stats.max_hp * (1 + 0.03 * growth_tier)))
            stats.shield += stats.max_hp * 0.02 * growth_tier
        elif stats.passive_key == "counter":
            stats.defense = int(round(stats.defense * (1 + 0.02 * growth_tier)))
            stats.crit_rate += 0.01 * growth_tier
        elif stats.passive_key == "trickster":
            stats.speed = int(round(stats.speed * (1 + 0.02 * growth_tier)))
            stats.dodge_bonus += 0.03 * growth_tier

        stats.current_hp = float(stats.max_hp)
        if stats.passive_key == "tank":
            stats.shield += stats.max_hp * 0.12
            if index == 0:
                stats.shield += stats.max_hp * 0.06
        team.append(stats)

    return team, bond_pack["active"]


def _apply_job_affinity(stats: DerivedStats, job: str, key: str, value: Any) -> None:
    affinity = JOB_AFFINITY.get(job, set())
    if key not in affinity:
        return
    if key == "hp_flat":
        stats.max_hp = int(round(stats.max_hp * 1.04))
    elif key == "atk_flat":
        stats.atk = int(round(stats.atk * 1.04))
    elif key == "def_flat":
        stats.defense = int(round(stats.defense * 1.04))
    elif key == "spd_flat":
        stats.speed = int(round(stats.speed * 1.04))
    elif key == "crit_rate":
        stats.crit_rate += 0.01
    elif key == "ignore_def":
        stats.ignore_def_pct += 0.01
    elif key == "regen":
        stats.regen_pct += 0.01


def alive_actors(
    left_team: list[DerivedStats],
    right_team: list[DerivedStats],
    rng: random.Random,
) -> list[tuple[str, DerivedStats]]:
    actors = [("left", card) for card in left_team if card.current_hp > 0]
    actors.extend(("right", card) for card in right_team if card.current_hp > 0)
    rng.shuffle(actors)
    actors.sort(key=lambda item: (item[1].speed, rng.random()), reverse=True)
    return actors


def team_alive(team: list[DerivedStats]) -> bool:
    return any(card.current_hp > 0 for card in team)


def first_alive(team: list[DerivedStats]) -> DerivedStats | None:
    for card in team:
        if card.current_hp > 0:
            return card
    return None


def do_attack(
    actor: DerivedStats,
    target: DerivedStats,
    rng: random.Random,
    round_no: int,
    primary_swing: bool,
    damage_scale: float = 1.0,
) -> str:
    dodge_rate = target.dodge_bonus if round_no == 1 else 0.0
    if target.position == 2:
        dodge_rate += 0.03
    if target.passive_key == "trickster" and not target.used_trickster_save:
        dodge_rate += 0.22
    if dodge_rate > 0 and rng.random() < dodge_rate:
        if target.passive_key == "trickster" and not target.used_trickster_save:
            target.used_trickster_save = True
            target.next_attack_force_crit = True
        return f"{actor.name} 出手了，但 {target.name} 闪开了。"

    attack_power = float(actor.atk)
    defense_power = float(target.defense) * (1 - _clamp(actor.ignore_def_pct, 0.0, 0.8))
    speed_gap = _clamp((actor.speed - target.speed) / 220.0, -0.08, 0.12)
    attack_power *= 1.0 + speed_gap

    if actor.position == 0:
        attack_power *= 1.03
    elif actor.position == 1:
        attack_power *= 1.04
    elif actor.position == 2:
        attack_power *= 1.05

    if actor.passive_key == "berserker" and actor.current_hp <= actor.max_hp * 0.5:
        attack_power *= 1.18
    raw_damage = max(18.0, attack_power * 1.14 - defense_power * 0.42)
    if actor.passive_key == "speedster" and round_no == 1 and primary_swing:
        raw_damage *= 1.20
    if target.passive_key == "controller" and round_no <= 2:
        raw_damage *= 0.88
    if actor.passive_key == "counter" and round_no >= 4:
        raw_damage *= 1.04
    raw_damage *= damage_scale
    crit = actor.next_attack_force_crit or rng.random() < actor.crit_rate
    actor.next_attack_force_crit = False
    if crit:
        raw_damage *= actor.crit_damage
    damage = apply_damage(target, raw_damage)
    result = f"{actor.name} 对 {target.name} 打出了 {damage} 伤害"
    if crit:
        result += "，还是暴击。"
    else:
        result += "。"
    if target.passive_key == "counter" and target.current_hp > 0 and rng.random() < (0.25 + 0.02 * target.star):
        counter_damage = max(1, int(round(damage * 0.18)))
        actor.current_hp = max(0.0, actor.current_hp - counter_damage)
        result += f" {target.name} 反弹了 {counter_damage} 点。"
    return result


def apply_damage(target: DerivedStats, damage: float) -> int:
    before = float(target.current_hp)
    remaining = float(damage)
    if target.shield > 0:
        absorbed = min(target.shield, remaining)
        target.shield -= absorbed
        remaining -= absorbed
    if remaining > 0:
        target.current_hp = max(0.0, target.current_hp - remaining)
    return int(round(max(0.0, before - target.current_hp)))
