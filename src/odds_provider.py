"""The Odds API v4 entegrasyonu: Avrupa ondalık oranları, SQLite önbellek ve oran hareketi (line movement)."""

from __future__ import annotations

import os
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

THE_ODDS_API_URL = "https://api.the-odds-api.com/v4/sports/basketball_nba/odds"
THE_ODDS_API_SCORES_URL = "https://api.the-odds-api.com/v4/sports/basketball_nba/scores/"
TSI_TZ = timezone(timedelta(hours=3))

# 30 NBA takımı için ESPN + The Odds API + kısaltma eşleştirme tablosu
_TEAM_ALIASES: dict[str, str] = {
    "atl": "ATL", "atlanta": "ATL", "hawks": "ATL", "atlanta hawks": "ATL",
    "bos": "BOS", "boston": "BOS", "celtics": "BOS", "boston celtics": "BOS",
    "bkn": "BKN", "brk": "BKN", "brooklyn": "BKN", "nets": "BKN", "brooklyn nets": "BKN",
    "cha": "CHA", "cho": "CHA", "charlotte": "CHA", "hornets": "CHA", "charlotte hornets": "CHA",
    "chi": "CHI", "chicago": "CHI", "bulls": "CHI", "chicago bulls": "CHI",
    "cle": "CLE", "cleveland": "CLE", "cavaliers": "CLE", "cavs": "CLE", "cleveland cavaliers": "CLE",
    "dal": "DAL", "dallas": "DAL", "mavericks": "DAL", "mavs": "DAL", "dallas mavericks": "DAL",
    "den": "DEN", "denver": "DEN", "nuggets": "DEN", "denver nuggets": "DEN",
    "det": "DET", "detroit": "DET", "pistons": "DET", "detroit pistons": "DET",
    "gs": "GSW", "gsw": "GSW", "golden state": "GSW", "warriors": "GSW", "golden state warriors": "GSW",
    "hou": "HOU", "houston": "HOU", "rockets": "HOU", "houston rockets": "HOU",
    "ind": "IND", "indiana": "IND", "pacers": "IND", "indiana pacers": "IND",
    "lac": "LAC", "la clippers": "LAC", "los angeles clippers": "LAC", "clippers": "LAC",
    "lal": "LAL", "la lakers": "LAL", "los angeles lakers": "LAL", "lakers": "LAL",
    "mem": "MEM", "memphis": "MEM", "grizzlies": "MEM", "memphis grizzlies": "MEM",
    "mia": "MIA", "miami": "MIA", "heat": "MIA", "miami heat": "MIA",
    "mil": "MIL", "milwaukee": "MIL", "bucks": "MIL", "milwaukee bucks": "MIL",
    "min": "MIN", "minnesota": "MIN", "timberwolves": "MIN", "wolves": "MIN", "minnesota timberwolves": "MIN",
    "no": "NOP", "nop": "NOP", "new orleans": "NOP", "pelicans": "NOP", "new orleans pelicans": "NOP",
    "ny": "NYK", "nyk": "NYK", "new york": "NYK", "knicks": "NYK", "new york knicks": "NYK",
    "okc": "OKC", "oklahoma city": "OKC", "thunder": "OKC", "oklahoma city thunder": "OKC",
    "orl": "ORL", "orlando": "ORL", "magic": "ORL", "orlando magic": "ORL",
    "phi": "PHI", "phl": "PHI", "philadelphia": "PHI", "76ers": "PHI", "sixers": "PHI", "philadelphia 76ers": "PHI",
    "phx": "PHX", "pho": "PHX", "phoenix": "PHX", "suns": "PHX", "phoenix suns": "PHX",
    "por": "POR", "portland": "POR", "trail blazers": "POR", "blazers": "POR", "portland trail blazers": "POR",
    "sac": "SAC", "sacramento": "SAC", "kings": "SAC", "sacramento kings": "SAC",
    "sa": "SAS", "sas": "SAS", "san antonio": "SAS", "spurs": "SAS", "san antonio spurs": "SAS",
    "tor": "TOR", "toronto": "TOR", "raptors": "TOR", "toronto raptors": "TOR",
    "utah": "UTA", "uta": "UTA", "jazz": "UTA", "utah jazz": "UTA",
    "wsh": "WAS", "was": "WAS", "washington": "WAS", "wizards": "WAS", "washington wizards": "WAS",
}


