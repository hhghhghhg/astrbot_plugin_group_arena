from __future__ import annotations

import random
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
    shield: float = 0.0
    crit_rate: float = 0.12
    crit_damage: float = 1.55
    ignore_def_pct: float = 0.0
    regen_pct: float = 0.0
    dodge_bonus: float = 0.0
    used_trickster_save: bool = False
    next_attack_force_crit: bool = False
    notes: list[str] = field(default_factory=list)


def summarize_team_bonds(front_card: dict[str, Any], other_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cards = [front_card] + [card for card in other_cards if card]
    tags = {tag for card in cards for tag in card.get("tags", [])}
    jobs = {card.get("job") for card in cards}
    source_counts: dict[str, int] = {}
    for card in cards:
        source_counts[card["source_user_id"]] = source_counts.get(card["source_user_id"], 0) + 1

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

    for round_no in range(1, 7):
        if not team_alive(left_team) or not team_alive(right_team):
            break
        events: list[str] = []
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
                event = do_attack(actor, target, rng, round_no, swing_idx == 0)
                events.append(event)
                if target.current_hp <= 0:
                    events.append(f"{target.name} 倒下了。")
        for card in left_team + right_team:
            if card.current_hp > 0 and card.regen_pct > 0:
                heal = card.max_hp * card.regen_pct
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
) -> dict[str, Any]:
    rng = random.Random(seed)
    team, bonds = build_team_stats(team_cards, equipment)
    boss_hp = float(boss_state["current_hp"])
    boss_max = int(boss_state["max_hp"])
    boss_atk = float(boss_state["attack"])
    boss_def = float(boss_state["defense"])
    rounds: list[dict[str, Any]] = []
    total_damage = 0

    for round_no in range(1, 7):
        if boss_hp <= 0 or not team_alive(team):
            break
        events: list[str] = []
        actors = [card for card in team if card.current_hp > 0]
        rng.shuffle(actors)
        actors.sort(key=lambda card: (card.speed, rng.random()), reverse=True)

        for actor in actors:
            if boss_hp <= 0:
                break
            swings = 2 if round_no == 1 and "night_repeat" in actor.notes else 1
            for _ in range(swings):
                damage = max(20.0, actor.atk * 1.14 - boss_def * (1 - min(0.8, actor.ignore_def_pct)) * 0.42)
                crit = actor.next_attack_force_crit or rng.random() < actor.crit_rate
                actor.next_attack_force_crit = False
                if actor.passive_key == "speedster" and round_no == 1:
                    damage *= 1.25
                if actor.passive_key == "berserker" and actor.current_hp <= actor.max_hp * 0.5:
                    damage *= 1.18
                if crit:
                    damage *= actor.crit_damage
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
        hurt = apply_damage(target, incoming)
        events.append(f"Boss 反手打了 {target.name} {hurt} 伤害。")
        for card in team:
            if card.current_hp > 0 and card.regen_pct > 0:
                heal = card.max_hp * card.regen_pct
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

    active_bonds = summarize_team_bonds(team_cards[0], team_cards[1:])[0]["active"] if team_cards else []
    team: list[DerivedStats] = []
    for card in team_cards:
        stats = DerivedStats(
            card_id=int(card["id"]),
            name=card["source_name"],
            source_name=card["source_name"],
            source_user_id=card["source_user_id"],
            rarity=card["rarity"],
            job=card["job"],
            passive_key=card["passive_key"],
            tags=list(card.get("tags", [])),
            max_hp=int(card["hp"] + (card["level"] - 1) * card["growth_hp"]),
            atk=int(card["atk"] + (card["level"] - 1) * card["growth_atk"]),
            defense=int(card["defense"] + (card["level"] - 1) * card["growth_defense"]),
            speed=int(card["speed"] + (card["level"] - 1) * card["growth_speed"]),
            current_hp=0,
        )
        for item in equip_map.get(int(card["id"]), []):
            apply_affix(
                stats,
                {
                    "key": item["main_stat_type"],
                    "label": item["main_stat_label"],
                    "kind": "ratio" if item["main_stat_type"] in {"crit_rate", "ignore_def", "regen"} else "flat",
                    "value": item["main_stat_value"],
                },
            )
            for affix in item.get("affixes", []):
                apply_affix(stats, affix)
        if any(bond["key"] == "same_source" for bond in active_bonds):
            stats.max_hp = int(round(stats.max_hp * 1.06))
            stats.atk = int(round(stats.atk * 1.06))
            stats.defense = int(round(stats.defense * 1.06))
            stats.speed = int(round(stats.speed * 1.06))
        if any(bond["key"] == "high_at" for bond in active_bonds):
            stats.ignore_def_pct += 0.12
        if any(bond["key"] == "ellipsis_guard" for bond in active_bonds) and stats.passive_key == "tank":
            stats.regen_pct += 0.04
        if any(bond["key"] == "question_control" for bond in active_bonds) and stats.passive_key == "controller":
            stats.notes.append("question_control")
        if any(bond["key"] == "emoji_trick" for bond in active_bonds) and stats.passive_key == "trickster":
            stats.dodge_bonus += 0.18
        if "夜猫子" in stats.tags and "复读怪" in stats.tags:
            stats.notes.append("night_repeat")
        stats.current_hp = float(stats.max_hp)
        if stats.passive_key == "tank":
            stats.shield += stats.max_hp * 0.12
        team.append(stats)
    return team, active_bonds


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


def do_attack(actor: DerivedStats, target: DerivedStats, rng: random.Random, round_no: int, primary_swing: bool) -> str:
    dodge_rate = target.dodge_bonus if round_no == 1 else 0.0
    if target.passive_key == "trickster" and not target.used_trickster_save:
        dodge_rate += 0.22
    if dodge_rate > 0 and rng.random() < dodge_rate:
        if target.passive_key == "trickster" and not target.used_trickster_save:
            target.used_trickster_save = True
            target.next_attack_force_crit = True
        return f"{actor.name} 出手了，但 {target.name} 闪开了。"

    attack_power = float(actor.atk)
    defense_power = float(target.defense) * (1 - min(0.8, actor.ignore_def_pct))
    if actor.passive_key == "berserker" and actor.current_hp <= actor.max_hp * 0.5:
        attack_power *= 1.18
    raw_damage = max(20.0, attack_power * 1.18 - defense_power * 0.45)
    if actor.passive_key == "speedster" and round_no == 1 and primary_swing:
        raw_damage *= 1.25
    if target.passive_key == "controller" and round_no <= 2:
        raw_damage *= 0.88
    crit = actor.next_attack_force_crit or rng.random() < actor.crit_rate
    actor.next_attack_force_crit = False
    if crit:
        raw_damage *= actor.crit_damage
    damage = apply_damage(target, raw_damage)
    result = f"{actor.name} 对 {target.name} 打出 {damage} 伤害"
    if crit:
        result += "，还是暴击。"
    else:
        result += "。"
    if target.passive_key == "counter" and target.current_hp > 0 and rng.random() < 0.25:
        counter_damage = max(1, int(round(damage * 0.18)))
        actor.current_hp = max(0.0, actor.current_hp - counter_damage)
        result += f" {target.name} 反弹了 {counter_damage} 点。"
    return result


def apply_damage(target: DerivedStats, damage: float) -> int:
    remaining = float(damage)
    if target.shield > 0:
        absorbed = min(target.shield, remaining)
        target.shield -= absorbed
        remaining -= absorbed
    if remaining > 0:
        target.current_hp = max(0.0, target.current_hp - remaining)
    return int(round(damage))
