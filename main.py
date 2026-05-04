from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import mimetypes
import random
import re
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

try:  # AstrBot may load the module directly.
    from .battle import simulate_boss_team, simulate_pvp_team, summarize_team_bonds
    from .catalog import (
        ACCESSORY_NAMES,
        ARMOR_NAMES,
        BATTLE_LOSE_LINES,
        BATTLE_WIN_LINES,
        BOSS_LINES,
        BOSS_TEMPLATES,
        CAPTURE_HEADLINES,
        DRAW_LINES,
        EQUIPMENT_RARITY_WEIGHTS,
        JOB_DEFS,
        PASSIVE_TEXT,
        RARITY_MULTIPLIERS,
        RARITY_ORDER,
        SLOT_MAIN_STATS,
        SeasonInfo,
        current_season,
        default_tags_for_job,
        generate_equipment,
        passive_name,
        passive_text,
        pick_job,
        roll_card_rarity,
        roll_equipment_rarity,
        summarize_affix,
        weighted_choice,
        boss_for_day,
        tower_for_floor,
    )
    from .renderer import ArenaRenderer
    from .storage import ArenaStorage
except ImportError:  # pragma: no cover
    from battle import simulate_boss_team, simulate_pvp_team, summarize_team_bonds
    from catalog import (
        ACCESSORY_NAMES,
        ARMOR_NAMES,
        BATTLE_LOSE_LINES,
        BATTLE_WIN_LINES,
        BOSS_LINES,
        BOSS_TEMPLATES,
        CAPTURE_HEADLINES,
        DRAW_LINES,
        EQUIPMENT_RARITY_WEIGHTS,
        JOB_DEFS,
        PASSIVE_TEXT,
        RARITY_MULTIPLIERS,
        RARITY_ORDER,
        SLOT_MAIN_STATS,
        SeasonInfo,
        current_season,
        default_tags_for_job,
        generate_equipment,
        passive_name,
        passive_text,
        pick_job,
        roll_card_rarity,
        roll_equipment_rarity,
        summarize_affix,
        weighted_choice,
        boss_for_day,
        tower_for_floor,
    )
    from renderer import ArenaRenderer
    from storage import ArenaStorage


PLUGIN_NAME = "astrbot_plugin_group_arena"
COMMANDS = {
    "抓群友",
    "我的卡组",
    "卡详情",
    "出战",
    "挑战",
    "签到",
    "训练",
    "探索",
    "闯塔",
    "每日任务",
    "任务领取",
    "升星",
    "抽装备",
    "背包",
    "装备",
    "强化",
    "分解",
    "羁绊",
    "图鉴",
    "排行榜",
    "赛季",
    "世界boss",
    "打boss",
}