def normalize_team_to_abbr(name: str) -> str:
    """ESPN, The Odds API veya serbest takım adlarını standart 3 harfli NBA kısaltmasına çevirir."""
    raw = " ".join(str(name or "").strip().lower().split())
    if not raw:
        return ""
    if raw in _TEAM_ALIASES:
        return _TEAM_ALIASES[raw]
    # Nokta veya tire temizleyip tekrar dene (örn. L.A. Clippers)
    cleaned = raw.replace(".", "").replace("-", " ")
    cleaned = " ".join(cleaned.split())
    if cleaned in _TEAM_ALIASES:
        return _TEAM_ALIASES[cleaned]
    for key, abbr in _TEAM_ALIASES.items():
        if len(key) >= 4 and key in cleaned:
            return abbr
    return raw.upper()[:3]


def american_to_decimal(odds: int | float | None) -> float | None:
    """Amerikan formatındaki oranı Avrupa ondalık (decimal) oranına çevirir."""
    if odds is None:
        return None
    try:
        val = float(odds)
    except (TypeError, ValueError):
        return None
    if val == 0:
        return None
    if val > 0:
        return round(1.0 + (val / 100.0), 2)
    return round(1.0 + (100.0 / abs(val)), 2)


def _round_half(value: float) -> float:
    return round(value * 2.0) / 2.0


def _mask_key(key: str) -> str:
    if not key:
        return "Tanımlı değil"
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}****{key[-4:]}"


def _calc_direction(opening: float | None, current: float | None, threshold: float = 0.02) -> dict[str, Any] | None:
    if opening is None or current is None:
        return None
    diff = round(current - opening, 2)
    if abs(diff) < threshold:
        direction = "flat"
    elif diff > 0:
        direction = "up"
    else:
        direction = "down"
    return {
        "opening": opening,
        "current": current,
        "delta": diff,
        "direction": direction,
    }


