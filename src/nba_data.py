"""Canlı NBA veri toplayıcı: ESPN public JSON API + The Odds API (ET ↔ TSİ saat uyumlu, sıfır sahte maç)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from src.odds_provider import OddsProvider, american_to_decimal, normalize_team_to_abbr
from src.schemas import InjuryEntry, MarketOdds, MatchContext, RecentGame, TeamInfo

ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
ESPN_SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
ESPN_TEAM_SCHEDULE_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/schedule"
ESPN_NEWS_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/news"
NBA_CDN_SCOREBOARD_URL = "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json"

ESPN_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.espn.com/",
    "Origin": "https://www.espn.com",
}

NBA_CDN_HEADERS = {
    "User-Agent": ESPN_BROWSER_HEADERS["User-Agent"],
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
}

ET_TZ = ZoneInfo("America/New_York")
IST_TZ = ZoneInfo("Europe/Istanbul")


def american_odds_to_prob(odds: int | float | None) -> float | None:
    """Amerikan bahis oranını ima edilen kazanma olasılığına (%) çevirir."""
    if odds is None:
        return None
    try:
        val = float(odds)
    except (TypeError, ValueError):
        return None
    if val == 0:
        return None
    if val < 0:
        return round((-val) / (-val + 100.0) * 100.0, 1)
    return round(100.0 / (val + 100.0) * 100.0, 1)


def _format_tipoff(utc_iso: str) -> tuple[str, str, str]:
    """UTC ISO zamanını (UTC string, TSİ string, TSİ tarih YYYY-AA-GG) üçlüsüne dönüştürür."""
    if not utc_iso:
        return "Bilinmiyor", "Bilinmiyor", datetime.now(IST_TZ).strftime("%Y-%m-%d")
    try:
        dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
        dt_ist = dt.astimezone(IST_TZ)
        return (
            dt.strftime("%Y-%m-%d %H:%M UTC"),
            dt_ist.strftime("%Y-%m-%d %H:%M TSİ"),
            dt_ist.strftime("%Y-%m-%d"),
        )
    except ValueError:
        return utc_iso, utc_iso, datetime.now(IST_TZ).strftime("%Y-%m-%d")


def _extract_record(competitor: dict[str, Any], rec_type: str) -> str:
    for rec in competitor.get("records", []) or []:
        rtype = str(rec.get("type", "")).lower()
        name = str(rec.get("name", "")).lower()
        if rec_type == "total" and (rtype == "total" or name in {"overall", "total"}):
            return str(rec.get("summary", "Bilinmiyor"))
        if rec_type == "home" and (rtype == "home" or name == "home"):
            return str(rec.get("summary", "Bilinmiyor"))
        if rec_type == "away" and (rtype == "road" or name in {"road", "away"}):
            return str(rec.get("summary", "Bilinmiyor"))
    return "Bilinmiyor"


def _parse_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(str(value).replace("+", "")))
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_espn_state(status_obj: dict[str, Any]) -> str:
    """ESPN status.type bilgisini SCHEDULED / IN_PROGRESS / FINAL olarak normalize eder."""
    if status_obj.get("completed", False):
        return "FINAL"
    state_raw = str(status_obj.get("state") or "").lower()
    if state_raw == "in":
        return "IN_PROGRESS"
    if state_raw == "post":
        return "FINAL"
    return "SCHEDULED"


def parse_espn_odds(competition: dict[str, Any]) -> MarketOdds:
    """ESPN competition.odds alanından piyasa oranlarını güvenli şekilde ayrıştırır."""
    odds_list = competition.get("odds") or []
    if not odds_list:
        return MarketOdds()
    primary = odds_list[0] or {}
    provider = str((primary.get("provider") or {}).get("name") or "ESPN Bet")
    details = str(primary.get("details") or "Veri yok")
    home_spread = _parse_float(primary.get("spread"))
    over_under = _parse_float(primary.get("overUnder"))

    home_ml = _parse_int(((primary.get("homeTeamOdds") or {}).get("moneyLine")))
    away_ml = _parse_int(((primary.get("awayTeamOdds") or {}).get("moneyLine")))

    if home_ml is None and isinstance(primary.get("moneyline"), dict):
        home_ml = _parse_int(((primary["moneyline"].get("home") or {}).get("close") or {}).get("odds"))
        away_ml = _parse_int(((primary["moneyline"].get("away") or {}).get("close") or {}).get("odds"))

    ms1_dec = american_to_decimal(home_ml)
    ms2_dec = american_to_decimal(away_ml)

    return MarketOdds(
        source="ESPN",
        provider=provider,
        spread_details=details,
        home_spread=home_spread,
        away_spread=round(-home_spread, 1) if home_spread is not None else None,
        over_under=over_under,
        home_moneyline=home_ml,
        away_moneyline=away_ml,
        ms1_decimal=ms1_dec,
        ms2_decimal=ms2_dec,
        home_implied_prob=american_odds_to_prob(home_ml),
        away_implied_prob=american_odds_to_prob(away_ml),
    )


def parse_espn_injuries(summary_json: dict[str, Any], home_abbr: str, away_abbr: str) -> tuple[list[InjuryEntry], list[InjuryEntry]]:
    """ESPN summary.injuries verisini ev ve deplasman listelerine ayırır."""
    home_injuries: list[InjuryEntry] = []
    away_injuries: list[InjuryEntry] = []
    home_norm = normalize_team_to_abbr(home_abbr)
    away_norm = normalize_team_to_abbr(away_abbr)

    for team_block in summary_json.get("injuries") or []:
        team_info = team_block.get("team") or {}
        abbr = normalize_team_to_abbr(str(team_info.get("abbreviation") or team_info.get("displayName") or ""))
        target_list = home_injuries if abbr == home_norm else away_injuries if abbr == away_norm else None
        if target_list is None:
            continue
        for item in team_block.get("injuries") or []:
            athlete = item.get("athlete") or {}
            pos = (athlete.get("position") or {}).get("abbreviation") or ""
            status = str(item.get("status") or "Bilinmiyor")
            short_comment = str(item.get("shortComment") or item.get("longComment") or "")
            player_name = str(athlete.get("displayName") or athlete.get("shortName") or "Bilinmeyen Oyuncu")
            target_list.append(
                InjuryEntry(
                    player=player_name,
                    position=str(pos),
                    status=status,
                    detail=short_comment[:180],
                )
            )
    return home_injuries, away_injuries


def parse_team_schedule(
    schedule_json: dict[str, Any],
    team_abbr: str,
    target_tipoff_utc: str,
) -> tuple[list[RecentGame], int | None, bool, float | None, float | None, str]:
    """Takım fikstüründen son maçları, dinlenme gününü, B2B durumunu ve skor ortalamalarını hesaplar."""
    events = schedule_json.get("events") or []
    completed: list[tuple[datetime, RecentGame]] = []
    target_norm = normalize_team_to_abbr(team_abbr)

    for ev in events:
        comp = (ev.get("competitions") or [{}])[0]
        status_type = ((comp.get("status") or {}).get("type") or {})
        if not status_type.get("completed", False):
            continue

        date_raw = str(ev.get("date") or "")
        try:
            ev_dt = datetime.fromisoformat(date_raw.replace("Z", "+00:00"))
        except ValueError:
            continue

        competitors = comp.get("competitors") or []
        my_comp = None
        opp_comp = None
        for c in competitors:
            c_raw = str((c.get("team") or {}).get("abbreviation") or (c.get("team") or {}).get("displayName") or "")
            if normalize_team_to_abbr(c_raw) == target_norm:
                my_comp = c
            else:
                opp_comp = c
        if not my_comp or not opp_comp:
            continue

        my_score = _parse_int((my_comp.get("score") or {}).get("value") if isinstance(my_comp.get("score"), dict) else my_comp.get("score"))
        opp_score = _parse_int((opp_comp.get("score") or {}).get("value") if isinstance(opp_comp.get("score"), dict) else opp_comp.get("score"))
        if my_score is None or opp_score is None:
            continue

        home_away = "Ev" if my_comp.get("homeAway") == "home" else "Deplasman"
        result = "G" if my_score > opp_score else "M"
        opp_abbr = normalize_team_to_abbr(str((opp_comp.get("team") or {}).get("abbreviation") or (opp_comp.get("team") or {}).get("displayName") or "RAK"))

        completed.append(
            (
                ev_dt,
                RecentGame(
                    date=ev_dt.astimezone(IST_TZ).strftime("%Y-%m-%d"),
                    opponent=opp_abbr,
                    home_or_away=home_away,  # type: ignore[arg-type]
                    result=result,  # type: ignore[arg-type]
                    team_score=my_score,
                    opponent_score=opp_score,
                ),
            )
        )

    completed.sort(key=lambda item: item[0])
    recent_games = [item[1] for item in completed[-5:]]

    avg_for: float | None = None
    avg_against: float | None = None
    if completed:
        all_for = [g.team_score for _, g in completed]
        all_against = [g.opponent_score for _, g in completed]
        avg_for = round(sum(all_for) / len(all_for), 1)
        avg_against = round(sum(all_against) / len(all_against), 1)

    streak_str = "Bilinmiyor"
    if completed:
        last_res = completed[-1][1].result
        count = 0
        for _, g in reversed(completed):
            if g.result == last_res:
                count += 1
            else:
                break
        streak_str = f"{count}{'G' if last_res == 'G' else 'M'}"

    rest_days: int | None = None
    is_b2b = False
    if completed and target_tipoff_utc:
        try:
            target_dt = datetime.fromisoformat(target_tipoff_utc.replace("Z", "+00:00"))
            prior = [dt for dt, _ in completed if dt < target_dt - timedelta(hours=6)]
            if prior:
                last_dt = prior[-1]
                day_diff = (target_dt.astimezone(ET_TZ).date() - last_dt.astimezone(ET_TZ).date()).days
                rest_days = max(0, day_diff - 1)
                is_b2b = day_diff <= 1
        except ValueError:
            pass

    return recent_games, rest_days, is_b2b, avg_for, avg_against, streak_str


class NBADataCollector:
    """ESPN public JSON API ve The Odds API üzerinden %100 gerçek NBA verisi toplar."""

    def __init__(self, timeout_seconds: float = 15.0, odds_provider: OddsProvider | None = None) -> None:
        from src.tracker import get_db_path

        self.timeout_seconds = timeout_seconds
        default_db = get_db_path(Path(__file__).resolve().parent.parent)
        self.odds_provider = odds_provider or OddsProvider(default_db)

    @staticmethod
    def _normalize_espn_date(date_str: str | None) -> str:
        if not date_str:
            return datetime.now(ET_TZ).strftime("%Y%m%d")
        return date_str.replace("-", "").strip()

    @staticmethod
    def _format_iso_date(date_str: str | None) -> str:
        if not date_str:
            return datetime.now(IST_TZ).strftime("%Y-%m-%d")
        clean = date_str.replace("-", "").strip()
        if len(clean) == 8:
            return f"{clean[:4]}-{clean[4:6]}-{clean[6:8]}"
        return date_str

    def _espn_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout_seconds,
            headers=ESPN_BROWSER_HEADERS,
            follow_redirects=True,
        )

    async def _load_odds_map(
        self, force_refresh: bool = False
    ) -> tuple[dict[tuple[str, str], dict[str, Any]], list[dict[str, Any]], str | None]:
        """The Odds API önbelleğinden (veya taze ise tek sorgudan) gerçek oranları yükler."""
        try:
            bundle = await self.odds_provider.get_all_odds(force_refresh=force_refresh)
            matches = bundle.get("matches", [])
            by_pair: dict[tuple[str, str], dict[str, Any]] = {}
            for item in matches:
                pair = (str(item.get("away_abbr") or "").upper(), str(item.get("home_abbr") or "").upper())
                if pair not in by_pair:
                    by_pair[pair] = item
            return by_pair, matches, bundle.get("error")
        except Exception as exc:  # noqa: BLE001
            return {}, [], str(exc)

    @staticmethod
    def _odds_matches_to_games(
        odds_matches: list[dict[str, Any]],
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        games: list[dict[str, Any]] = []
        for m in odds_matches:
            commence = str(m.get("commence_time") or "")
            _, tipoff_tsi, ist_date = _format_tipoff(commence)
            if commence and window_start is not None and window_end is not None:
                try:
                    dt_ist = datetime.fromisoformat(commence.replace("Z", "+00:00")).astimezone(IST_TZ)
                    if not (window_start <= dt_ist <= window_end):
                        continue
                except ValueError:
                    pass
            home_abbr = str(m.get("home_abbr") or "")
            away_abbr = str(m.get("away_abbr") or "")
            games.append(
                {
                    "game_id": str(m.get("event_id") or m.get("match_key") or ""),
                    "espn_date": ist_date,
                    "match_date": ist_date,
                    "away_abbr": away_abbr,
                    "away_name": str(m.get("away_team") or away_abbr),
                    "away_record": "-",
                    "away_score": None,
                    "home_abbr": home_abbr,
                    "home_name": str(m.get("home_team") or home_abbr),
                    "home_record": "-",
                    "home_score": None,
                    "tipoff_utc_iso": commence,
                    "tipoff_tsi": tipoff_tsi,
                    "spread": f"{home_abbr} {m['home_spread']:+.1f}" if m.get("home_spread") is not None else "-",
                    "over_under": m.get("over_under"),
                    "state": "SCHEDULED",
                    "status": "Planlandı (The Odds API)",
                    "completed": False,
                    "odds_decimal": m,
                }
            )
        return games

    async def _fetch_nba_cdn_games(
        self,
        odds_by_pair: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Resmi NBA CDN (todaysScoreboard_00.json) üzerinden günün maç ve skorlarını çeker."""
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                headers=NBA_CDN_HEADERS,
                follow_redirects=True,
            ) as client:
                resp = await client.get(NBA_CDN_SCOREBOARD_URL)
                resp.raise_for_status()
                payload = resp.json()

            sb = payload.get("scoreboard") or {}
            games: list[dict[str, Any]] = []
            for g in sb.get("games") or []:
                home_raw = g.get("homeTeam") or {}
                away_raw = g.get("awayTeam") or {}
                home_abbr = normalize_team_to_abbr(str(home_raw.get("teamTricode") or home_raw.get("teamName") or ""))
                away_abbr = normalize_team_to_abbr(str(away_raw.get("teamTricode") or away_raw.get("teamName") or ""))
                commence = str(g.get("gameTimeUTC") or "")
                _, tipoff_tsi, ist_date = _format_tipoff(commence)

                g_status = int(g.get("gameStatus") or 1)
                if g_status == 3:
                    state = "FINAL"
                elif g_status == 2:
                    state = "IN_PROGRESS"
                else:
                    state = "SCHEDULED"

                h_score = _parse_int(home_raw.get("score")) if g_status in (2, 3) else None
                a_score = _parse_int(away_raw.get("score")) if g_status in (2, 3) else None

                matched_odds = (odds_by_pair or {}).get((away_abbr, home_abbr)) or {}
                spread_str = (
                    f"{home_abbr} {matched_odds['home_spread']:+.1f}"
                    if matched_odds.get("home_spread") is not None
                    else "-"
                )
                games.append(
                    {
                        "game_id": str(g.get("gameId") or f"{away_abbr}@{home_abbr}:{ist_date}"),
                        "espn_date": str(sb.get("gameDate") or ist_date),
                        "match_date": ist_date,
                        "away_abbr": away_abbr,
                        "away_name": f"{away_raw.get('teamCity', '')} {away_raw.get('teamName', '')}".strip() or away_abbr,
                        "away_record": f"{away_raw.get('wins', 0)}-{away_raw.get('losses', 0)}" if "wins" in away_raw else "-",
                        "away_score": a_score,
                        "home_abbr": home_abbr,
                        "home_name": f"{home_raw.get('teamCity', '')} {home_raw.get('teamName', '')}".strip() or home_abbr,
                        "home_record": f"{home_raw.get('wins', 0)}-{home_raw.get('losses', 0)}" if "wins" in home_raw else "-",
                        "home_score": h_score,
                        "tipoff_utc_iso": commence,
                        "tipoff_tsi": tipoff_tsi,
                        "spread": spread_str,
                        "over_under": matched_odds.get("over_under"),
                        "state": state,
                        "status": str(g.get("gameStatusText") or "Planlandı"),
                        "completed": state == "FINAL",
                        "odds_decimal": matched_odds,
                    }
                )
            return games, None
        except Exception as exc:  # noqa: BLE001
            return [], f"NBA CDN skor/bülten hatası: {exc}"

    def _parse_espn_event(
        self,
        ev: dict[str, Any],
        espn_query_date_iso: str,
        odds_by_pair: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any] | None:
        comp = (ev.get("competitions") or [{}])[0]
        competitors = comp.get("competitors") or []
        home = next((c for c in competitors if c.get("homeAway") == "home"), None)
        away = next((c for c in competitors if c.get("homeAway") == "away"), None)
        if not home or not away:
            return None

        odds = parse_espn_odds(comp)
        raw_utc = str(ev.get("date") or "")
        _, tipoff_tsi, ist_date = _format_tipoff(raw_utc)
        status_obj = (comp.get("status") or {}).get("type") or {}
        state = _normalize_espn_state(status_obj)

        away_abbr = normalize_team_to_abbr(str((away.get("team") or {}).get("abbreviation") or (away.get("team") or {}).get("displayName") or ""))
        home_abbr = normalize_team_to_abbr(str((home.get("team") or {}).get("abbreviation") or (home.get("team") or {}).get("displayName") or ""))

        matched_odds = odds_by_pair.get((away_abbr, home_abbr))
        if matched_odds:
            odds_decimal = matched_odds
            spread_str = f"{home_abbr} {matched_odds['home_spread']:+.1f}" if matched_odds.get("home_spread") is not None else odds.spread_details
            ou_val = matched_odds.get("over_under") if matched_odds.get("over_under") is not None else odds.over_under
        else:
            spread_str = odds.spread_details
            ou_val = odds.over_under
            odds_decimal = {
                "source": odds.source,
                "ms1_decimal": odds.ms1_decimal,
                "ms2_decimal": odds.ms2_decimal,
                "home_spread": odds.home_spread,
                "home_spread_odds": None,
                "away_spread": odds.away_spread,
                "away_spread_odds": None,
                "over_under": odds.over_under,
                "over_odds": None,
                "under_odds": None,
                "movements": {},
                "line_movement": [],
            }

        return {
            "game_id": str(ev.get("id") or ""),
            "espn_date": espn_query_date_iso,
            "match_date": ist_date,
            "away_abbr": away_abbr,
            "away_name": str((away.get("team") or {}).get("displayName") or ""),
            "away_record": _extract_record(away, "total"),
            "away_score": _parse_int(away.get("score")),
            "home_abbr": home_abbr,
            "home_name": str((home.get("team") or {}).get("displayName") or ""),
            "home_record": _extract_record(home, "total"),
            "home_score": _parse_int(home.get("score")),
            "tipoff_utc_iso": raw_utc,
            "tipoff_tsi": tipoff_tsi,
            "spread": spread_str,
            "over_under": ou_val,
            "state": state,
            "status": str(status_obj.get("shortDetail") or status_obj.get("description") or "Planlandı"),
            "completed": state == "FINAL",
            "odds_decimal": odds_decimal,
            "_raw_event": ev,
        }

    async def list_games(self, date_str: str | None = None) -> list[dict[str, Any]]:
        """Belirtilen ET/TSİ tarihi için ESPN (hata halinde The Odds API + NBA CDN) NBA maç bültenini döndürür."""
        espn_date = self._normalize_espn_date(date_str)
        iso_date = self._format_iso_date(espn_date)
        odds_by_pair, odds_matches, _ = await self._load_odds_map(force_refresh=False)

        try:
            async with self._espn_client() as client:
                resp = await client.get(ESPN_SCOREBOARD_URL, params={"dates": espn_date})
                resp.raise_for_status()
                data = resp.json()

            games: list[dict[str, Any]] = []
            for ev in data.get("events") or []:
                parsed = self._parse_espn_event(ev, iso_date, odds_by_pair)
                if parsed is not None:
                    games.append(parsed)
            if games:
                return games
        except Exception:  # noqa: BLE001
            pass

        # Yedek 1: The Odds API Scores + Odds
        scores_games, _ = await self.odds_provider.get_scores(days_from=3)
        fallback_games = [
            g for g in scores_games
            if not date_str or g.get("match_date") == iso_date
        ]
        if not fallback_games:
            odds_games = self._odds_matches_to_games(odds_matches)
            fallback_games = [
                g for g in odds_games
                if not date_str or g.get("match_date") == iso_date
            ]

        # Yedek 2: Resmi NBA CDN
        if not fallback_games:
            cdn_games, _ = await self._fetch_nba_cdn_games(odds_by_pair)
            fallback_games = [
                g for g in cdn_games
                if not date_str or g.get("match_date") == iso_date or g.get("espn_date") == iso_date
            ]
        return fallback_games

    async def fetch_scoreboard_window(
        self,
        days_back: int = 1,
        days_forward: int = 1,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """ABD Doğu Saati (ET) merkezli [-days_back, +days_forward] gün penceresindeki ESPN maçlarını birleştirir."""
        anchor_et: date = datetime.now(ET_TZ).date()
        target_dates = [anchor_et + timedelta(days=offset) for offset in range(-days_back, days_forward + 1)]

        odds_by_pair, _, _ = await self._load_odds_map(force_refresh=False)
        seen_ids: set[str] = set()
        merged: list[dict[str, Any]] = []
        errors: list[str] = []

        async with self._espn_client() as client:
            for d_obj in target_dates:
                espn_d = d_obj.strftime("%Y%m%d")
                iso_d = d_obj.strftime("%Y-%m-%d")
                try:
                    resp = await client.get(ESPN_SCOREBOARD_URL, params={"dates": espn_d})
                    resp.raise_for_status()
                    payload = resp.json()
                    for ev in payload.get("events") or []:
                        parsed = self._parse_espn_event(ev, iso_d, odds_by_pair)
                        if not parsed or not parsed["game_id"]:
                            continue
                        if parsed["game_id"] in seen_ids:
                            continue
                        seen_ids.add(parsed["game_id"])
                        merged.append(parsed)
                except httpx.HTTPStatusError as exc:
                    errors.append(f"ESPN Scoreboard HTTP {exc.response.status_code} ({iso_d})")
                    if exc.response.status_code in (403, 429):
                        break
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"ESPN Scoreboard bağlantı hatası ({iso_d}): {exc}")

        merged.sort(key=lambda item: str(item.get("tipoff_utc_iso") or item.get("tipoff_tsi") or ""))
        return merged, errors

    async def fetch_upcoming_games(self, hours_ahead: int = 36) -> tuple[list[dict[str, Any]], list[str]]:
        """TSİ'ye göre yaklaşan 24-36 saat içindeki gerçek SCHEDULED + IN_PROGRESS NBA maçlarını döndürür."""
        all_games, espn_errors = await self.fetch_scoreboard_window(days_back=1, days_forward=1)
        now_ist = datetime.now(IST_TZ)
        window_start = now_ist - timedelta(hours=3)
        window_end = now_ist + timedelta(hours=hours_ahead)

        upcoming: list[dict[str, Any]] = []
        for g in all_games:
            state = g.get("state")
            if state == "FINAL":
                continue
            if state == "IN_PROGRESS":
                upcoming.append(g)
                continue
            utc_raw = str(g.get("tipoff_utc_iso") or "")
            if utc_raw:
                try:
                    dt_ist = datetime.fromisoformat(utc_raw.replace("Z", "+00:00")).astimezone(IST_TZ)
                    if window_start <= dt_ist <= window_end:
                        upcoming.append(g)
                except ValueError:
                    upcoming.append(g)
            else:
                upcoming.append(g)

        errors = list(espn_errors)
        # ESPN erişilemezse veya boş dönerse The Odds API gerçek bültenini ve NBA CDN'i yedek olarak kullan
        if not upcoming:
            odds_by_pair, odds_matches, odds_err = await self._load_odds_map(force_refresh=False)
            if not odds_matches and not odds_err:
                odds_by_pair, odds_matches, odds_err = await self._load_odds_map(force_refresh=True)

            upcoming = self._odds_matches_to_games(odds_matches, window_start=window_start, window_end=window_end)
            if odds_err and not upcoming:
                errors.append(odds_err)

            if not upcoming:
                cdn_games, cdn_err = await self._fetch_nba_cdn_games(odds_by_pair)
                for cg in cdn_games:
                    if cg.get("state") != "FINAL":
                        upcoming.append(cg)
                if cdn_err and not upcoming:
                    errors.append(cdn_err)

        upcoming.sort(key=lambda item: str(item.get("tipoff_utc_iso") or item.get("tipoff_tsi") or ""))
        if upcoming:
            errors = []
        return upcoming, errors

    async def fetch_recent_scores(self, hours_back: int = 48) -> tuple[list[dict[str, Any]], list[str]]:
        """Son 48 saat içinde FINAL olmuş veya halen IN_PROGRESS durumundaki gerçek NBA maçlarını döndürür."""
        all_games, espn_errors = await self.fetch_scoreboard_window(days_back=2, days_forward=1)
        now_ist = datetime.now(IST_TZ)
        cutoff = now_ist - timedelta(hours=hours_back)

        recent: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()

        def _append_recent(g: dict[str, Any]) -> None:
            key = (str(g.get("away_abbr") or ""), str(g.get("home_abbr") or ""), str(g.get("match_date") or ""))
            if key in seen_keys:
                return
            seen_keys.add(key)
            recent.append(g)

        for g in all_games:
            state = g.get("state")
            if state == "IN_PROGRESS":
                _append_recent(g)
                continue
            if state == "FINAL":
                utc_raw = str(g.get("tipoff_utc_iso") or "")
                if utc_raw:
                    try:
                        dt_ist = datetime.fromisoformat(utc_raw.replace("Z", "+00:00")).astimezone(IST_TZ)
                        if dt_ist >= cutoff:
                            _append_recent(g)
                        continue
                    except ValueError:
                        pass
                _append_recent(g)

        errors = list(espn_errors)
        if espn_errors or not recent:
            fallback_ok = False
            odds_scores, odds_err = await self.odds_provider.get_scores(days_from=3)
            if odds_err is None:
                fallback_ok = True
            else:
                errors.append(odds_err)

            for sg in odds_scores:
                if sg.get("state") not in {"FINAL", "IN_PROGRESS"}:
                    continue
                utc_raw = str(sg.get("tipoff_utc_iso") or "")
                if sg.get("state") == "FINAL" and utc_raw:
                    try:
                        dt_ist = datetime.fromisoformat(utc_raw.replace("Z", "+00:00")).astimezone(IST_TZ)
                        if dt_ist < cutoff:
                            continue
                    except ValueError:
                        pass
                _append_recent(sg)

            cdn_games, cdn_err = await self._fetch_nba_cdn_games()
            if cdn_err is None:
                fallback_ok = True
            elif not fallback_ok:
                errors.append(cdn_err)

            for cg in cdn_games:
                if cg.get("state") in {"FINAL", "IN_PROGRESS"}:
                    _append_recent(cg)

            if fallback_ok or recent:
                errors = []

        return recent, errors

    async def fetch_completed_scores(self, date_str: str) -> list[dict[str, Any]]:
        """Tamamlanmış NBA maçlarının nihai skorlarını döndürür."""
        games = await self.list_games(date_str=date_str)
        return [
            g
            for g in games
            if g.get("completed") and g.get("home_score") is not None and g.get("away_score") is not None
        ]

    @staticmethod
    def _matches_team(competitor: dict[str, Any], query: str) -> bool:
        q = query.strip().lower()
        q_norm = normalize_team_to_abbr(query)
        team = competitor.get("team") or {}
        team_abbr_raw = str(team.get("abbreviation") or "")
        team_disp_raw = str(team.get("displayName") or "")
        if q_norm and (q_norm == normalize_team_to_abbr(team_abbr_raw) or q_norm == normalize_team_to_abbr(team_disp_raw)):
            return True
        candidates = [
            team_abbr_raw.lower(),
            team_disp_raw.lower(),
            str(team.get("shortDisplayName") or "").lower(),
            str(team.get("name") or "").lower(),
            str(team.get("location") or "").lower(),
        ]
        return any(q == c or (len(q) >= 3 and q in c) for c in candidates if c)

    @staticmethod
    def _build_odds_model(
        base_odds: MarketOdds,
        api_odds: dict[str, Any] | None,
        home_abbr: str,
    ) -> MarketOdds:
        if not api_odds:
            return base_odds
        ms1_dec = api_odds.get("ms1_decimal") or base_odds.ms1_decimal
        ms2_dec = api_odds.get("ms2_decimal") or base_odds.ms2_decimal
        h_spread = api_odds.get("home_spread") if api_odds.get("home_spread") is not None else base_odds.home_spread
        a_spread = api_odds.get("away_spread") if api_odds.get("away_spread") is not None else base_odds.away_spread
        ou_val = api_odds.get("over_under") if api_odds.get("over_under") is not None else base_odds.over_under
        return base_odds.model_copy(
            update={
                "source": "The Odds API",
                "provider": f"The Odds API ({api_odds.get('bookmaker_count', 0)} büro ort.)",
                "bookmaker_count": int(api_odds.get("bookmaker_count") or 0),
                "spread_details": f"{home_abbr} {h_spread:+.1f}" if h_spread is not None else base_odds.spread_details,
                "home_spread": h_spread,
                "home_spread_odds": api_odds.get("home_spread_odds"),
                "away_spread": a_spread,
                "away_spread_odds": api_odds.get("away_spread_odds"),
                "over_under": ou_val,
                "over_odds": api_odds.get("over_odds"),
                "under_odds": api_odds.get("under_odds"),
                "ms1_decimal": ms1_dec,
                "ms2_decimal": ms2_dec,
                "home_implied_prob": round(100.0 / ms1_dec, 1) if ms1_dec and ms1_dec > 1.0 else base_odds.home_implied_prob,
                "away_implied_prob": round(100.0 / ms2_dec, 1) if ms2_dec and ms2_dec > 1.0 else base_odds.away_implied_prob,
                "opening_ms1_decimal": api_odds.get("opening_ms1_decimal"),
                "opening_ms2_decimal": api_odds.get("opening_ms2_decimal"),
                "opening_home_spread": api_odds.get("opening_home_spread"),
                "opening_over_under": api_odds.get("opening_over_under"),
                "line_movement": api_odds.get("line_movement") or [],
                "snapshot_updated_at": api_odds.get("snapshot_updated_at"),
            }
        )

    async def fetch_match_context(
        self,
        team1: str,
        team2: str | None = None,
        date_str: str | None = None,
    ) -> MatchContext:
        """Belirtilen gerçek NBA takımları için ESPN + The Odds API verilerini hata toleranslı şekilde toplar."""
        if team2 is None:
            for sep in ("@", " vs ", " VS ", "-"):
                if sep in team1:
                    parts = [p.strip() for p in team1.split(sep) if p.strip()]
                    if len(parts) == 2:
                        team1, team2 = parts[0], parts[1]
                        break

        warnings: list[str] = []
        anchor_date = (
            datetime.strptime(self._format_iso_date(date_str), "%Y-%m-%d").date()
            if date_str
            else datetime.now(ET_TZ).date()
        )
        candidate_dates = [anchor_date + timedelta(days=d) for d in (0, -1, 1)]

        matched_event: dict[str, Any] | None = None
        available_labels: list[str] = []

        async with self._espn_client() as client:
            for d_obj in candidate_dates:
                espn_d = d_obj.strftime("%Y%m%d")
                try:
                    sb_resp = await client.get(ESPN_SCOREBOARD_URL, params={"dates": espn_d})
                    sb_resp.raise_for_status()
                    events = sb_resp.json().get("events") or []
                except httpx.HTTPStatusError as exc:
                    warnings.append(f"ESPN Scoreboard ({d_obj.isoformat()}) alınamadı: {exc}")
                    if exc.response.status_code in (403, 429):
                        break
                    continue
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"ESPN Scoreboard ({d_obj.isoformat()}) alınamadı: {exc}")
                    continue

                for ev in events:
                    comp = (ev.get("competitions") or [{}])[0]
                    competitors = comp.get("competitors") or []
                    c_home = next((c for c in competitors if c.get("homeAway") == "home"), {})
                    c_away = next((c for c in competitors if c.get("homeAway") == "away"), {})
                    lbl = f"{normalize_team_to_abbr((c_away.get('team') or {}).get('abbreviation', '?'))} @ {normalize_team_to_abbr((c_home.get('team') or {}).get('abbreviation', '?'))}"
                    if lbl not in available_labels:
                        available_labels.append(lbl)

                    if team2:
                        if any(self._matches_team(c, team1) for c in competitors) and any(self._matches_team(c, team2) for c in competitors):
                            matched_event = ev
                            break
                    elif any(self._matches_team(c, team1) for c in competitors):
                        matched_event = ev
                        break
                if matched_event:
                    break

            # ESPN'de bulunamazsa The Odds API gerçek bülteninde ara
            if not matched_event:
                api_only = None
                if team2:
                    api_only = await self.odds_provider.find_match_odds(team1, team2, date_str=date_str, force_refresh=False)
                if api_only:
                    home_abbr = str(api_only["home_abbr"])
                    away_abbr = str(api_only["away_abbr"])
                    tipoff_utc, tipoff_tsi, ist_date = _format_tipoff(str(api_only.get("commence_time") or ""))
                    odds_model = self._build_odds_model(MarketOdds(), api_only, home_abbr)
                    warnings.append("ESPN eşleşmesi alınamadığı için gerçek The Odds API bülteninden oluşturuldu.")
                    return MatchContext(
                        game_id=str(api_only.get("event_id") or api_only.get("match_key")),
                        date_str=ist_date,
                        tipoff_utc=tipoff_utc,
                        tipoff_tsi=tipoff_tsi,
                        venue="Bilinmiyor",
                        status_detail="Planlandı (The Odds API Yedek)",
                        home_team=TeamInfo(id=home_abbr, abbreviation=home_abbr, name=str(api_only.get("home_team") or home_abbr)),
                        away_team=TeamInfo(id=away_abbr, abbreviation=away_abbr, name=str(api_only.get("away_team") or away_abbr)),
                        odds=odds_model,
                        data_warnings=warnings,
                    )

                raise ValueError(
                    f"'{team1}'" + (f" ve '{team2}'" if team2 else "")
                    + f" için gerçek maç eşleşmesi bulunamadı. Mevcut bülten: {', '.join(available_labels) or 'Maç yok'}"
                )

            comp = (matched_event.get("competitions") or [{}])[0]
            competitors = comp.get("competitors") or []
            home_comp = next(c for c in competitors if c.get("homeAway") == "home")
            away_comp = next(c for c in competitors if c.get("homeAway") == "away")

            home_team_raw = home_comp.get("team") or {}
            away_team_raw = away_comp.get("team") or {}
            home_id = str(home_team_raw.get("id") or "")
            away_id = str(away_team_raw.get("id") or "")
            home_abbr = normalize_team_to_abbr(str(home_team_raw.get("abbreviation") or home_team_raw.get("displayName") or ""))
            away_abbr = normalize_team_to_abbr(str(away_team_raw.get("abbreviation") or away_team_raw.get("displayName") or ""))

            game_id = str(matched_event.get("id") or "")
            raw_date = str(matched_event.get("date") or "")
            tipoff_utc, tipoff_tsi, ist_date = _format_tipoff(raw_date)
            venue = str((comp.get("venue") or {}).get("fullName") or "Bilinmiyor")
            status_detail = str(((comp.get("status") or {}).get("type") or {}).get("shortDetail") or "Planlandı")

            base_odds = parse_espn_odds(comp)
            try:
                api_odds = await self.odds_provider.find_match_odds(away_abbr, home_abbr, date_str=ist_date, force_refresh=False)
            except Exception as exc:  # noqa: BLE001
                api_odds = None
                warnings.append(f"The Odds API oran eşleştirmesi alınamadı (ESPN yedeği kullanılıyor): {exc}")

            odds = self._build_odds_model(base_odds, api_odds, home_abbr)
            if odds.home_spread is None and odds.over_under is None and odds.ms1_decimal is None:
                warnings.append("ESPN Scoreboard ve The Odds API üzerinden bahis oranları henüz açıklanmamış veya eksik.")

            home_injuries: list[InjuryEntry] = []
            away_injuries: list[InjuryEntry] = []
            h2h_list: list[str] = []

            try:
                sum_resp = await client.get(ESPN_SUMMARY_URL, params={"event": game_id})
                sum_resp.raise_for_status()
                sum_json = sum_resp.json()
                home_injuries, away_injuries = parse_espn_injuries(sum_json, home_abbr, away_abbr)

                for series in sum_json.get("seasonseries") or []:
                    for ev_s in series.get("events") or []:
                        s_comp = (ev_s.get("competitions") or [{}])[0]
                        if ((s_comp.get("status") or {}).get("type") or {}).get("completed"):
                            sc_parts = []
                            for sc in s_comp.get("competitors") or []:
                                sc_abbr = normalize_team_to_abbr(str((sc.get("team") or {}).get("abbreviation") or "?"))
                                sc_val = sc.get("score", "?")
                                sc_parts.append(f"{sc_abbr} {sc_val}")
                            h2h_list.append(" - ".join(sc_parts))
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"ESPN Summary (sakatlık/H2H) alınamadı: {exc}")

            home_recent: list[RecentGame] = []
            home_rest: int | None = None
            home_b2b = False
            home_ppg: float | None = None
            home_oppg: float | None = None
            home_streak = "Bilinmiyor"
            try:
                hs_resp = await client.get(ESPN_TEAM_SCHEDULE_URL.format(team_id=home_id))
                hs_resp.raise_for_status()
                home_recent, home_rest, home_b2b, home_ppg, home_oppg, home_streak = parse_team_schedule(
                    hs_resp.json(), home_abbr, raw_date
                )
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"{home_abbr} fikstür/form verisi alınamadı: {exc}")

            away_recent: list[RecentGame] = []
            away_rest: int | None = None
            away_b2b = False
            away_ppg: float | None = None
            away_oppg: float | None = None
            away_streak = "Bilinmiyor"
            try:
                as_resp = await client.get(ESPN_TEAM_SCHEDULE_URL.format(team_id=away_id))
                as_resp.raise_for_status()
                away_recent, away_rest, away_b2b, away_ppg, away_oppg, away_streak = parse_team_schedule(
                    as_resp.json(), away_abbr, raw_date
                )
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"{away_abbr} fikstür/form verisi alınamadı: {exc}")

            headlines: list[str] = []
            try:
                news_resp = await client.get(ESPN_NEWS_URL, params={"limit": 30})
                news_resp.raise_for_status()
                articles = news_resp.json().get("articles") or []
                keywords = {
                    home_abbr.lower(),
                    away_abbr.lower(),
                    str(home_team_raw.get("name") or "").lower(),
                    str(away_team_raw.get("name") or "").lower(),
                    str(home_team_raw.get("location") or "").lower(),
                    str(away_team_raw.get("location") or "").lower(),
                }
                keywords.discard("")
                for art in articles:
                    hl = str(art.get("headline") or "")
                    desc = str(art.get("description") or "")
                    blob = f"{hl} {desc}".lower()
                    if any(k in blob for k in keywords):
                        headlines.append(hl)
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"ESPN haber akışı alınamadı: {exc}")

        return MatchContext(
            game_id=game_id,
            date_str=ist_date,
            tipoff_utc=tipoff_utc,
            tipoff_tsi=tipoff_tsi,
            venue=venue,
            status_detail=status_detail,
            home_team=TeamInfo(
                id=home_id,
                abbreviation=home_abbr,
                name=str(home_team_raw.get("displayName") or home_abbr),
                record=_extract_record(home_comp, "total"),
                home_record=_extract_record(home_comp, "home"),
                away_record=_extract_record(home_comp, "away"),
                streak=home_streak,
                avg_points_for=home_ppg,
                avg_points_against=home_oppg,
                rest_days=home_rest,
                is_back_to_back=home_b2b,
                injuries=home_injuries,
                recent_games=home_recent,
            ),
            away_team=TeamInfo(
                id=away_id,
                abbreviation=away_abbr,
                name=str(away_team_raw.get("displayName") or away_abbr),
                record=_extract_record(away_comp, "total"),
                home_record=_extract_record(away_comp, "home"),
                away_record=_extract_record(away_comp, "away"),
                streak=away_streak,
                avg_points_for=away_ppg,
                avg_points_against=away_oppg,
                rest_days=away_rest,
                is_back_to_back=away_b2b,
                injuries=away_injuries,
                recent_games=away_recent,
            ),
            odds=odds,
            head_to_head=h2h_list,
            news_headlines=headlines[:6],
            data_warnings=warnings,
        )
