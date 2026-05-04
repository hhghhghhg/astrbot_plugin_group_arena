from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class ArenaStorage:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS player_state (
                    group_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    nickname TEXT NOT NULL DEFAULT '',
                    gold INTEGER NOT NULL DEFAULT 200,
                    scrap INTEGER NOT NULL DEFAULT 30,
                    capture_used INTEGER NOT NULL DEFAULT 0,
                    challenge_used INTEGER NOT NULL DEFAULT 0,
                    boss_used INTEGER NOT NULL DEFAULT 0,
                    explore_used INTEGER NOT NULL DEFAULT 0,
                    tower_used INTEGER NOT NULL DEFAULT 0,
                    tower_floor INTEGER NOT NULL DEFAULT 1,
                    tower_best_floor INTEGER NOT NULL DEFAULT 0,
                    tower_week_key TEXT NOT NULL DEFAULT '',
                    last_checkin_key TEXT NOT NULL DEFAULT '',
                    main_card_id INTEGER,
                    support_card1_id INTEGER,
                    support_card2_id INTEGER,
                    season_id TEXT NOT NULL DEFAULT '',
                    season_points INTEGER NOT NULL DEFAULT 0,
                    wins INTEGER NOT NULL DEFAULT 0,
                    losses INTEGER NOT NULL DEFAULT 0,
                    streak INTEGER NOT NULL DEFAULT 0,
                    best_streak INTEGER NOT NULL DEFAULT 0,
                    last_reset_key TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (group_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS friend_card (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    source_user_id TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    avatar_path TEXT NOT NULL DEFAULT '',
                    rarity TEXT NOT NULL,
                    job TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    passive_key TEXT NOT NULL,
                    level INTEGER NOT NULL DEFAULT 1,
                    star INTEGER NOT NULL DEFAULT 1,
                    hp INTEGER NOT NULL,
                    atk INTEGER NOT NULL,
                    defense INTEGER NOT NULL,
                    speed INTEGER NOT NULL,
                    growth_hp INTEGER NOT NULL,
                    growth_atk INTEGER NOT NULL,
                    growth_defense INTEGER NOT NULL,
                    growth_speed INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS equipment (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    rarity TEXT NOT NULL,
                    name TEXT NOT NULL,
                    main_stat_type TEXT NOT NULL,
                    main_stat_label TEXT NOT NULL,
                    main_stat_value REAL NOT NULL,
                    affixes_json TEXT NOT NULL,
                    level INTEGER NOT NULL DEFAULT 0,
                    equipped_card_id INTEGER,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS message_cache (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    message_id TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL,
                    nickname TEXT NOT NULL,
                    timestamp INTEGER NOT NULL,
                    plain_text TEXT NOT NULL,
                    image_count INTEGER NOT NULL DEFAULT 0,
                    at_count INTEGER NOT NULL DEFAULT 0,
                    component_flags TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS season_state (
                    group_id TEXT NOT NULL,
                    season_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    started_at INTEGER NOT NULL,
                    ended_at INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    archived_at INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (group_id, season_id)
                );

                CREATE TABLE IF NOT EXISTS boss_state (
                    group_id TEXT PRIMARY KEY,
                    day_key TEXT NOT NULL,
                    boss_key TEXT NOT NULL,
                    boss_name TEXT NOT NULL,
                    boss_phase INTEGER NOT NULL DEFAULT 1,
                    current_hp INTEGER NOT NULL,
                    max_hp INTEGER NOT NULL,
                    attack INTEGER NOT NULL,
                    defense INTEGER NOT NULL,
                    damage_board_json TEXT NOT NULL,
                    claim_log_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS boss_mail (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    day_key TEXT NOT NULL,
                    boss_name TEXT NOT NULL,
                    reward_gold INTEGER NOT NULL DEFAULT 0,
                    reward_scrap INTEGER NOT NULL DEFAULT 0,
                    reward_equipment_json TEXT NOT NULL DEFAULT '',
                    claimed INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_card_owner ON friend_card (group_id, owner_user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_equipment_owner ON equipment (group_id, owner_user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_message_group_time ON message_cache (group_id, timestamp DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_message_dedup ON message_cache (group_id, source, COALESCE(message_id, ''), COALESCE(fingerprint, ''));
                CREATE INDEX IF NOT EXISTS idx_boss_mail_lookup ON boss_mail (group_id, user_id, claimed, created_at DESC);
                """
            )
            self._ensure_column(conn, "player_state", "explore_used", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "player_state", "tower_used", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "player_state", "tower_floor", "INTEGER NOT NULL DEFAULT 1")
            self._ensure_column(conn, "player_state", "tower_best_floor", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "player_state", "tower_week_key", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "player_state", "last_checkin_key", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "boss_state", "boss_phase", "INTEGER NOT NULL DEFAULT 1")

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        names = {str(row["name"]) for row in rows}
        if column not in names:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    def upsert_player(self, group_id: str, user_id: str, nickname: str) -> dict[str, Any]:
        now_ts = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO player_state (
                    group_id, user_id, nickname, season_id, updated_at
                ) VALUES (?, ?, ?, '', ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET
                    nickname = excluded.nickname,
                    updated_at = excluded.updated_at
                """,
                (group_id, user_id, nickname, now_ts),
            )
            conn.commit()
            return self.get_player(group_id, user_id, conn=conn)

    def get_player(self, group_id: str, user_id: str, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        own_conn = conn is None
        conn = conn or self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM player_state WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            ).fetchone()
            if not row:
                raise KeyError(f"player_state missing: {group_id}/{user_id}")
            return dict(row)
        finally:
            if own_conn:
                conn.close()

    def patch_player(self, group_id: str, user_id: str, values: dict[str, Any]) -> dict[str, Any]:
        if not values:
            return self.get_player(group_id, user_id)
        values = dict(values)
        values["updated_at"] = int(time.time())
        columns = ", ".join(f"{key} = ?" for key in values.keys())
        params = list(values.values()) + [group_id, user_id]
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE player_state SET {columns} WHERE group_id = ? AND user_id = ?",
                params,
            )
            conn.commit()
            return self.get_player(group_id, user_id, conn=conn)

    def increment_player(self, group_id: str, user_id: str, delta: dict[str, int]) -> dict[str, Any]:
        if not delta:
            return self.get_player(group_id, user_id)
        with self._lock, self._connect() as conn:
            row = self.get_player(group_id, user_id, conn=conn)
            payload: dict[str, Any] = {}
            for key, value in delta.items():
                payload[key] = int(row.get(key, 0)) + int(value)
            return self.patch_player(group_id, user_id, payload)

    def create_card(self, payload: dict[str, Any]) -> dict[str, Any]:
        record = dict(payload)
        record["tags_json"] = json.dumps(record.get("tags_json") or record.get("tags") or [], ensure_ascii=False)
        record["created_at"] = int(record.get("created_at") or time.time())
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO friend_card (
                    group_id, owner_user_id, source_user_id, source_name, avatar_path,
                    rarity, job, tags_json, passive_key, level, star, hp, atk, defense,
                    speed, growth_hp, growth_atk, growth_defense, growth_speed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["group_id"],
                    record["owner_user_id"],
                    record["source_user_id"],
                    record["source_name"],
                    record.get("avatar_path", ""),
                    record["rarity"],
                    record["job"],
                    record["tags_json"],
                    record["passive_key"],
                    int(record.get("level", 1)),
                    int(record.get("star", 1)),
                    int(record["hp"]),
                    int(record["atk"]),
                    int(record["defense"]),
                    int(record["speed"]),
                    int(record["growth_hp"]),
                    int(record["growth_atk"]),
                    int(record["growth_defense"]),
                    int(record["growth_speed"]),
                    record["created_at"],
                ),
            )
            card_id = int(cursor.lastrowid)
            conn.commit()
            return self.get_card(card_id, conn=conn)

    def get_card(self, card_id: int, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        own_conn = conn is None
        conn = conn or self._connect()
        try:
            row = conn.execute("SELECT * FROM friend_card WHERE id = ?", (card_id,)).fetchone()
            if not row:
                raise KeyError(f"card missing: {card_id}")
            data = dict(row)
            data["tags"] = json.loads(data.pop("tags_json") or "[]")
            return data
        finally:
            if own_conn:
                conn.close()

    def list_cards(self, group_id: str, owner_user_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM friend_card WHERE group_id = ? AND owner_user_id = ? ORDER BY created_at DESC, id DESC",
                (group_id, owner_user_id),
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["tags"] = json.loads(data.pop("tags_json") or "[]")
            result.append(data)
        return result

    def list_cards_by_ids(self, card_ids: list[int]) -> list[dict[str, Any]]:
        if not card_ids:
            return []
        placeholders = ", ".join("?" for _ in card_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM friend_card WHERE id IN ({placeholders})",
                card_ids,
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["tags"] = json.loads(data.pop("tags_json") or "[]")
            result.append(data)
        return result

    def patch_card(self, card_id: int, values: dict[str, Any]) -> dict[str, Any]:
        if not values:
            return self.get_card(card_id)
        values = dict(values)
        if "tags" in values and "tags_json" not in values:
            values["tags_json"] = json.dumps(values.pop("tags"), ensure_ascii=False)
        columns = ", ".join(f"{key} = ?" for key in values.keys())
        params = list(values.values()) + [card_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE friend_card SET {columns} WHERE id = ?", params)
            conn.commit()
            return self.get_card(card_id, conn=conn)

    def patch_card(self, card_id: int, values: dict[str, Any]) -> dict[str, Any]:
        if not values:
            return self.get_card(card_id)
        values = dict(values)
        if "tags" in values and "tags_json" not in values:
            values["tags_json"] = json.dumps(values.pop("tags"), ensure_ascii=False)
        columns = ", ".join(f"{key} = ?" for key in values.keys())
        params = list(values.values()) + [card_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE friend_card SET {columns} WHERE id = ?", params)
            conn.commit()
            return self.get_card(card_id, conn=conn)

    def create_equipment(self, payload: dict[str, Any]) -> dict[str, Any]:
        record = dict(payload)
        record["affixes_json"] = json.dumps(record.get("affixes_json") or record.get("affixes") or [], ensure_ascii=False)
        record["created_at"] = int(record.get("created_at") or time.time())
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO equipment (
                    group_id, owner_user_id, slot, rarity, name, main_stat_type,
                    main_stat_label, main_stat_value, affixes_json, level, equipped_card_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["group_id"],
                    record["owner_user_id"],
                    record["slot"],
                    record["rarity"],
                    record["name"],
                    record["main_stat_type"],
                    record["main_stat_label"],
                    float(record["main_stat_value"]),
                    record["affixes_json"],
                    int(record.get("level", 0)),
                    record.get("equipped_card_id"),
                    record["created_at"],
                ),
            )
            eq_id = int(cursor.lastrowid)
            conn.commit()
            return self.get_equipment(eq_id, conn=conn)

    def get_equipment(self, equipment_id: int, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        own_conn = conn is None
        conn = conn or self._connect()
        try:
            row = conn.execute("SELECT * FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
            if not row:
                raise KeyError(f"equipment missing: {equipment_id}")
            data = dict(row)
            data["affixes"] = json.loads(data.pop("affixes_json") or "[]")
            return data
        finally:
            if own_conn:
                conn.close()

    def list_equipment(self, group_id: str, owner_user_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM equipment WHERE group_id = ? AND owner_user_id = ? ORDER BY rarity DESC, created_at DESC, id DESC",
                (group_id, owner_user_id),
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["affixes"] = json.loads(data.pop("affixes_json") or "[]")
            result.append(data)
        return result

    def list_equipment_by_card_ids(self, card_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        if not card_ids:
            return {}
        placeholders = ", ".join("?" for _ in card_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM equipment WHERE equipped_card_id IN ({placeholders})",
                card_ids,
            ).fetchall()
        mapping: dict[int, list[dict[str, Any]]] = {card_id: [] for card_id in card_ids}
        for row in rows:
            data = dict(row)
            data["affixes"] = json.loads(data.pop("affixes_json") or "[]")
            mapping.setdefault(int(data["equipped_card_id"]), []).append(data)
        return mapping

    def patch_equipment(self, equipment_id: int, values: dict[str, Any]) -> dict[str, Any]:
        if not values:
            return self.get_equipment(equipment_id)
        values = dict(values)
        if "affixes" in values and "affixes_json" not in values:
            values["affixes_json"] = json.dumps(values.pop("affixes"), ensure_ascii=False)
        columns = ", ".join(f"{key} = ?" for key in values.keys())
        params = list(values.values()) + [equipment_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE equipment SET {columns} WHERE id = ?", params)
            conn.commit()
            return self.get_equipment(equipment_id, conn=conn)

    def delete_equipment(self, equipment_ids: list[int]) -> int:
        if not equipment_ids:
            return 0
        placeholders = ", ".join("?" for _ in equipment_ids)
        with self._lock, self._connect() as conn:
            cursor = conn.execute(f"DELETE FROM equipment WHERE id IN ({placeholders})", equipment_ids)
            conn.commit()
            return int(cursor.rowcount or 0)

    def cache_message(self, payload: dict[str, Any]) -> None:
        record = dict(payload)
        record.setdefault("message_id", "")
        record.setdefault("fingerprint", "")
        with self._lock, self._connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO message_cache (
                        group_id, message_id, sender_id, nickname, timestamp, plain_text,
                        image_count, at_count, component_flags, source, fingerprint
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["group_id"],
                        record["message_id"],
                        record["sender_id"],
                        record["nickname"],
                        int(record["timestamp"]),
                        record["plain_text"],
                        int(record.get("image_count", 0)),
                        int(record.get("at_count", 0)),
                        record.get("component_flags", ""),
                        record.get("source", ""),
                        record.get("fingerprint", ""),
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                return

    def recent_messages(self, group_id: str, cutoff_ts: int, limit: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM message_cache
                WHERE group_id = ? AND timestamp >= ?
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
                """,
                (group_id, cutoff_ts, int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_boss_state(self, group_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = dict(payload)
        data["damage_board_json"] = json.dumps(data.get("damage_board_json") or data.get("damage_board") or [], ensure_ascii=False)
        data["claim_log_json"] = json.dumps(data.get("claim_log_json") or data.get("claim_log") or [], ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO boss_state (
                    group_id, day_key, boss_key, boss_name, boss_phase, current_hp, max_hp,
                    attack, defense, damage_board_json, claim_log_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    day_key = excluded.day_key,
                    boss_key = excluded.boss_key,
                    boss_name = excluded.boss_name,
                    boss_phase = excluded.boss_phase,
                    current_hp = excluded.current_hp,
                    max_hp = excluded.max_hp,
                    attack = excluded.attack,
                    defense = excluded.defense,
                    damage_board_json = excluded.damage_board_json,
                    claim_log_json = excluded.claim_log_json,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    data["day_key"],
                    data["boss_key"],
                    data["boss_name"],
                    int(data.get("boss_phase") or data.get("phase") or 1),
                    int(data["current_hp"]),
                    int(data["max_hp"]),
                    int(data["attack"]),
                    int(data["defense"]),
                    data["damage_board_json"],
                    data["claim_log_json"],
                    int(data.get("updated_at") or time.time()),
                ),
            )
            conn.commit()
            return self.get_boss_state(group_id, conn=conn)

    def get_boss_state(self, group_id: str, *, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
        own_conn = conn is None
        conn = conn or self._connect()
        try:
            row = conn.execute("SELECT * FROM boss_state WHERE group_id = ?", (group_id,)).fetchone()
            if not row:
                return None
            data = dict(row)
            data["damage_board"] = json.loads(data.pop("damage_board_json") or "[]")
            data["claim_log"] = json.loads(data.pop("claim_log_json") or "[]")
            return data
        finally:
            if own_conn:
                conn.close()

    def create_boss_mail(self, group_id: str, user_id: str, day_key: str, boss_name: str, reward_gold: int, reward_scrap: int, reward_equipment: dict[str, Any] | None) -> None:
        payload = json.dumps(reward_equipment or {}, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO boss_mail (
                    group_id, user_id, day_key, boss_name, reward_gold,
                    reward_scrap, reward_equipment_json, claimed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (group_id, user_id, day_key, boss_name, int(reward_gold), int(reward_scrap), payload, int(time.time())),
            )
            conn.commit()

    def pending_boss_mail(self, group_id: str, user_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM boss_mail
                WHERE group_id = ? AND user_id = ? AND claimed = 0
                ORDER BY created_at ASC, id ASC
                """,
                (group_id, user_id),
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["reward_equipment"] = json.loads(data.pop("reward_equipment_json") or "{}")
            result.append(data)
        return result

    def mark_boss_mail_claimed(self, ids: list[int]) -> None:
        if not ids:
            return
        placeholders = ", ".join("?" for _ in ids)
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE boss_mail SET claimed = 1 WHERE id IN ({placeholders})", ids)
            conn.commit()

    def save_season_snapshot(self, group_id: str, season_id: str, label: str, started_at: int, ended_at: int, snapshot: list[dict[str, Any]]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO season_state (
                    group_id, season_id, label, started_at, ended_at, snapshot_json, archived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (group_id, season_id, label, started_at, ended_at, json.dumps(snapshot, ensure_ascii=False), int(time.time())),
            )
            conn.commit()

    def get_season_snapshot(self, group_id: str, season_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM season_state WHERE group_id = ? AND season_id = ?",
                (group_id, season_id),
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["snapshot"] = json.loads(data.pop("snapshot_json") or "[]")
        return data

    def latest_season_snapshot(self, group_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM season_state WHERE group_id = ? ORDER BY season_id DESC LIMIT 1",
                (group_id,),
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["snapshot"] = json.loads(data.pop("snapshot_json") or "[]")
        return data

    def leaderboard(self, group_id: str, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM player_state
                WHERE group_id = ?
                ORDER BY season_points DESC, wins DESC, best_streak DESC, updated_at DESC
                LIMIT ?
                """,
                (group_id, int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_players(self, group_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM player_state WHERE group_id = ? ORDER BY updated_at DESC",
                (group_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def reset_group_season(self, group_id: str, season_id: str) -> None:
        now_ts = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE player_state
                SET season_id = ?, season_points = 0, streak = 0, updated_at = ?
                WHERE group_id = ?
                """,
                (season_id, now_ts, group_id),
            )
            conn.commit()

    def set_team(self, group_id: str, user_id: str, main_card_id: int | None, support_card1_id: int | None, support_card2_id: int | None) -> dict[str, Any]:
        return self.patch_player(
            group_id,
            user_id,
            {
                "main_card_id": main_card_id,
                "support_card1_id": support_card1_id,
                "support_card2_id": support_card2_id,
            },
        )

    def list_group_cards(self, group_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM friend_card WHERE group_id = ? ORDER BY created_at DESC, id DESC",
                (group_id,),
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["tags"] = json.loads(data.pop("tags_json") or "[]")
            result.append(data)
        return result
