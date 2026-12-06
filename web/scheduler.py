"""ESPN canlı/final skor takibi ve otomatik konsey + kupon sonuçlandırma motoru."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from src.nba_data import NBADataCollector
from src.tracker import PredictionTracker

TSI_TZ = timezone(timedelta(hours=3))


class AutoSettlementScheduler:
    """Belirli aralıklarla ESPN skorlarını kontrol edip bekleyen tahmin ve kuponları sonuçlandırır."""

    def __init__(
        self,
        tracker: PredictionTracker,
        collector: NBADataCollector,
        interval_seconds: int = 120,
        daily_coupon_callback: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.tracker = tracker
        self.collector = collector
        self.daily_coupon_callback = daily_coupon_callback
        self.enabled: bool = True
        self.interval_seconds: int = max(30, interval_seconds)
        self.is_checking: bool = False
        self.last_run_at: str | None = None
        self.last_summary: str = "Henüz kontrol yapılmadı."
        self.last_error: str | None = None
        self.total_runs_settled: int = 0
        self.total_legs_settled: int = 0
        self.recent_events: list[dict[str, str]] = []
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def _log_event(self, level: str, message: str) -> None:
        stamp = datetime.now(TSI_TZ).strftime("%H:%M:%S")
        self.recent_events.insert(0, {"time": stamp, "level": level, "message": message})
        if len(self.recent_events) > 30:
            self.recent_events = self.recent_events[:30]

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="auto-settlement-loop")
            self._log_event("info", f"Otomatik sonuçlandırma motoru başlatıldı ({self.interval_seconds} sn periyot).")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _check_daily_auto_coupon(self) -> None:
        if not self.daily_coupon_callback:
            return
        if self.tracker.get_setting("auto_coupon_enabled", "true").lower() != "true":
            return

        now_tsi = datetime.now(TSI_TZ)
        today_str = now_tsi.strftime("%Y-%m-%d")
        if self.tracker.get_setting("auto_coupon_last_date", "") == today_str:
            return

        target_hhmm = self.tracker.get_setting("auto_coupon_time", "19:00")
        if now_tsi.strftime("%H:%M") >= target_hhmm:
            self.tracker.set_setting("auto_coupon_last_date", today_str)
            self._log_event("info", f"Günlük otomatik kupon zamanlayıcısı tetiklendi ({target_hhmm} TSİ).")
            await self.daily_coupon_callback()

    async def _loop(self) -> None:
        # Sunucu açılışında kısa bir beklemeden sonra ilk kontrolü yap
        await asyncio.sleep(5)
        while True:
            try:
                if self.enabled:
                    await self.run_once(manual=False)
                await self._check_daily_auto_coupon()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                self._log_event("error", f"Zamanlayıcı döngü hatası: {exc}")
            await asyncio.sleep(self.interval_seconds)

    async def run_once(self, manual: bool = False) -> dict[str, Any]:
        """Bekleyen tüm konsey tahminlerini ve kupon bacaklarını ESPN üzerinden tek seferde kontrol eder."""
        if self._lock.locked():
            return {"status": "busy", "message": "Kontrol zaten devam ediyor.", **self.get_status()}

        async with self._lock:
            self.is_checking = True
            self.last_error = None
            runs_settled_now = 0
            legs_settled_now = 0
            live_updated_now = 0
            settled_coupon_ids: set[str] = set()

            try:
                pending_runs = self.tracker.get_pending_runs(include_mock=False)
                pending_legs = self.tracker.get_pending_coupon_legs()

                dates = sorted(
                    {r["match_date"] for r in pending_runs if r.get("match_date")}
                    | {l["match_date"] for l in pending_legs if l.get("match_date")}
                )

                if not dates:
                    self.last_run_at = datetime.now(TSI_TZ).strftime("%Y-%m-%d %H:%M:%S TSİ")
                    self.last_summary = "Bekleyen maç veya kupon bacağı yok."
                    if manual:
                        self._log_event("info", self.last_summary)
                    return {
                        "status": "ok",
                        "runs_settled": 0,
                        "legs_settled": 0,
                        "coupons_settled": 0,
                        "live_updated": 0,
                        **self.get_status(),
                    }

                # Son 48 saatteki tüm FINAL ve IN_PROGRESS maçları çek (ET ↔ TSİ gece farkını kapsar)
                recent_games, fetch_errors = await self.collector.fetch_recent_scores(hours_back=48)
                if fetch_errors:
                    self.last_error = "; ".join(fetch_errors)
                    self._log_event("warn", self.last_error)

                # Ayrıca 48 saatten eski bekleyen tarihler varsa onları da çek
                games_pool: list[dict[str, Any]] = list(recent_games)
                seen_gids = {str(g.get("game_id") or "") for g in games_pool}
                recent_dates = {str(g.get("match_date") or "") for g in games_pool} | {str(g.get("espn_date") or "") for g in games_pool}
                for d in dates:
                    if d not in recent_dates:
                        try:
                            for g in await self.collector.list_games(date_str=d):
                                gid = str(g.get("game_id") or "")
                                if gid and gid not in seen_gids:
                                    seen_gids.add(gid)
                                    games_pool.append(g)
                        except Exception as exc:  # noqa: BLE001
                            self.last_error = f"{d} ESPN verisi alınamadı: {exc}"
                            self._log_event("warn", self.last_error)

                # 1. Bekleyen konsey tahminlerini kapat
                for run in pending_runs:
                    match = next(
                        (
                            g
                            for g in games_pool
                            if g.get("game_id") == run["game_id"]
                            or (g.get("away_abbr") == run["away_team"] and g.get("home_abbr") == run["home_team"])
                        ),
                        None,
                    )
                    if match and match.get("completed") and match.get("away_score") is not None and match.get("home_score") is not None:
                        outcome = self.tracker.record_result(run["run_id"], int(match["away_score"]), int(match["home_score"]))
                        runs_settled_now += 1
                        self.total_runs_settled += 1
                        badge = "TUTTU" if outcome["is_correct"] else "YATTI"
                        self._log_event("success", f"Tahmin sonuçlandı: {outcome['matchup']} ({outcome['score']}) → {badge}")

                # 2. Bekleyen kupon bacaklarını güncelle veya kapat
                for leg in pending_legs:
                    match = next(
                        (
                            g
                            for g in games_pool
                            if (leg.get("game_id") and g.get("game_id") == leg["game_id"])
                            or (g.get("away_abbr") == leg["away_team"] and g.get("home_abbr") == leg["home_team"])
                        ),
                        None,
                    )
                    if not match:
                        continue

                    a_score = match.get("away_score")
                    h_score = match.get("home_score")
                    if match.get("completed") and a_score is not None and h_score is not None:
                        if str(leg.get("market_type") or "").upper() == "OZEL":
                            self.tracker.update_leg_live_score(leg["id"], f"Final: {leg['away_team']} {a_score} - {leg['home_team']} {h_score}")
                            self._log_event("warn", f"{leg['coupon_id']} özel bacağı tamamlandı; manuel onay bekliyor.")
                            continue
                        try:
                            res = self.tracker.settle_coupon_leg(leg["id"], away_score=int(a_score), home_score=int(h_score))
                            legs_settled_now += 1
                            self.total_legs_settled += 1
                            if res.get("coupon_status") in {"WON", "LOST", "VOID"} and res.get("coupon_id"):
                                settled_coupon_ids.add(str(res["coupon_id"]))
                            self._log_event(
                                "success",
                                f"Kupon bacağı güncellendi ({res['coupon_id']}): {leg['matchup']} → {res['leg_status']} (Kupon: {res['coupon_status']})",
                            )
                        except ValueError as exc:
                            self._log_event("warn", f"Kupon bacağı ({leg['id']}) değerlendirilemedi: {exc}")
                    elif a_score is not None and h_score is not None and (int(a_score) > 0 or int(h_score) > 0):
                        live_txt = f"CANLI: {leg['away_team']} {a_score} - {leg['home_team']} {h_score} ({match.get('status', 'Canlı')})"
                        self.tracker.update_leg_live_score(leg["id"], live_txt)
                        live_updated_now += 1

                coupons_settled_now = len(settled_coupon_ids)
                self.last_run_at = datetime.now(TSI_TZ).strftime("%Y-%m-%d %H:%M:%S TSİ")
                self.last_summary = (
                    f"{len(dates)} tarih tarandı: {runs_settled_now} tahmin, "
                    f"{legs_settled_now} kupon bacağı sonuçlandı, {live_updated_now} canlı skor güncellendi."
                )
                if manual or runs_settled_now > 0 or legs_settled_now > 0:
                    self._log_event("info", self.last_summary)

                return {
                    "status": "ok",
                    "runs_settled": runs_settled_now,
                    "legs_settled": legs_settled_now,
                    "coupons_settled": coupons_settled_now,
                    "live_updated": live_updated_now,
                    **self.get_status(),
                }
            finally:
                self.is_checking = False

    def configure(self, enabled: bool | None = None, interval_seconds: int | None = None) -> dict[str, Any]:
        if enabled is not None:
            self.enabled = bool(enabled)
            self._log_event("info", f"Otomatik sonuçlandırma {'aktif edildi' if self.enabled else 'duraklatıldı'}.")
        if interval_seconds is not None:
            self.interval_seconds = max(30, min(3600, int(interval_seconds)))
            self._log_event("info", f"Kontrol periyodu {self.interval_seconds} saniye olarak ayarlandı.")
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_seconds": self.interval_seconds,
            "is_checking": self.is_checking,
            "last_run_at": self.last_run_at,
            "last_summary": self.last_summary,
            "last_error": self.last_error,
            "total_runs_settled": self.total_runs_settled,
            "total_legs_settled": self.total_legs_settled,
            "recent_events": self.recent_events,
        }
