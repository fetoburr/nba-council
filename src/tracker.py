"""SQLite tabanlı konsey tahmin geçmişi ve model isabet karnesi."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.schemas import CouncilResult

TSI_TZ = timezone(timedelta(hours=3))
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))


def get_data_dir(base_dir: Path | None = None) -> Path:
    """Kalıcı veri klasörünü ortam değişkeninden (DATA_DIR) okur ve gerekirse oluşturur."""
    raw = os.getenv("DATA_DIR", "data").strip() or "data"
    path = Path(raw)
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_db_path(base_dir: Path | None = None) -> Path:
    """SQLite veritabanı dosya yolunu (DATA_DIR / 'history.sqlite') döner."""
    return get_data_dir(base_dir) / "history.sqlite"


class PredictionTracker:
    """Konsey ve tekil ajanların tahminlerini SQLite veritabanında takip eder."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path if db_path is not None else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS council_runs (
                    run_id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL,
                    match_date TEXT NOT NULL,
                    matchup TEXT NOT NULL,
                    away_team TEXT NOT NULL,
                    home_team TEXT NOT NULL,
                    picked_winner TEXT NOT NULL,
                    home_win_prob REAL NOT NULL,
                    confidence_score INTEGER NOT NULL,
                    confidence_tier TEXT NOT NULL,
                    best_bet_type TEXT NOT NULL,
                    best_bet_pick TEXT NOT NULL,
                    total_cost_usd REAL NOT NULL DEFAULT 0.0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    is_mock INTEGER NOT NULL DEFAULT 0,
                    report_path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    actual_away_score INTEGER,
                    actual_home_score INTEGER,
                    actual_winner TEXT,
                    is_correct INTEGER,
                    settled_at TEXT
                );

                CREATE TABLE IF NOT EXISTS agent_predictions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL,
                    model TEXT NOT NULL,
                    r1_pick TEXT NOT NULL,
                    r1_home_prob REAL NOT NULL,
                    r1_confidence INTEGER NOT NULL,
                    r2_pick TEXT NOT NULL,
                    r2_home_prob REAL NOT NULL,
                    r2_confidence INTEGER NOT NULL,
                    changed_pick INTEGER NOT NULL DEFAULT 0,
                    r1_correct INTEGER,
                    r2_correct INTEGER,
                    FOREIGN KEY (run_id) REFERENCES council_runs(run_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS coupons (
                    coupon_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    stake REAL NOT NULL,
                    total_odds REAL NOT NULL,
                    potential_payout REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    notes TEXT NOT NULL DEFAULT '',
                    confidence_score INTEGER NOT NULL DEFAULT 0,
                    council_summary TEXT NOT NULL DEFAULT '',
                    risk_mode TEXT NOT NULL DEFAULT 'safe',
                    details_json TEXT,
                    is_mock INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    settled_at TEXT
                );

                CREATE TABLE IF NOT EXISTS coupon_legs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    coupon_id TEXT NOT NULL,
                    run_id TEXT,
                    game_id TEXT,
                    match_date TEXT NOT NULL,
                    matchup TEXT NOT NULL,
                    tipoff_tsi TEXT NOT NULL DEFAULT '',
                    away_team TEXT NOT NULL,
                    home_team TEXT NOT NULL,
                    market_type TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    line_value REAL,
                    pick_side TEXT NOT NULL,
                    odds REAL NOT NULL,
                    short_reason TEXT NOT NULL DEFAULT '',
                    consensus_score INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    live_score TEXT,
                    actual_away_score INTEGER,
                    actual_home_score INTEGER,
                    settled_at TEXT,
                    FOREIGN KEY (coupon_id) REFERENCES coupons(coupon_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

            # Mevcut veritabanları için güvenli şema göçü (migration)
            self._ensure_columns(
                conn,
                "coupons",
                {
                    "confidence_score": "INTEGER NOT NULL DEFAULT 0",
                    "council_summary": "TEXT NOT NULL DEFAULT ''",
                    "risk_mode": "TEXT NOT NULL DEFAULT 'safe'",
                    "details_json": "TEXT",
                    "is_mock": "INTEGER NOT NULL DEFAULT 0",
                    "coupon_date": "TEXT NOT NULL DEFAULT ''",
                    "coupon_type": "TEXT NOT NULL DEFAULT 'GUVENLI'",
                    "stake_tl": "REAL NOT NULL DEFAULT 100.0",
                    "potential_payout_tl": "REAL NOT NULL DEFAULT 0.0",
                    "actual_payout_tl": "REAL",
                    "net_profit_tl": "REAL",
                },
            )
            self._ensure_columns(
                conn,
                "coupon_legs",
                {
                    "tipoff_tsi": "TEXT NOT NULL DEFAULT ''",
                    "short_reason": "TEXT NOT NULL DEFAULT ''",
                    "consensus_score": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            # Mevcut satırları yeni TL alanlarıyla uyumlu hale getir
            conn.execute(
                """
                UPDATE coupons
                SET coupon_date = CASE WHEN coupon_date = '' THEN substr(created_at, 1, 10) ELSE coupon_date END,
                    coupon_type = CASE WHEN risk_mode = 'standard' THEN 'STANDART' WHEN coupon_type = '' THEN 'GUVENLI' ELSE coupon_type END,
                    stake_tl = CASE WHEN stake_tl = 100.0 AND stake != 100.0 THEN stake ELSE stake_tl END,
                    potential_payout_tl = CASE WHEN potential_payout_tl = 0.0 AND potential_payout > 0.0 THEN potential_payout ELSE potential_payout_tl END
                """
            )
            conn.execute(
                """
                UPDATE coupons
                SET actual_payout_tl = CASE
                        WHEN status = 'WON' THEN potential_payout_tl
                        WHEN status = 'LOST' THEN 0.0
                        WHEN status = 'VOID' THEN stake_tl
                        ELSE NULL
                    END,
                    net_profit_tl = CASE
                        WHEN status = 'WON' THEN round(potential_payout_tl - stake_tl, 2)
                        WHEN status = 'LOST' THEN round(-stake_tl, 2)
                        WHEN status = 'VOID' THEN 0.0
                        ELSE NULL
                    END
                WHERE status IN ('WON', 'LOST', 'VOID') AND net_profit_tl IS NULL
                """
            )
            for k, v in (
                ("starting_bankroll_tl", "150.0"),
                ("auto_coupon_enabled", "true"),
                ("auto_coupon_time", "19:00"),
                ("auto_coupon_profile", "budget"),
            ):
                conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)", (k, v))
            # Eski varsayılan 100 TL başlangıç kasasını 150 TL'ye yükselt
            conn.execute(
                "UPDATE app_settings SET value = '150.0' WHERE key = 'starting_bankroll_tl' AND value IN ('100', '100.0')"
            )

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, required: dict[str, str]) -> None:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col_name, col_def in required.items():
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def get_setting(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def save_run(self, result: CouncilResult, report_path: str) -> None:
        """Yeni bir konsey çalıştırmasını ve 6 analistin R1/R2 tahminlerini kaydeder."""
        mc = result.match_context
        v = result.final_verdict
        rev_map = {r.agent_id: r for r in result.round2_revisions}

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO council_runs (
                    run_id, game_id, match_date, matchup, away_team, home_team,
                    picked_winner, home_win_prob, confidence_score, confidence_tier,
                    best_bet_type, best_bet_pick, total_cost_usd, total_tokens,
                    is_mock, report_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.run_id,
                    mc.game_id,
                    mc.date_str,
                    mc.matchup_label,
                    mc.away_team.abbreviation,
                    mc.home_team.abbreviation,
                    v.picked_winner,
                    v.home_win_probability,
                    v.confidence_score,
                    v.confidence_tier,
                    v.best_bet_type,
                    v.best_bet_pick,
                    result.total_cost_usd,
                    result.total_tokens,
                    1 if result.is_mock else 0,
                    report_path,
                    result.timestamp_iso,
                ),
            )

            conn.execute("DELETE FROM agent_predictions WHERE run_id = ?", (result.run_id,))
            for op in result.round1_opinions:
                rev = rev_map.get(op.agent_id)
                r2_pick = rev.revised_winner if rev else op.picked_winner
                r2_prob = rev.revised_home_win_probability if rev else op.home_win_probability
                r2_conf = rev.revised_confidence if rev else op.confidence
                changed = 1 if (rev and rev.changed_pick) else 0
                conn.execute(
                    """
                    INSERT INTO agent_predictions (
                        run_id, agent_id, agent_name, model,
                        r1_pick, r1_home_prob, r1_confidence,
                        r2_pick, r2_home_prob, r2_confidence, changed_pick
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        result.run_id,
                        op.agent_id,
                        op.agent_name,
                        op.model,
                        op.picked_winner,
                        op.home_win_probability,
                        op.confidence,
                        r2_pick,
                        r2_prob,
                        r2_conf,
                        changed,
                    ),
                )

    def record_result(self, identifier: str, away_score: int, home_score: int) -> dict[str, Any]:
        """run_id (veya öneki) ya da game_id üzerinden maç sonucunu işler ve isabeti günceller."""
        ident = identifier.strip()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM council_runs
                WHERE run_id = ? OR run_id LIKE ? OR game_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (ident, f"{ident}%", ident),
            ).fetchone()

            if row is None:
                raise LookupError(f"'{identifier}' ile eşleşen konsey kaydı bulunamadı.")

            if home_score == away_score:
                raise ValueError("NBA maçları berabere bitemez; geçerli deplasman ve ev skorları girin.")

            actual_winner = row["home_team"] if home_score > away_score else row["away_team"]
            is_correct = 1 if row["picked_winner"].upper() == actual_winner.upper() else 0
            settled_at = datetime.now(TSI_TZ).isoformat()

            conn.execute(
                """
                UPDATE council_runs
                SET actual_away_score = ?, actual_home_score = ?, actual_winner = ?,
                    is_correct = ?, settled_at = ?
                WHERE run_id = ?
                """,
                (away_score, home_score, actual_winner, is_correct, settled_at, row["run_id"]),
            )

            preds = conn.execute(
                "SELECT id, r1_pick, r2_pick FROM agent_predictions WHERE run_id = ?",
                (row["run_id"],),
            ).fetchall()
            for p in preds:
                r1_ok = 1 if p["r1_pick"].upper() == actual_winner.upper() else 0
                r2_ok = 1 if p["r2_pick"].upper() == actual_winner.upper() else 0
                conn.execute(
                    "UPDATE agent_predictions SET r1_correct = ?, r2_correct = ? WHERE id = ?",
                    (r1_ok, r2_ok, p["id"]),
                )

        return {
            "run_id": row["run_id"],
            "matchup": row["matchup"],
            "picked_winner": row["picked_winner"],
            "actual_winner": actual_winner,
            "score": f"{row['away_team']} {away_score} - {row['home_team']} {home_score}",
            "is_correct": bool(is_correct),
        }

    def get_pending_runs(self, date_str: str | None = None, include_mock: bool = False) -> list[dict[str, Any]]:
        """Henüz sonucu girilmemiş konsey tahminlerini döndürür."""
        clauses = ["actual_winner IS NULL"]
        params: list[Any] = []
        if not include_mock:
            clauses.append("is_mock = 0")
        if date_str:
            clauses.append("match_date = ?")
            params.append(date_str)

        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM council_runs WHERE {where_sql} ORDER BY created_at DESC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_runs(self, limit: int = 15, include_mock: bool = False) -> list[dict[str, Any]]:
        """Son konsey çalıştırmalarını döndürür."""
        where_sql = "" if include_mock else "WHERE is_mock = 0"
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM council_runs {where_sql} ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_council_summary(self, include_mock: bool = False) -> dict[str, Any]:
        """Konsey genel istatistik özetini hesaplar."""
        where_sql = "" if include_mock else "WHERE is_mock = 0"
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_runs,
                    SUM(CASE WHEN actual_winner IS NOT NULL THEN 1 ELSE 0 END) AS settled_runs,
                    SUM(CASE WHEN is_correct = 1 THEN 1 ELSE 0 END) AS correct_runs,
                    COALESCE(SUM(total_cost_usd), 0.0) AS total_cost_usd,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM council_runs {where_sql}
                """
            ).fetchone()

        total_runs = int(row["total_runs"] or 0)
        settled = int(row["settled_runs"] or 0)
        correct = int(row["correct_runs"] or 0)
        hit_rate = round((correct / settled) * 100.0, 1) if settled > 0 else 0.0

        return {
            "total_runs": total_runs,
            "settled_runs": settled,
            "pending_runs": total_runs - settled,
            "correct_runs": correct,
            "hit_rate": hit_rate,
            "total_cost_usd": round(float(row["total_cost_usd"] or 0.0), 4),
            "total_tokens": int(row["total_tokens"] or 0),
        }

    def get_model_leaderboard(self, include_mock: bool = False) -> list[dict[str, Any]]:
        """Ajan ve model bazında Tur 1 vs Tur 2 isabet oranlarını hesaplar."""
        mock_filter = "" if include_mock else "WHERE cr.is_mock = 0"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    ap.agent_id,
                    ap.agent_name,
                    ap.model,
                    COUNT(*) AS total_picks,
                    SUM(CASE WHEN cr.actual_winner IS NOT NULL THEN 1 ELSE 0 END) AS settled_picks,
                    SUM(CASE WHEN ap.r1_correct = 1 THEN 1 ELSE 0 END) AS r1_hits,
                    SUM(CASE WHEN ap.r2_correct = 1 THEN 1 ELSE 0 END) AS r2_hits,
                    SUM(ap.changed_pick) AS pick_changes,
                    ROUND(AVG(ap.r2_confidence), 1) AS avg_confidence
                FROM agent_predictions ap
                JOIN council_runs cr ON cr.run_id = ap.run_id
                {mock_filter}
                GROUP BY ap.agent_id, ap.agent_name, ap.model
                ORDER BY
                    CASE WHEN SUM(CASE WHEN cr.actual_winner IS NOT NULL THEN 1 ELSE 0 END) > 0
                         THEN CAST(SUM(CASE WHEN ap.r2_correct = 1 THEN 1 ELSE 0 END) AS REAL) /
                              SUM(CASE WHEN cr.actual_winner IS NOT NULL THEN 1 ELSE 0 END)
                         ELSE 0 END DESC,
                    ap.agent_id ASC
                """
            ).fetchall()

        leaderboard: list[dict[str, Any]] = []
        for r in rows:
            settled = int(r["settled_picks"] or 0)
            r1_hits = int(r["r1_hits"] or 0)
            r2_hits = int(r["r2_hits"] or 0)
            leaderboard.append(
                {
                    "agent_id": r["agent_id"],
                    "agent_name": r["agent_name"],
                    "model": r["model"],
                    "total_picks": int(r["total_picks"] or 0),
                    "settled_picks": settled,
                    "r1_hits": r1_hits,
                    "r2_hits": r2_hits,
                    "r1_rate": round((r1_hits / settled) * 100.0, 1) if settled > 0 else 0.0,
                    "r2_rate": round((r2_hits / settled) * 100.0, 1) if settled > 0 else 0.0,
                    "pick_changes": int(r["pick_changes"] or 0),
                    "avg_confidence": float(r["avg_confidence"] or 0.0),
                }
            )
        return leaderboard

    def get_run_detail(self, run_id: str) -> dict[str, Any] | None:
        """Tek bir konsey çalıştırmasının veritabanı kaydını ve JSON/Markdown raporunu döndürür."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM council_runs WHERE run_id = ?", (run_id.strip(),)).fetchone()
            if row is None:
                return None
            preds = conn.execute(
                "SELECT * FROM agent_predictions WHERE run_id = ? ORDER BY id ASC",
                (row["run_id"],),
            ).fetchall()

        detail: dict[str, Any] = dict(row)
        detail["agent_predictions"] = [dict(p) for p in preds]

        report_path = Path(detail.get("report_path") or "")
        if report_path.exists():
            detail["report_markdown"] = report_path.read_text(encoding="utf-8")
            json_path = report_path.parent / "konsey_verisi.json"
            if json_path.exists():
                try:
                    detail["council_data"] = json.loads(json_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    detail["council_data"] = None
            else:
                detail["council_data"] = None
        else:
            detail["report_markdown"] = None
            detail["council_data"] = None
        return detail

    # --- KUPON TAKİP SİSTEMİ ---

    def create_coupon(
        self,
        title: str,
        stake: float,
        legs: list[dict[str, Any]],
        notes: str = "",
        confidence_score: int = 0,
        council_summary: str = "",
        risk_mode: str = "safe",
        details: dict[str, Any] | None = None,
        is_mock: bool = False,
        coupon_type: str | None = None,
        coupon_date: str | None = None,
    ) -> dict[str, Any]:
        """Yeni bir bahis kuponu ve bacaklarını SQLite veritabanına kaydeder."""
        if not legs:
            raise ValueError("Kupon oluşturmak için en az 1 maç bacağı eklemelisiniz.")
        if stake <= 0:
            raise ValueError("Kupon tutarı (stake) 0'dan büyük olmalıdır.")

        total_odds = 1.0
        normalized_legs: list[dict[str, Any]] = []
        for leg in legs:
            odds_val = float(leg.get("odds") or 1.0)
            if odds_val < 1.01:
                raise ValueError("Her bacağın oranı en az 1.01 olmalıdır.")
            total_odds *= odds_val
            away_team = str(leg.get("away_team") or "").strip().upper()
            home_team = str(leg.get("home_team") or "").strip().upper()
            matchup = str(leg.get("matchup") or f"{away_team} @ {home_team}").strip()
            normalized_legs.append(
                {
                    "run_id": leg.get("run_id"),
                    "game_id": leg.get("game_id"),
                    "match_date": str(leg.get("match_date") or datetime.now(TSI_TZ).strftime("%Y-%m-%d")),
                    "matchup": matchup,
                    "tipoff_tsi": str(leg.get("tipoff_tsi") or ""),
                    "away_team": away_team,
                    "home_team": home_team,
                    "market_type": str(leg.get("market_type") or "MS").strip().upper(),
                    "selection": str(leg.get("selection") or "").strip(),
                    "line_value": float(leg["line_value"]) if leg.get("line_value") not in (None, "") else None,
                    "pick_side": str(leg.get("pick_side") or "HOME").strip().upper(),
                    "odds": round(odds_val, 2),
                    "short_reason": str(leg.get("short_reason") or ""),
                    "consensus_score": int(leg.get("consensus_score") or 0),
                }
            )

        total_odds = round(total_odds, 2)
        stake_tl = round(float(stake), 2)
        potential_payout = round(stake_tl * total_odds, 2)
        coupon_id = f"KUP-{uuid.uuid4().hex[:8].upper()}"
        now_dt = datetime.now(TSI_TZ)
        created_at = now_dt.isoformat()
        resolved_date = (coupon_date or now_dt.strftime("%Y-%m-%d")).strip()
        resolved_type = (coupon_type or ("STANDART" if risk_mode == "standard" else "GUVENLI")).strip().upper()
        details_json = json.dumps(details, ensure_ascii=False) if details is not None else None

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO coupons (
                    coupon_id, title, stake, total_odds, potential_payout, status, notes,
                    confidence_score, council_summary, risk_mode, details_json, is_mock, created_at,
                    coupon_date, coupon_type, stake_tl, potential_payout_tl, actual_payout_tl, net_profit_tl
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    coupon_id,
                    title.strip() or f"NBA Kupon ({len(normalized_legs)} Maç)",
                    stake_tl,
                    total_odds,
                    potential_payout,
                    notes.strip(),
                    int(confidence_score),
                    council_summary.strip(),
                    risk_mode,
                    details_json,
                    1 if is_mock else 0,
                    created_at,
                    resolved_date,
                    resolved_type,
                    stake_tl,
                    potential_payout,
                ),
            )
            for item in normalized_legs:
                conn.execute(
                    """
                    INSERT INTO coupon_legs (
                        coupon_id, run_id, game_id, match_date, matchup, tipoff_tsi, away_team, home_team,
                        market_type, selection, line_value, pick_side, odds, short_reason, consensus_score, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
                    """,
                    (
                        coupon_id,
                        item["run_id"],
                        item["game_id"],
                        item["match_date"],
                        item["matchup"],
                        item["tipoff_tsi"],
                        item["away_team"],
                        item["home_team"],
                        item["market_type"],
                        item["selection"],
                        item["line_value"],
                        item["pick_side"],
                        item["odds"],
                        item["short_reason"],
                        item["consensus_score"],
                    ),
                )

        coupons = self.list_coupons(limit=100)
        return next(c for c in coupons if c["coupon_id"] == coupon_id)

    def list_coupons(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Kuponları ve bağlı bacaklarını listeler."""
        params: list[Any] = []
        where_sql = ""
        if status and status.upper() != "ALL":
            where_sql = "WHERE status = ?"
            params.append(status.upper())
        params.append(limit)

        with self._connect() as conn:
            coupon_rows = conn.execute(
                f"SELECT * FROM coupons {where_sql} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            if not coupon_rows:
                return []

            coupon_ids = [r["coupon_id"] for r in coupon_rows]
            placeholders = ",".join("?" for _ in coupon_ids)
            leg_rows = conn.execute(
                f"SELECT * FROM coupon_legs WHERE coupon_id IN ({placeholders}) ORDER BY id ASC",
                coupon_ids,
            ).fetchall()

        legs_by_coupon: dict[str, list[dict[str, Any]]] = {cid: [] for cid in coupon_ids}
        for leg in leg_rows:
            legs_by_coupon[leg["coupon_id"]].append(dict(leg))

        result: list[dict[str, Any]] = []
        for c in coupon_rows:
            item = dict(c)
            raw_det = item.pop("details_json", None)
            try:
                item["details"] = json.loads(raw_det) if raw_det else None
            except json.JSONDecodeError:
                item["details"] = None
            item["legs"] = legs_by_coupon.get(c["coupon_id"], [])
            result.append(item)
        return result

    def get_latest_coupon(self) -> dict[str, Any] | None:
        items = self.list_coupons(limit=1)
        return items[0] if items else None

    def update_coupon_leg_odds(
        self,
        leg_id: int,
        odds: float,
        line_value: float | None = None,
        selection: str | None = None,
    ) -> dict[str, Any]:
        """Kupon bacağının oranını (ve istenirse baremini) günceller ve toplam kupon oranını yeniden hesaplar."""
        odds_val = round(float(odds), 2)
        if odds_val < 1.01:
            raise ValueError("Oran en az 1.01 olmalıdır.")

        with self._connect() as conn:
            leg = conn.execute("SELECT * FROM coupon_legs WHERE id = ?", (leg_id,)).fetchone()
            if leg is None:
                raise LookupError(f"Kupon bacağı bulunamadı: {leg_id}")

            new_line = leg["line_value"] if line_value is None else float(line_value)
            new_sel = leg["selection"] if selection is None else selection.strip()
            conn.execute(
                "UPDATE coupon_legs SET odds = ?, line_value = ?, selection = ? WHERE id = ?",
                (odds_val, new_line, new_sel, leg_id),
            )

            coupon = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (leg["coupon_id"],)).fetchone()
            all_legs = conn.execute("SELECT * FROM coupon_legs WHERE coupon_id = ?", (leg["coupon_id"],)).fetchall()
            effective_odds = 1.0
            for l in all_legs:
                if l["status"] != "PUSH":
                    effective_odds *= float(l["odds"])
            effective_odds = round(effective_odds, 2)
            stake_tl = float(coupon["stake_tl"] or coupon["stake"])
            payout = round(stake_tl * effective_odds, 2)
            conn.execute(
                "UPDATE coupons SET total_odds = ?, potential_payout = ?, potential_payout_tl = ? WHERE coupon_id = ?",
                (effective_odds, payout, payout, leg["coupon_id"]),
            )

        updated_list = self.list_coupons(limit=100)
        return next(c for c in updated_list if c["coupon_id"] == leg["coupon_id"])

    def delete_coupon(self, coupon_id: str) -> bool:
        """Belirtilen kuponu ve bacaklarını siler."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM coupons WHERE coupon_id = ?", (coupon_id.strip(),))
            return cur.rowcount > 0

    def get_pending_coupon_legs(self, date_str: str | None = None) -> list[dict[str, Any]]:
        """Henüz sonuçlanmamış kupon bacaklarını döndürür."""
        clauses = ["status = 'PENDING'"]
        params: list[Any] = []
        if date_str:
            clauses.append("match_date = ?")
            params.append(date_str)
        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM coupon_legs WHERE {where_sql} ORDER BY id ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def update_leg_live_score(self, leg_id: int, live_score: str) -> None:
        """Devam eden maçlar için kupon bacağındaki canlı skor bilgisini günceller."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE coupon_legs SET live_score = ? WHERE id = ? AND status = 'PENDING'",
                (live_score, leg_id),
            )

    @staticmethod
    def _evaluate_leg_outcome(leg: sqlite3.Row, away_score: int, home_score: int) -> str:
        market = str(leg["market_type"] or "MS").upper()
        side = str(leg["pick_side"] or "").upper()
        home_team = str(leg["home_team"] or "").upper()
        away_team = str(leg["away_team"] or "").upper()
        line = leg["line_value"]

        if market == "MS":
            if home_score == away_score:
                return "PUSH"
            if side in {"HOME", home_team}:
                return "WON" if home_score > away_score else "LOST"
            if side in {"AWAY", away_team}:
                return "WON" if away_score > home_score else "LOST"
            raise ValueError(f"MS marketi için geçersiz taraf: {side}")

        if market == "HANDIKAP":
            if line is None:
                raise ValueError("HANDIKAP marketi için barem (line_value) zorunludur.")
            line_f = float(line)
            if side in {"HOME", home_team}:
                diff = (home_score + line_f) - away_score
            elif side in {"AWAY", away_team}:
                diff = (away_score + line_f) - home_score
            else:
                raise ValueError(f"HANDIKAP marketi için geçersiz taraf: {side}")
            if abs(diff) < 1e-6:
                return "PUSH"
            return "WON" if diff > 0 else "LOST"

        if market == "ALT_UST":
            if line is None:
                raise ValueError("ALT_UST marketi için barem (line_value) zorunludur.")
            total = away_score + home_score
            line_f = float(line)
            if abs(total - line_f) < 1e-6:
                return "PUSH"
            if side in {"OVER", "UST", "ÜST"}:
                return "WON" if total > line_f else "LOST"
            if side in {"UNDER", "ALT"}:
                return "WON" if total < line_f else "LOST"
            raise ValueError(f"ALT_UST marketi için geçersiz taraf: {side}")

        raise ValueError(f"Otomatik değerlendirme '{market}' marketini desteklemiyor; manuel durum seçin.")

    def settle_coupon_leg(
        self,
        leg_id: int,
        away_score: int | None = None,
        home_score: int | None = None,
        manual_status: str | None = None,
    ) -> dict[str, Any]:
        """Tek bir kupon bacağını sonuçlandırır ve ana kuponun durumunu yeniden hesaplar."""
        now_iso = datetime.now(TSI_TZ).isoformat()
        with self._connect() as conn:
            leg = conn.execute("SELECT * FROM coupon_legs WHERE id = ?", (leg_id,)).fetchone()
            if leg is None:
                raise LookupError(f"Kupon bacağı bulunamadı: {leg_id}")

            if manual_status:
                new_status = manual_status.strip().upper()
                if new_status not in {"WON", "LOST", "PUSH", "PENDING"}:
                    raise ValueError(f"Geçersiz bacak durumu: {new_status}")
            else:
                if away_score is None or home_score is None:
                    raise ValueError("Skor veya manuel durum (WON/LOST/PUSH) girilmelidir.")
                new_status = self._evaluate_leg_outcome(leg, int(away_score), int(home_score))

            live_str = f"{leg['away_team']} {away_score} - {leg['home_team']} {home_score}" if (away_score is not None and home_score is not None) else leg["live_score"]
            conn.execute(
                """
                UPDATE coupon_legs
                SET status = ?, actual_away_score = COALESCE(?, actual_away_score),
                    actual_home_score = COALESCE(?, actual_home_score),
                    live_score = ?, settled_at = ?
                WHERE id = ?
                """,
                (new_status, away_score, home_score, live_str, now_iso if new_status != "PENDING" else None, leg_id),
            )

            coupon = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (leg["coupon_id"],)).fetchone()
            all_legs = conn.execute("SELECT * FROM coupon_legs WHERE coupon_id = ?", (leg["coupon_id"],)).fetchall()

            statuses = [l["status"] for l in all_legs]
            stake_tl = round(float(coupon["stake_tl"] or coupon["stake"]), 2)
            if "LOST" in statuses:
                coupon_status = "LOST"
                raw_prod = 1.0
                for l in all_legs:
                    raw_prod *= float(l["odds"])
                effective_odds = round(raw_prod if all_legs else float(coupon["total_odds"]), 2)
                payout = round(stake_tl * effective_odds, 2)
                actual_payout_tl: float | None = 0.0
                net_profit_tl: float | None = round(-stake_tl, 2)
                coupon_settled = now_iso
            elif "PENDING" in statuses:
                coupon_status = "PENDING"
                effective_odds = float(coupon["total_odds"])
                payout = round(stake_tl * effective_odds, 2)
                actual_payout_tl = None
                net_profit_tl = None
                coupon_settled = None
            elif all(s == "PUSH" for s in statuses):
                coupon_status = "VOID"
                effective_odds = 1.0
                payout = stake_tl
                actual_payout_tl = stake_tl
                net_profit_tl = 0.0
                coupon_settled = now_iso
            else:
                coupon_status = "WON"
                effective_odds = 1.0
                for l in all_legs:
                    if l["status"] == "WON":
                        effective_odds *= float(l["odds"])
                effective_odds = round(effective_odds, 2)
                payout = round(stake_tl * effective_odds, 2)
                actual_payout_tl = payout
                net_profit_tl = round(payout - stake_tl, 2)
                coupon_settled = now_iso

            conn.execute(
                """
                UPDATE coupons
                SET status = ?, total_odds = ?, potential_payout = ?, potential_payout_tl = ?,
                    actual_payout_tl = ?, net_profit_tl = ?, settled_at = ?
                WHERE coupon_id = ?
                """,
                (coupon_status, effective_odds, payout, payout, actual_payout_tl, net_profit_tl, coupon_settled, leg["coupon_id"]),
            )

        return {
            "leg_id": leg_id,
            "coupon_id": leg["coupon_id"],
            "leg_status": new_status,
            "coupon_status": coupon_status,
            "potential_payout": payout,
        }

    def get_coupon_stats(self) -> dict[str, Any]:
        """Kupon finansal KPI metriklerini, maç bacağı isabet oranını ve kâr eğrisini hesaplar."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM coupons ORDER BY created_at ASC").fetchall()
            leg_rows = conn.execute("SELECT status FROM coupon_legs").fetchall()

        total_coupons = len(rows)
        pending = sum(1 for r in rows if r["status"] == "PENDING")
        won = sum(1 for r in rows if r["status"] == "WON")
        lost = sum(1 for r in rows if r["status"] == "LOST")
        void = sum(1 for r in rows if r["status"] == "VOID")

        settled_non_void = won + lost
        win_rate = round((won / settled_non_void) * 100.0, 1) if settled_non_void > 0 else 0.0

        total_legs = len(leg_rows)
        won_legs = sum(1 for l in leg_rows if l["status"] == "WON")
        lost_legs = sum(1 for l in leg_rows if l["status"] == "LOST")
        settled_legs = won_legs + lost_legs
        leg_hit_rate = round((won_legs / settled_legs) * 100.0, 1) if settled_legs > 0 else 0.0

        total_staked = 0.0
        total_returned = 0.0
        running_net = 0.0
        profit_curve: list[dict[str, Any]] = []

        for r in rows:
            stake = float(r["stake"])
            st = r["status"]
            if st == "WON":
                total_staked += stake
                payout = float(r["potential_payout"])
                total_returned += payout
                running_net = round(running_net + (payout - stake), 2)
                profit_curve.append({"label": r["coupon_id"], "net_profit": running_net})
            elif st == "LOST":
                total_staked += stake
                running_net = round(running_net - stake, 2)
                profit_curve.append({"label": r["coupon_id"], "net_profit": running_net})
            elif st == "VOID":
                total_staked += stake
                total_returned += stake
                profit_curve.append({"label": r["coupon_id"], "net_profit": running_net})

        net_profit = round(total_returned - total_staked, 2)
        roi_pct = round((net_profit / total_staked) * 100.0, 1) if total_staked > 0 else 0.0

        return {
            "total_coupons": total_coupons,
            "pending": pending,
            "won": won,
            "lost": lost,
            "void": void,
            "win_rate": win_rate,
            "total_legs": total_legs,
            "settled_legs": settled_legs,
            "won_legs": won_legs,
            "lost_legs": lost_legs,
            "leg_hit_rate": leg_hit_rate,
            "total_staked": round(total_staked, 2),
            "total_returned": round(total_returned, 2),
            "net_profit": net_profit,
            "roi_pct": roi_pct,
            "profit_curve": profit_curve,
        }

    def get_today_coupons(self, today_str: str | None = None) -> dict[str, dict[str, Any] | None]:
        """Bugüne ait Güvenli (100 TL) ve Standart (50 TL) kupon çiftini döndürür."""
        target_date = today_str or datetime.now(TSI_TZ).strftime("%Y-%m-%d")
        all_recent = self.list_coupons(limit=40)
        safe_c = next(
            (c for c in all_recent if (c.get("coupon_date") or str(c.get("created_at") or "")[:10]) == target_date and c.get("coupon_type") == "GUVENLI"),
            None,
        )
        std_c = next(
            (c for c in all_recent if (c.get("coupon_date") or str(c.get("created_at") or "")[:10]) == target_date and c.get("coupon_type") == "STANDART"),
            None,
        )
        return {"GUVENLI": safe_c, "STANDART": std_c}

    def has_today_pair(self, today_str: str | None = None) -> bool:
        pair = self.get_today_coupons(today_str=today_str)
        return pair["GUVENLI"] is not None and pair["STANDART"] is not None

    def delete_today_coupons(self, today_str: str | None = None) -> int:
        target_date = today_str or datetime.now(TSI_TZ).strftime("%Y-%m-%d")
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM coupons WHERE coupon_date = ?", (target_date,))
            return cur.rowcount

    def _build_ledger_series(self, rows: list[sqlite3.Row], starting_tl: float) -> list[dict[str, Any]]:
        """Kasa bakiyesinin kronolojik nakit akışı (oynanma anı -stake, sonuç anı +payout) serisini üretir."""
        events: list[tuple[str, int, str, str, float]] = []
        for r in rows:
            stake = float(r["stake_tl"] or r["stake"] or 0.0)
            st = str(r["status"] or "PENDING").upper()
            ctype = str(r["coupon_type"] or "GUVENLI").upper()
            type_lbl = "Güvenli" if ctype == "GUVENLI" else "Standart"
            date_raw = str(r["coupon_date"] or str(r["created_at"] or "")[:10])
            ddmm = f"{date_raw[8:10]}.{date_raw[5:7]}" if len(date_raw) >= 10 else date_raw
            stake_str = f"{stake:.0f}" if stake.is_integer() else f"{stake:.2f}"
            created_ts = str(r["created_at"] or "")
            cid = str(r["coupon_id"] or "")

            events.append((
                created_ts,
                0,
                cid,
                f"{ddmm} {type_lbl} (-{stake_str} TL)",
                round(-stake, 2),
            ))

            if st in {"WON", "LOST", "VOID"}:
                settled_ts = str(r["settled_at"] or created_ts)
                if st == "WON":
                    payout = (
                        float(r["actual_payout_tl"])
                        if r["actual_payout_tl"] is not None
                        else float(r["potential_payout_tl"] or r["potential_payout"] or 0.0)
                    )
                    ev_lbl = f"{ddmm} {type_lbl} (+{payout:.2f} TL)"
                    ev_delta = round(payout, 2)
                elif st == "VOID":
                    ev_lbl = f"{ddmm} {type_lbl} (+{stake_str} TL İade)"
                    ev_delta = round(stake, 2)
                else:
                    ev_lbl = f"{ddmm} {type_lbl} (Kayıp 0 TL)"
                    ev_delta = 0.0

                events.append((settled_ts, 1, cid, ev_lbl, ev_delta))

        events.sort(key=lambda item: (item[0], item[1], item[2]))
        series: list[dict[str, Any]] = [
            {
                "label": "Başlangıç",
                "balance_tl": round(starting_tl, 2),
                "net_profit_tl": 0.0,
                "delta_tl": 0.0,
            }
        ]
        bal = starting_tl
        for _, _, _, lbl, delta_tl in events:
            bal = round(bal + delta_tl, 2)
            series.append(
                {
                    "label": lbl,
                    "balance_tl": bal,
                    "net_profit_tl": round(bal - starting_tl, 2),
                    "delta_tl": delta_tl,
                }
            )
        return series

    def get_bankroll_summary(self, today_str: str | None = None) -> dict[str, Any]:
        """150 TL başlangıçlı gerçek cüzdan (cashflow) mantığıyla kasa bakiyesini ve serileri hesaplar."""
        target_date = today_str or datetime.now(TSI_TZ).strftime("%Y-%m-%d")
        starting_tl = float(self.get_setting("starting_bankroll_tl", "150.0") or "150.0")

        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM coupons ORDER BY created_at ASC").fetchall()
            leg_rows = conn.execute("SELECT status FROM coupon_legs").fetchall()

        today_staked_tl = sum(
            float(r["stake_tl"] or r["stake"] or 0.0)
            for r in rows
            if (r["coupon_date"] or str(r["created_at"])[:10]) == target_date
        )

        won = sum(1 for r in rows if r["status"] == "WON")
        lost = sum(1 for r in rows if r["status"] == "LOST")
        pending = sum(1 for r in rows if r["status"] == "PENDING")
        void = sum(1 for r in rows if r["status"] == "VOID")

        won_legs = sum(1 for l in leg_rows if l["status"] == "WON")
        lost_legs = sum(1 for l in leg_rows if l["status"] == "LOST")
        settled_legs = won_legs + lost_legs
        leg_hit_rate = round((won_legs / settled_legs) * 100.0, 1) if settled_legs > 0 else 0.0

        total_staked_tl = 0.0
        pending_stake_tl = 0.0
        total_returned_tl = 0.0

        for r in rows:
            st = str(r["status"] or "PENDING").upper()
            stake = float(r["stake_tl"] or r["stake"] or 0.0)
            total_staked_tl += stake

            if st == "PENDING":
                pending_stake_tl += stake
            elif st == "WON":
                payout = (
                    float(r["actual_payout_tl"])
                    if r["actual_payout_tl"] is not None
                    else float(r["potential_payout_tl"] or r["potential_payout"] or 0.0)
                )
                total_returned_tl += payout
            elif st == "VOID":
                total_returned_tl += stake

        current_bankroll_tl = round(starting_tl - total_staked_tl + total_returned_tl, 2)
        net_profit_tl = round(current_bankroll_tl - starting_tl, 2)
        roi_pct = round((net_profit_tl / total_staked_tl) * 100.0, 1) if total_staked_tl > 0 else 0.0

        safe_rows = [r for r in rows if str(r["coupon_type"] or "GUVENLI").upper() == "GUVENLI"]
        std_rows = [r for r in rows if str(r["coupon_type"] or "GUVENLI").upper() != "GUVENLI"]

        return {
            "starting_bankroll_tl": round(starting_tl, 2),
            "current_bankroll_tl": current_bankroll_tl,
            "net_profit_tl": net_profit_tl,
            "total_staked_tl": round(total_staked_tl, 2),
            "pending_stake_tl": round(pending_stake_tl, 2),
            "total_returned_tl": round(total_returned_tl, 2),
            "today_staked_tl": round(today_staked_tl, 2),
            "roi_pct": roi_pct,
            "total_coupons": len(rows),
            "won_coupons": won,
            "lost_coupons": lost,
            "pending_coupons": pending,
            "void_coupons": void,
            "won_legs": won_legs,
            "settled_legs": settled_legs,
            "leg_hit_rate": leg_hit_rate,
            "series_all": self._build_ledger_series(rows, starting_tl),
            "series_safe": self._build_ledger_series(safe_rows, starting_tl),
            "series_standard": self._build_ledger_series(std_rows, starting_tl),
        }
