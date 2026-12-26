"""SQLite storage layer using aiosqlite."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite

from vinted_sniper.core.models import DealEvaluation, MarketBaseline, TargetSKU

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=5000;
PRAGMA temp_store=MEMORY;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seen_items (
    item_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (item_id, target_id)
);

CREATE INDEX IF NOT EXISTS idx_seen_items_target ON seen_items (target_id, item_id);
CREATE INDEX IF NOT EXISTS idx_seen_items_age ON seen_items (first_seen_at);

CREATE TABLE IF NOT EXISTS price_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    price REAL NOT NULL,
    total_price REAL NOT NULL,
    sampled_at TEXT NOT NULL,
    UNIQUE (target_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_price_samples_target ON price_samples (target_id, sampled_at DESC, total_price);

CREATE TABLE IF NOT EXISTS baselines (
    target_id TEXT PRIMARY KEY,
    sample_count INTEGER NOT NULL,
    p25_price REAL NOT NULL,
    median_price REAL NOT NULL,
    p75_price REAL NOT NULL,
    min_clean_price REAL NOT NULL,
    max_clean_price REAL NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    price REAL NOT NULL,
    total_price REAL NOT NULL,
    reference_price REAL NOT NULL,
    discount_pct REAL NOT NULL,
    estimated_net_margin_eur REAL NOT NULL,
    risk_level TEXT NOT NULL,
    risk_flags_json TEXT NOT NULL,
    discord_message_id TEXT,
    feedback TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alerts_target ON alerts (target_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_item ON alerts (item_id);

CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class SniperDatabase:

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._targets_cache: list[dict[str, object]] | None = None
        self._targets_cache_version: int = 0

    def _invalidate_targets_cache(self) -> None:
        self._targets_cache_version += 1
        self._targets_cache = None

    async def connect(self) -> None:
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        async with self._write_lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    async def __aenter__(self) -> SniperDatabase:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    async def upsert_target(self, target: TargetSKU) -> None:
        target.validate()
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO targets (id, config_json, enabled, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    config_json = excluded.config_json,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    target.id,
                    json.dumps(target.to_dict(), ensure_ascii=False),
                    int(target.enabled),
                    _utc_now(),
                ),
            )
            await self.conn.commit()
            self._invalidate_targets_cache()

    async def upsert_targets_batch(self, targets: list[TargetSKU]) -> int:
        """Atomically validate and upsert multiple targets in a single transaction."""
        for target in targets:
            target.validate()
        if not targets:
            return 0
        now = _utc_now()
        rows = [
            (
                target.id,
                json.dumps(target.to_dict(), ensure_ascii=False),
                int(target.enabled),
                now,
            )
            for target in targets
        ]
        async with self._write_lock:
            try:
                await self.conn.executemany(
                    """
                    INSERT INTO targets (id, config_json, enabled, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        config_json = excluded.config_json,
                        enabled = excluded.enabled,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
                await self.conn.commit()
                self._invalidate_targets_cache()
            except Exception:
                await self.conn.rollback()
                raise
        return len(targets)

    async def seed_targets_if_empty(self, targets: list[TargetSKU]) -> int:
        """Atomically insert initial targets only when the targets table is empty."""
        for target in targets:
            target.validate()
        async with self._write_lock:
            cursor = await self.conn.execute("SELECT COUNT(*) AS cnt FROM targets")
            row = await cursor.fetchone()
            if row and int(row["cnt"]) > 0:
                return 0
            if not targets:
                return 0
            now = _utc_now()
            rows = [
                (
                    target.id,
                    json.dumps(target.to_dict(), ensure_ascii=False),
                    int(target.enabled),
                    now,
                )
                for target in targets
            ]
            try:
                await self.conn.executemany(
                    """
                    INSERT INTO targets (id, config_json, enabled, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    rows,
                )
                await self.conn.commit()
                self._invalidate_targets_cache()
            except Exception:
                await self.conn.rollback()
                raise
            return len(targets)

    async def list_targets(self, *, enabled_only: bool = False) -> list[TargetSKU]:
        """Return fresh TargetSKU copies of stored targets (race-safe cache)."""
        cached = self._targets_cache
        if cached is None:
            version_before = self._targets_cache_version
            cursor = await self.conn.execute("SELECT config_json, enabled FROM targets ORDER BY id")
            rows = await cursor.fetchall()
            parsed_dicts: list[dict[str, object]] = []
            for row in rows:
                data = json.loads(row["config_json"])
                data["enabled"] = bool(row["enabled"])
                parsed_dicts.append(data)
            if self._targets_cache_version == version_before:
                self._targets_cache = parsed_dicts
            cached = parsed_dicts

        targets = [TargetSKU.from_dict(d) for d in cached]
        if enabled_only:
            return [t for t in targets if t.enabled]
        return targets

    async def get_target(self, target_id: str) -> TargetSKU | None:
        """Fetch a single TargetSKU by id."""
        cursor = await self.conn.execute(
            "SELECT config_json, enabled FROM targets WHERE id = ?",
            (target_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        data = json.loads(row["config_json"])
        data["enabled"] = bool(row["enabled"])
        return TargetSKU.from_dict(data)

    async def set_target_enabled(self, target_id: str, enabled: bool) -> bool:
        """Enable or disable a target atomically. Returns True if a row was updated."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "SELECT config_json FROM targets WHERE id = ?",
                (target_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return False
            data = json.loads(row["config_json"])
            data["enabled"] = bool(enabled)
            await self.conn.execute(
                "UPDATE targets SET config_json = ?, enabled = ?, updated_at = ? WHERE id = ?",
                (json.dumps(data, ensure_ascii=False), int(enabled), _utc_now(), target_id),
            )
            await self.conn.commit()
            self._invalidate_targets_cache()
            return True

    async def delete_target(self, target_id: str) -> bool:
        """Delete a target and its orphaned baseline by id. Returns True if deleted."""
        async with self._write_lock:
            try:
                cursor = await self.conn.execute("DELETE FROM targets WHERE id = ?", (target_id,))
                await self.conn.execute("DELETE FROM baselines WHERE target_id = ?", (target_id,))
                await self.conn.commit()
                self._invalidate_targets_cache()
                return cursor.rowcount > 0
            except Exception:
                await self.conn.rollback()
                raise

    async def is_seen(self, target_id: str, item_id: str) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM seen_items WHERE target_id = ? AND item_id = ?",
            (target_id, item_id),
        )
        return (await cursor.fetchone()) is not None

    async def get_seen_ids(self, target_id: str, item_ids: list[str]) -> set[str]:
        """Batch-check which item_ids have already been seen for target_id."""
        if not item_ids:
            return set()
        found: set[str] = set()
        chunk_size = 500
        for idx in range(0, len(item_ids), chunk_size):
            batch = item_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in batch)
            cursor = await self.conn.execute(
                f"SELECT item_id FROM seen_items WHERE target_id = ? AND item_id IN ({placeholders})",
                [target_id, *batch],
            )
            rows = await cursor.fetchall()
            found.update(str(r["item_id"]) for r in rows)
        return found

    async def mark_seen(self, target_id: str, item_ids: list[str]) -> None:
        """Record one or more item_ids as seen for target_id."""
        if not item_ids:
            return
        now = _utc_now()
        async with self._write_lock:
            await self.conn.executemany(
                """
                INSERT OR IGNORE INTO seen_items (item_id, target_id, first_seen_at)
                VALUES (?, ?, ?)
                """,
                [(str(item_id), target_id, now) for item_id in item_ids],
            )
            await self.conn.commit()

    async def record_scan_batch(
        self,
        target_id: str,
        *,
        samples: list[tuple[str, float, float]],
        seen_ids: list[str],
    ) -> None:
        """Atomically persist price samples and seen item IDs in a single commit."""
        if not samples and not seen_ids:
            return
        now = _utc_now()
        async with self._write_lock:
            try:
                if samples:
                    await self.conn.executemany(
                        """
                        INSERT INTO price_samples (target_id, item_id, price, total_price, sampled_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(target_id, item_id) DO UPDATE SET
                            price = excluded.price,
                            total_price = excluded.total_price,
                            sampled_at = excluded.sampled_at
                        """,
                        [(target_id, item_id, price, total_price, now) for item_id, price, total_price in samples],
                    )
                if seen_ids:
                    await self.conn.executemany(
                        """
                        INSERT OR IGNORE INTO seen_items (item_id, target_id, first_seen_at)
                        VALUES (?, ?, ?)
                        """,
                        [(str(item_id), target_id, now) for item_id in seen_ids],
                    )
                await self.conn.commit()
            except Exception:
                await self.conn.rollback()
                raise

    async def count_seen(self, target_id: str | None = None) -> int:
        """Count total seen items globally or for one target."""
        if target_id is None:
            cursor = await self.conn.execute("SELECT COUNT(*) AS cnt FROM seen_items")
        else:
            cursor = await self.conn.execute(
                "SELECT COUNT(*) AS cnt FROM seen_items WHERE target_id = ?", (target_id,)
            )
        row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0

    async def record_price_samples(
        self, target_id: str, samples: list[tuple[str, float, float]]
    ) -> None:
        """Store clean price samples `(item_id, price, total_price)` for a target."""
        if not samples:
            return
        now = _utc_now()
        async with self._write_lock:
            await self.conn.executemany(
                """
                INSERT INTO price_samples (target_id, item_id, price, total_price, sampled_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(target_id, item_id) DO UPDATE SET
                    price = excluded.price,
                    total_price = excluded.total_price,
                    sampled_at = excluded.sampled_at
                """,
                [(target_id, item_id, price, total_price, now) for item_id, price, total_price in samples],
            )
            await self.conn.commit()

    async def get_recent_sample_prices(
        self,
        target_id: str,
        limit: int = 200,
        *,
        since_hours: float | None = None,
    ) -> list[float]:
        """Return recent clean `total_price` values stored for a target."""
        if since_hours is not None and since_hours > 0:
            cutoff = (datetime.now(UTC) - timedelta(hours=since_hours)).isoformat()
            cursor = await self.conn.execute(
                """
                SELECT total_price FROM price_samples
                WHERE target_id = ? AND sampled_at >= ?
                ORDER BY sampled_at DESC
                LIMIT ?
                """,
                (target_id, cutoff, limit),
            )
        else:
            cursor = await self.conn.execute(
                """
                SELECT total_price FROM price_samples
                WHERE target_id = ?
                ORDER BY sampled_at DESC
                LIMIT ?
                """,
                (target_id, limit),
            )
        rows = await cursor.fetchall()
        return [float(row["total_price"]) for row in rows]

    async def save_baseline(self, baseline: MarketBaseline) -> None:
        """Insert or update the computed MarketBaseline for a target."""
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO baselines (
                    target_id, sample_count, p25_price, median_price, p75_price,
                    min_clean_price, max_clean_price, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_id) DO UPDATE SET
                    sample_count = excluded.sample_count,
                    p25_price = excluded.p25_price,
                    median_price = excluded.median_price,
                    p75_price = excluded.p75_price,
                    min_clean_price = excluded.min_clean_price,
                    max_clean_price = excluded.max_clean_price,
                    updated_at = excluded.updated_at
                """,
                (
                    baseline.target_id,
                    baseline.sample_count,
                    baseline.p25_price,
                    baseline.median_price,
                    baseline.p75_price,
                    baseline.min_clean_price,
                    baseline.max_clean_price,
                    baseline.updated_at,
                ),
            )
            await self.conn.commit()

    async def get_baseline(self, target_id: str) -> MarketBaseline | None:
        """Fetch stored MarketBaseline for a target, or None if not calibrated yet."""
        cursor = await self.conn.execute(
            "SELECT * FROM baselines WHERE target_id = ?", (target_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return MarketBaseline(
            target_id=str(row["target_id"]),
            sample_count=int(row["sample_count"]),
            p25_price=float(row["p25_price"]),
            median_price=float(row["median_price"]),
            p75_price=float(row["p75_price"]),
            min_clean_price=float(row["min_clean_price"]),
            max_clean_price=float(row["max_clean_price"]),
            updated_at=str(row["updated_at"]),
        )

    async def list_baselines(self) -> dict[str, MarketBaseline]:
        """Return all stored baselines keyed by target_id."""
        cursor = await self.conn.execute("SELECT * FROM baselines")
        rows = await cursor.fetchall()
        return {
            str(r["target_id"]): MarketBaseline(
                target_id=str(r["target_id"]),
                sample_count=int(r["sample_count"]),
                p25_price=float(r["p25_price"]),
                median_price=float(r["median_price"]),
                p75_price=float(r["p75_price"]),
                min_clean_price=float(r["min_clean_price"]),
                max_clean_price=float(r["max_clean_price"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        }

    async def has_alerted_item(self, item_id: str) -> bool:
        """Return True if an alert has already been recorded for this item_id across any target."""
        cursor = await self.conn.execute(
            "SELECT 1 FROM alerts WHERE item_id = ? LIMIT 1",
            (str(item_id),),
        )
        return (await cursor.fetchone()) is not None

    async def record_alert(
        self, evaluation: DealEvaluation, *, discord_message_id: str | None = None
    ) -> int:
        """Persist a triggered snipe alert and return its row id."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                """
                INSERT INTO alerts (
                    item_id, target_id, title, url, price, total_price,
                    reference_price, discount_pct, estimated_net_margin_eur,
                    risk_level, risk_flags_json, discord_message_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    evaluation.listing.item_id,
                    evaluation.target.id,
                    evaluation.listing.title,
                    evaluation.listing.url,
                    evaluation.listing.price,
                    evaluation.listing.total_price,
                    evaluation.reference_price,
                    evaluation.discount_pct,
                    evaluation.estimated_net_margin_eur,
                    evaluation.risk.level,
                    json.dumps(evaluation.risk.flags, ensure_ascii=False),
                    discord_message_id,
                    _utc_now(),
                ),
            )
            await self.conn.commit()
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

    async def update_alert_message_id(self, alert_id: int, discord_message_id: str) -> bool:
        """Associate a sent Discord message ID with an alert row."""
        async with self._write_lock:
            cursor = await self.conn.execute(
                "UPDATE alerts SET discord_message_id = ? WHERE id = ?",
                (discord_message_id, alert_id),
            )
            await self.conn.commit()
            return cursor.rowcount > 0

    async def delete_alert(self, alert_id: int) -> bool:
        """Delete an alert row (e.g., if Discord delivery failed)."""
        async with self._write_lock:
            cursor = await self.conn.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))
            await self.conn.commit()
            return cursor.rowcount > 0

    async def set_alert_feedback(self, alert_id: int, feedback: str) -> bool:
        """Save user feedback ('good' or 'bad') on a recorded alert."""
        if feedback not in {"good", "bad"}:
            raise ValueError("Feedback must be 'good' or 'bad'.")
        async with self._write_lock:
            cursor = await self.conn.execute(
                "UPDATE alerts SET feedback = ? WHERE id = ?", (feedback, alert_id)
            )
            await self.conn.commit()
            return cursor.rowcount > 0

    async def get_feedback_summary(self) -> dict[str, int]:
        """Return counts of total alerts and good/bad feedback votes."""
        cursor = await self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN feedback = 'good' THEN 1 ELSE 0 END) AS good,
                SUM(CASE WHEN feedback = 'bad' THEN 1 ELSE 0 END) AS bad
            FROM alerts
            """
        )
        row = await cursor.fetchone()
        return {
            "total": int(row["total"] or 0) if row else 0,
            "good": int(row["good"] or 0) if row else 0,
            "bad": int(row["bad"] or 0) if row else 0,
        }

    async def get_feedback_by_target(self) -> dict[str, dict[str, int]]:
        """Return per-target counts of total alerts and good/bad feedback votes."""
        cursor = await self.conn.execute(
            """
            SELECT
                target_id,
                COUNT(*) AS total,
                SUM(CASE WHEN feedback = 'good' THEN 1 ELSE 0 END) AS good,
                SUM(CASE WHEN feedback = 'bad' THEN 1 ELSE 0 END) AS bad
            FROM alerts
            GROUP BY target_id
            """
        )
        rows = await cursor.fetchall()
        return {
            str(r["target_id"]): {
                "total": int(r["total"] or 0),
                "good": int(r["good"] or 0),
                "bad": int(r["bad"] or 0),
            }
            for r in rows
        }

    async def get_setting(self, key: str) -> str | None:
        """Fetch a persisted bot setting by key."""
        cursor = await self.conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return str(row["value"]) if row is not None else None

    async def set_setting(self, key: str, value: str | None) -> None:
        """Persist or delete a bot setting key/value pair."""
        async with self._write_lock:
            if value is None:
                await self.conn.execute("DELETE FROM bot_settings WHERE key = ?", (key,))
            else:
                await self.conn.execute(
                    """
                    INSERT INTO bot_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, value, _utc_now()),
                )
            await self.conn.commit()

    async def prune_old_data(
        self,
        *,
        seen_max_age_days: int = 30,
        max_samples_per_target: int = 300,
    ) -> dict[str, int]:
        """Prune old seen_items and excess price_samples, and checkpoint the WAL."""
        cutoff = (datetime.now(UTC) - timedelta(days=seen_max_age_days)).isoformat()
        async with self._write_lock:
            try:
                seen_cur = await self.conn.execute(
                    "DELETE FROM seen_items WHERE first_seen_at < ?", (cutoff,)
                )
                seen_deleted = (
                    seen_cur.rowcount if seen_cur.rowcount and seen_cur.rowcount > 0 else 0
                )

                sample_cur = await self.conn.execute(
                    """
                    DELETE FROM price_samples
                    WHERE id IN (
                        SELECT id FROM (
                            SELECT id,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY target_id
                                       ORDER BY sampled_at DESC, id DESC
                                   ) AS rn
                            FROM price_samples
                        )
                        WHERE rn > ?
                    )
                    """,
                    (max_samples_per_target,),
                )
                samples_deleted = (
                    sample_cur.rowcount if sample_cur.rowcount and sample_cur.rowcount > 0 else 0
                )
                await self.conn.commit()
            except Exception:
                await self.conn.rollback()
                raise
            if str(self.db_path) != ":memory:":
                await self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"seen_deleted": seen_deleted, "samples_deleted": samples_deleted}