@register(PLUGIN_NAME, "Codex", "抓群友、挑战、抽装备、打世界Boss的群聊小游戏", "0.1.0")
class GroupArenaPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.plugin_dir = Path(__file__).resolve().parent
        self.data_dir = self.plugin_dir / "data"
        self.render_dir = self.data_dir / "renders"
        self.avatar_dir = self.data_dir / "avatars"
        self.history_dir = self.data_dir / "history"
        self.asset_dir = self.plugin_dir / "assets"
        for path in (self.data_dir, self.render_dir, self.avatar_dir, self.history_dir, self.asset_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.storage = ArenaStorage(self.data_dir / "group_arena.db")
        self.renderer = ArenaRenderer(
            self.plugin_dir,
            width=self._int_conf("render_width", 960),
            scale=self._int_conf("render_scale", 2),
        )
        self._locks: dict[str, asyncio.Lock] = {}
        self._rng = random.Random()
        self._default_avatar = self.asset_dir / "default_avatar.svg"

    async def initialize(self):
        self._ensure_default_assets()
        logger.info("[群友斗兽场] 插件已初始化")

    async def terminate(self):
        await self.renderer.close()
        logger.info("[群友斗兽场] 插件已停止")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def cache_group_message(self, event: AstrMessageEvent):
        try:
            group_id = self._group_id(event)
            sender_id = str(event.get_sender_id() or "")
            if not group_id or not sender_id:
                return
            sender_name = self._safe_name(event.get_sender_name() or sender_id)
            parts = self._event_to_parts(event)
            text = self._message_parts_to_text(parts)
            if not text:
                return
            now_ts = int(time.time())
            flags = self._component_flags(parts)
            message_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
            payload = {
                "group_id": group_id,
                "message_id": message_id,
                "sender_id": sender_id,
                "nickname": sender_name,
                "timestamp": now_ts,
                "plain_text": text[:600],
                "image_count": sum(1 for part in parts if part.get("type") == "image"),
                "at_count": sum(1 for part in parts if part.get("type") == "at"),
                "component_flags": ",".join(sorted(flags)),
                "source": "event",
                "fingerprint": self._message_fingerprint(sender_id, now_ts, text),
            }
            await asyncio.gather(
                asyncio.to_thread(self.storage.cache_message, payload),
                self._store_astrbot_history(event, group_id, sender_id, sender_name, parts),
                return_exceptions=True,
            )
        except Exception as exc:
            logger.debug(f"[群友斗兽场] 缓存消息失败: {exc}")

    @filter.command("抓群友", alias={"斗兽场抓群友"})
    async def cmd_capture(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return

        async with self._group_lock(group_id):
            try:
                player = self._ensure_player(event)
                if player["capture_used"] >= self._daily_limit("daily_capture_limit", 3):
                    yield event.plain_result("今天抓群友次数用完了。")
                    return

                messages = await self._collect_messages(
                    event,
                    days=self._int_conf("history_days", 7),
                    max_messages=1200,
                )
                active_pool = self._build_capture_pool(messages)
                if not active_pool:
                    yield event.plain_result("最近聊天不够，抓不到人。")
                    return

                target = self._weighted_pick(active_pool, key="weight")
                avatar_path = await self._ensure_avatar(target["sender_id"], target["nickname"])
                card = self._create_card_from_target(target, player["user_id"], group_id, avatar_path)
                if not player.get("main_card_id"):
                    self.storage.set_team(group_id, player["user_id"], card["id"], None, None)
                self.storage.patch_player(
                    group_id,
                    player["user_id"],
                    {"capture_used": player["capture_used"] + 1},
                )
                self._mission_progress(group_id, player["user_id"], "capture", 1)
                result = {
                    "headline": self._rng.choice(CAPTURE_HEADLINES),
                    "background": self._asset_data_url("bg_capture"),
                    "card": self._card_view_data(card, self._file_to_data_url(avatar_path), equipped=[]),
                    "pool_size": len(active_pool),
                    "result": self._result_banner(
                        tone="rare" if card["rarity"] in {"史诗", "传说"} else "success",
                        kicker="CAPTURE SUCCESS",
                        value=f"{card['rarity']} {card['job']}",
                        note=card.get("passive_text") or passive_text(card["passive_key"]),
                        chips=[
                            {"label": "等级", "value": f"Lv.{card.get('level', 1)}"},
                            {"label": "星级", "value": f"★{card.get('star', 1)}"},
                            {"label": "活跃池", "value": str(len(active_pool))},
                        ],
                    ),
                }
                image = await self._render_image("capture", result, f"capture_{group_id}_{card['id']}")
                if image:
                    yield event.chain_result([image])
                else:
                    yield event.plain_result(self._capture_text(card))
            except Exception as exc:
                logger.exception("[群友斗兽场] 抓群友失败")
                yield event.plain_result(f"抓群友失败：{type(exc).__name__}: {exc}")

    @filter.command("我的卡组", alias={"斗兽场卡组", "斗兽场我的卡组"})
    async def cmd_my_deck(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        page = self._parse_int(tokens[1] if len(tokens) > 1 else None) or 1
        async for item in self._render_deck_like(event, mode="deck", page=page):
            yield item

    @filter.command("卡详情", alias={"斗兽场卡详情"})
    async def cmd_card_detail(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        ref = self._parse_int(tokens[1] if len(tokens) > 1 else None)
        if ref is None:
            yield event.plain_result("用法：/卡详情 <序号>")
            return
        card = self._resolve_card_ref(event, ref)
        if not card:
            yield event.plain_result("没找到这张卡。")
            return
        async for item in self._render_deck_like(event, mode="detail", card=card):
            yield item

    @filter.command("出战", alias={"斗兽场出战"})
    async def cmd_set_team(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        if len(tokens) == 1:
            async for item in self._render_deck_like(event, mode="deck"):
                yield item
            return
        refs = [self._parse_int(token) for token in tokens[1:4]]
        refs = [ref for ref in refs if ref is not None]
        if not refs:
            yield event.plain_result("用法：/出战 <卡1序号> [卡2序号] [卡3序号]")
            return
        group_id = self._group_id(event)
        player = self._ensure_player(event)
        cards = self.storage.list_cards(group_id, player["user_id"])
        if not cards:
            yield event.plain_result("你还没有卡。")
            return
        chosen = []
        for ref in refs[:3]:
            card = self._resolve_card_ref(event, ref)
            if not card or card["owner_user_id"] != player["user_id"]:
                yield event.plain_result("有卡序号不属于你，或者不存在。")
                return
            if card["id"] not in [c["id"] for c in chosen]:
                chosen.append(card)
        while len(chosen) < 3 and len(chosen) < len(cards):
            for card in cards:
                if card["id"] not in [c["id"] for c in chosen]:
                    chosen.append(card)
                    if len(chosen) == 3:
                        break
        main_id = chosen[0]["id"] if chosen else None
        sup1 = chosen[1]["id"] if len(chosen) > 1 else None
        sup2 = chosen[2]["id"] if len(chosen) > 2 else None
        self.storage.set_team(group_id, player["user_id"], main_id, sup1, sup2)
        names = " / ".join(card["source_name"] for card in chosen) if chosen else "空"
        yield event.plain_result(f"已设置出战队伍：{names}")

    @filter.command("挑战", alias={"斗兽场挑战", "直接挑战", "开打", "决斗"})
    async def cmd_challenge(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        target_user_id = self._extract_target_user_id(event)
        if not target_user_id:
            yield event.plain_result("用法：/挑战 @某人")
            return
        if str(target_user_id) == str(event.get_sender_id() or ""):
            yield event.plain_result("不能挑战自己。")
            return

        async with self._group_lock(group_id):
            try:
                player = self._ensure_player(event)
                if player["challenge_used"] >= self._daily_limit("daily_challenge_limit", 5):
                    yield event.plain_result("今天挑战次数用完了。")
                    return

                attacker_cards = self._get_team_cards(group_id, player["user_id"])
                defender_player = self._ensure_player_by_id(group_id, target_user_id, self._extract_target_name(event, target_user_id))
                defender_cards = self._get_team_cards(group_id, target_user_id)
                if not attacker_cards or not defender_cards:
                    yield event.plain_result("双方都得有卡并且设置队伍。")
                    return

                attacker_equipment = self._get_equipment_for_cards([card["id"] for card in attacker_cards])
                defender_equipment = self._get_equipment_for_cards([card["id"] for card in defender_cards])
                seed = self._seed_for_battle(group_id, player["user_id"], target_user_id)
                result = simulate_pvp_team(
                    attacker_cards,
                    attacker_equipment,
                    defender_cards,
                    defender_equipment,
                    seed,
                )
                winner = result["winner"]
                win = winner == "left"
                draw = winner == "draw"
                reward = self._challenge_reward(result, win, draw, player)
                reward_gold = int(reward["gold"])
                reward_points = int(reward["points"])
                if win:
                    streak = int(player["streak"]) + 1
                    self.storage.patch_player(
                        group_id,
                        player["user_id"],
                        {
                            "gold": int(player["gold"]) + reward_gold,
                            "season_points": int(player["season_points"]) + reward_points,
                            "wins": int(player["wins"]) + 1,
                            "losses": int(player["losses"]),
                            "streak": streak,
                            "best_streak": max(int(player["best_streak"]), streak),
                            "challenge_used": int(player["challenge_used"]) + 1,
                        },
                    )
                    self.storage.patch_player(
                        group_id,
                        target_user_id,
                        {
                            "season_points": int(defender_player["season_points"]) + 3,
                            "losses": int(defender_player["losses"]) + 1,
                            "streak": 0,
                        },
                    )
                elif draw:
                    self.storage.patch_player(
                        group_id,
                        player["user_id"],
                        {
                            "gold": int(player["gold"]) + reward_gold,
                            "season_points": int(player["season_points"]) + reward_points,
                            "challenge_used": int(player["challenge_used"]) + 1,
                            "streak": 0,
                        },
                    )
                else:
                    self.storage.patch_player(
                        group_id,
                        player["user_id"],
                        {
                            "gold": int(player["gold"]) + reward_gold,
                            "season_points": int(player["season_points"]) + reward_points,
                            "losses": int(player["losses"]) + 1,
                            "streak": 0,
                            "challenge_used": int(player["challenge_used"]) + 1,
                        },
                    )
                    self.storage.patch_player(
                        group_id,
                        target_user_id,
                        {
                            "season_points": int(defender_player["season_points"]) + 7,
                            "wins": int(defender_player["wins"]) + 1,
                            "streak": int(defender_player["streak"]) + 1,
                            "best_streak": max(int(defender_player["best_streak"]), int(defender_player["streak"]) + 1),
                        },
                    )

                render = {
                    "background": self._asset_data_url("bg_battle"),
                    "default_avatar": self._file_to_data_url(self._default_avatar),
                    "title": "挑战战报",
                    "winner": "left" if win else "right" if winner == "right" else "draw",
                    "left": {"cards": [self._battle_card_view_data(card) for card in result["left"]["cards"]]},
                    "right": {"cards": [self._battle_card_view_data(card) for card in result["right"]["cards"]]},
                    "rounds": result["rounds"],
                    "line": reward["line"],
                    "season_points": int(player["season_points"]) + reward_points,
                    "reward": f"{'胜利' if win else '失败' if not draw else '平局'} +{reward_gold}金币 +{reward_points}赛季分",
                    "result": self._result_banner(
                        tone="success" if win else "fail" if not draw else "neutral",
                        kicker="MATCH RESULT",
                        value=f"{'胜利' if win else '平局' if draw else '战败'} · +{reward_gold} 金币 / +{reward_points} 分",
                        note=reward["line"],
                        chips=[
                            {"label": "回合", "value": str(len(result["rounds"]))},
                            {"label": "连胜", "value": str(int(player["streak"]) + 1 if win else 0)},
                            {"label": "我方血", "value": str(int(result["left"]["cards"][0]["current_hp"]) if result["left"]["cards"] else 0)},
                            {"label": "对方血", "value": str(int(result["right"]["cards"][0]["current_hp"]) if result["right"]["cards"] else 0)},
                        ],
                    ),
                }
                image = await self._render_image("battle", render, f"battle_{group_id}_{player['user_id']}_{target_user_id}")
                if image:
                    yield event.chain_result([image])
                else:
                    yield event.plain_result(self._battle_text(result, attacker_cards, defender_cards, win, draw))
            except Exception as exc:
                logger.exception("[群友斗兽场] 挑战失败")
                yield event.plain_result(f"挑战失败：{type(exc).__name__}: {exc}")

    @filter.command("签到", alias={"斗兽场签到", "每日补给"})
    async def cmd_checkin(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            today = self._daily_reset_key()
            if str(player.get("last_checkin_key") or "") == today:
                yield event.plain_result("今天已经领过补给了，明天再来薅。")
                return
            gold = self._rng.randint(90, 140)
            scrap = self._rng.randint(18, 32)
            if int(player.get("streak") or 0) >= 3:
                gold += 25
            updated = self.storage.patch_player(
                group_id,
                player["user_id"],
                {
                    "gold": int(player["gold"]) + gold,
                    "scrap": int(player["scrap"]) + scrap,
                    "season_points": int(player["season_points"]) + 3,
                    "last_checkin_key": today,
                },
            )
            payload = {
                "background": self._asset_data_url("bg_capture"),
                "title": "每日补给",
                "headline": self._rng.choice(["今天的补给箱看起来像样多了。", "后勤给你塞了一包资源。", "签到成功，钱包终于不是空的。"]),
                "rows": [
                    {"label": "金币", "value": f"+{gold}"},
                    {"label": "强化零件", "value": f"+{scrap}"},
                    {"label": "赛季分", "value": "+3"},
                ],
                "footer": f"当前金币 {updated['gold']}，零件 {updated['scrap']}。",
                "player": self._player_panel(updated),
                "result": self._result_banner(
                    tone="success",
                    kicker="DAILY SUPPLY",
                    value=f"+{gold} 金币 / +{scrap} 零件",
                    note="赛季分 +3 · 补给已入账",
                    chips=[
                        {"label": "今日补给", "value": "已领取"},
                        {"label": "当前金币", "value": str(updated["gold"])},
                        {"label": "当前零件", "value": str(updated["scrap"])},
                    ],
                ),
            }
            image = await self._render_image("activity", payload, f"checkin_{group_id}_{player['user_id']}")
            if image:
                yield event.chain_result([image])
            else:
                yield event.plain_result(f"签到成功：金币 +{gold}，零件 +{scrap}，赛季分 +3。")

    @filter.command("训练", alias={"斗兽场训练", "升级"})
    async def cmd_train(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        ref = self._parse_int(tokens[1] if len(tokens) > 1 else None)
        if ref is None:
            yield event.plain_result("用法：/训练 <卡序号>")
            return
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            card = self._resolve_card_ref(event, ref)
            if not card or card["owner_user_id"] != player["user_id"]:
                yield event.plain_result("没找到这张卡，去 /我的卡组 看序号。")
                return
            level = int(card["level"])
            if level >= self._int_conf("max_card_level", 30):
                yield event.plain_result("这张卡已经练到当前上限了。")
                return
            cost_gold = 60 + level * 18
            cost_scrap = 10 + level * 3
            if int(player["gold"]) < cost_gold or int(player["scrap"]) < cost_scrap:
                yield event.plain_result(f"资源不够：需要金币 {cost_gold}、零件 {cost_scrap}。")
                return
            updated_player = self.storage.patch_player(
                group_id,
                player["user_id"],
                {
                    "gold": int(player["gold"]) - cost_gold,
                    "scrap": int(player["scrap"]) - cost_scrap,
                },
            )
            next_level = level + 1
            train_plan = self._training_growth_plan(card, group_id, player["user_id"])
            growth_patch = {
                "level": next_level,
                "growth_hp": int(card["growth_hp"]) + int(train_plan["growth"].get("growth_hp", 0)),
                "growth_atk": int(card["growth_atk"]) + int(train_plan["growth"].get("growth_atk", 0)),
                "growth_defense": int(card["growth_defense"]) + int(train_plan["growth"].get("growth_defense", 0)),
                "growth_speed": int(card["growth_speed"]) + int(train_plan["growth"].get("growth_speed", 0)),
            }
            updated_card = self.storage.patch_card(card["id"], growth_patch)
            star_before = int(card.get("star") or 1)
            star_after = star_before
            if next_level % 10 == 0 and star_before < 5:
                star_after = star_before + 1
                updated_card = self.storage.patch_card(card["id"], {"star": star_after})
            growth_text = self._growth_delta_text(train_plan["growth"])
            payload = {
                "background": self._asset_data_url("bg_battle"),
                "title": "训练完成",
                "headline": train_plan["line"],
                "rows": [
                    {"label": "等级", "value": f"Lv.{level} → Lv.{next_level} / ★{star_before} → ★{star_after}" if star_after != star_before else f"Lv.{level} → Lv.{next_level} / ★{star_after}"},
                    {"label": "属性提升", "value": growth_text},
                    {"label": "消耗", "value": f"金币 {cost_gold} / 零件 {cost_scrap}"},
                ],
                "footer": f"余额 {updated_player['gold']} 金币 / {updated_player['scrap']} 零件。{train_plan['tip']}",
                "player": self._player_panel(updated_player),
                "result": self._result_banner(
                    tone="rare" if star_after != star_before else "success",
                    kicker="TRAIN COMPLETE",
                    value=f"Lv.{level} → Lv.{next_level}",
                    note=f"{growth_text} · {train_plan['tip']}",
                    chips=[
                        {"label": "星级", "value": f"★{star_before} → ★{star_after}"},
                        {"label": "消耗", "value": f"{cost_gold}金/{cost_scrap}件"},
                        {"label": "方向", "value": train_plan["focus"][0]},
                    ],
                ),
                "card": self._card_view_data(updated_card, self._avatar_data_url(updated_card["source_user_id"]), []),
            }
            image = await self._render_image("activity", payload, f"train_{group_id}_{player['user_id']}_{card['id']}")
            if image:
                yield event.chain_result([image])
            else:
                yield event.plain_result(f"训练成功：{card['source_name']} Lv.{level} -> Lv.{level + 1}。")

    @filter.command("探索", alias={"斗兽场探索", "巡逻"})
    async def cmd_explore(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            if int(player.get("explore_used") or 0) >= self._daily_limit("daily_explore_limit", 2):
                yield event.plain_result("今天探索次数用完了。")
                return
            team = self._get_team_cards(group_id, player["user_id"])
            if not team:
                yield event.plain_result("你还没有出战队伍，先 /抓群友。")
                return
            reward = self._roll_explore_event(group_id, player, team)
            gold = int(reward["gold"])
            scrap = int(reward["scrap"])
            points = int(reward["points"])
            updated = self.storage.patch_player(
                group_id,
                player["user_id"],
                {
                    "gold": int(player["gold"]) + gold,
                    "scrap": int(player["scrap"]) + scrap,
                    "season_points": int(player["season_points"]) + points,
                    "explore_used": int(player.get("explore_used") or 0) + 1,
                },
            )
            equipment_view = None
            if reward.get("equipment"):
                saved = self.storage.create_equipment({**reward["equipment"], "group_id": group_id, "owner_user_id": player["user_id"]})
                equipment_view = self._equipment_view_data(saved)
            payload = {
                "background": self._asset_data_url("bg_boss"),
                "title": "探索报告",
                "headline": reward["line"],
                "rows": [
                    {"label": "金币", "value": f"+{gold}"},
                    {"label": "强化零件", "value": f"+{scrap}"},
                    {"label": "赛季分", "value": f"+{points}"},
                    {"label": "探索次数", "value": f"{updated.get('explore_used', 0)}/{self._daily_limit('daily_explore_limit', 2)}"},
                    {"label": "探索倾向", "value": reward.get("route", "外环巡逻")},
                    {"label": "队伍评分", "value": str(reward.get("power", 0))},
                ],
                "footer": f"当前金币 {updated['gold']}，零件 {updated['scrap']}。{reward.get('tip', '')}",
                "player": self._player_panel(updated),
                "result": self._result_banner(
                    tone="rare" if equipment_view else "success",
                    kicker="EXPLORE REPORT",
                    value=f"+{gold} 金币 / +{scrap} 零件 / +{points} 分",
                    note=reward["line"],
                    chips=[
                        {"label": "路线", "value": reward.get("route", "外环巡逻")},
                        {"label": "战力", "value": str(reward.get("power", 0))},
                        {"label": "掉落", "value": equipment_view["rarity"] if equipment_view else "无"},
                    ],
                ),
                "cards": [self._card_view_data(card, self._avatar_data_url(card["source_user_id"]), []) for card in team],
                "items": [equipment_view] if equipment_view else [],
            }
            image = await self._render_image("activity", payload, f"explore_{group_id}_{player['user_id']}_{int(time.time())}")
            if image:
                yield event.chain_result([image])
            else:
                yield event.plain_result(f"探索完成：金币 +{gold}，零件 +{scrap}，赛季分 +{points}。")

    @filter.command("闯塔", alias={"斗兽场闯塔", "爬塔", "塔战"})
    async def cmd_tower(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            if int(player.get("tower_used") or 0) >= self._daily_limit("daily_tower_limit", 3):
                yield event.plain_result("今天闯塔次数用完了。")
                return
            team = self._get_team_cards(group_id, player["user_id"])
            if not team:
                yield event.plain_result("你还没有出战队伍，先 /抓群友 或 /出战。")
                return
            reward = self._tower_challenge(group_id, player, team)
            updated = self.storage.patch_player(
                group_id,
                player["user_id"],
                {
                    "gold": int(player["gold"]) + int(reward["gold"]),
                    "scrap": int(player["scrap"]) + int(reward["scrap"]),
                    "season_points": int(player["season_points"]) + int(reward["points"]),
                    "tower_used": int(player.get("tower_used") or 0) + 1,
                    "tower_floor": int(reward["next_floor"]),
                    "tower_best_floor": max(int(player.get("tower_best_floor") or 0), int(reward["clear_floor"])),
                },
            )
            payload = {
                "background": self._asset_data_url("bg_tower"),
                "title": "闯塔战报",
                "headline": reward["headline"],
                "tower": {
                    "floor": reward["floor"],
                    "name": reward["tower_name"],
                    "stage": reward["stage_name"],
                    "hp": reward["tower_hp"],
                    "max_hp": reward["tower_max_hp"],
                    "attack": reward["tower_atk"],
                    "defense": reward["tower_def"],
                    "reward": reward["reward_line"],
                    "win": reward["win"],
                },
                "battle": reward["battle"],
                "rows": reward["rows"],
                "footer": f"当前推进到第 {updated['tower_floor']} 层，历史最高 {updated['tower_best_floor']} 层。",
                "player": self._player_panel(updated),
                "result": self._result_banner(
                    tone="rare" if reward["win"] else "fail",
                    kicker="TOWER RAID",
                    value=f"F{reward['floor']} {'通关' if reward['win'] else '未破'}",
                    note=f"伤害 {reward['damage']} · {reward['reward_line']}",
                    chips=[
                        {"label": "核心", "value": f"{max(0, reward['tower_hp'])}/{reward['tower_max_hp']}"},
                        {"label": "回合", "value": str(len(reward["battle"].get("rounds") or []))},
                        {"label": "下一层", "value": f"F{reward['next_floor']}"},
                    ],
                ),
                "cards": [self._battle_card_view_data(card) for card in reward["battle"]["hero"]["cards"]],
            }
            image = await self._render_image("tower", payload, f"tower_{group_id}_{player['user_id']}_{reward['floor']}")
            if image:
                yield event.chain_result([image])
            else:
                yield event.plain_result(self._tower_text(reward))

    @filter.command("抽装备", alias={"斗兽场抽装备"})
    async def cmd_draw_equipment(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        count = self._parse_int(tokens[1] if len(tokens) > 1 else None) or 1
        if count not in {1, 10}:
            count = 1
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            cost = self._int_conf("draw_cost_single", 120) if count == 1 else self._int_conf("draw_cost_ten", 1080)
            if player["gold"] < cost:
                yield event.plain_result("金币不够。")
                return
            player = self.storage.patch_player(group_id, player["user_id"], {"gold": int(player["gold"]) - cost})
            items = [generate_equipment(self._rng, group_id, player["user_id"]) for _ in range(count)]
            if count == 10 and not any(item["rarity"] in {"史诗", "传说"} for item in items):
                items[-1] = generate_equipment(self._rng, group_id, player["user_id"], guarantee_epic=True)
            saved = [self.storage.create_equipment(item) for item in items]
            rarity_counts = {rarity: sum(1 for item in saved if item["rarity"] == rarity) for rarity in RARITY_ORDER}
            payload = {
                "background": self._asset_data_url("bg_draw"),
                "title": "抽装备结果",
                "headline": self._rng.choice(DRAW_LINES),
                "items": [self._equipment_view_data(item) for item in saved],
                "gold_left": player["gold"],
                "cost": cost,
                "result": self._result_banner(
                    tone="rare" if any(item["rarity"] in {"史诗", "传说"} for item in saved) else "success",
                    kicker="EQUIPMENT DROP",
                    value=f"{count} 抽 · 战利品已入库",
                    note=f"消耗 {cost} 金币，剩余 {player['gold']} 金币。",
                    chips=[
                        {"label": rarity, "value": str(rarity_counts.get(rarity, 0))}
                        for rarity in RARITY_ORDER
                    ],
                ),
            }
            image = await self._render_image("draw", payload, f"draw_{group_id}_{player['user_id']}_{int(time.time())}")
            if image:
                yield event.chain_result([image])
            else:
                yield event.plain_result(self._draw_text(saved, cost, player["gold"]))

    @filter.command("背包", alias={"斗兽场背包"})
    async def cmd_inventory(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        page = self._parse_int(tokens[1] if len(tokens) > 1 else None) or 1
        async for item in self._render_deck_like(event, mode="inventory", page=page):
            yield item

    @filter.command("装备", alias={"斗兽场装备"})
    async def cmd_equip(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        if len(tokens) < 3:
            yield event.plain_result("用法：/装备 <卡序号> <装备序号>")
            return
        group_id = self._group_id(event)
        player = self._ensure_player(event)
        card = self._resolve_card_ref(event, self._parse_int(tokens[1]) or -1)
        equipment = self._resolve_equipment_ref(group_id, player["user_id"], tokens[2])
        if not card or not equipment:
            yield event.plain_result("卡或装备不存在。")
            return
        if card["owner_user_id"] != player["user_id"] or equipment["owner_user_id"] != player["user_id"]:
            yield event.plain_result("只能操作自己的卡和装备。")
            return
        same_slot = [item for item in self.storage.list_equipment(group_id, player["user_id"]) if item["equipped_card_id"] == card["id"] and item["slot"] == equipment["slot"] and item["id"] != equipment["id"]]
        for item in same_slot:
            self.storage.patch_equipment(item["id"], {"equipped_card_id": None})
        self.storage.patch_equipment(equipment["id"], {"equipped_card_id": card["id"]})
        yield event.plain_result(f"已装备到 {card['source_name']}：{equipment['name']}")

    @filter.command("强化", alias={"斗兽场强化"})
    async def cmd_refine(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        if len(tokens) < 2:
            yield event.plain_result("用法：/强化 <装备序号>")
            return
        group_id = self._group_id(event)
        player = self._ensure_player(event)
        equipment = self._resolve_equipment_ref(group_id, player["user_id"], tokens[1])
        if not equipment:
            yield event.plain_result("没找到这件装备。")
            return
        cost = 4 + int(equipment["level"])
        if player["scrap"] < cost:
            yield event.plain_result("强化零件不够。")
            return
        success_rate = max(35, 92 - int(equipment["level"]) * 4)
        self.storage.patch_player(group_id, player["user_id"], {"scrap": int(player["scrap"]) - cost})
        if self._rng.randint(1, 100) <= success_rate:
            equipment = self.storage.patch_equipment(equipment["id"], {"level": int(equipment["level"]) + 1})
            yield event.plain_result(f"强化成功：{equipment['name']} +{equipment['level']}。")
        else:
            yield event.plain_result(f"强化失败：{equipment['name']} 保住了等级。")

    @filter.command("分解", alias={"斗兽场分解"})
    async def cmd_disassemble(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        if len(tokens) < 2:
            yield event.plain_result("用法：/分解 <装备序号|批量关键字>")
            return
        group_id = self._group_id(event)
        player = self._ensure_player(event)
        owned = self.storage.list_equipment(group_id, player["user_id"])
        token = tokens[1]
        targets: list[dict[str, Any]] = []
        target = self._resolve_equipment_ref(group_id, player["user_id"], token)
        if target:
            targets = [target]
        else:
            key = token.strip().lower()
            if key in {"普通", "稀有", "史诗", "传说"}:
                targets = [item for item in owned if item["rarity"] == key and not item["equipped_card_id"]]
            elif key in {"未装备", "未装"}:
                targets = [item for item in owned if not item["equipped_card_id"]]
            elif key in {"全部普通", "全部稀有", "全部史诗", "全部传说"}:
                rarity = key.replace("全部", "")
                targets = [item for item in owned if item["rarity"] == rarity]
            else:
                yield event.plain_result("没理解分解条件。")
                return
        if not targets:
            yield event.plain_result("没有可分解的装备。")
            return
        gold_gain = 0
        scrap_gain = 0
        deleted = []
        for item in targets:
            g, s = self._salvage_reward(item)
            gold_gain += g
            scrap_gain += s
            deleted.append(item["id"])
        self.storage.delete_equipment(deleted)
        self.storage.patch_player(
            group_id,
            player["user_id"],
            {"gold": int(player["gold"]) + gold_gain, "scrap": int(player["scrap"]) + scrap_gain},
        )
        yield event.plain_result(f"分解完成：金币 +{gold_gain}，零件 +{scrap_gain}。")

    @filter.command("羁绊", alias={"斗兽场羁绊"})
    async def cmd_bonds(self, event: AstrMessageEvent):
        cards = self._get_team_cards(self._group_id(event), str(event.get_sender_id() or ""))
        if not cards:
            yield event.plain_result("你还没有队伍。")
            return
        bonds = summarize_team_bonds(cards[0], cards[1:])
        active = bonds[0]["active"]
        near = bonds[0]["near"]
        lines = ["当前羁绊："]
        for bond in active:
            lines.append(f"已激活 - {bond['name']}：{bond['description']}")
        for bond in near[:5]:
            lines.append(f"接近激活 - {bond['name']}：{bond['description']}")
        if len(lines) == 1:
            lines.append("暂无羁绊。")
        yield event.plain_result("\n".join(lines))

    @filter.command("图鉴", alias={"斗兽场图鉴"})
    async def cmd_codex(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        page = self._parse_int(tokens[1] if len(tokens) > 1 else None) or 1
        async for item in self._render_deck_like(event, mode="codex", page=page):
            yield item

    @filter.command("排行榜", alias={"斗兽场排行榜", "斗兽场排行"})
    async def cmd_rank(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        self._ensure_season(group_id)
        rows = self.storage.leaderboard(group_id, 10)
        payload = {
            "background": self._asset_data_url("bg_ranking"),
            "title": "排行榜",
            "season_label": self._season_info().label,
            "rows": self._leaderboard_rows(rows, group_id),
            "headline": "按赛季分优先排序",
            "snapshot": self.storage.latest_season_snapshot(group_id)["label"] if self.storage.latest_season_snapshot(group_id) else "",
        }
        image = await self._render_image("ranking", payload, f"rank_{group_id}")
        if image:
            yield event.chain_result([image])
        else:
            yield event.plain_result(self._rank_text(rows))

    @filter.command("赛季", alias={"斗兽场赛季"})
    async def cmd_season(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        self._ensure_season(group_id)
        rows = self.storage.leaderboard(group_id, 10)
        last = self.storage.latest_season_snapshot(group_id)
        payload = {
            "background": self._asset_data_url("bg_ranking"),
            "title": "赛季",
            "season_label": self._season_info().label,
            "rows": self._leaderboard_rows(rows, group_id),
            "snapshot": last["snapshot"] if last else [],
            "snapshot_label": last["label"] if last else "暂无历史赛季",
            "headline": "当前赛季与历史快照",
        }
        image = await self._render_image("ranking", payload, f"season_{group_id}")
        if image:
            yield event.chain_result([image])
        else:
            yield event.plain_result("赛季面板生成失败。")

    @filter.command("世界boss", alias={"斗兽场世界boss", "斗兽场boss"})
    async def cmd_world_boss(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        player = self._ensure_player(event)
        claimed = self._claim_pending_boss_mail(group_id, player["user_id"])
        boss = self._ensure_boss_state(group_id)
        payload = self._boss_payload(group_id, boss, claimed_summary=claimed)
        image = await self._render_image("boss", payload, f"boss_{group_id}")
        if image:
            yield event.chain_result([image])
        else:
            yield event.plain_result(self._boss_text(boss))

    @filter.command("打boss", alias={"斗兽场打boss", "斗兽场揍boss"})
    async def cmd_attack_boss(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            if player["boss_used"] >= self._daily_limit("daily_boss_limit", 2):
                yield event.plain_result("今天打Boss次数用完了。")
                return
            claimed = self._claim_pending_boss_mail(group_id, player["user_id"])
            boss = self._ensure_boss_state(group_id)
            if boss["current_hp"] <= 0:
                boss = self._advance_boss_phase(group_id, boss)
                payload = self._boss_payload(group_id, boss, claimed_summary=claimed)
                image = await self._render_image("boss", payload, f"boss_phase_{group_id}")
                if image:
                    yield event.chain_result([image])
                else:
                    yield event.plain_result("Boss 已刷新下一阶段。")
                return

            cards = self._get_team_cards(group_id, player["user_id"])
            if not cards:
                yield event.plain_result("你还没有可以打Boss的队伍。")
                return
            equip = self._get_equipment_for_cards([card["id"] for card in cards])
            seed = self._seed_for_battle(group_id, player["user_id"], boss["day_key"])
            result = simulate_boss_team(cards, equip, boss, seed)
            damage = result["damage"]
            fight_gold = 45 + damage // 70
            fight_scrap = 18 + damage // 180
            fight_points = max(5, damage // 95)
            boss["current_hp"] = max(0, boss["current_hp"] - damage)
            damage_board = boss.get("damage_board", [])
            damage_board.append(
                {
                    "user_id": player["user_id"],
                    "nickname": player["nickname"] if "nickname" in player else self._safe_name(event.get_sender_name() or player["user_id"]),
                    "damage": damage,
                }
            )
            boss["damage_board"] = self._merge_damage_board(damage_board)
            boss["claim_log"] = boss.get("claim_log", [])
            boss = self.storage.upsert_boss_state(group_id, boss)
            self.storage.patch_player(
                group_id,
                player["user_id"],
                {
                    "boss_used": int(player["boss_used"]) + 1,
                    "gold": int(player["gold"]) + fight_gold,
                    "scrap": int(player["scrap"]) + fight_scrap,
                    "season_points": int(player["season_points"]) + fight_points,
                },
            )
            if result["killed"]:
                self._award_boss_kill_bonus(group_id, player["user_id"], player["nickname"], boss, damage)
                self._finalize_boss_rewards(group_id, boss)
                boss = self._advance_boss_phase(group_id, boss)
            payload = self._boss_payload(
                group_id,
                self.storage.get_boss_state(group_id) or boss,
                claimed_summary=claimed,
                battle=result,
                result_banner=self._result_banner(
                    tone="rare" if result["killed"] else "success",
                    kicker="BOSS STRIKE",
                    value=f"{damage} 伤害",
                    note=(
                        f"击杀奖励已触发 · +{fight_gold + 520} 金币 / +{fight_scrap + 80} 零件"
                        if result["killed"]
                        else f"+{fight_gold} 金币 / +{fight_scrap} 零件 / +{fight_points} 分"
                    ),
                    chips=[
                        {"label": "回合", "value": str(len(result.get("rounds") or []))},
                        {"label": "Boss", "value": "已击杀" if result["killed"] else "仍存活"},
                        {"label": "剩余", "value": str(max(0, int(result.get("boss_remaining_hp") or 0)))},
                    ],
                ),
            )
            image = await self._render_image("boss", payload, f"boss_fight_{group_id}_{player['user_id']}")
            if image:
                yield event.chain_result([image])
            else:
                yield event.plain_result(self._boss_fight_text(result, damage, boss))

    async def _render_deck_like(self, event: AstrMessageEvent, *, mode: str, card: dict[str, Any] | None = None, page: int = 1):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        player = self._ensure_player(event)
        cards = self.storage.list_cards(group_id, player["user_id"])
        if not cards:
            yield event.plain_result("你还没有卡。先抓群友。")
            return
        if mode == "detail" and not card:
            yield event.plain_result("没找到卡。")
            return
        team = self._get_team_cards(group_id, player["user_id"])
        card_numbers = {item["id"]: index + 1 for index, item in enumerate(cards)}
        cards = [{**item, "display_no": card_numbers.get(item["id"])} for item in cards]
        team = [{**item, "display_no": card_numbers.get(item["id"])} for item in team]
        detail_card = {**card, "display_no": card_numbers.get(card["id"])} if card else None
        inventory_items = [
            {**item, "display_no": index + 1}
            for index, item in enumerate(self.storage.list_equipment(group_id, player["user_id"]))
        ]
        equipped_items = self._get_equipment_for_cards([item["id"] for item in cards])
        equipment_map = self._group_equipment_by_card(equipped_items)
        card_page_size = 8
        inventory_page_size = 9
        codex_page_size = 8
        card_page = self._paginate(cards, page, card_page_size)
        inventory_page = self._paginate(inventory_items, page, inventory_page_size)
        codex_rows = self._codex_view_data(cards)["rows"]
        codex_page = self._paginate(codex_rows, page, codex_page_size)
        payload = {
            "background": self._asset_data_url("bg_capture"),
            "mode": mode,
            "title": {
                "deck": "我的卡组",
                "detail": "卡详情",
                "inventory": "背包",
                "codex": "图鉴",
            }.get(mode, "面板"),
            "player": self._player_panel(player),
            "cards": [self._card_view_data(item, self._avatar_data_url(item["source_user_id"]), equipment_map.get(item["id"], [])) for item in card_page["items"]],
            "team": [self._card_view_data(item, self._avatar_data_url(item["source_user_id"]), equipment_map.get(item["id"], [])) for item in team],
            "detail": self._detail_card_data(detail_card, equipment_map.get(detail_card["id"], [])) if detail_card else None,
            "inventory": [self._equipment_view_data(item) for item in inventory_page["items"]],
            "codex": {"rows": codex_page["items"]},
            "pagination": {
                "deck": {**card_page, "items": None},
                "inventory": {**inventory_page, "items": None},
                "codex": {**codex_page, "items": None},
            },
        }
        template = "deck"
        image = await self._render_image(template, payload, f"deck_{mode}_{group_id}_{player['user_id']}")
        if image:
            yield event.chain_result([image])
        else:
            if mode == "detail" and card:
                yield event.plain_result(self._detail_text(card))
            else:
                yield event.plain_result(self._deck_text(cards, team))

    def _ensure_default_assets(self) -> None:
        if not self._default_avatar.exists():
            self._default_avatar.write_text(
                """<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">
<defs>
  <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0%" stop-color="#2b3140"/>
    <stop offset="100%" stop-color="#10131b"/>
  </linearGradient>
</defs>
<rect width="256" height="256" rx="40" fill="url(#g)"/>
<circle cx="128" cy="100" r="46" fill="#7f8aa3"/>
<path d="M48 220c14-40 50-64 80-64s66 24 80 64" fill="#7f8aa3"/>
</svg>""",
                encoding="utf-8",
            )

    def _ensure_player(self, event: AstrMessageEvent) -> dict[str, Any]:
        group_id = self._group_id(event)
        user_id = str(event.get_sender_id() or "")
        nickname = self._safe_name(event.get_sender_name() or user_id)
        self._ensure_season(group_id)
        player = self.storage.upsert_player(group_id, user_id, nickname)
        return self._ensure_daily_reset(group_id, user_id, nickname, player)

    def _ensure_player_by_id(self, group_id: str, user_id: str, nickname: str) -> dict[str, Any]:
        self._ensure_season(group_id)
        player = self.storage.upsert_player(group_id, user_id, nickname)
        return self._ensure_daily_reset(group_id, user_id, nickname, player)

    def _ensure_daily_reset(self, group_id: str, user_id: str, nickname: str, player: dict[str, Any]) -> dict[str, Any]:
        reset_key = self._daily_reset_key()
        if str(player.get("last_reset_key") or "") != reset_key:
            player = self.storage.patch_player(
                group_id,
                user_id,
                {
                    "nickname": nickname,
                    "capture_used": 0,
                    "challenge_used": 0,
                    "boss_used": 0,
                    "explore_used": 0,
                    "tower_used": 0,
                    "last_reset_key": reset_key,
                },
            )
        if str(player.get("season_id") or "") != self._season_info().season_id:
            player = self.storage.patch_player(group_id, user_id, {"season_id": self._season_info().season_id})
        return player

    def _ensure_season(self, group_id: str) -> SeasonInfo:
        season = self._season_info()
        players = self.storage.list_players(group_id)
        if not players:
            return season
        current_ids = {str(p.get("season_id") or "") for p in players}
        if current_ids == {season.season_id}:
            return season
        old_ids = [item for item in current_ids if item and item != season.season_id]
        if old_ids:
            snapshot = self.storage.leaderboard(group_id, 10)
            self.storage.save_season_snapshot(
                group_id,
                old_ids[0],
                f"{old_ids[0]} 赛季",
                self._season_start_ts(old_ids[0]),
                self._season_end_ts(old_ids[0]),
                snapshot,
            )
        self.storage.reset_group_season(group_id, season.season_id)
        return season

    def _season_info(self) -> SeasonInfo:
        return current_season()

    def _daily_reset_key(self) -> str:
        now = datetime.now()
        reset_hour = self._int_conf("boss_reset_hour", 4)
        if now.hour < reset_hour:
            now -= timedelta(days=1)
        return now.strftime("%Y-%m-%d")

    def _season_start_ts(self, season_id: str) -> int:
        try:
            year, month = map(int, season_id.split("-"))
            return int(datetime(year, month, 1, 4, 0, 0).timestamp())
        except Exception:
            return int(time.time())

    def _season_end_ts(self, season_id: str) -> int:
        try:
            year, month = map(int, season_id.split("-"))
            if month == 12:
                next_month = datetime(year + 1, 1, 1)
            else:
                next_month = datetime(year, month + 1, 1)
            return int((next_month - timedelta(seconds=1)).timestamp())
        except Exception:
            return int(time.time())

    def _group_lock(self, group_id: str) -> asyncio.Lock:
        if group_id not in self._locks:
            self._locks[group_id] = asyncio.Lock()
        return self._locks[group_id]

    def _command_tokens(self, event: AstrMessageEvent) -> list[str]:
        text = str(getattr(event, "message_str", "") or "").strip()
        return [token for token in re.split(r"\s+", text) if token]

    def _parse_int(self, value: Any) -> int | None:
        try:
            if value is None:
                return None
            return int(str(value).strip())
        except Exception:
            return None

    def _paginate(self, items: list[Any], page: int, page_size: int) -> dict[str, Any]:
        total = len(items)
        page_size = max(1, int(page_size))
        total_pages = max(1, math.ceil(total / page_size))
        current = min(max(1, int(page or 1)), total_pages)
        start = (current - 1) * page_size
        end = start + page_size
        return {
            "items": items[start:end],
            "page": current,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "start_no": start + 1 if total else 0,
            "end_no": min(end, total),
            "has_prev": current > 1,
            "has_next": current < total_pages,
        }

    def _group_id(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_group_id() or "")
        except Exception:
            return ""

    def _platform_id(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_platform_id() or "default")
        except Exception:
            return "default"

    def _safe_name(self, value: Any) -> str:
        text = re.sub(r"[\r\n\t]+", " ", str(value or "").strip() or "群友")
        return self._clip_text(text, 18)

    def _clip_text(self, text: str, max_len: int) -> str:
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        return text if len(text) <= max_len else text[: max_len - 1] + "…"

    def _int_conf(self, key: str, default: int) -> int:
        try:
            return int(self.config.get(key, default))
        except (TypeError, ValueError):
            return default

    def _bool_conf(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on", "是", "开"}
        return bool(value)

    def _daily_limit(self, key: str, default: int) -> int:
        return max(1, self._int_conf(key, default))

    def _message_parts_to_text(self, parts: list[dict[str, Any]]) -> str:
        texts: list[str] = []
        for part in parts:
            typ = str(part.get("type") or "")
            if typ in {"plain", "text"}:
                texts.append(str(part.get("text") or ""))
            elif typ == "at":
                texts.append(f"@{part.get('name') or part.get('target_id') or '某人'}")
            elif typ in {"image", "emoji"}:
                texts.append("[图]")
            elif typ == "file":
                texts.append(f"[文件:{part.get('name') or '文件'}]")
            elif typ == "video":
                texts.append("[视频]")
            elif typ == "reply":
                texts.append("[回复]")
            elif typ == "record":
                texts.append("[语音]")
        return re.sub(r"\s+", " ", "".join(texts)).strip()

    def _event_to_parts(self, event: AstrMessageEvent) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        try:
            messages = event.get_messages() or []
        except Exception:
            messages = []
        for seg in messages:
            cls = seg.__class__.__name__.lower()
            typ = str(getattr(seg, "type", "") or "").lower()
            if "plain" in typ or cls == "plain":
                text = str(getattr(seg, "text", "") or "").strip()
                if text:
                    parts.append({"type": "plain", "text": text})
            elif "at" in typ or cls in {"at", "atall"}:
                target = getattr(seg, "qq", None) or getattr(seg, "target", None) or getattr(seg, "target_id", None)
                parts.append({"type": "at", "target_id": str(target or ""), "name": str(target or "某人")})
            elif "image" in typ or cls == "image":
                parts.append({"type": "image"})
            elif "face" in typ or cls == "face":
                parts.append({"type": "emoji"})
            elif "reply" in typ or cls == "reply":
                parts.append({"type": "reply"})
            elif "record" in typ or cls == "record":
                parts.append({"type": "record"})
            elif "video" in typ or cls == "video":
                parts.append({"type": "video"})
            elif "file" in typ or cls == "file":
                parts.append({"type": "file", "name": str(getattr(seg, "name", "") or "文件")})
            elif getattr(seg, "text", None):
                text = str(getattr(seg, "text") or "").strip()
                if text:
                    parts.append({"type": "plain", "text": text})
        if not parts:
            fallback = str(getattr(event, "message_str", "") or "").strip()
            if fallback:
                parts.append({"type": "plain", "text": fallback})
        return parts

    def _component_flags(self, parts: list[dict[str, Any]]) -> set[str]:
        return {str(part.get("type") or "") for part in parts if part.get("type")}

    def _message_fingerprint(self, sender_id: str, timestamp: int, text: str) -> str:
        raw = f"{sender_id}:{timestamp}:{text[:80]}".encode("utf-8", errors="ignore")
        return hashlib.sha1(raw).hexdigest()

    async def _store_astrbot_history(self, event: AstrMessageEvent, group_id: str, sender_id: str, sender_name: str, parts: list[dict[str, Any]]) -> None:
        mgr = self._message_history_manager()
        if not mgr or not hasattr(mgr, "insert"):
            return
        payload = parts or [{"type": "plain", "text": self._message_parts_to_text(parts)}]
        try:
            await mgr.insert(
                platform_id=self._platform_id(event),
                user_id=group_id,
                content={"type": "user", "message": payload},
                sender_id=sender_id,
                sender_name=sender_name,
            )
        except TypeError:
            await mgr.insert(self._platform_id(event), group_id, {"type": "user", "message": payload}, sender_id, sender_name)
        except Exception as exc:
            logger.debug(f"[群友斗兽场] 写入 AstrBot 历史失败: {exc}")

    def _message_history_manager(self) -> Any:
        return getattr(self.context, "message_history_manager", None) or getattr(self.context, "platform_message_history_manager", None)

    def _onebot_bot(self, event: AstrMessageEvent) -> Any:
        for candidate in (getattr(event, "bot", None), getattr(event, "client", None)):
            if candidate and hasattr(candidate, "call_action"):
                return candidate
        platform_manager = getattr(self.context, "platform_manager", None)
        get_insts = getattr(platform_manager, "get_insts", None)
        if not callable(get_insts):
            return None
        try:
            platforms = list(get_insts() or [])
        except Exception:
            return None
        platform_id = self._platform_id(event)
        for platform in platforms:
            metadata = getattr(platform, "metadata", None)
            if str(getattr(metadata, "id", "") or "") == platform_id:
                for attr in ("get_client", "bot", "client"):
                    try:
                        candidate = getattr(platform, attr, None)
                        candidate = candidate() if callable(candidate) else candidate
                    except Exception:
                        continue
                    if candidate and hasattr(candidate, "call_action"):
                        return candidate
        return None

    async def _collect_messages(self, event: AstrMessageEvent, *, days: int, max_messages: int) -> list[dict[str, Any]]:
        group_id = self._group_id(event)
        cutoff_ts = int((datetime.now() - timedelta(days=days)).timestamp())
        sources = await asyncio.gather(
            self._fetch_onebot_messages(event, group_id, days, max_messages),
            self._fetch_astrbot_history(event, group_id, days, max_messages),
            asyncio.to_thread(self.storage.recent_messages, group_id, cutoff_ts, max_messages),
            return_exceptions=True,
        )
        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_fp: set[str] = set()
        names = ["onebot", "astrbot", "local"]
        stats: dict[str, int] = {}
        for name, source in zip(names, sources):
            if isinstance(source, Exception):
                stats[name] = -1
                continue
            stats[name] = len(source or [])
            for msg in source or []:
                sender_id = str(msg.get("sender_id") or msg.get("user_id") or "")
                text = str(msg.get("plain_text") or msg.get("text") or "")
                timestamp = int(msg.get("timestamp") or 0)
                if not sender_id or not text:
                    continue
                msg_id = str(msg.get("message_id") or "")
                fingerprint = str(msg.get("fingerprint") or self._message_fingerprint(sender_id, timestamp, text))
                if msg_id and msg_id in seen_ids:
                    continue
                if fingerprint in seen_fp:
                    continue
                if msg_id:
                    seen_ids.add(msg_id)
                seen_fp.add(fingerprint)
                merged.append(
                    {
                        "message_id": msg_id,
                        "sender_id": sender_id,
                        "nickname": self._safe_name(msg.get("nickname") or msg.get("sender_name") or sender_id),
                        "timestamp": timestamp,
                        "text": text,
                        "image_count": int(msg.get("image_count") or 0),
                        "at_count": int(msg.get("at_count") or 0),
                        "source": name,
                    }
                )
        merged.sort(key=lambda item: item["timestamp"])
        logger.info(
            f"[群友斗兽场] 历史来源: onebot={stats.get('onebot',0)} astrbot={stats.get('astrbot',0)} local={stats.get('local',0)} merged={len(merged)}"
        )
        return merged[-max_messages:]

    async def _fetch_onebot_messages(self, event: AstrMessageEvent, group_id: str, days: int, max_messages: int) -> list[dict[str, Any]]:
        bot = self._onebot_bot(event)
        if not bot or not hasattr(bot, "call_action"):
            return []
        start_ts = int((datetime.now() - timedelta(days=days)).timestamp())
        end_ts = int(time.time())
        chunk_size = max(20, min(100, self._int_conf("onebot_chunk_size", 100)))
        anchor: Any = None
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _ in range(max(1, math.ceil(max_messages / chunk_size) + 3)):
            params: dict[str, Any] = {
                "group_id": int(group_id) if str(group_id).isdigit() else group_id,
                "count": min(chunk_size, max_messages - len(results)),
                "reverseOrder": True,
            }
            if anchor is not None:
                params["message_seq"] = anchor
            try:
                response = await bot.call_action("get_group_msg_history", **params)
            except Exception as exc:
                logger.debug(f"[群友斗兽场] OneBot 历史失败: {exc}")
                break
            batch = (response or {}).get("messages") if isinstance(response, dict) else None
            if not batch:
                break
            first = batch[0]
            last = batch[-1]
            earliest = first if int(first.get("time") or 0) <= int(last.get("time") or 0) else last
            for raw in batch:
                ts = int(raw.get("time") or 0)
                if ts < start_ts or ts > end_ts:
                    continue
                normalized = self._normalize_onebot_message(raw, group_id)
                if not normalized:
                    continue
                msg_id = str(normalized.get("message_id") or "")
                if msg_id and msg_id in seen:
                    continue
                if msg_id:
                    seen.add(msg_id)
                results.append(normalized)
            if len(results) >= max_messages or int(earliest.get("time") or 0) <= start_ts:
                break
            next_anchor = earliest.get("message_seq") or earliest.get("real_id") or earliest.get("seq") or earliest.get("message_id")
            if next_anchor is None or str(next_anchor) == str(anchor):
                break
            anchor = next_anchor
            await asyncio.sleep(0.03)
        results.sort(key=lambda item: item["timestamp"])
        return results[-max_messages:]

    async def _fetch_astrbot_history(self, event: AstrMessageEvent, group_id: str, days: int, max_messages: int) -> list[dict[str, Any]]:
        mgr = self._message_history_manager()
        if not mgr or not hasattr(mgr, "get"):
            return []
        platform_id = self._platform_id(event)
        cutoff_ts = int((datetime.now() - timedelta(days=days)).timestamp())
        page = 1
        page_size = min(max(50, max_messages), 200)
        messages: list[dict[str, Any]] = []
        while len(messages) < max_messages:
            try:
                try:
                    rows = await mgr.get(platform_id=platform_id, user_id=group_id, page=page, page_size=page_size)
                except TypeError:
                    rows = await mgr.get(platform_id, group_id, page, page_size)
            except Exception as exc:
                logger.debug(f"[群友斗兽场] AstrBot 历史失败: {exc}")
                break
            if not rows:
                break
            oldest_ts = 0
            for row in rows:
                content = getattr(row, "content", None) or {}
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except Exception:
                        content = {}
                created_at = getattr(row, "created_at", None) or getattr(row, "updated_at", None)
                row_ts = int(created_at.timestamp()) if isinstance(created_at, datetime) else 0
                if row_ts:
                    oldest_ts = row_ts if not oldest_ts else min(oldest_ts, row_ts)
                if row_ts and row_ts < cutoff_ts:
                    continue
                parts = content.get("message") or content.get("messages") or content.get("content") or []
                text = self._message_parts_to_text(parts)
                if not text:
                    continue
                messages.append(
                    {
                        "message_id": str(getattr(row, "id", "") or ""),
                        "sender_id": str(getattr(row, "sender_id", "") or ""),
                        "nickname": self._safe_name(getattr(row, "sender_name", "") or getattr(row, "sender_id", "") or ""),
                        "timestamp": row_ts,
                        "text": text,
                        "image_count": int(content.get("image_count") or 0),
                        "at_count": int(content.get("at_count") or 0),
                        "source": "astrbot",
                    }
                )
            if len(rows) < page_size or (oldest_ts and oldest_ts < cutoff_ts):
                break
            page += 1
        messages.sort(key=lambda item: item["timestamp"])
        return messages[-max_messages:]

    def _normalize_onebot_message(self, raw: dict[str, Any], group_id: str) -> dict[str, Any] | None:
        sender = raw.get("sender") or {}
        text = self._onebot_chain_to_text(raw.get("message"))
        if not text:
            return None
        return {
            "message_id": str(raw.get("message_id") or raw.get("message_seq") or ""),
            "sender_id": str(sender.get("user_id") or raw.get("user_id") or ""),
            "nickname": self._safe_name(sender.get("card") or sender.get("nickname") or raw.get("nickname") or ""),
            "timestamp": int(raw.get("time") or 0),
            "text": text,
            "image_count": sum(1 for item in raw.get("message") or [] if isinstance(item, dict) and item.get("type") in {"image", "mface", "bface", "sface"}),
            "at_count": sum(1 for item in raw.get("message") or [] if isinstance(item, dict) and item.get("type") == "at"),
            "source": "onebot",
        }

    def _onebot_chain_to_text(self, chain: Any) -> str:
        if isinstance(chain, str):
            return chain.strip()
        if not isinstance(chain, list):
            return ""
        parts: list[str] = []
        for seg in chain:
            if not isinstance(seg, dict):
                continue
            typ = str(seg.get("type") or "")
            data = seg.get("data") or {}
            if typ == "text":
                parts.append(str(data.get("text") or ""))
            elif typ == "at":
                target = str(data.get("qq") or data.get("target") or "")
                parts.append(f"@{target}" if target else "@某人")
            elif typ in {"image", "mface", "bface", "sface"}:
                parts.append("[图]")
            elif typ == "face":
                parts.append("[表情]")
            elif typ == "record":
                parts.append("[语音]")
            elif typ == "video":
                parts.append("[视频]")
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    def _build_capture_pool(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[str, dict[str, Any]] = {}
        for msg in messages:
            uid = str(msg["sender_id"])
            item = grouped.setdefault(
                uid,
                {
                    "sender_id": uid,
                    "nickname": msg["nickname"],
                    "messages": [],
                    "image_count": 0,
                    "at_count": 0,
                    "active_days": set(),
                    "night_count": 0,
                },
            )
            item["messages"].append(msg["text"])
            item["image_count"] += int(msg.get("image_count") or 0)
            item["at_count"] += int(msg.get("at_count") or 0)
            item["active_days"].add(datetime.fromtimestamp(int(msg["timestamp"])).strftime("%Y-%m-%d"))
            hour = datetime.fromtimestamp(int(msg["timestamp"])).hour
            if 0 <= hour <= 5:
                item["night_count"] += 1
        pool = []
        for item in grouped.values():
            stats = self._infer_user_tags(
                item["messages"],
                item["image_count"],
                item["at_count"],
                item["active_days"],
                item["night_count"],
            )
            if len(stats["plain_messages"]) < self._int_conf("min_messages_for_capture", 3):
                continue
            pool.append(
                {
                    "sender_id": item["sender_id"],
                    "nickname": item["nickname"],
                    "tags": stats["tags"],
                    "stats": stats,
                    "image_count": item["image_count"],
                    "at_count": item["at_count"],
                    "active_days": list(item["active_days"]),
                    "message_count": len(item["messages"]),
                    "weight": min(len(item["messages"]), 8) + min(3, len(stats["tags"])),
                }
            )
        return pool

    def _infer_user_tags(self, messages: list[str], image_count: int, at_count: int, active_days: set[str], night_count: int) -> dict[str, Any]:
        plain_messages = [re.sub(r"\s+", " ", msg).strip() for msg in messages if msg and msg.strip()]
        total = len(plain_messages)
        if not total:
            return {"tags": [], "plain_messages": []}
        repeat_ratio = 0.0
        if total >= 2:
            counts = Counter(plain_messages)
            repeats = sum(count for count in counts.values() if count > 1)
            repeat_ratio = repeats / total
        question_density = sum(msg.count("?") + msg.count("？") for msg in plain_messages) / max(1, total)
        ellipsis_density = sum(msg.count("...") + msg.count("…") + msg.count("。。。") for msg in plain_messages) / max(1, total)
        tags: list[str] = []
        if night_count >= max(1, total // 3):
            tags.append("夜猫子")
        if total >= 22:
            tags.append("高频王")
        if len(active_days) <= 2 and total <= 6:
            tags.append("潜水人机")
        if repeat_ratio >= 0.25:
            tags.append("复读怪")
        if image_count >= max(1, total // 2):
            tags.append("表情包")
        if at_count >= max(4, total // 4):
            tags.append("艾特狂魔")
        if question_density >= 0.5:
            tags.append("问号王")
        if ellipsis_density >= 0.4:
            tags.append("省略号大师")
        return {"tags": tags, "plain_messages": plain_messages}

    def _create_card_from_target(self, target: dict[str, Any], owner_user_id: str, group_id: str, avatar_path: Path) -> dict[str, Any]:
        rarity = roll_card_rarity(self._rng)
        job = self._pick_job_for_tags(list(target.get("tags") or []))
        base = JOB_DEFS[job]
        multiplier = RARITY_MULTIPLIERS[rarity]
        tags = list(target.get("tags") or [])
        for tag in default_tags_for_job(job):
            if len(tags) >= 3:
                break
            if tag not in tags:
                tags.append(tag)
        tags = tags[:3]
        stats = target.get("stats") or {}
        star = 1
        if any(tag in {"高频王", "艾特狂魔"} for tag in tags):
            star += 1
        if target.get("image_count", 0) >= 2 or target.get("at_count", 0) >= 4:
            star += 1
        if len(stats.get("plain_messages") or []) >= 30 or len(target.get("active_days") or []) >= 5:
            star += 1
        if rarity in {"史诗", "传说"}:
            star += 1
        card_payload = {
            "group_id": group_id,
            "owner_user_id": owner_user_id,
            "source_user_id": target["sender_id"],
            "source_name": self._safe_name(target["nickname"]),
            "avatar_path": str(avatar_path),
            "rarity": rarity,
            "job": job,
            "tags": tags,
            "passive_key": base["passive"],
            "level": 1,
            "star": min(3, star),
            "hp": int(round(base["hp"] * multiplier)),
            "atk": int(round(base["atk"] * multiplier)),
            "defense": int(round(base["def"] * multiplier)),
            "speed": int(round(base["spd"] * multiplier)),
            "growth_hp": max(10, int(round(base["hp"] * 0.08))),
            "growth_atk": max(4, int(round(base["atk"] * 0.08))),
            "growth_defense": max(4, int(round(base["def"] * 0.08))),
            "growth_speed": max(4, int(round(base["spd"] * 0.08))),
        }
        return self.storage.create_card(card_payload)

    def _pick_job_for_tags(self, tags: list[str]) -> str:
        tag_set = set(tags)
        weights = {
            "狂战": 16,
            "速攻": 16,
            "控场": 16,
            "肉盾": 16,
            "反击": 16,
            "诡术": 16,
        }
        if "高频王" in tag_set:
            weights["狂战"] += 16
            weights["速攻"] += 8
        if "夜猫子" in tag_set:
            weights["速攻"] += 14
            weights["诡术"] += 8
        if "问号王" in tag_set:
            weights["控场"] += 18
            weights["反击"] += 6
        if "省略号大师" in tag_set or "潜水人机" in tag_set:
            weights["肉盾"] += 18
            weights["反击"] += 8
        if "复读怪" in tag_set:
            weights["反击"] += 16
            weights["控场"] += 6
        if "表情包" in tag_set:
            weights["诡术"] += 18
            weights["速攻"] += 6
        if "艾特狂魔" in tag_set:
            weights["狂战"] += 10
            weights["控场"] += 10
        return weighted_choice(self._rng, weights)

    async def _ensure_avatar(self, user_id: str, nickname: str) -> Path:
        avatar = self.avatar_dir / f"{user_id}.png"
        if avatar.exists() and time.time() - avatar.stat().st_mtime < 7 * 24 * 3600:
            return avatar
        url = f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640"
        try:
            await asyncio.to_thread(self._download_file, url, avatar)
            return avatar
        except Exception:
            return self._ensure_default_avatar_copy(user_id, nickname)

    def _download_file(self, url: str, path: Path) -> None:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
        if not data:
            raise RuntimeError("empty avatar")
        path.write_bytes(data)

    def _ensure_default_avatar_copy(self, user_id: str, nickname: str) -> Path:
        target = self.avatar_dir / f"{user_id}_fallback.svg"
        if not target.exists():
            target.write_text(self._default_avatar.read_text(encoding="utf-8"), encoding="utf-8")
        return target

    def _asset_data_url(self, key: str) -> str:
        mapping = {
            "bg_capture": self.asset_dir / "bg_capture.png",
            "bg_battle": self.asset_dir / "bg_battle.png",
            "bg_boss": self.asset_dir / "bg_boss.png",
            "bg_tower": self.asset_dir / "bg_tower.png",
            "bg_draw": self.asset_dir / "bg_battle.png",
            "bg_ranking": self.asset_dir / "bg_boss.png",
        }
        path = mapping.get(key)
        if not path or not path.exists():
            return ""
        return self._file_to_data_url(path)

    def _avatar_data_url(self, user_id: str) -> str:
        path = self.avatar_dir / f"{user_id}.png"
        if not path.exists():
            fallback = self._ensure_default_avatar_copy(user_id, user_id)
            path = fallback
        return self._file_to_data_url(path)

    def _file_to_data_url(self, path: Path) -> str:
        data = path.read_bytes()
        mime = self._detect_mime_type(path, data)
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"

    def _detect_mime_type(self, path: Path, data: bytes) -> str:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            return "image/webp"
        head = data[:256].lstrip()
        if head.startswith(b"<svg") or head.startswith(b"<?xml"):
            if b"<svg" in head[:128]:
                return "image/svg+xml"
        return mimetypes.guess_type(path.name)[0] or "application/octet-stream"

    def _player_panel(self, player: dict[str, Any]) -> dict[str, Any]:
        return {
            "nickname": player["nickname"],
            "gold": int(player["gold"]),
            "scrap": int(player["scrap"]),
            "season_points": int(player["season_points"]),
            "wins": int(player["wins"]),
            "losses": int(player["losses"]),
            "streak": int(player["streak"]),
            "tower_floor": int(player.get("tower_floor") or 1),
            "tower_best_floor": int(player.get("tower_best_floor") or 0),
        }

    def _card_view_data(self, card: dict[str, Any], avatar: str, equipped: list[dict[str, Any]]) -> dict[str, Any]:
        tags = list(card.get("tags") or [])
        return {
            "id": card["id"],
            "display_no": card.get("display_no"),
            "name": card["source_name"],
            "avatar": avatar,
            "rarity": card["rarity"],
            "job": card["job"],
            "tags": tags,
            "passive": passive_name(card["passive_key"]),
            "passive_text": passive_text(card["passive_key"]),
            "level": int(card["level"]),
            "star": int(card["star"]),
            "hp": int(card["hp"]),
            "atk": int(card["atk"]),
            "defense": int(card["defense"]),
            "speed": int(card["speed"]),
            "growth": {
                "hp": int(card["growth_hp"]),
                "atk": int(card["growth_atk"]),
                "defense": int(card["growth_defense"]),
                "speed": int(card["growth_speed"]),
            },
            "equipped": [self._equipment_view_data(item) for item in equipped],
        }

    def _battle_card_view_data(self, card: dict[str, Any]) -> dict[str, Any]:
        current_hp = int(card.get("current_hp") or 0)
        max_hp = int(card.get("max_hp") or current_hp)
        passive_key = str(card.get("passive_key") or "")
        return {
            "id": card.get("card_id") or card.get("id"),
            "display_no": card.get("display_no"),
            "name": card.get("source_name") or card.get("name") or "",
            "avatar": self._avatar_data_url(str(card.get("source_user_id") or "")),
            "rarity": card.get("rarity") or "",
            "job": card.get("job") or "",
            "passive": passive_name(passive_key),
            "passive_text": card.get("passive_text") or passive_text(passive_key),
            "hp": current_hp,
            "max_hp": max_hp,
            "atk": int(card.get("atk") or 0),
            "defense": int(card.get("defense") or 0),
            "speed": int(card.get("speed") or 0),
        }

    def _detail_card_data(self, card: dict[str, Any], equipped: list[dict[str, Any]]) -> dict[str, Any]:
        avatar = self._avatar_data_url(card["source_user_id"])
        return self._card_view_data(card, avatar, equipped)

    def _equipment_view_data(self, item: dict[str, Any]) -> dict[str, Any]:
        affixes = item.get("affixes") or []
        return {
            "id": item["id"],
            "display_no": item.get("display_no"),
            "name": item["name"],
            "slot": item["slot"],
            "rarity": item["rarity"],
            "level": int(item["level"]),
            "main_stat_label": item["main_stat_label"],
            "main_stat_value": self._scaled_equipment_value(item),
            "affixes": [summarize_affix(affix) for affix in affixes],
            "equipped_card_id": item.get("equipped_card_id"),
        }

    def _scaled_equipment_value(self, item: dict[str, Any]) -> float:
        level = int(item.get("level") or 0)
        base = float(item.get("main_stat_value") or 0)
        return base * (1 + 0.08 * level)

    def _team_panel_data(self, cards: list[dict[str, Any]], equipment: list[dict[str, Any]]) -> dict[str, Any]:
        views = []
        eq_map = self._group_equipment_by_card(equipment)
        for card in cards:
            views.append(self._card_view_data(card, self._avatar_data_url(card["source_user_id"]), eq_map.get(card["id"], [])))
        return {"cards": views}

    def _group_equipment_by_card(self, equipment: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
        mapping: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for item in equipment:
            mapping[int(item.get("equipped_card_id") or 0)].append(item)
        return mapping

    def _get_team_cards(self, group_id: str, user_id: str) -> list[dict[str, Any]]:
        player = self.storage.get_player(group_id, user_id)
        card_ids = [player.get("main_card_id"), player.get("support_card1_id"), player.get("support_card2_id")]
        cards = [card for card in self.storage.list_cards_by_ids([int(cid) for cid in card_ids if cid]) if card["owner_user_id"] == user_id]
        if cards:
            card_map = {card["id"]: card for card in cards}
            result = []
            for cid in card_ids:
                if cid and int(cid) in card_map:
                    result.append(card_map[int(cid)])
            if result:
                return result
        owned = self.storage.list_cards(group_id, user_id)
        return owned[:3]

    def _get_equipment_for_cards(self, card_ids: list[int]) -> list[dict[str, Any]]:
        if not card_ids:
            return []
        mapping = self.storage.list_equipment_by_card_ids(card_ids)
        equipment: list[dict[str, Any]] = []
        for cid in card_ids:
            equipment.extend(mapping.get(cid, []))
        return equipment

    def _resolve_card_ref(self, event: AstrMessageEvent, ref: int) -> dict[str, Any] | None:
        group_id = self._group_id(event)
        user_id = str(event.get_sender_id() or "")
        cards = self.storage.list_cards(group_id, user_id)
        if not cards:
            return None
        index = ref - 1
        if 0 <= index < len(cards):
            return cards[index]
        return None

    def _resolve_equipment_ref(self, group_id: str, user_id: str, token: str) -> dict[str, Any] | None:
        equipment = self.storage.list_equipment(group_id, user_id)
        ref = self._parse_int(token)
        if ref is None:
            return None
        index = ref - 1
        if 0 <= index < len(equipment):
            return equipment[index]
        return None

    def _seed_for_battle(self, *parts: Any) -> int:
        raw = "::".join(str(part) for part in parts).encode("utf-8", errors="ignore")
        return int(hashlib.sha1(raw).hexdigest()[:12], 16)

    def _weighted_pick(self, items: list[dict[str, Any]], *, key: str = "weight") -> dict[str, Any]:
        total = sum(max(1, int(item.get(key) or 1)) for item in items)
        pick = self._rng.uniform(0, total)
        cur = 0.0
        for item in items:
            cur += max(1, int(item.get(key) or 1))
            if pick <= cur:
                return item
        return items[-1]

    def _mission_progress(self, group_id: str, user_id: str, mission_key: str, amount: int = 1) -> None:
        return None

    def _battle_text(self, result: dict[str, Any], attacker_cards: list[dict[str, Any]], defender_cards: list[dict[str, Any]], win: bool, draw: bool) -> str:
        left = attacker_cards[0]["source_name"] if attacker_cards else "你"
        right = defender_cards[0]["source_name"] if defender_cards else "对面"
        lines = [f"{left} vs {right}"]
        for item in result["rounds"]:
            lines.append(f"第{item['round']}回合：左{item['left_hp']} / 右{item['right_hp']}")
            lines.extend(item["events"][:3])
        lines.append(self._rng.choice(BATTLE_WIN_LINES if win else BATTLE_LOSE_LINES if not draw else ["双方都没打穿。"]))
        return "\n".join(lines)

    def _challenge_reward(self, result: dict[str, Any], win: bool, draw: bool, player: dict[str, Any]) -> dict[str, Any]:
        rounds = result.get("rounds") or []
        last = rounds[-1] if rounds else {"left_hp": 0, "right_hp": 0}
        left_hp = int(last.get("left_hp") or 0)
        right_hp = int(last.get("right_hp") or 0)
        hp_gap = left_hp - right_hp
        if win:
            gold = self._rng.randint(38, 52)
            points = 12
            streak = int(player.get("streak") or 0) + 1
            if streak >= 3:
                gold += 8 + min(24, (streak - 3) * 3)
            if len(rounds) <= 3 and hp_gap > 260:
                gold += 10
                points += 2
                line = "这把像开了碾压模式，对面血条被一轮轮削到没话说。"
            elif hp_gap < 90:
                gold += 6
                points += 3
                line = "险胜局最刺激，最后一口气硬是把场面咬回来了。"
            else:
                line = self._rng.choice(BATTLE_WIN_LINES)
            return {"gold": gold, "points": points, "line": line}
        if draw:
            return {"gold": self._rng.randint(18, 24), "points": 6, "line": "双方都没打穿，属于互相给对方刮痧打磨。"}
        gold = self._rng.randint(12, 18)
        points = 5
        if abs(hp_gap) < 100:
            gold += 6
            points += 2
            line = "虽然输了，但这把差一点就翻了，奖励按惜败给你补点。"
        else:
            line = self._rng.choice(BATTLE_LOSE_LINES)
        return {"gold": gold, "points": points, "line": line}

    def _training_growth_plan(self, card: dict[str, Any], group_id: str, user_id: str) -> dict[str, Any]:
        tags = set(card.get("tags") or [])
        passive_key = str(card.get("passive_key") or "")
        growth = {"growth_hp": 0, "growth_atk": 0, "growth_defense": 0, "growth_speed": 0}
        focus: list[str] = []

        def add(key: str, amount: int, label: str) -> None:
            growth[key] += amount
            if label not in focus:
                focus.append(label)

        passive_focus = {
            "berserker": ("growth_atk", 1, "狂战火力"),
            "speedster": ("growth_speed", 1, "速攻先手"),
            "controller": ("growth_defense", 1, "控场抗压"),
            "tank": ("growth_hp", 2, "肉盾血量"),
            "counter": ("growth_defense", 1, "反击韧性"),
            "trickster": ("growth_speed", 1, "诡术身法"),
        }
        key, amount, label = passive_focus.get(passive_key, ("growth_atk", 1, "基础输出"))
        add(key, amount, label)
        if passive_key == "counter":
            add("growth_atk", 1, "反打输出")

        if "高频王" in tags or "艾特狂魔" in tags:
            add("growth_atk", 1, "压制火力")
        if "夜猫子" in tags or "问号王" in tags:
            add("growth_speed", 1, "抢节奏")
        if "省略号大师" in tags or "潜水人机" in tags:
            add("growth_hp", 1, "站场耐久")
        if "表情包" in tags or "复读怪" in tags:
            add("growth_defense", 1, "稳定发挥")

        team = self._get_team_cards(group_id, user_id)
        for idx, team_card in enumerate(team):
            if int(team_card["id"]) != int(card["id"]):
                continue
            if idx == 0:
                add("growth_hp", 1, "前排承压")
            elif idx == 1:
                add("growth_atk", 1, "中位爆发")
            elif idx == 2:
                add("growth_speed", 1, "后位收割")
            break

        equipment = self._get_equipment_for_cards([int(card["id"])])
        if any(item.get("equipped_card_id") == card["id"] for item in equipment):
            add("growth_defense", 1, "装备磨合")

        focus = focus[:3] or ["基础训练"]
        line = f"{card['source_name']} 进训练舱走了一轮 {focus[0]} 课，出来以后数值不是虚胖。"
        tip = "训练会根据职业、标签、队伍位置和装备契合度改变成长。"
        return {"growth": growth, "focus": focus, "line": line, "tip": tip}

    def _growth_delta_text(self, growth: dict[str, int]) -> str:
        labels = [
            ("growth_hp", "HP"),
            ("growth_atk", "ATK"),
            ("growth_defense", "DEF"),
            ("growth_speed", "SPD"),
        ]
        parts = [f"{label}+{int(growth.get(key) or 0)}" for key, label in labels if int(growth.get(key) or 0) > 0]
        return " / ".join(parts) if parts else "基础成长"

    def _tower_challenge(self, group_id: str, player: dict[str, Any], team: list[dict[str, Any]]) -> dict[str, Any]:
        floor = max(1, int(player.get("tower_floor") or 1))
        tower = tower_for_floor(floor)
        stage_names = ["下层围栏", "升降平台", "核心门厅", "高压王座"]
        stage_name = stage_names[(floor - 1) % len(stage_names)]
        boss_state = {
            "current_hp": tower["hp"],
            "max_hp": tower["hp"],
            "attack": tower["atk"],
            "defense": tower["def"],
        }
        equipment = self._get_equipment_for_cards([card["id"] for card in team])
        seed = self._seed_for_battle(group_id, player["user_id"], "tower", floor, int(player.get("tower_used") or 0))
        battle = simulate_boss_team(team, equipment, boss_state, seed, max_rounds=None)
        win = bool(battle.get("killed"))
        damage = int(battle.get("damage") or 0)
        hp_left = int(battle.get("boss_remaining_hp") or 0)
        if win:
            gold = 90 + floor * 18 + min(120, damage // 55)
            scrap = 24 + floor * 5 + min(50, damage // 160)
            points = 8 + floor // 2
            next_floor = floor + 1
            clear_floor = floor
            headline = self._rng.choice([
                "塔门被你打穿了，下一层的灯已经亮起来。",
                "这一层守卫被拆到断电，队伍往上推进。",
                "高塔认证通过，奖励舱直接弹开。",
            ])
        else:
            gold = 36 + floor * 8 + min(60, damage // 90)
            scrap = 10 + floor * 3 + min(28, damage // 220)
            points = 3 + floor // 4
            next_floor = floor
            clear_floor = max(0, floor - 1)
            headline = self._rng.choice([
                "这一层没打穿，但塔壁已经被你刮掉一层漆。",
                "守卫还站着，奖励少一点，下一次继续冲。",
                "队伍被拦在门口，不过战斗数据已经入账。",
            ])
        reward_line = f"+{gold}金币 / +{scrap}零件 / +{points}赛季分"
        rows = [
            {"label": "本层伤害", "value": str(damage)},
            {"label": "战斗回合", "value": str(len(battle.get("rounds") or []))},
            {"label": "剩余核心", "value": f"{max(0, hp_left)}/{tower['hp']}"},
            {"label": "结算奖励", "value": reward_line},
            {"label": "下一层", "value": f"F{next_floor}"},
        ]
        return {
            "floor": floor,
            "tower_name": tower["name"],
            "stage_name": stage_name,
            "tower_hp": max(0, hp_left),
            "tower_max_hp": tower["hp"],
            "tower_atk": tower["atk"],
            "tower_def": tower["def"],
            "battle": battle,
            "win": win,
            "damage": damage,
            "gold": gold,
            "scrap": scrap,
            "points": points,
            "next_floor": next_floor,
            "clear_floor": clear_floor,
            "headline": headline,
            "reward_line": reward_line,
            "rows": rows,
        }

    def _tower_text(self, reward: dict[str, Any]) -> str:
        status = "通关" if reward.get("win") else "未通关"
        return f"闯塔 F{reward['floor']} {status}：伤害 {reward['damage']}，奖励 {reward['reward_line']}，下一层 F{reward['next_floor']}。"

    def _activity_payload(
        self,
        *,
        title: str,
        headline: str,
        rows: list[dict[str, Any]],
        footer: str,
        player: dict[str, Any],
        result: dict[str, Any] | None = None,
        card: dict[str, Any] | None = None,
        cards: list[dict[str, Any]] | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "background": self._asset_data_url("bg_battle"),
            "title": title,
            "headline": headline,
            "rows": rows,
            "footer": footer,
            "player": self._player_panel(player),
            "result": result or {},
            "card": card or {},
            "cards": cards or [],
            "items": items or [],
        }

    def _result_banner(
        self,
        *,
        tone: str,
        kicker: str,
        value: str,
        note: str = "",
        chips: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "tone": tone,
            "kicker": kicker,
            "value": value,
            "note": note,
            "chips": chips or [],
        }

    def _roll_explore_event(self, group_id: str, player: dict[str, Any], team: list[dict[str, Any]]) -> dict[str, Any]:
        tags = {tag for card in team for tag in card.get("tags", [])}
        jobs = {card.get("job") for card in team}
        avg_star = sum(int(card.get("star") or 1) for card in team) / max(1, len(team))
        power = sum(
            int(card["atk"]) + int(card["defense"]) + int(card["speed"]) + int(card["level"]) * 12 + int(card.get("star") or 1) * 18
            for card in team
        )
        bond_pack = summarize_team_bonds(team[0], team[1:])[0] if team else {"active": [], "near": []}
        active_bonds = bond_pack.get("active") or []
        near_bonds = bond_pack.get("near") or []
        base_gold = 34 + min(92, power // 20)
        base_scrap = 9 + min(42, power // 52)
        points = 4 + min(5, int(avg_star) - 1) + min(4, len(active_bonds))
        route_weights = {
            "盘口清账": 18 + (10 if "高频王" in tags or "艾特狂魔" in tags else 0),
            "维修废墟": 18 + (10 if "肉盾" in jobs or "省略号大师" in tags else 0),
            "黑箱储物": 16 + (10 if "表情包" in tags or "诡术" in jobs else 0),
            "训练残响": 14 + (8 if "夜猫子" in tags or "复读怪" in tags else 0),
            "神殿暗门": 4 + len(active_bonds) * 4 + int(avg_star),
        }
        route = weighted_choice(self._rng, route_weights)
        roll = self._rng.random()
        reward: dict[str, Any] = {
            "gold": self._rng.randint(base_gold, base_gold + 34),
            "scrap": self._rng.randint(base_scrap, base_scrap + 15),
            "points": points,
            "route": route,
            "power": power,
            "tip": self._explore_tip(tags, jobs, active_bonds, near_bonds),
            "line": "小队在斗兽场外环巡了一圈，回来的时候背包明显鼓了一截。",
        }
        if route == "盘口清账":
            reward["gold"] += 58 + min(70, power // 45)
            reward["points"] += 2
            reward["line"] = "高频压制队去地下盘口转了一圈，账本没拿到，金币倒是拿了不少。"
        elif route == "维修废墟":
            reward["scrap"] += 28 + min(42, power // 80)
            reward["line"] = "队伍把维修区翻了个底朝天，能拧下来的零件一个没留。"
        elif route == "黑箱储物":
            guarantee = self._rng.random() < (0.10 + 0.03 * len(active_bonds) + 0.02 * max(0, avg_star - 1))
            reward["equipment"] = generate_equipment(self._rng, group_id, player["user_id"], guarantee_epic=guarantee)
            reward["points"] += 3
            reward["line"] = "诡术路线摸进黑箱储物间，开出来的装备看着不像正经渠道。"
        elif route == "训练残响":
            reward["gold"] += 24
            reward["scrap"] += 18
            reward["points"] += 4
            reward["line"] = "队伍扫到一段旧训练数据，没直接升级，但赛季表现被狠狠抬了一手。"
        elif route == "神殿暗门":
            reward["gold"] += 96
            reward["scrap"] += 44
            reward["points"] += 8
            if roll > 0.45:
                reward["equipment"] = generate_equipment(self._rng, group_id, player["user_id"], guarantee_epic=True)
            reward["line"] = "羁绊把神殿暗门震开了，这种收益不像探索，像抢劫。"
        if "潜水人机" in tags:
            reward["scrap"] += 10
        if "问号王" in tags:
            reward["points"] += 1
        return reward

    def _explore_tip(self, tags: set[str], jobs: set[str], active_bonds: list[dict[str, Any]], near_bonds: list[dict[str, Any]]) -> str:
        if active_bonds:
            names = "、".join(str(item.get("name") or "") for item in active_bonds[:2])
            return f"已激活羁绊会提高探索上限：{names}。"
        if near_bonds:
            names = "、".join(str(item.get("name") or "") for item in near_bonds[:2])
            return f"队伍差一点能触发：{names}。"
        if "表情包" in tags or "诡术" in jobs:
            return "表情包和诡术更容易摸到装备路线。"
        if "高频王" in tags or "艾特狂魔" in tags:
            return "高频和艾特更偏金币路线。"
        if "肉盾" in jobs or "省略号大师" in tags:
            return "肉盾和省略号更偏零件路线。"
        return "换不同标签的队伍探索，收益倾向会变。"

    def _draw_text(self, items: list[dict[str, Any]], cost: int, gold_left: int) -> str:
        lines = [f"花费 {cost} 金币，剩余 {gold_left} 金币。"]
        for item in items:
            affixes = " / ".join(summarize_affix(affix) for affix in item.get("affixes") or [])
            lines.append(f"{item['name']} [{item['slot']}] {item['rarity']} +{item['level']} {item['main_stat_label']} {item['main_stat_value']:.0f}")
            if affixes:
                lines.append(f"  {affixes}")
        return "\n".join(lines)

    def _capture_text(self, card: dict[str, Any]) -> str:
        return (
            f"抓到 {card['source_name']} 的 {card['rarity']}{card['job']}。\n"
            f"标签：{' / '.join(card.get('tags') or [])}\n"
            f"被动：{passive_name(card['passive_key'])}"
        )

    def _detail_text(self, card: dict[str, Any]) -> str:
        return (
            f"{card['source_name']} - {card['rarity']}{card['job']}\n"
            f"HP {card['hp']} ATK {card['atk']} DEF {card['defense']} SPD {card['speed']}\n"
            f"标签：{' / '.join(card.get('tags') or [])}"
        )

    def _deck_text(self, cards: list[dict[str, Any]], team: list[dict[str, Any]]) -> str:
        lines = ["你的卡组："]
        for idx, card in enumerate(cards, start=1):
            lines.append(f"{idx}. {card['source_name']} {card['rarity']}{card['job']} Lv.{card['level']}")
        lines.append("")
        lines.append("当前队伍：")
        for card in team:
            lines.append(f"- {card['source_name']} ({card['rarity']}{card['job']})")
        return "\n".join(lines)

    def _rank_text(self, rows: list[dict[str, Any]]) -> str:
        lines = ["排行榜："]
        for idx, row in enumerate(rows, start=1):
            lines.append(f"{idx}. {row['nickname']} 分数{row['season_points']} 胜{row['wins']} 负{row['losses']}")
        return "\n".join(lines)

    def _codex_view_data(self, cards: list[dict[str, Any]]) -> dict[str, Any]:
        grouped: dict[str, dict[str, Any]] = {}
        for card in cards:
            key = card["source_user_id"]
            item = grouped.setdefault(
                key,
                {
                    "source_user_id": key,
                    "name": card["source_name"],
                    "avatar": self._avatar_data_url(key),
                    "count": 0,
                    "rarities": [],
                },
            )
            item["count"] += 1
            item["rarities"].append(card["rarity"])
        return {"rows": list(grouped.values())}

    def _leaderboard_rows(self, rows: list[dict[str, Any]], group_id: str) -> list[dict[str, Any]]:
        result = []
        for idx, row in enumerate(rows, start=1):
            result.append(
                {
                    "rank": idx,
                    "nickname": row["nickname"],
                    "points": int(row["season_points"]),
                    "wins": int(row["wins"]),
                    "losses": int(row["losses"]),
                    "streak": int(row["streak"]),
                    "avatar": self._avatar_data_url(row["user_id"]),
                }
            )
        return result

    def _boss_payload(
        self,
        group_id: str,
        boss: dict[str, Any],
        *,
        claimed_summary: str | None = None,
        battle: dict[str, Any] | None = None,
        result_banner: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        top = sorted(boss.get("damage_board") or [], key=lambda item: int(item.get("damage") or 0), reverse=True)[:10]
        rows = []
        for idx, item in enumerate(top, start=1):
            rows.append(
                {
                    "rank": idx,
                    "nickname": self._safe_name(item.get("nickname") or item.get("user_id") or ""),
                    "avatar": self._avatar_data_url(str(item.get("user_id") or "")),
                    "damage": int(item.get("damage") or 0),
                }
            )
        progress = 0.0 if boss["max_hp"] <= 0 else max(0.0, min(1.0, boss["current_hp"] / boss["max_hp"]))
        return {
            "background": self._asset_data_url("bg_boss"),
            "title": "世界 Boss",
            "boss": {
                "name": boss["boss_name"],
                "phase": int(boss.get("boss_phase") or boss.get("phase") or 1),
                "hp": int(boss["current_hp"]),
                "max_hp": int(boss["max_hp"]),
                "progress": progress,
                "attack": int(boss["attack"]),
                "defense": int(boss["defense"]),
            },
            "rows": rows,
            "headline": self._rng.choice(BOSS_LINES),
            "claimed_summary": claimed_summary or "",
            "battle": battle or {},
            "result": result_banner or {},
        }

    def _boss_text(self, boss: dict[str, Any]) -> str:
        top = sorted(boss.get("damage_board") or [], key=lambda item: int(item.get("damage") or 0), reverse=True)[:10]
        lines = [f"{boss['boss_name']} HP {boss['current_hp']}/{boss['max_hp']}"]
        for idx, item in enumerate(top, start=1):
            lines.append(f"{idx}. {item.get('nickname') or item.get('user_id')} {item.get('damage') or 0}")
        return "\n".join(lines)

    def _boss_fight_text(self, result: dict[str, Any], damage: int, boss: dict[str, Any]) -> str:
        lines = [f"本次伤害 {damage}。Boss 剩余 {boss['current_hp']}/{boss['max_hp']}。"]
        for item in result["rounds"]:
            lines.append(f"第{item['round']}回合：{' / '.join(item['events'][:3])}")
        return "\n".join(lines)

    def _merge_damage_board(self, board: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for item in board:
            uid = str(item.get("user_id") or "")
            if not uid:
                continue
            current = merged.setdefault(uid, {"user_id": uid, "nickname": item.get("nickname") or uid, "damage": 0})
            current["damage"] += int(item.get("damage") or 0)
        return sorted(merged.values(), key=lambda item: item["damage"], reverse=True)

    def _ensure_boss_state(self, group_id: str) -> dict[str, Any]:
        today_key = self._daily_reset_key()
        state = self.storage.get_boss_state(group_id)
        if state and state["day_key"] == today_key:
            if int(state.get("current_hp") or 0) <= 0:
                return self._advance_boss_phase(group_id, state)
            return state
        if state:
            self._finalize_boss_rewards(group_id, state)
        template = boss_for_day(today_key)
        new_state = {
            "group_id": group_id,
            "day_key": today_key,
            "boss_key": template["key"],
            "boss_name": template["name"],
            "boss_phase": 1,
            "current_hp": template["hp"],
            "max_hp": template["hp"],
            "attack": template["atk"],
            "defense": template["def"],
            "damage_board": [],
            "claim_log": [],
            "updated_at": int(time.time()),
        }
        return self.storage.upsert_boss_state(group_id, new_state)

    def _advance_boss_phase(self, group_id: str, boss: dict[str, Any]) -> dict[str, Any]:
        phase = int(boss.get("boss_phase") or boss.get("phase") or 1) + 1
        next_hp = int(boss.get("max_hp") or 0) + max(5000, int(boss.get("max_hp") or 0) // 4)
        next_atk = int(boss.get("attack") or 0) + max(8, int(boss.get("attack") or 0) // 10)
        next_def = int(boss.get("defense") or 0) + max(5, int(boss.get("defense") or 0) // 12)
        boss["boss_phase"] = phase
        boss["current_hp"] = next_hp
        boss["max_hp"] = next_hp
        boss["attack"] = next_atk
        boss["defense"] = next_def
        boss["damage_board"] = []
        boss["claim_log"] = []
        base_name = re.sub(r"·P\d+$", "", str(boss["boss_name"]))
        boss["boss_name"] = f"{base_name}·P{phase}"
        boss["updated_at"] = int(time.time())
        return self.storage.upsert_boss_state(group_id, boss)

    def _claim_pending_boss_mail(self, group_id: str, user_id: str) -> str | None:
        mails = self.storage.pending_boss_mail(group_id, user_id)
        if not mails:
            return None
        player = self.storage.get_player(group_id, user_id)
        gold = int(player["gold"])
        scrap = int(player["scrap"])
        notes = []
        created_equipment = []
        for mail in mails:
            gold += int(mail["reward_gold"])
            scrap += int(mail["reward_scrap"])
            if mail.get("reward_equipment"):
                created_equipment.append(self.storage.create_equipment({**mail["reward_equipment"], "group_id": group_id, "owner_user_id": user_id}))
            notes.append(f"+{mail['reward_gold']}金 +{mail['reward_scrap']}零件")
        self.storage.patch_player(group_id, user_id, {"gold": gold, "scrap": scrap})
        self.storage.mark_boss_mail_claimed([mail["id"] for mail in mails])
        return "；".join(notes)

    def _finalize_boss_rewards(self, group_id: str, boss: dict[str, Any]) -> None:
        if boss.get("claim_log"):
            return
        day_key = str(boss.get("day_key") or self._daily_reset_key())
        board = sorted(boss.get("damage_board") or [], key=lambda item: int(item.get("damage") or 0), reverse=True)[:10]
        for rank, item in enumerate(board, start=1):
            damage = int(item.get("damage") or 0)
            gold = 60 + damage // 80
            scrap = 22 + damage // 190
            equipment_reward = generate_equipment(self._rng, group_id, str(item.get("user_id") or ""), guarantee_epic=rank == 1)
            self.storage.create_boss_mail(group_id, str(item.get("user_id") or ""), day_key, boss["boss_name"], gold, scrap, equipment_reward)
        boss["claim_log"] = [item.get("user_id") for item in board]
        self.storage.upsert_boss_state(group_id, boss)

    def _award_boss_kill_bonus(self, group_id: str, user_id: str, nickname: str, boss: dict[str, Any], damage: int) -> None:
        player = self.storage.get_player(group_id, user_id)
        bonus = {
            "gold": int(player["gold"]) + 520,
            "scrap": int(player["scrap"]) + 80,
        }
        equipment_reward = generate_equipment(self._rng, group_id, user_id, guarantee_epic=True)
        self.storage.patch_player(group_id, user_id, bonus)
        self.storage.create_equipment({**equipment_reward, "owner_user_id": user_id, "group_id": group_id})

    def _salvage_reward(self, equipment: dict[str, Any]) -> tuple[int, int]:
        rarity_idx = RARITY_ORDER.index(equipment["rarity"]) if equipment["rarity"] in RARITY_ORDER else 0
        level = int(equipment.get("level") or 0)
        gold = 16 + rarity_idx * 14 + level * 6
        scrap = 4 + rarity_idx * 4 + level * 2
        return gold, scrap

    async def _render_image(self, template_name: str, data: dict[str, Any], stem: str) -> Comp.Image | None:
        path = self.render_dir / f"{stem}.png"
        try:
            await self.renderer.render(template_name, data, path)
            return Comp.Image.fromFileSystem(str(path))
        except Exception as exc:
            logger.warning(f"[群友斗兽场] 渲染失败: {template_name}: {exc}")
            return None

    def _extract_target_user_id(self, event: AstrMessageEvent) -> str:
        try:
            for part in event.get_messages() or []:
                if str(getattr(part, "type", "") or "").lower().endswith("at"):
                    target = getattr(part, "qq", None) or getattr(part, "target", None) or getattr(part, "target_id", None)
                    if target:
                        return str(target)
        except Exception:
            pass
        text = str(getattr(event, "message_str", "") or "")
        match = re.search(r"(\d{5,})", text)
        return match.group(1) if match else ""

    def _extract_target_name(self, event: AstrMessageEvent, user_id: str) -> str:
        try:
            for part in event.get_messages() or []:
                if str(getattr(part, "type", "") or "").lower().endswith("at"):
                    name = getattr(part, "name", None)
                    if name:
                        return self._safe_name(name)
        except Exception:
            pass
        return self._safe_name(user_id)
