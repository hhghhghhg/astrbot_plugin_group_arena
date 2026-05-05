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
from astrbot.api import AstrBotConfig, ToolSet, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

try:  # AstrBot may load the module directly.
    from .battle import build_team_stats, simulate_boss_team, simulate_pvp_team, summarize_team_bonds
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
    from battle import build_team_stats, simulate_boss_team, simulate_pvp_team, summarize_team_bonds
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
    "自动配队",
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
    "智能装备",
    "强化",
    "智能强化",
    "分解",
    "智能分解",
    "羁绊",
    "图鉴",
    "排行榜",
    "赛季",
    "世界boss",
    "打boss",
}


class _ArenaCommandEvent:
    def __init__(self, base: AstrMessageEvent, message_str: str, messages: list[Any] | None = None):
        self._base = base
        self.message_str = message_str
        self._messages = messages

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def get_messages(self):
        if self._messages is not None:
            return self._messages
        return self._base.get_messages()

    def plain_result(self, message: str):
        return self._base.plain_result(message)

    def chain_result(self, chain: list[Any]):
        return self._base.chain_result(chain)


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
        self._llm_tool_names: set[str] = set()

    async def initialize(self):
        self._ensure_default_assets()
        self._register_llm_tools()
        logger.info("[群友斗兽场] 插件已初始化")

    async def terminate(self):
        self._unregister_llm_tools()
        await self.renderer.close()
        logger.info("[群友斗兽场] 插件已停止")

    @filter.on_llm_request()
    async def inject_arena_llm_hint(self, event: AstrMessageEvent, req: Any) -> None:
        if not self._group_id(event):
            return
        prompt = str(getattr(req, "prompt", "") or getattr(event, "message_str", "") or "")
        if not self._looks_like_arena_request(prompt):
            return
        req.system_prompt = (req.system_prompt or "") + "\n" + self._arena_llm_prompt()
        if req.func_tool is None:
            req.func_tool = ToolSet()
        manager = self.context.get_llm_tool_manager()
        for name in self._llm_tool_names:
            tool = manager.get_func(name)
            if tool and getattr(tool, "active", True):
                req.func_tool.add_tool(tool)

    def _register_llm_tools(self) -> None:
        manager = self.context.get_llm_tool_manager()
        for name in (
            "group_arena_view",
            "group_arena_action",
            "group_arena_use_daily",
            "group_arena_analyze",
        ):
            manager.remove_func(name)
            self._llm_tool_names.discard(name)

        self._add_llm_tool(
            "group_arena_view",
            "查看群友斗兽场面板并直接发送图片结果。适合用户说打开卡组、看背包、看第几页、看卡详情、看世界Boss、看排行、看图鉴、看羁绊、看今日剩余次数。",
            [
                {"name": "panel", "type": "string", "description": "面板类型：deck 卡组, inventory 背包, codex 图鉴, detail 卡详情, ranking 排行榜, season 赛季, boss 世界Boss, bonds 羁绊, daily 每日次数。"},
                {"name": "page", "type": "number", "description": "页码，用户说第几页或卡组1时传 1。默认 1。"},
                {"name": "card_no", "type": "number", "description": "卡详情要看的卡序号。其他面板可传 0。"},
            ],
            self.llm_group_arena_view,
        )
        self._add_llm_tool(
            "group_arena_action",
            "执行一次群友斗兽场动作并直接发送结果。适合抓群友、签到、训练、探索、闯塔、抽装备、出战、自动配队、给某张卡自动装合适装备、自动强化最值得强化的装备、自动分解没价值的装备、挑战、装备、强化、分解、打Boss。",
            [
                {"name": "action", "type": "string", "description": "动作：capture 抓群友, checkin 签到, train 训练, explore 探索, tower 闯塔, draw 抽装备, set_team 出战, auto_team 自动配队, smart_equip 自动给指定卡装合适装备, smart_refine 自动强化最值得强化的装备, smart_disassemble 自动分解没价值的装备, challenge 挑战, equip 装备, refine 强化, disassemble 分解, boss 打Boss, world_boss 看Boss。"},
                {"name": "card_no", "type": "number", "description": "卡序号，用于训练、出战、装备。没有就传 0。"},
                {"name": "equipment_no", "type": "number", "description": "装备序号，用于装备、强化、分解。没有就传 0。"},
                {"name": "count", "type": "number", "description": "抽装备数量，只能是 1 或 10。默认 1。"},
                {"name": "target", "type": "string", "description": "挑战对象，可填 QQ 号或群内昵称关键词。"},
                {"name": "extra", "type": "string", "description": "额外参数，例如出战多个卡序号写 '1 2 3'，自动配队可写 strongest/best，智能装备时可写卡名，分解关键词写 '普通' 或 '未装备'。"},
            ],
            self.llm_group_arena_action,
        )
        self._add_llm_tool(
            "group_arena_use_daily",
            "连续执行群友斗兽场每日次数直到用完或无法继续，只返回一次汇总结果。适合用户说把今天闯塔次数用完、把探索次数用完、把Boss次数打完、把抓群友次数用完。",
            [
                {"name": "action", "type": "string", "description": "要用完的每日动作：capture 抓群友, explore 探索, tower 闯塔, boss 打Boss, checkin 签到。"},
                {"name": "max_times", "type": "number", "description": "最多连续执行次数，默认 8，防止误触发过长操作。"},
            ],
            self.llm_group_arena_use_daily,
        )
        self._add_llm_tool(
            "group_arena_analyze",
            "分析当前卡组强度或比较两人的当前队伍，只返回一条简洁结论。适合用户说评价一下我的卡组、分析我的卡组、我的卡组厉害还是他的卡组厉害。",
            [
                {"name": "mode", "type": "string", "description": "分析类型：review 评价我的当前队伍，compare 比较我和目标的当前队伍。"},
                {"name": "target", "type": "string", "description": "比较对象，可填 QQ 号、群昵称关键词，或在原消息里直接 @ 对方。评价自己时可留空。"},
            ],
            self.llm_group_arena_analyze,
        )

    def _add_llm_tool(self, name: str, desc: str, args: list[dict[str, Any]], handler: Any) -> None:
        self.context.get_llm_tool_manager().add_func(name, args, desc, handler)
        self._llm_tool_names.add(name)

    def _unregister_llm_tools(self) -> None:
        manager = self.context.get_llm_tool_manager()
        for name in list(self._llm_tool_names):
            manager.remove_func(name)
        self._llm_tool_names.clear()

    async def llm_group_arena_view(self, event: AstrMessageEvent, panel: str = "deck", page: float = 1, card_no: float = 0):
        """查看群友斗兽场面板。"""
        command = self._llm_view_command(panel, page, card_no)
        async for item in self._run_llm_command(event, command):
            yield item

    async def llm_group_arena_action(
        self,
        event: AstrMessageEvent,
        action: str = "",
        card_no: float = 0,
        equipment_no: float = 0,
        count: float = 1,
        target: str = "",
        extra: str = "",
    ):
        """执行一次群友斗兽场动作。"""
        command = self._llm_action_command(
            event,
            action,
            card_no=card_no,
            equipment_no=equipment_no,
            count=count,
            target=target,
            extra=extra,
        )
        if not command:
            yield "没有识别到可执行的群友斗兽场动作。"
            return
        async for item in self._run_llm_command(event, command):
            yield item

    async def llm_group_arena_use_daily(self, event: AstrMessageEvent, action: str = "tower", max_times: float = 8):
        """连续使用每日次数。"""
        group_id = self._group_id(event)
        if not group_id:
            yield "群友斗兽场只能在群聊中使用。"
            return
        action_key = self._normalize_arena_action(action)
        counter_key = {
            "capture": "capture_used",
            "explore": "explore_used",
            "tower": "tower_used",
            "boss": "boss_used",
        }.get(action_key)
        limit_key_default = {
            "capture": ("daily_capture_limit", 3),
            "explore": ("daily_explore_limit", 2),
            "tower": ("daily_tower_limit", 3),
            "boss": ("daily_boss_limit", 2),
        }.get(action_key)
        if action_key == "checkin":
            player = self._ensure_player(event)
            today = self._daily_reset_key()
            if str(player.get("last_checkin_key") or "") == today:
                yield "今天已经签过到了。"
                return
            before = self._snapshot_player_metrics(group_id, str(event.get_sender_id() or ""))
            await self._run_llm_command_silent(event, "签到")
            after = self._snapshot_player_metrics(group_id, str(event.get_sender_id() or ""))
            yield self._daily_batch_summary(
                action_key="checkin",
                command="签到",
                runs=1,
                before=before,
                after=after,
            )
            return
        if not counter_key or not limit_key_default:
            yield "这个动作没有每日次数可用完。可用：抓群友、探索、闯塔、打Boss、签到。"
            return

        command = self._llm_action_command(event, action_key)
        if not command:
            yield "没有识别到可执行的每日动作。"
            return
        max_runs = max(1, min(12, self._coerce_int(max_times, 8)))
        runs = 0
        user_id = str(event.get_sender_id() or "")
        before = self._snapshot_player_metrics(group_id, user_id)
        before_extra = {
            "card_count": len(self.storage.list_cards(group_id, user_id)),
            "equipment_count": len(self.storage.list_equipment(group_id, user_id)),
            "boss": self.storage.get_boss_state(group_id) if action_key == "boss" else None,
        }
        for _ in range(max_runs):
            player = self._ensure_player(event)
            limit = self._daily_limit(*limit_key_default)
            if int(player.get(counter_key) or 0) >= limit:
                break
            before_used = int(player.get(counter_key) or 0)
            await self._run_llm_command_silent(event, command)
            runs += 1
            try:
                after_player = self.storage.get_player(group_id, user_id)
            except Exception:
                break
            if int(after_player.get(counter_key) or 0) <= before_used:
                break
        after = self._snapshot_player_metrics(group_id, user_id)
        after_extra = {
            "card_count": len(self.storage.list_cards(group_id, user_id)),
            "equipment_count": len(self.storage.list_equipment(group_id, user_id)),
            "boss": self.storage.get_boss_state(group_id) if action_key == "boss" else None,
        }
        yield self._daily_batch_summary(
            action_key=action_key,
            command=command,
            runs=runs,
            before=before,
            after=after,
            before_extra=before_extra,
            after_extra=after_extra,
        )

    async def llm_group_arena_analyze(self, event: AstrMessageEvent, mode: str = "review", target: str = ""):
        """分析卡组强度或比较两套队伍。"""
        group_id = self._group_id(event)
        if not group_id:
            yield "群友斗兽场只能在群聊中使用。"
            return
        mode_text = str(mode or "").strip().lower()
        if mode_text == "compare" or str(target or "").strip():
            target_user_id = self._extract_target_user_id(event)
            if not target_user_id:
                target_user_id = self._resolve_target_user_id_for_llm(event, target)
            if not target_user_id:
                yield "没找到你要比较的对象，最好直接 @ 对方。"
                return
            if str(target_user_id) == str(event.get_sender_id() or ""):
                yield self._analyze_team_review(event)
                return
            yield self._analyze_team_compare(event, target_user_id)
            return
        yield self._analyze_team_review(event)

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

    @filter.command("自动配队", alias={"斗兽场自动配队", "最强阵容", "自动阵容"})
    async def cmd_auto_team(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            cards = self.storage.list_cards(group_id, player["user_id"])
            if not cards:
                yield event.plain_result("你还没有卡。先抓群友。")
                return
            equipment = self.storage.list_equipment(group_id, player["user_id"])
            result = self._auto_build_best_team(group_id, player["user_id"], cards, equipment)
            team = result["team"]
            names = " / ".join(card["source_name"] for card in team) if team else "空"
            equipped_lines = []
            for card in team:
                items = result["equipment_map"].get(card["id"], [])
                if items:
                    equipped_lines.append(f"{card['source_name']}：{'、'.join(item['name'] for item in items)}")
            detail = f"；装备已重配：{'；'.join(equipped_lines)}" if equipped_lines else ""
            yield event.plain_result(f"已自动配好当前最强阵容：{names}。评分 {result['score']}，风格 {result['style']}{detail}")

    @filter.command("每日状态", alias={"斗兽场每日状态", "今日次数", "剩余次数"})
    async def cmd_daily_status(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        player = self._ensure_player(event)
        yield event.plain_result(self._daily_status_text(player))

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
        token = tokens[1] if len(tokens) > 1 else ""
        card_hint = self._resolve_card_ref_token(event, token)
        if not card_hint:
            yield event.plain_result("用法：/训练 <卡序号或卡名>")
            return
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            card = self._resolve_card_ref(event, int(card_hint["display_no"]))
            if not card or card["owner_user_id"] != player["user_id"]:
                yield event.plain_result("没找到这张卡，去 /我的卡组 看序号或确认名字。")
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
            yield event.plain_result("用法：/装备 <卡序号或卡名> <装备序号>")
            return
        group_id = self._group_id(event)
        player = self._ensure_player(event)
        card_hint = self._resolve_card_ref_token(event, tokens[1])
        card = self._resolve_card_ref(event, int(card_hint["display_no"])) if card_hint else None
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

    @filter.command("智能装备", alias={"斗兽场智能装备", "自动装备"})
    async def cmd_smart_equip(self, event: AstrMessageEvent):
        tokens = self._command_tokens(event)
        if len(tokens) < 2:
            yield event.plain_result("用法：/智能装备 <卡序号或卡名>")
            return
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            card_hint = self._resolve_card_ref_token(event, " ".join(tokens[1:]))
            card = self._resolve_card_ref(event, int(card_hint["display_no"])) if card_hint else None
            if not card or card["owner_user_id"] != player["user_id"]:
                yield event.plain_result("没找到这张卡。")
                return
            equipment = self.storage.list_equipment(group_id, player["user_id"])
            result = self._smart_equip_for_card(card, equipment)
            if not result["equipped"]:
                yield event.plain_result(f"{card['source_name']} 现在没有更合适的可用装备。")
                return
            names = "、".join(item["name"] for item in result["equipped"])
            yield event.plain_result(f"已给 {card['source_name']} 自动装上更合适的装备：{names}")

    @filter.command("智能强化", alias={"斗兽场智能强化", "自动强化"})
    async def cmd_smart_refine(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            equipment = self.storage.list_equipment(group_id, player["user_id"])
            target = self._pick_best_refine_target(group_id, player["user_id"], equipment)
            if not target:
                yield event.plain_result("当前没有值得优先强化的装备。")
                return
            cost = 4 + int(target["level"])
            if int(player["scrap"]) < cost:
                yield event.plain_result(f"强化零件不够。当前最该强化的是 {target['name']}，还差 {cost - int(player['scrap'])}。")
                return
            success, target = self._refine_once(group_id, player["user_id"], target)
            if success:
                yield event.plain_result(f"已自动强化最值得投资源的装备：{target['name']}，现在 +{target['level']}。")
            else:
                yield event.plain_result(f"已尝试强化最值得投资源的装备：{target['name']}，这次失败，等级保住。")

    @filter.command("智能分解", alias={"斗兽场智能分解", "自动分解"})
    async def cmd_smart_disassemble(self, event: AstrMessageEvent):
        group_id = self._group_id(event)
        if not group_id:
            yield event.plain_result("这个命令只能在群里用。")
            return
        async with self._group_lock(group_id):
            player = self._ensure_player(event)
            owned = self.storage.list_equipment(group_id, player["user_id"])
            targets = self._pick_low_value_equipment(group_id, player["user_id"], owned)
            if not targets:
                yield event.plain_result("当前没筛出适合自动分解的低价值装备。")
                return
            gold_gain, scrap_gain, count = self._disassemble_items(group_id, player["user_id"], player, targets)
            preview = "、".join(item["name"] for item in targets[:4])
            suffix = "..." if len(targets) > 4 else ""
            yield event.plain_result(f"已自动分解 {count} 件低价值装备：{preview}{suffix}。金币 +{gold_gain}，零件 +{scrap_gain}。")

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
        success, equipment = self._refine_once(group_id, player["user_id"], equipment)
        if success:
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
        gold_gain, scrap_gain, _ = self._disassemble_items(group_id, player["user_id"], player, targets)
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

    async def _run_llm_command(self, event: AstrMessageEvent, command: str):
        proxy = self._make_command_event(event, command)
        handler = self._command_handler_for(command)
        if not handler:
            yield event.plain_result(f"没有这个群友斗兽场动作：/{command}")
            return
        async for item in handler(proxy):
            yield item

    async def _run_llm_command_silent(self, event: AstrMessageEvent, command: str) -> None:
        async for _ in self._run_llm_command(event, command):
            pass

    def _make_command_event(self, event: AstrMessageEvent, command: str) -> AstrMessageEvent:
        text = command if str(command).startswith("/") else f"/{command}"
        messages = None
        at_match = re.search(r"@(\d{5,})", text)
        if at_match:
            try:
                messages = list(event.get_messages() or [])
            except Exception:
                messages = []
            messages.append(Comp.At(qq=at_match.group(1), name=at_match.group(1)))
        return _ArenaCommandEvent(event, text, messages)  # type: ignore[return-value]

    def _command_handler_for(self, command: str) -> Any:
        name = str(command).lstrip("/").split(maxsplit=1)[0].lower()
        return {
            "抓群友": self.cmd_capture,
            "我的卡组": self.cmd_my_deck,
            "卡详情": self.cmd_card_detail,
            "出战": self.cmd_set_team,
            "自动配队": self.cmd_auto_team,
            "每日状态": self.cmd_daily_status,
            "挑战": self.cmd_challenge,
            "签到": self.cmd_checkin,
            "训练": self.cmd_train,
            "探索": self.cmd_explore,
            "闯塔": self.cmd_tower,
            "抽装备": self.cmd_draw_equipment,
            "背包": self.cmd_inventory,
            "装备": self.cmd_equip,
            "智能装备": self.cmd_smart_equip,
            "强化": self.cmd_refine,
            "智能强化": self.cmd_smart_refine,
            "分解": self.cmd_disassemble,
            "智能分解": self.cmd_smart_disassemble,
            "羁绊": self.cmd_bonds,
            "图鉴": self.cmd_codex,
            "排行榜": self.cmd_rank,
            "赛季": self.cmd_season,
            "世界boss": self.cmd_world_boss,
            "打boss": self.cmd_attack_boss,
        }.get(name)

    def _llm_view_command(self, panel: Any, page: Any, card_no: Any) -> str:
        key = self._normalize_arena_panel(panel)
        page_no = self._coerce_int(page, 1)
        card_ref = self._coerce_int(card_no, 0)
        if key == "inventory":
            return f"背包 {page_no}"
        if key == "codex":
            return f"图鉴 {page_no}"
        if key == "detail":
            return f"卡详情 {max(1, card_ref or page_no)}"
        if key == "ranking":
            return "排行榜"
        if key == "season":
            return "赛季"
        if key == "boss":
            return "世界boss"
        if key == "bonds":
            return "羁绊"
        if key == "daily":
            return "每日状态"
        return f"我的卡组 {page_no}"

    def _llm_action_command(
        self,
        event: AstrMessageEvent,
        action: Any,
        *,
        card_no: Any = 0,
        equipment_no: Any = 0,
        count: Any = 1,
        target: Any = "",
        extra: Any = "",
    ) -> str:
        key = self._normalize_arena_action(action)
        card_ref = self._coerce_int(card_no, 0)
        equipment_ref = self._coerce_int(equipment_no, 0)
        draw_count = 10 if self._coerce_int(count, 1) == 10 else 1
        extra_text = str(extra or "").strip()
        if key == "capture":
            return "抓群友"
        if key == "checkin":
            return "签到"
        if key == "train":
            if card_ref > 0:
                return f"训练 {max(1, card_ref)}"
            resolved = self._resolve_card_ref_token(event, extra_text or str(target or ""))
            if resolved:
                return f"训练 {resolved['display_no']}"
            return ""
        if key == "explore":
            return "探索"
        if key == "tower":
            return "闯塔"
        if key == "draw":
            return f"抽装备 {draw_count}"
        if key == "set_team":
            refs = [token for token in re.findall(r"\d+", extra_text)[:3]]
            if not refs and card_ref:
                refs = [str(card_ref)]
            return f"出战 {' '.join(refs)}".strip()
        if key == "auto_team":
            return "自动配队"
        if key == "smart_equip":
            if card_ref > 0:
                return f"智能装备 {card_ref}"
            resolved = self._resolve_card_ref_token(event, extra_text or str(target or ""))
            if resolved:
                return f"智能装备 {resolved['display_no']}"
            return ""
        if key == "smart_refine":
            return "智能强化"
        if key == "smart_disassemble":
            return "智能分解"
        if key == "challenge":
            target_user_id = self._resolve_target_user_id_for_llm(event, str(target or extra_text or ""))
            return f"挑战 @{target_user_id}" if target_user_id else ""
        if key == "equip":
            return f"装备 {max(1, card_ref)} {max(1, equipment_ref)}"
        if key == "refine":
            return f"强化 {max(1, equipment_ref or card_ref)}"
        if key == "disassemble":
            token = extra_text or str(max(1, equipment_ref or card_ref))
            return f"分解 {token}"
        if key == "world_boss":
            return "世界boss"
        if key == "boss":
            return "打boss"
        return ""

    def _normalize_arena_panel(self, value: Any) -> str:
        text = str(value or "").strip().lower()
        aliases = {
            "deck": {"deck", "cards", "card", "卡组", "我的卡组", "卡牌", "我的牌"},
            "inventory": {"inventory", "bag", "背包", "装备背包", "装备"},
            "codex": {"codex", "图鉴", "收集"},
            "detail": {"detail", "card_detail", "卡详情", "详情"},
            "ranking": {"rank", "ranking", "leaderboard", "排行", "排行榜"},
            "season": {"season", "赛季"},
            "boss": {"boss", "world_boss", "世界boss", "世界Boss", "boss面板"},
            "bonds": {"bond", "bonds", "羁绊"},
            "daily": {"daily", "daily_status", "每日状态", "今日次数", "剩余次数", "次数", "日常"},
        }
        for key, words in aliases.items():
            if text in {word.lower() for word in words}:
                return key
        return "deck"

    def _normalize_arena_action(self, value: Any) -> str:
        text = str(value or "").strip().lower()
        aliases = {
            "capture": {"capture", "抓", "抓群友", "抽卡", "抓卡"},
            "checkin": {"checkin", "签到", "补给", "每日补给"},
            "train": {"train", "训练", "升级"},
            "explore": {"explore", "探索", "巡逻"},
            "tower": {"tower", "闯塔", "爬塔", "塔战"},
            "draw": {"draw", "抽装备", "装备抽卡", "抽奖"},
            "set_team": {"set_team", "team", "出战", "上阵", "编队"},
            "auto_team": {"auto_team", "自动配队", "自动阵容", "最强阵容", "最佳阵容", "配队", "配阵容", "凑阵容"},
            "smart_equip": {"smart_equip", "智能装备", "自动装备", "合适装备", "推荐装备", "配装备", "装合适的装备"},
            "smart_refine": {"smart_refine", "智能强化", "自动强化", "强化最值得强化的装备", "最值得强化", "强化推荐"},
            "smart_disassemble": {"smart_disassemble", "智能分解", "自动分解", "分解没价值的装备", "清垃圾装备", "垃圾分解"},
            "challenge": {"challenge", "挑战", "打人", "对战", "pk", "决斗"},
            "equip": {"equip", "装备", "穿装备", "装上"},
            "refine": {"refine", "强化", "强化装备"},
            "disassemble": {"disassemble", "分解", "拆装备"},
            "world_boss": {"world_boss", "世界boss", "看boss", "boss面板"},
            "boss": {"boss", "打boss", "打Boss", "揍boss"},
        }
        for key, words in aliases.items():
            if text in {word.lower() for word in words}:
                return key
        return text

    def _resolve_target_user_id_for_llm(self, event: AstrMessageEvent, target: str) -> str:
        target = str(target or "").strip()
        match = re.search(r"\d{5,}", target)
        if match:
            return match.group(0)
        group_id = self._group_id(event)
        if not group_id or not target:
            return ""
        target_norm = target.lower()
        players = self.storage.list_players(group_id)
        for player in players:
            nickname = str(player.get("nickname") or "")
            if nickname and (target_norm in nickname.lower() or nickname.lower() in target_norm):
                return str(player.get("user_id") or "")
        cards = self.storage.list_group_cards(group_id)
        for card in cards:
            nickname = str(card.get("source_name") or "")
            if nickname and (target_norm in nickname.lower() or nickname.lower() in target_norm):
                return str(card.get("source_user_id") or "")
        return ""

    def _coerce_int(self, value: Any, default: int = 0) -> int:
        parsed = self._parse_int(value)
        if parsed is not None:
            return parsed
        try:
            return int(float(str(value).strip()))
        except Exception:
            return default

    def _looks_like_arena_request(self, text: str) -> bool:
        text = str(text or "")
        if not text:
            return False
        keywords = (
            "斗兽场",
            "卡组",
            "卡牌",
            "抓群友",
            "群友",
            "签到",
            "训练",
            "探索",
            "闯塔",
            "爬塔",
            "抽装备",
            "背包",
            "装备",
            "强化",
            "分解",
            "阵容",
            "配队",
            "世界boss",
            "打boss",
            "boss",
            "排行榜",
            "赛季",
            "羁绊",
            "次数",
            "日常",
        )
        return any(word.lower() in text.lower() for word in keywords)

    def _arena_llm_prompt(self) -> str:
        return (
            "[群友斗兽场]\n"
            "当用户用自然语言表达群友斗兽场操作时，优先调用工具，不要要求用户改用斜杠命令。\n"
            "查看类需求调用 group_arena_view，例如“打开我的卡组1”表示 panel=deck,page=1；“看背包第2页”表示 panel=inventory,page=2。\n"
            "查看每日剩余次数时调用 group_arena_view 且 panel=daily，例如“我还有哪个每天次数没清”“今天还剩几次”。\n"
            "单次动作调用 group_arena_action，例如抓群友、签到、训练3、训练魔鬼司令、探索、闯塔、抽装备10、打Boss、挑战某人、自动配队。\n"
            "用户说“把今天的闯塔/探索/Boss/抓群友次数用完”时调用 group_arena_use_daily，并且优先只给一次汇总结果，不要连续发多条。\n"
            "用户说“评价一下我的卡组”“分析我的卡组”“我的卡组厉害还是他的卡组厉害@某人”时调用 group_arena_analyze。\n"
            "用户说“在我的背包里帮我凑一套最强阵容”“给我自动配队”时，调用 group_arena_action 且 action=auto_team，不要只打开背包。\n"
            "用户说“给4装上合适的装备”“给魔鬼司令推荐装备”时，调用 group_arena_action 且 action=smart_equip，不要要求用户先报装备序号。\n"
            "用户说“强化最值得强化的装备”时，调用 group_arena_action 且 action=smart_refine。\n"
            "用户说“分解没价值的装备”“帮我清垃圾装备”时，调用 group_arena_action 且 action=smart_disassemble。\n"
            "卡和装备都使用图片面板中显示的序号，不使用数据库 id。工具执行后通常已经把图片或文本发到群里，最终回复只需简短确认，不要把同一结果重复说一遍。"
        )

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

    def _resolve_card_ref_token(self, event: AstrMessageEvent, token: str) -> dict[str, Any] | None:
        group_id = self._group_id(event)
        user_id = str(event.get_sender_id() or "")
        cards = self.storage.list_cards(group_id, user_id)
        if not cards:
            return None
        token = str(token or "").strip()
        if not token:
            return None
        ref = self._parse_int(token)
        if ref is not None:
            index = ref - 1
            if 0 <= index < len(cards):
                return {**cards[index], "display_no": index + 1}
        normalized = token.lower().replace(" ", "")
        candidates: list[tuple[int, dict[str, Any]]] = []
        for index, card in enumerate(cards):
            name = str(card.get("source_name") or "").strip()
            safe = name.lower().replace(" ", "")
            if not safe:
                continue
            score = 0
            if safe == normalized:
                score = 1000
            elif normalized in safe:
                score = 700 + len(normalized)
            elif safe in normalized:
                score = 500 + len(safe)
            if score:
                candidates.append((score, {**card, "display_no": index + 1}))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], int(item[1].get("level") or 1), int(item[1].get("star") or 1), int(item[1].get("id") or 0)), reverse=True)
        return candidates[0][1]

    def _resolve_equipment_ref(self, group_id: str, user_id: str, token: str) -> dict[str, Any] | None:
        equipment = self.storage.list_equipment(group_id, user_id)
        ref = self._parse_int(token)
        if ref is None:
            return None
        index = ref - 1
        if 0 <= index < len(equipment):
            return equipment[index]
        return None

    def _daily_status_text(self, player: dict[str, Any]) -> str:
        rows = [
            ("签到", 1, 1 if str(player.get("last_checkin_key") or "") == self._daily_reset_key() else 0),
            ("抓群友", self._daily_limit("daily_capture_limit", 3), int(player.get("capture_used") or 0)),
            ("挑战", self._daily_limit("daily_challenge_limit", 5), int(player.get("challenge_used") or 0)),
            ("探索", self._daily_limit("daily_explore_limit", 2), int(player.get("explore_used") or 0)),
            ("闯塔", self._daily_limit("daily_tower_limit", 3), int(player.get("tower_used") or 0)),
            ("Boss", self._daily_limit("daily_boss_limit", 2), int(player.get("boss_used") or 0)),
        ]
        uncleared = [name for name, limit, used in rows if used < limit]
        lines = ["今日剩余次数："]
        for name, limit, used in rows:
            left = max(0, limit - used)
            lines.append(f"- {name}：{left}/{limit}（已用 {used}）")
        if uncleared:
            lines.append("还没清掉的有：" + "、".join(uncleared))
        else:
            lines.append("今天能清的次数已经基本清完了。")
        return "\n".join(lines)

    def _auto_build_best_team(
        self,
        group_id: str,
        user_id: str,
        cards: list[dict[str, Any]],
        equipment: list[dict[str, Any]],
    ) -> dict[str, Any]:
        card_pool = list(cards)[:]
        card_scores = sorted(
            ((self._single_card_power(card), card) for card in card_pool),
            key=lambda item: item[0],
            reverse=True,
        )
        chosen = [card for _, card in card_scores[:3]]
        if not chosen:
            return {"team": [], "equipment_map": {}, "score": 0, "style": "空"}

        equip_pool = [dict(item) for item in equipment]
        for item in equip_pool:
            if item.get("equipped_card_id"):
                self.storage.patch_equipment(int(item["id"]), {"equipped_card_id": None})
                item["equipped_card_id"] = None

        chosen_ids = {int(card["id"]) for card in chosen}
        for card in chosen:
            slot_best: dict[str, tuple[float, dict[str, Any]]] = {}
            for item in equip_pool:
                if item.get("equipped_card_id"):
                    continue
                score = self._equipment_fit_score(card, item)
                slot = str(item.get("slot") or "")
                best = slot_best.get(slot)
                if best is None or score > best[0]:
                    slot_best[slot] = (score, item)
            for _, item in slot_best.values():
                self.storage.patch_equipment(int(item["id"]), {"equipped_card_id": int(card["id"])})
                item["equipped_card_id"] = int(card["id"])

        main_id = int(chosen[0]["id"]) if chosen else None
        sup1 = int(chosen[1]["id"]) if len(chosen) > 1 else None
        sup2 = int(chosen[2]["id"]) if len(chosen) > 2 else None
        self.storage.set_team(group_id, user_id, main_id, sup1, sup2)

        equipped = self._get_equipment_for_cards([int(card["id"]) for card in chosen])
        equipment_map = self._group_equipment_by_card(equipped)
        bundle = self._team_analysis_bundle(chosen, equipped)
        return {
            "team": chosen,
            "equipment_map": equipment_map,
            "score": int(bundle["score"]),
            "style": str(bundle["style"]),
        }

    def _smart_equip_for_card(self, card: dict[str, Any], equipment: list[dict[str, Any]]) -> dict[str, Any]:
        owned = [dict(item) for item in equipment if str(item.get("owner_user_id") or "") == str(card.get("owner_user_id") or "")]
        current = [item for item in owned if int(item.get("equipped_card_id") or 0) == int(card["id"])]
        current_by_slot = {str(item.get("slot") or ""): item for item in current}
        equipped: list[dict[str, Any]] = []

        for slot in ("武器", "护甲", "饰品"):
            best_item = None
            best_score = -1e18
            for item in owned:
                if str(item.get("slot") or "") != slot:
                    continue
                equip_to = int(item.get("equipped_card_id") or 0)
                if equip_to and equip_to != int(card["id"]):
                    continue
                score = self._equipment_fit_score(card, item)
                if score > best_score:
                    best_score = score
                    best_item = item
            if not best_item:
                continue
            current_item = current_by_slot.get(slot)
            if current_item and int(current_item["id"]) != int(best_item["id"]):
                self.storage.patch_equipment(int(current_item["id"]), {"equipped_card_id": None})
            if not current_item or int(current_item["id"]) != int(best_item["id"]):
                self.storage.patch_equipment(int(best_item["id"]), {"equipped_card_id": int(card["id"])})
            equipped.append(self.storage.get_equipment(int(best_item["id"])))
        return {"equipped": equipped}

    def _pick_best_refine_target(self, group_id: str, user_id: str, equipment: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not equipment:
            return None
        cards = self.storage.list_cards(group_id, user_id)
        team = self._get_team_cards(group_id, user_id)
        card_map = {int(card["id"]): card for card in cards}
        team_ids = {int(card["id"]) for card in team}
        best: tuple[float, dict[str, Any]] | None = None
        for item in equipment:
            level = int(item.get("level") or 0)
            if level >= 15:
                continue
            equipped_card_id = int(item.get("equipped_card_id") or 0)
            if equipped_card_id and equipped_card_id in card_map:
                fit = self._equipment_fit_score(card_map[equipped_card_id], item)
            else:
                fit = self._equipment_future_value(cards, item)
            priority = fit
            rarity = str(item.get("rarity") or "")
            priority += {"普通": 0, "稀有": 16, "史诗": 42, "传说": 88}.get(rarity, 0)
            priority -= level * 18
            if equipped_card_id in team_ids:
                priority += 120
            elif equipped_card_id:
                priority += 55
            elif rarity in {"史诗", "传说"}:
                priority += 28
            if best is None or priority > best[0]:
                best = (priority, item)
        return best[1] if best else None

    def _pick_low_value_equipment(self, group_id: str, user_id: str, equipment: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not equipment:
            return []
        cards = self.storage.list_cards(group_id, user_id)
        candidates: list[tuple[str, float, dict[str, Any]]] = []
        for item in equipment:
            if item.get("equipped_card_id"):
                continue
            rarity = str(item.get("rarity") or "")
            level = int(item.get("level") or 0)
            if rarity not in {"普通", "稀有"}:
                continue
            if level > 1:
                continue
            utility = self._equipment_future_value(cards, item)
            if rarity == "普通":
                utility -= 18
            candidates.append((str(item.get("slot") or ""), utility, item))
        if not candidates:
            return []

        by_slot: dict[str, list[tuple[float, dict[str, Any]]]] = defaultdict(list)
        for slot, utility, item in candidates:
            by_slot[slot].append((utility, item))

        trash: list[dict[str, Any]] = []
        for slot, rows in by_slot.items():
            rows.sort(key=lambda pair: pair[0], reverse=True)
            keep_n = 2
            for idx, (utility, item) in enumerate(rows):
                rarity = str(item.get("rarity") or "")
                if idx >= keep_n and (rarity == "普通" or utility < 150):
                    trash.append(item)
                elif rarity == "普通" and utility < 85 and idx >= 1:
                    trash.append(item)
        unique: dict[int, dict[str, Any]] = {}
        for item in trash:
            unique[int(item["id"])] = item
        return sorted(unique.values(), key=lambda item: (str(item.get("slot") or ""), str(item.get("rarity") or ""), int(item.get("id") or 0)))

    def _equipment_future_value(self, cards: list[dict[str, Any]], equipment: dict[str, Any]) -> float:
        if not cards:
            return 0.0
        return max(self._equipment_fit_score(card, equipment) for card in cards)

    def _refine_once(self, group_id: str, user_id: str, equipment: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        level = int(equipment.get("level") or 0)
        cost = 4 + level
        self.storage.patch_player(group_id, user_id, {"scrap": int(self.storage.get_player(group_id, user_id)["scrap"]) - cost})
        success_rate = max(35, 92 - level * 4)
        if self._rng.randint(1, 100) <= success_rate:
            equipment = self.storage.patch_equipment(int(equipment["id"]), {"level": level + 1})
            return True, equipment
        return False, self.storage.get_equipment(int(equipment["id"]))

    def _disassemble_items(self, group_id: str, user_id: str, player: dict[str, Any], targets: list[dict[str, Any]]) -> tuple[int, int, int]:
        gold_gain = 0
        scrap_gain = 0
        deleted: list[int] = []
        for item in targets:
            g, s = self._salvage_reward(item)
            gold_gain += g
            scrap_gain += s
            deleted.append(int(item["id"]))
        self.storage.delete_equipment(deleted)
        self.storage.patch_player(
            group_id,
            user_id,
            {"gold": int(player["gold"]) + gold_gain, "scrap": int(player["scrap"]) + scrap_gain},
        )
        return gold_gain, scrap_gain, len(deleted)

    def _single_card_power(self, card: dict[str, Any]) -> float:
        level = max(1, int(card.get("level") or 1))
        star = max(1, int(card.get("star") or 1))
        growth = (
            int(card.get("growth_hp") or 0) * 0.18
            + int(card.get("growth_atk") or 0) * 2.6
            + int(card.get("growth_defense") or 0) * 1.8
            + int(card.get("growth_speed") or 0) * 2.0
        )
        base = (
            int(card.get("hp") or 0) * 0.24
            + int(card.get("atk") or 0) * 3.5
            + int(card.get("defense") or 0) * 2.3
            + int(card.get("speed") or 0) * 2.8
        )
        rarity_bonus = {"普通": 0, "稀有": 45, "史诗": 115, "传说": 220}.get(str(card.get("rarity") or ""), 0)
        tag_bonus = len(card.get("tags") or []) * 12
        return base + growth * level + star * 38 + rarity_bonus + tag_bonus

    def _equipment_fit_score(self, card: dict[str, Any], equipment: dict[str, Any]) -> float:
        score = 0.0
        scaled_main = float(self._scaled_equipment_value(equipment))
        slot = str(equipment.get("slot") or "")
        job = str(card.get("job") or "")
        rarity_bonus = {"普通": 0, "稀有": 18, "史诗": 52, "传说": 110}.get(str(equipment.get("rarity") or ""), 0)
        score += rarity_bonus + int(equipment.get("level") or 0) * 8

        main_type = str(equipment.get("main_stat_type") or "")
        score += self._stat_key_fit_weight(job, main_type) * scaled_main
        for affix in equipment.get("affixes") or []:
            value = float(affix.get("value") or 0)
            if affix.get("kind") == "ratio":
                value *= 100
            score += self._stat_key_fit_weight(job, str(affix.get("key") or "")) * value * 0.72

        if slot == "武器":
            score += 24 if job in {"狂战", "速攻", "诡术"} else 8
        elif slot == "护甲":
            score += 24 if job in {"肉盾", "反击", "控场"} else 10
        elif slot == "饰品":
            score += 18 if job in {"速攻", "诡术", "控场"} else 10
        return score

    def _stat_key_fit_weight(self, job: str, key: str) -> float:
        table = {
            "狂战": {"atk_flat": 3.0, "crit_rate": 2.4, "ignore_def": 2.2, "spd_flat": 1.4, "hp_flat": 1.0, "def_flat": 0.8, "regen": 0.6},
            "速攻": {"spd_flat": 3.0, "crit_rate": 2.5, "atk_flat": 2.2, "ignore_def": 1.8, "hp_flat": 0.7, "def_flat": 0.6, "regen": 0.5},
            "控场": {"spd_flat": 2.5, "ignore_def": 1.9, "def_flat": 1.7, "regen": 1.5, "atk_flat": 1.3, "hp_flat": 1.2, "crit_rate": 1.0},
            "肉盾": {"hp_flat": 3.0, "def_flat": 2.8, "regen": 2.2, "spd_flat": 0.8, "atk_flat": 0.7, "crit_rate": 0.5, "ignore_def": 0.4},
            "反击": {"def_flat": 2.6, "hp_flat": 2.1, "crit_rate": 1.8, "ignore_def": 1.7, "atk_flat": 1.5, "regen": 1.2, "spd_flat": 0.9},
            "诡术": {"spd_flat": 2.9, "crit_rate": 2.3, "ignore_def": 2.1, "atk_flat": 1.8, "regen": 0.9, "hp_flat": 0.7, "def_flat": 0.6},
        }
        return table.get(job, {}).get(key, 0.5)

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

    def _snapshot_player_metrics(self, group_id: str, user_id: str) -> dict[str, int]:
        try:
            player = self.storage.get_player(group_id, user_id)
        except Exception:
            return {
                "gold": 0,
                "scrap": 0,
                "season_points": 0,
                "capture_used": 0,
                "explore_used": 0,
                "tower_used": 0,
                "boss_used": 0,
                "challenge_used": 0,
                "tower_floor": 1,
                "tower_best_floor": 0,
            }
        return {
            "gold": int(player.get("gold") or 0),
            "scrap": int(player.get("scrap") or 0),
            "season_points": int(player.get("season_points") or 0),
            "capture_used": int(player.get("capture_used") or 0),
            "explore_used": int(player.get("explore_used") or 0),
            "tower_used": int(player.get("tower_used") or 0),
            "boss_used": int(player.get("boss_used") or 0),
            "challenge_used": int(player.get("challenge_used") or 0),
            "tower_floor": int(player.get("tower_floor") or 1),
            "tower_best_floor": int(player.get("tower_best_floor") or 0),
        }

    def _snapshot_collection_state(self, group_id: str, user_id: str) -> dict[str, Any]:
        cards = self.storage.list_cards(group_id, user_id)
        equipment = self.storage.list_equipment(group_id, user_id)
        return {
            "cards": [{"id": int(card["id"]), "name": str(card.get("source_name") or "")} for card in cards],
            "equipment": [{"id": int(item["id"]), "name": str(item.get("name") or "")} for item in equipment],
            "boss": self.storage.get_boss_state(group_id),
        }

    def _daily_batch_summary(
        self,
        *,
        action_key: str,
        command: str,
        runs: int,
        before: dict[str, int],
        after: dict[str, int],
        before_extra: dict[str, Any] | None = None,
        after_extra: dict[str, Any] | None = None,
    ) -> str:
        if runs <= 0:
            return f"今天的 /{command} 已经用完了，或者当前条件不满足，没继续执行。"

        delta_gold = after.get("gold", 0) - before.get("gold", 0)
        delta_scrap = after.get("scrap", 0) - before.get("scrap", 0)
        delta_points = after.get("season_points", 0) - before.get("season_points", 0)
        gains: list[str] = []
        if delta_gold:
            gains.append(f"金币{delta_gold:+d}")
        if delta_scrap:
            gains.append(f"零件{delta_scrap:+d}")
        if delta_points:
            gains.append(f"赛季分{delta_points:+d}")
        if not gains:
            gains.append("资源无变化")

        details: list[str] = []
        before_extra = before_extra or {}
        after_extra = after_extra or {}
        if action_key == "capture":
            before_ids = {int(item["id"]) for item in before_extra.get("cards", [])}
            new_cards = [item["name"] for item in after_extra.get("cards", []) if int(item["id"]) not in before_ids]
            if new_cards:
                details.append("新卡 " + "、".join(new_cards[:4]))
        elif action_key == "explore":
            before_ids = {int(item["id"]) for item in before_extra.get("equipment", [])}
            new_items = [item["name"] for item in after_extra.get("equipment", []) if int(item["id"]) not in before_ids]
            if new_items:
                details.append("新装备 " + "、".join(new_items[:4]))
        elif action_key == "tower":
            floor_before = before.get("tower_floor", 1)
            floor_after = after.get("tower_floor", floor_before)
            best_after = after.get("tower_best_floor", floor_after)
            details.append(f"塔层 F{floor_before} -> F{floor_after}")
            details.append(f"历史最高 F{best_after}")
        elif action_key == "boss":
            boss = after_extra.get("boss") or {}
            if boss:
                details.append(f"{boss.get('boss_name', 'Boss')} P{int(boss.get('boss_phase') or 1)}")
                details.append(f"剩余 {max(0, int(boss.get('current_hp') or 0))}/{max(1, int(boss.get('max_hp') or 1))}")

        return f"已帮你把今天的 /{command} 跑了 {runs} 次，{'，'.join(gains)}。{'；'.join(details)}".rstrip("。；") + "。"

    def _team_analysis_bundle(self, cards: list[dict[str, Any]], equipment: list[dict[str, Any]]) -> dict[str, Any]:
        derived, _ = build_team_stats(cards, equipment)
        bond_state = summarize_team_bonds(cards[0], cards[1:])[0] if cards else {"active": [], "near": []}
        equipment_map = self._group_equipment_by_card(equipment)
        gear_slots = sum(len(items) for items in equipment_map.values())
        burst = sum(card.atk * 3.1 + card.speed * 1.7 + card.crit_rate * 120 + card.ignore_def_pct * 135 for card in derived)
        sustain = sum(card.max_hp * 0.24 + card.defense * 2.7 + card.shield * 0.16 + card.regen_pct * 260 for card in derived)
        control = sum((18 if card.passive_key == "controller" else 0) + (12 if card.passive_key == "trickster" else 0) for card in derived)
        score = int(round(burst + sustain + control + len(bond_state.get("active", [])) * 48))
        avg_speed = sum(card.speed for card in derived) / max(1, len(derived))
        carry = max(derived, key=lambda card: card.atk * 2.6 + card.speed * 1.3 + card.max_hp * 0.08)
        if len(bond_state.get("active", [])) >= 2:
            style = "羁绊联动"
        elif sustain > burst * 1.2:
            style = "站场消耗"
        elif avg_speed >= 88 or burst > sustain * 1.16:
            style = "先手爆发"
        else:
            style = "均衡推进"
        return {
            "derived": derived,
            "active_bonds": list(bond_state.get("active", [])),
            "near_bonds": list(bond_state.get("near", [])),
            "gear_slots": gear_slots,
            "burst": burst,
            "sustain": sustain,
            "control": control,
            "score": score,
            "style": style,
            "avg_speed": avg_speed,
            "carry": carry,
        }

    def _team_strength_band(self, score: int) -> str:
        if score >= 2350:
            return "很能打"
        if score >= 1850:
            return "已经成型"
        if score >= 1450:
            return "能稳定上桌"
        return "还在发育"

    def _team_review_weakness_and_advice(self, bundle: dict[str, Any], team_size: int) -> tuple[str, str]:
        if team_size < 3:
            return "队伍还没满编", "先抓满 3 张能上场的卡"
        if bundle["gear_slots"] < team_size * 2:
            carry_name = bundle["carry"].source_name
            return "装备覆盖还偏薄", f"优先给 {carry_name} 补满两件以上装备"
        if not bundle["active_bonds"] and bundle["near_bonds"]:
            bond = bundle["near_bonds"][0]["name"]
            return "羁绊差最后一口气", f"围着 {bond} 去补标签或换人"
        if bundle["avg_speed"] < 78:
            return "先手偏慢，容易被抢节奏", "补速度饰品，或者把速攻/诡术卡顶到前排"
        if bundle["sustain"] < bundle["burst"] * 0.78:
            return "爆发够了，但站场有点薄", "给前排补护甲和生命词条"
        carry_name = bundle["carry"].source_name
        return "整体短板不大，更多是数值还差一点", f"继续训练 {carry_name}，顺手补星级"

    def _analyze_team_review(self, event: AstrMessageEvent) -> str:
        group_id = self._group_id(event)
        player = self._ensure_player(event)
        all_cards = self.storage.list_cards(group_id, player["user_id"])
        if not all_cards:
            return "你现在还没卡，先抓群友再让我锐评。"
        team = self._get_team_cards(group_id, player["user_id"])
        if not team:
            return "你现在还没能上场的队伍，先抓群友。"
        equipment = self._get_equipment_for_cards([card["id"] for card in team])
        bundle = self._team_analysis_bundle(team, equipment)
        high_rarity = sum(1 for card in all_cards if card["rarity"] in {"史诗", "传说"})
        strengths: list[str] = []
        if bundle["active_bonds"]:
            strengths.append("成型羁绊 " + "、".join(bond["name"] for bond in bundle["active_bonds"][:2]))
        strengths.append(f"{bundle['carry'].source_name} 这张主力卡压场能力最强")
        weakness, advice = self._team_review_weakness_and_advice(bundle, len(team))
        return (
            f"你这套当前更像{bundle['style']}，纸面评分 {bundle['score']}，属于{self._team_strength_band(bundle['score'])}。"
            f"亮点是{'，'.join(strengths[:2])}；短板是{weakness}。"
            f"优先{advice}。另外你卡池里一共有 {len(all_cards)} 张卡，史诗以上 {high_rarity} 张。"
        )

    def _compare_reason_lines(self, mine: dict[str, Any], other: dict[str, Any]) -> list[str]:
        reasons: list[str] = []
        speed_gap = mine["avg_speed"] - other["avg_speed"]
        if speed_gap >= 8:
            reasons.append("你先手更稳")
        elif speed_gap <= -8:
            reasons.append("对面先手更容易抢到")
        if len(mine["active_bonds"]) > len(other["active_bonds"]):
            reasons.append("你的羁绊联动更完整")
        elif len(mine["active_bonds"]) < len(other["active_bonds"]):
            reasons.append("对面的羁绊更成型")
        if mine["gear_slots"] >= other["gear_slots"] + 2:
            reasons.append("你的装备覆盖更满")
        elif other["gear_slots"] >= mine["gear_slots"] + 2:
            reasons.append("对面的装备厚度更高")
        if mine["burst"] > other["burst"] * 1.12:
            reasons.append("你的爆发线更硬")
        elif other["burst"] > mine["burst"] * 1.12:
            reasons.append("对面的爆发更凶")
        if mine["sustain"] > other["sustain"] * 1.15:
            reasons.append("你更能站场")
        elif other["sustain"] > mine["sustain"] * 1.15:
            reasons.append("对面更能拖后期")
        return reasons

    def _analyze_team_compare(self, event: AstrMessageEvent, target_user_id: str) -> str:
        group_id = self._group_id(event)
        me = self._ensure_player(event)
        my_team = self._get_team_cards(group_id, me["user_id"])
        if not my_team:
            return "你自己都还没队伍，先抓群友再来比。"

        target_name = self._extract_target_name(event, target_user_id)
        try:
            other = self.storage.get_player(group_id, target_user_id)
        except Exception:
            other = self._ensure_player_by_id(group_id, target_user_id, target_name)
        other_team = self._get_team_cards(group_id, target_user_id)
        if not other_team:
            return f"{other.get('nickname', target_name)} 现在还没能打的队伍，暂时比不了。"

        my_equipment = self._get_equipment_for_cards([card["id"] for card in my_team])
        other_equipment = self._get_equipment_for_cards([card["id"] for card in other_team])
        mine = self._team_analysis_bundle(my_team, my_equipment)
        rival = self._team_analysis_bundle(other_team, other_equipment)

        wins = 0
        losses = 0
        draws = 0
        base_seed = self._seed_for_battle(group_id, me["user_id"], target_user_id, "llm-compare")
        for idx in range(5):
            result = simulate_pvp_team(my_team, my_equipment, other_team, other_equipment, base_seed + idx * 7919)
            winner = result.get("winner")
            if winner == "left":
                wins += 1
            elif winner == "right":
                losses += 1
            else:
                draws += 1

        if wins >= losses + 2:
            verdict = "你这套更强一点"
        elif losses >= wins + 2:
            verdict = f"{other.get('nickname', target_name)} 这套更强一点"
        else:
            verdict = "这俩队伍挺接近，真打起来更看先手和暴击"

        reasons = self._compare_reason_lines(mine, rival)
        reason_line = "，".join(reasons[:2]) if reasons else "双方都没有特别离谱的断层"
        return (
            f"按当前出战队来看，{verdict}。"
            f"纸面评分你这边 {mine['score']}，对面 {rival['score']}；5 盘模拟你赢 {wins} 盘、输 {losses} 盘、平 {draws} 盘。"
            f"关键差距在{reason_line}。"
        )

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
        sender_id = str(event.get_sender_id() or "")
        targets: list[str] = []
        try:
            for part in event.get_messages() or []:
                if str(getattr(part, "type", "") or "").lower().endswith("at"):
                    target = getattr(part, "qq", None) or getattr(part, "target", None) or getattr(part, "target_id", None)
                    if target:
                        targets.append(str(target))
        except Exception:
            pass
        for target in reversed(targets):
            if target and target != sender_id:
                return target
        if targets:
            return targets[-1]
        text = str(getattr(event, "message_str", "") or "")
        matches = re.findall(r"(\d{5,})", text)
        for target in reversed(matches):
            if target and target != sender_id:
                return target
        return matches[-1] if matches else ""

    def _extract_target_name(self, event: AstrMessageEvent, user_id: str) -> str:
        picked = ""
        try:
            for part in event.get_messages() or []:
                if str(getattr(part, "type", "") or "").lower().endswith("at"):
                    target = getattr(part, "qq", None) or getattr(part, "target", None) or getattr(part, "target_id", None)
                    name = getattr(part, "name", None)
                    if target and str(target) == str(user_id) and name:
                        return self._safe_name(name)
                    if name:
                        picked = self._safe_name(name)
        except Exception:
            pass
        if picked:
            return picked
        group_id = self._group_id(event)
        if group_id:
            try:
                player = self.storage.get_player(group_id, str(user_id))
                nickname = str(player.get("nickname") or "").strip()
                if nickname:
                    return self._safe_name(nickname)
            except Exception:
                pass
        return self._safe_name(user_id)