class OddsProvider:
    """The Odds API üzerinden Avrupa ondalık oranlarını çeker, önbellekler ve oran hareketini hesaplar."""

    def __init__(self, db_path: Path, env_path: Path | None = None, timeout_seconds: float = 15.0) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.env_path = env_path or (db_path.parent.parent / ".env")
        self.timeout_seconds = timeout_seconds
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        default_ttl = int(os.getenv("ODDS_CACHE_TTL_MINUTES", "30") or "30")
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS odds_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    match_key TEXT NOT NULL,
                    commence_time TEXT NOT NULL,
                    away_team TEXT NOT NULL,
                    home_team TEXT NOT NULL,
                    away_abbr TEXT NOT NULL,
                    home_abbr TEXT NOT NULL,
                    bookmaker_count INTEGER NOT NULL DEFAULT 0,
                    ms1_decimal REAL,
                    ms2_decimal REAL,
                    home_spread REAL,
                    home_spread_odds REAL,
                    away_spread REAL,
                    away_spread_odds REAL,
                    total_line REAL,
                    over_odds REAL,
                    under_odds REAL,
                    fetched_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_odds_event_fetched
                    ON odds_snapshots(event_id, fetched_at);
                CREATE INDEX IF NOT EXISTS idx_odds_abbrs
                    ON odds_snapshots(away_abbr, home_abbr, fetched_at);

                CREATE TABLE IF NOT EXISTS odds_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_fetched_at TEXT,
                    requests_remaining INTEGER,
                    requests_used INTEGER,
                    cache_ttl_minutes INTEGER NOT NULL DEFAULT 30,
                    last_match_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT
                );
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO odds_meta (id, cache_ttl_minutes, last_match_count)
                VALUES (1, ?, 0)
                """,
                (max(5, min(240, default_ttl)),),
            )

    def _get_api_key(self) -> str:
        if self.env_path.exists():
            load_dotenv(self.env_path, override=False)
        return os.getenv("THE_ODDS_API_KEY", "").strip()

    def _get_meta(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM odds_meta WHERE id = 1").fetchone()
        return dict(row) if row else {
            "last_fetched_at": None,
            "requests_remaining": None,
            "requests_used": None,
            "cache_ttl_minutes": 30,
            "last_match_count": 0,
            "last_error": None,
        }

    def set_cache_ttl(self, minutes: int) -> dict[str, Any]:
        ttl = max(5, min(240, int(minutes)))
        with self._connect() as conn:
            conn.execute("UPDATE odds_meta SET cache_ttl_minutes = ? WHERE id = 1", (ttl,))
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        key = self._get_api_key()
        meta = self._get_meta()
        cached_matches = self._load_cached_views()
        return {
            "configured": bool(key),
            "masked_key": _mask_key(key),
            "requests_remaining": meta.get("requests_remaining"),
            "requests_used": meta.get("requests_used"),
            "quota_limit": 500,
            "cache_ttl_minutes": int(meta.get("cache_ttl_minutes") or 30),
            "last_fetched_at": meta.get("last_fetched_at"),
            "cached_matches_count": len(cached_matches),
            "last_error": meta.get("last_error"),
        }

    @staticmethod
    def _aggregate_event(ev: dict[str, Any], fetched_at: str) -> dict[str, Any]:
        event_id = str(ev.get("id") or "")
        commence_time = str(ev.get("commence_time") or "")
        home_team = str(ev.get("home_team") or "")
        away_team = str(ev.get("away_team") or "")
        home_abbr = normalize_team_to_abbr(home_team)
        away_abbr = normalize_team_to_abbr(away_team)

        date_part = commence_time[:10] if len(commence_time) >= 10 else datetime.now(TSI_TZ).strftime("%Y-%m-%d")
        match_key = f"{away_abbr}@{home_abbr}:{date_part}"

        ms1_list: list[float] = []
        ms2_list: list[float] = []
        spread_entries: list[tuple[float, float | None, float | None]] = []
        total_entries: list[tuple[float, float | None, float | None]] = []

        bookmakers = ev.get("bookmakers") or []
        for bm in bookmakers:
            for market in bm.get("markets") or []:
                mkey = market.get("key")
                outcomes = market.get("outcomes") or []

                if mkey == "h2h":
                    for o in outcomes:
                        o_abbr = normalize_team_to_abbr(str(o.get("name") or ""))
                        price = o.get("price")
                        if price and float(price) > 1.0:
                            if o_abbr == home_abbr:
                                ms1_list.append(float(price))
                            elif o_abbr == away_abbr:
                                ms2_list.append(float(price))

                elif mkey == "spreads":
                    h_pt: float | None = None
                    h_pr: float | None = None
                    a_pr: float | None = None
                    for o in outcomes:
                        o_abbr = normalize_team_to_abbr(str(o.get("name") or ""))
                        pt = o.get("point")
                        pr = o.get("price")
                        if o_abbr == home_abbr and pt is not None:
                            h_pt = float(pt)
                            h_pr = float(pr) if pr and float(pr) > 1.0 else None
                        elif o_abbr == away_abbr:
                            a_pr = float(pr) if pr and float(pr) > 1.0 else None
                    if h_pt is not None:
                        spread_entries.append((h_pt, h_pr, a_pr))

                elif mkey == "totals":
                    t_pt: float | None = None
                    ov_pr: float | None = None
                    un_pr: float | None = None
                    for o in outcomes:
                        name_l = str(o.get("name") or "").strip().lower()
                        pt = o.get("point")
                        pr = o.get("price")
                        if pt is not None:
                            t_pt = float(pt)
                        if name_l == "over" and pr and float(pr) > 1.0:
                            ov_pr = float(pr)
                        elif name_l == "under" and pr and float(pr) > 1.0:
                            un_pr = float(pr)
                    if t_pt is not None:
                        total_entries.append((t_pt, ov_pr, un_pr))

        ms1_dec = round(statistics.mean(ms1_list), 2) if ms1_list else None
        ms2_dec = round(statistics.mean(ms2_list), 2) if ms2_list else None

        home_spread: float | None = None
        away_spread: float | None = None
        home_spread_odds: float | None = None
        away_spread_odds: float | None = None
        if spread_entries:
            home_spread = _round_half(statistics.median(e[0] for e in spread_entries))
            away_spread = round(-home_spread, 1)
            matching_h = [e[1] for e in spread_entries if abs(e[0] - home_spread) <= 0.5 and e[1] is not None]
            matching_a = [e[2] for e in spread_entries if abs(e[0] - home_spread) <= 0.5 and e[2] is not None]
            if not matching_h:
                matching_h = [e[1] for e in spread_entries if e[1] is not None]
            if not matching_a:
                matching_a = [e[2] for e in spread_entries if e[2] is not None]
            home_spread_odds = round(statistics.mean(matching_h), 2) if matching_h else None
            away_spread_odds = round(statistics.mean(matching_a), 2) if matching_a else None

        total_line: float | None = None
        over_odds: float | None = None
        under_odds: float | None = None
        if total_entries:
            total_line = _round_half(statistics.median(e[0] for e in total_entries))
            matching_ov = [e[1] for e in total_entries if abs(e[0] - total_line) <= 0.5 and e[1] is not None]
            matching_un = [e[2] for e in total_entries if abs(e[0] - total_line) <= 0.5 and e[2] is not None]
            if not matching_ov:
                matching_ov = [e[1] for e in total_entries if e[1] is not None]
            if not matching_un:
                matching_un = [e[2] for e in total_entries if e[2] is not None]
            over_odds = round(statistics.mean(matching_ov), 2) if matching_ov else None
            under_odds = round(statistics.mean(matching_un), 2) if matching_un else None

        return {
            "event_id": event_id,
            "match_key": match_key,
            "commence_time": commence_time,
            "away_team": away_team,
            "home_team": home_team,
            "away_abbr": away_abbr,
            "home_abbr": home_abbr,
            "bookmaker_count": len(bookmakers),
            "ms1_decimal": ms1_dec,
            "ms2_decimal": ms2_dec,
            "home_spread": home_spread,
            "home_spread_odds": home_spread_odds,
            "away_spread": away_spread,
            "away_spread_odds": away_spread_odds,
            "total_line": total_line,
            "over_odds": over_odds,
            "under_odds": under_odds,
            "fetched_at": fetched_at,
        }

    def _save_snapshots(self, snapshots: list[dict[str, Any]], fetched_at: str, remaining: int | None, used: int | None) -> None:
        with self._connect() as conn:
            for snap in snapshots:
                conn.execute(
                    """
                    INSERT INTO odds_snapshots (
                        event_id, match_key, commence_time, away_team, home_team,
                        away_abbr, home_abbr, bookmaker_count,
                        ms1_decimal, ms2_decimal,
                        home_spread, home_spread_odds, away_spread, away_spread_odds,
                        total_line, over_odds, under_odds, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snap["event_id"], snap["match_key"], snap["commence_time"],
                        snap["away_team"], snap["home_team"], snap["away_abbr"], snap["home_abbr"],
                        snap["bookmaker_count"], snap["ms1_decimal"], snap["ms2_decimal"],
                        snap["home_spread"], snap["home_spread_odds"],
                        snap["away_spread"], snap["away_spread_odds"],
                        snap["total_line"], snap["over_odds"], snap["under_odds"],
                        snap["fetched_at"],
                    ),
                )
            conn.execute(
                """
                UPDATE odds_meta
                SET last_fetched_at = ?, requests_remaining = COALESCE(?, requests_remaining),
                    requests_used = COALESCE(?, requests_used),
                    last_match_count = ?, last_error = NULL
                WHERE id = 1
                """,
                (fetched_at, remaining, used, len(snapshots)),
            )

    @staticmethod
    def _build_view_from_rows(opening: sqlite3.Row, current: sqlite3.Row) -> dict[str, Any]:
        ms1_mov = _calc_direction(opening["ms1_decimal"], current["ms1_decimal"], threshold=0.02)
        ms2_mov = _calc_direction(opening["ms2_decimal"], current["ms2_decimal"], threshold=0.02)
        spread_mov = _calc_direction(opening["home_spread"], current["home_spread"], threshold=0.4)
        total_mov = _calc_direction(opening["total_line"], current["total_line"], threshold=0.4)

        arrows = {"up": "↑", "down": "↓", "flat": ""}
        movement_notes: list[str] = []
        if ms1_mov and ms1_mov["direction"] != "flat":
            movement_notes.append(f"MS 1 ({current['home_abbr']}): {ms1_mov['opening']:.2f} → {ms1_mov['current']:.2f} ({arrows[ms1_mov['direction']]})")
        if ms2_mov and ms2_mov["direction"] != "flat":
            movement_notes.append(f"MS 2 ({current['away_abbr']}): {ms2_mov['opening']:.2f} → {ms2_mov['current']:.2f} ({arrows[ms2_mov['direction']]})")
        if spread_mov and spread_mov["direction"] != "flat":
            movement_notes.append(f"Handikap ({current['home_abbr']}): {spread_mov['opening']:+.1f} → {spread_mov['current']:+.1f} ({arrows[spread_mov['direction']]})")
        if total_mov and total_mov["direction"] != "flat":
            movement_notes.append(f"Alt/Üst: {total_mov['opening']:.1f} → {total_mov['current']:.1f} ({arrows[total_mov['direction']]})")

        return {
            "source": "The Odds API",
            "event_id": current["event_id"],
            "match_key": current["match_key"],
            "commence_time": current["commence_time"],
            "away_team": current["away_team"],
            "home_team": current["home_team"],
            "away_abbr": current["away_abbr"],
            "home_abbr": current["home_abbr"],
            "bookmaker_count": current["bookmaker_count"],
            "ms1_decimal": current["ms1_decimal"],
            "ms2_decimal": current["ms2_decimal"],
            "home_spread": current["home_spread"],
            "home_spread_odds": current["home_spread_odds"],
            "away_spread": current["away_spread"],
            "away_spread_odds": current["away_spread_odds"],
            "over_under": current["total_line"],
            "over_odds": current["over_odds"],
            "under_odds": current["under_odds"],
            "opening_ms1_decimal": opening["ms1_decimal"],
            "opening_ms2_decimal": opening["ms2_decimal"],
            "opening_home_spread": opening["home_spread"],
            "opening_over_under": opening["total_line"],
            "movements": {
                "ms1": ms1_mov,
                "ms2": ms2_mov,
                "spread": spread_mov,
                "total": total_mov,
            },
            "line_movement": movement_notes,
            "snapshot_updated_at": current["fetched_at"],
        }

    def _load_cached_views(self) -> list[dict[str, Any]]:
        """Veritabanındaki en son çekilen oranları açılış değerleriyle karşılaştırarak döndürür."""
        with self._connect() as conn:
            meta = conn.execute("SELECT last_fetched_at FROM odds_meta WHERE id = 1").fetchone()
            last_fetched = meta["last_fetched_at"] if meta else None
            if not last_fetched:
                latest_rows = conn.execute(
                    """
                    SELECT s.* FROM odds_snapshots s
                    INNER JOIN (
                        SELECT event_id, MAX(id) AS max_id FROM odds_snapshots GROUP BY event_id
                    ) latest ON s.id = latest.max_id
                    ORDER BY s.commence_time ASC
                    """
                ).fetchall()
            else:
                latest_rows = conn.execute(
                    "SELECT * FROM odds_snapshots WHERE fetched_at = ? ORDER BY commence_time ASC",
                    (last_fetched,),
                ).fetchall()

            if not latest_rows:
                return []

            views: list[dict[str, Any]] = []
            for cur in latest_rows:
                opening = conn.execute(
                    "SELECT * FROM odds_snapshots WHERE event_id = ? ORDER BY id ASC LIMIT 1",
                    (cur["event_id"],),
                ).fetchone()
                views.append(self._build_view_from_rows(opening or cur, cur))
            return views

    def _is_cache_fresh(self) -> bool:
        meta = self._get_meta()
        last_str = meta.get("last_fetched_at")
        if not last_str:
            return False
        ttl_min = int(meta.get("cache_ttl_minutes") or 30)
        try:
            last_dt = datetime.fromisoformat(last_str)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=TSI_TZ)
            age = datetime.now(TSI_TZ) - last_dt
            return age < timedelta(minutes=ttl_min)
        except ValueError:
            return False

    async def get_all_odds(self, force_refresh: bool = False) -> dict[str, Any]:
        """Önbellek taze ise SQLite'dan okur; süresi dolduysa veya force_refresh=True ise The Odds API'den çeker."""
        if not force_refresh and self._is_cache_fresh():
            cached = self._load_cached_views()
            meta = self._get_meta()
            return {
                "from_cache": True,
                "matches": cached,
                "matches_count": len(cached),
                "requests_remaining": meta.get("requests_remaining"),
                "requests_used": meta.get("requests_used"),
                "fetched_at": meta.get("last_fetched_at"),
                "error": None,
            }

        api_key = self._get_api_key()
        if not api_key:
            cached = self._load_cached_views()
            meta = self._get_meta()
            err = "THE_ODDS_API_KEY tanımlı değil; önbellekteki/ESPN oranları kullanılıyor."
            return {
                "from_cache": True,
                "matches": cached,
                "matches_count": len(cached),
                "requests_remaining": meta.get("requests_remaining"),
                "requests_used": meta.get("requests_used"),
                "fetched_at": meta.get("last_fetched_at"),
                "error": err,
            }

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                resp = await client.get(
                    THE_ODDS_API_URL,
                    params={
                        "apiKey": api_key,
                        "regions": "eu,us",
                        "markets": "h2h,spreads,totals",
                        "oddsFormat": "decimal",
                    },
                )
                resp.raise_for_status()
                events = resp.json()

            rem_hdr = resp.headers.get("x-requests-remaining")
            used_hdr = resp.headers.get("x-requests-used")
            remaining = int(float(rem_hdr)) if rem_hdr is not None else None
            used = int(float(used_hdr)) if used_hdr is not None else None

            fetched_at = datetime.now(TSI_TZ).isoformat()
            snapshots = [self._aggregate_event(ev, fetched_at) for ev in (events or [])]
            self._save_snapshots(snapshots, fetched_at, remaining, used)
            views = self._load_cached_views()

            return {
                "from_cache": False,
                "matches": views,
                "matches_count": len(views),
                "requests_remaining": remaining,
                "requests_used": used,
                "fetched_at": fetched_at,
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001
            err_msg = f"The Odds API isteği başarısız oldu: {exc}"
            with self._connect() as conn:
                conn.execute("UPDATE odds_meta SET last_error = ? WHERE id = 1", (err_msg,))
            cached = self._load_cached_views()
            meta = self._get_meta()
            return {
                "from_cache": True,
                "matches": cached,
                "matches_count": len(cached),
                "requests_remaining": meta.get("requests_remaining"),
                "requests_used": meta.get("requests_used"),
                "fetched_at": meta.get("last_fetched_at"),
                "error": err_msg,
            }

    async def find_match_odds(
        self,
        away_team: str,
        home_team: str,
        date_str: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any] | None:
        """Verilen deplasman ve ev sahibi takımları normalize ederek en uygun maçın oranını döndürür."""
        away_abbr = normalize_team_to_abbr(away_team)
        home_abbr = normalize_team_to_abbr(home_team)
        bundle = await self.get_all_odds(force_refresh=force_refresh)
        candidates = [
            m
            for m in bundle.get("matches", [])
            if m.get("away_abbr") == away_abbr and m.get("home_abbr") == home_abbr
        ]
        if not candidates:
            return None
        if date_str and len(candidates) > 1:
            clean_date = date_str[:10]
            exact = [c for c in candidates if str(c.get("commence_time") or "").startswith(clean_date)]
            if exact:
                return exact[0]
        return candidates[0]

    async def get_scores(self, days_from: int = 3) -> tuple[list[dict[str, Any]], str | None]:
        """The Odds API Scores ucundan son günlerin FINAL ve canlı NBA skorlarını çeker."""
        api_key = self._get_api_key()
        if not api_key:
            return [], "THE_ODDS_API_KEY tanımlı değil."

        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                resp = await client.get(
                    THE_ODDS_API_SCORES_URL,
                    params={
                        "apiKey": api_key,
                        "daysFrom": max(1, min(3, int(days_from))),
                    },
                )
                resp.raise_for_status()
                events = resp.json()

            rem_hdr = resp.headers.get("x-requests-remaining")
            used_hdr = resp.headers.get("x-requests-used")
            if rem_hdr is not None or used_hdr is not None:
                remaining = int(float(rem_hdr)) if rem_hdr is not None else None
                used = int(float(used_hdr)) if used_hdr is not None else None
                with self._connect() as conn:
                    conn.execute(
                        """
                        UPDATE odds_meta
                        SET requests_remaining = COALESCE(?, requests_remaining),
                            requests_used = COALESCE(?, requests_used)
                        WHERE id = 1
                        """,
                        (remaining, used),
                    )

            games: list[dict[str, Any]] = []
            for ev in events or []:
                home_team = str(ev.get("home_team") or "")
                away_team = str(ev.get("away_team") or "")
                home_abbr = normalize_team_to_abbr(home_team)
                away_abbr = normalize_team_to_abbr(away_team)
                commence_time = str(ev.get("commence_time") or "")

                ist_date = datetime.now(TSI_TZ).strftime("%Y-%m-%d")
                tipoff_tsi = "Bilinmiyor"
                if commence_time:
                    try:
                        dt_ist = datetime.fromisoformat(commence_time.replace("Z", "+00:00")).astimezone(TSI_TZ)
                        ist_date = dt_ist.strftime("%Y-%m-%d")
                        tipoff_tsi = dt_ist.strftime("%d.%m.%Y %H:%M TSİ")
                    except ValueError:
                        pass

                home_score: int | None = None
                away_score: int | None = None
                for sc in ev.get("scores") or []:
                    sc_abbr = normalize_team_to_abbr(str(sc.get("name") or ""))
                    raw_val = sc.get("score")
                    try:
                        val = int(float(str(raw_val))) if raw_val is not None else None
                    except (TypeError, ValueError):
                        val = None
                    if sc_abbr == home_abbr:
                        home_score = val
                    elif sc_abbr == away_abbr:
                        away_score = val

                completed = bool(ev.get("completed"))
                if completed:
                    state = "FINAL"
                    status_txt = "Final (The Odds API)"
                elif home_score is not None and away_score is not None:
                    state = "IN_PROGRESS"
                    status_txt = "Canlı (The Odds API)"
                else:
                    state = "SCHEDULED"
                    status_txt = "Planlandı (The Odds API)"

                games.append(
                    {
                        "game_id": str(ev.get("id") or f"{away_abbr}@{home_abbr}:{ist_date}"),
                        "espn_date": ist_date,
                        "match_date": ist_date,
                        "away_abbr": away_abbr,
                        "away_name": away_team or away_abbr,
                        "away_score": away_score,
                        "home_abbr": home_abbr,
                        "home_name": home_team or home_abbr,
                        "home_score": home_score,
                        "tipoff_utc_iso": commence_time,
                        "tipoff_tsi": tipoff_tsi,
                        "state": state,
                        "status": status_txt,
                        "completed": completed,
                    }
                )
            return games, None
        except Exception as exc:  # noqa: BLE001
            return [], f"The Odds API Scores isteği başarısız oldu: {exc}"
