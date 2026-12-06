"""FastAPI Web Sunucusu, REST API ve arka plan konsey iş yöneticisi."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

load_dotenv(BASE_DIR / ".env", override=False)

from src.llm_client import OpenRouterClient, get_free_provider_keys
from src.nba_data import NBADataCollector
from src.odds_provider import OddsProvider
from src.orchestrator import CouncilOrchestrator
from src.reporter import MarkdownReporter
from src.schemas import load_council_config
from src.tracker import PredictionTracker, get_data_dir
from web.auth import (
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE_SECONDS,
    create_session_token,
    get_panel_password,
    is_auth_enabled,
    is_https_request,
    verify_cron_secret,
    verify_password,
    verify_session_token,
)
from web.scheduler import AutoSettlementScheduler

CONFIG_PATH = BASE_DIR / "config" / "agents.yaml"
PROMPTS_DIR = BASE_DIR / "prompts"
DATA_DIR = get_data_dir(BASE_DIR)
_raw_data_dir = os.getenv("DATA_DIR", "").strip()
OUTPUTS_DIR = (DATA_DIR / "outputs") if (_raw_data_dir and _raw_data_dir != "data") else (BASE_DIR / "outputs")
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "history.sqlite"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

TSI_TZ = timezone(timedelta(hours=3))

tracker = PredictionTracker(DB_PATH)

_PROVIDER_KEY_MAP: tuple[tuple[str, str, str], ...] = (
    ("openrouter_api_key", "OPENROUTER_API_KEY", "provider_key_openrouter"),
    ("gemini_api_key", "GEMINI_API_KEY", "provider_key_gemini"),
    ("groq_api_key", "GROQ_API_KEY", "provider_key_groq"),
)


def _hydrate_saved_provider_keys() -> None:
    """Ortam değişkeninde yoksa kalıcı SQLite ayarlarından kaydedilmiş sağlayıcı anahtarlarını yükler."""
    for _, env_name, db_key in _PROVIDER_KEY_MAP:
        current = os.getenv(env_name, "").strip()
        if not current or "BURAYA_API_ANAHTARINIZI_YAZIN" in current:
            saved = tracker.get_setting(db_key, "").strip()
            if saved:
                os.environ[env_name] = saved


_hydrate_saved_provider_keys()
odds_provider = OddsProvider(DB_PATH, env_path=BASE_DIR / ".env")
collector = NBADataCollector(odds_provider=odds_provider)
reporter = MarkdownReporter(OUTPUTS_DIR)
scheduler = AutoSettlementScheduler(tracker=tracker, collector=collector, interval_seconds=120)

analysis_jobs: dict[str, dict[str, Any]] = {}
daily_coupon_jobs: dict[str, dict[str, Any]] = {}
_pair_lock = asyncio.Lock()


def _has_openrouter_key() -> bool:
    load_dotenv(BASE_DIR / ".env", override=False)
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    return bool(key) and "BURAYA_API_ANAHTARINIZI_YAZIN" not in key


def _has_live_ai_key(profile: str | None = None) -> bool:
    load_dotenv(BASE_DIR / ".env", override=False)
    prof = (profile or tracker.get_setting("auto_coupon_profile", "free") or "free").strip().lower()
    providers = get_free_provider_keys()
    if prof == "free":
        return any(providers.values())
    return providers["openrouter"]


def _resolve_default_mock_llm(profile: str | None = None) -> bool:
    """Seçili profil için canlı API anahtarı tanımlıysa ve kullanıcı manuel açmadıysa gerçek AI modunda (False) başlar."""
    if not _has_live_ai_key(profile):
        return True
    explicit = tracker.get_setting("auto_coupon_mock_llm", "").strip().lower()
    return explicit == "true"


def _mask_secret(value: str) -> str:
    val = value.strip()
    if not val or "BURAYA_API_ANAHTARINIZI_YAZIN" in val:
        return "Tanımlı değil"
    if len(val) <= 10:
        return "*" * len(val)
    return f"{val[:6]}****{val[-4:]}"


def _upsert_env_var(env_path: Path, key: str, value: str) -> None:
    if not env_path.exists():
        example_path = env_path.parent / ".env.example"
        if example_path.exists():
            env_path.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            env_path.write_text("", encoding="utf-8")
    lines = env_path.read_text(encoding="utf-8").splitlines()
    updated = False
    new_lines: list[str] = []
    for line in lines:
        if line.startswith(f"{key}="):
            new_lines.append(f"{key}={value}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"{key}={value}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


@asynccontextmanager
async def lifespan(_: FastAPI):
    scheduler.start()
    asyncio.create_task(_startup_auto_ensure())
    try:
        yield
    finally:
        await scheduler.stop()


async def _startup_auto_ensure() -> None:
    if os.getenv("CRON_SECRET", "").strip():
        return
    await asyncio.sleep(1.0)
    try:
        await ensure_today_coupons(force=False)
    except Exception:  # noqa: BLE001
        pass


app = FastAPI(
    title="NBA Multi-Agent Council Dashboard",
    description="8 farklı yapay zeka modeliyle 3 turlu NBA analiz, kupon takip ve otomatik sonuçlandırma paneli.",
    version="1.0.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

_AUTH_EXEMPT_EXACT = {
    "/health",
    "/login",
    "/logout",
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/manifest.json",
}


@app.middleware("http")
async def panel_auth_middleware(request: Request, call_next):
    if not is_auth_enabled():
        return await call_next(request)

    path = request.url.path
    if path in _AUTH_EXEMPT_EXACT or path.startswith("/static/") or path.startswith("/api/cron/"):
        return await call_next(request)

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if verify_session_token(token, get_panel_password()):
        return await call_next(request)

    if path.startswith("/api/"):
        return JSONResponse({"detail": "Oturum gerekli. Lütfen giriş yapın."}, status_code=401)
    return RedirectResponse(url="/login", status_code=302)


# --- İstek Şemaları ---

class AnalyzeRequest(BaseModel):
    away_team: str = Field(..., min_length=2)
    home_team: str = Field(..., min_length=2)
    date: str | None = None
    profile: str = "budget"
    mock: bool = False


class SettleRunRequest(BaseModel):
    away_score: int = Field(..., ge=0)
    home_score: int = Field(..., ge=0)


class CouponLegInput(BaseModel):
    run_id: str | None = None
    game_id: str | None = None
    match_date: str | None = None
    matchup: str | None = None
    away_team: str
    home_team: str
    market_type: str = "MS"
    selection: str
    line_value: float | None = None
    pick_side: str = "HOME"
    odds: float = Field(..., gt=1.0)


class CreateCouponRequest(BaseModel):
    title: str = "NBA Günlük Kupon"
    stake: float = Field(..., gt=0)
    notes: str = ""
    legs: list[CouponLegInput] = Field(..., min_length=1)


class SettleLegRequest(BaseModel):
    away_score: int | None = None
    home_score: int | None = None
    manual_status: str | None = None


class SchedulerToggleRequest(BaseModel):
    enabled: bool | None = None
    interval_seconds: int | None = None


class OddsConfigRequest(BaseModel):
    cache_ttl_minutes: int = Field(..., ge=5, le=240)


class DailyCouponGenerateRequest(BaseModel):
    risk_mode: str = "safe"  # safe (2-3 maç) | standard (3-4 maç)
    profile: str = "budget"
    mock_llm: bool = False
    stake: float = Field(100.0, gt=0)


class UpdateLegOddsRequest(BaseModel):
    odds: float = Field(..., gt=1.0)
    line_value: float | None = None
    selection: str | None = None


class SettingsUpdateRequest(BaseModel):
    openrouter_api_key: str | None = None
    gemini_api_key: str | None = None
    groq_api_key: str | None = None
    odds_cache_ttl_minutes: int | None = Field(None, ge=5, le=240)
    starting_bankroll_tl: float | None = Field(None, gt=0)
    auto_coupon_enabled: bool | None = None
    auto_coupon_time: str | None = None
    auto_coupon_risk_mode: str | None = None
    auto_coupon_profile: str | None = None
    auto_coupon_mock_llm: bool | None = None


class RegenerateRequest(BaseModel):
    profile: str | None = None
    mock_llm: bool | None = None


# --- Arka Plan Analiz Çalıştırıcısı ---

async def _execute_analysis_job(job_id: str, req: AnalyzeRequest) -> None:
    job = analysis_jobs[job_id]
    started = time.perf_counter()

    def _update_stage(stage: str) -> None:
        job["stage"] = stage
        job["elapsed_seconds"] = round(time.perf_counter() - started, 1)

    llm_client: OpenRouterClient | None = None
    try:
        config = load_council_config(CONFIG_PATH).for_profile(req.profile)
        prof_norm = req.profile.strip().lower()
        resolved_timeout = 25 if prof_norm == "budget" else (35 if prof_norm == "free" else config.defaults.timeout_seconds)
        llm_client = OpenRouterClient(
            timeout_seconds=resolved_timeout,
            max_retries=config.defaults.max_retries,
            max_tokens=config.defaults.max_tokens,
            max_concurrency=config.defaults.max_concurrency,
            mock_mode=req.mock,
            free_only=(prof_norm == "free"),
        )

        _update_stage("ESPN üzerinden gerçek maç verileri ve sakatlık raporu toplanıyor...")
        match_context = await collector.fetch_match_context(
            team1=req.away_team,
            team2=req.home_team,
            date_str=req.date,
        )

        orchestrator = CouncilOrchestrator(
            config=config,
            llm_client=llm_client,
            prompts_dir=PROMPTS_DIR,
        )
        result = await orchestrator.run(
            match_context=match_context,
            on_progress=_update_stage,
            is_mock=req.mock,
        )

        report_path, _ = reporter.save_report(result)
        tracker.save_run(result, str(report_path))

        job["status"] = "completed"
        job["stage"] = "Konsey analizi tamamlandı ve rapor kaydedildi."
        job["elapsed_seconds"] = round(time.perf_counter() - started, 1)
        job["run_id"] = result.run_id
        job["report_path"] = str(report_path)
        job["result"] = result.model_dump()
    except Exception as exc:  # noqa: BLE001
        job["status"] = "failed"
        job["stage"] = "Analiz sırasında hata oluştu."
        job["error"] = str(exc)
        job["elapsed_seconds"] = round(time.perf_counter() - started, 1)
    finally:
        if llm_client is not None:
            await llm_client.aclose()


async def _execute_daily_pair_job(
    job_id: str,
    target_date: str,
    profile: str,
    mock_llm: bool,
    force: bool = False,
) -> None:
    job = daily_coupon_jobs[job_id]
    started = time.perf_counter()

    def _set_stage(stage: str, pct: int) -> None:
        job["stage"] = stage
        job["progress_pct"] = pct
        job["elapsed_seconds"] = round(time.perf_counter() - started, 1)

    llm_client: OpenRouterClient | None = None
    try:
        prof_norm = profile.strip().lower()
        is_free = prof_norm == "free"
        config = load_council_config(CONFIG_PATH).for_profile(prof_norm)
        resolved_timeout = 35 if is_free else (25 if prof_norm == "budget" else config.defaults.timeout_seconds)
        resolved_concurrency = 4 if is_free else max(int(config.defaults.max_concurrency), 24)
        llm_client = OpenRouterClient(
            timeout_seconds=resolved_timeout,
            max_retries=2 if is_free else config.defaults.max_retries,
            max_tokens=1200 if is_free else config.defaults.max_tokens,
            max_concurrency=resolved_concurrency,
            mock_mode=mock_llm,
            free_only=is_free,
        )

        _set_stage("Günün gerçek NBA bülteni ve oranları toplanıyor...", 8)
        upcoming, slate_errors = await collector.fetch_upcoming_games(hours_ahead=36)
        if not upcoming:
            err_detail = f" (Detay: {'; '.join(slate_errors)})" if slate_errors else ""
            raise ValueError(f"Önümüzdeki 36 saat içinde oynanacak gerçek NBA maçı bulunamadı.{err_detail}")

        total_games = len(upcoming)
        job["total_matches"] = total_games
        orchestrator = CouncilOrchestrator(config=config, llm_client=llm_client, prompts_dir=PROMPTS_DIR)

        if is_free:
            def _on_free_progress(stage_txt: str, pct_val: int, done_agents: int) -> None:
                job["completed_matches"] = min(total_games, int((pct_val / 90) * total_games))
                _set_stage(stage_txt, pct_val)

            safe_decision, std_decision, analyzed_digest = await orchestrator.run_free_slate_council(
                upcoming_games=upcoming,
                is_mock=mock_llm,
                on_progress=_on_free_progress,
            )
            job["completed_matches"] = total_games
            analyzed_count = total_games
        else:
            _set_stage(
                f"8 model en fazla 4 maçı paralel analiz ediyor (0/{total_games} tamamlandı)...",
                12,
            )

            async def _fetch_ctx(g: dict[str, Any]):
                return await collector.fetch_match_context(
                    team1=g["away_abbr"],
                    team2=g["home_abbr"],
                    date_str=g.get("espn_date") or g.get("match_date"),
                )

            def _on_match_complete(completed: int, total: int, mc, res) -> None:
                rep_path, _ = reporter.save_report(res)
                tracker.save_run(res, str(rep_path))
                job["completed_matches"] = completed
                pct = 12 + int((completed / max(1, total)) * 74)
                _set_stage(
                    f"8 model günün maçlarını paralel analiz ediyor ({completed}/{total} tamamlandı • Son: {mc.matchup_label})...",
                    pct,
                )

            def _on_match_error(completed: int, total: int, g: dict[str, Any], exc: Exception) -> None:
                job["completed_matches"] = completed
                pct = 12 + int((completed / max(1, total)) * 74)
                label = f"{g.get('away_abbr', '?')} @ {g.get('home_abbr', '?')}"
                _set_stage(
                    f"Paralel analiz sürüyor ({completed}/{total} • {label} atlandı: {exc})...",
                    pct,
                )

            analyzed_results = await orchestrator.run_batch(
                match_items=upcoming,
                context_fetcher=_fetch_ctx,
                max_parallel_matches=4,
                is_mock=mock_llm,
                on_match_complete=_on_match_complete,
                on_match_error=_on_match_error,
            )

            _set_stage("Başantrenör Güvenli (100 TL) ve Standart (50 TL) kuponları kesinleştiriyor...", 88)
            safe_decision, std_decision = await orchestrator.synthesize_daily_pair(analyzed_results)

            analyzed_digest = [
                {
                    "run_id": r.run_id,
                    "matchup": r.match_context.matchup_label,
                    "tipoff_tsi": r.match_context.tipoff_tsi,
                    "picked_winner": r.final_verdict.picked_winner,
                    "confidence_score": r.final_verdict.confidence_score,
                    "trap_game_risk": r.critique.trap_game_risk,
                    "executive_summary": r.final_verdict.executive_summary,
                    "contrarian_case": r.critique.contrarian_case,
                    "votes": [
                        {
                            "agent_name": rev.agent_name,
                            "model": rev.model,
                            "pick": rev.revised_winner,
                            "home_prob": rev.revised_home_win_probability,
                            "confidence": rev.revised_confidence,
                            "rationale": rev.updated_rationale,
                        }
                        for rev in r.round2_revisions
                    ],
                }
                for r in analyzed_results
            ]
            analyzed_count = len(analyzed_results)

        if force:
            tracker.delete_today_coupons(target_date)

        safe_coupon = tracker.create_coupon(
            title=safe_decision.title,
            stake=100.0,
            legs=[p.model_dump() for p in safe_decision.selected_picks],
            notes=f"{prof_norm.upper()} profili • {analyzed_count} maç analiz edildi",
            confidence_score=safe_decision.confidence_score,
            council_summary=safe_decision.council_summary,
            risk_mode="safe",
            details={"eliminated_matches": [e.model_dump() for e in safe_decision.eliminated_matches], "analyzed_matches": analyzed_digest},
            is_mock=mock_llm,
            coupon_type="GUVENLI",
            coupon_date=target_date,
        )
        std_coupon = tracker.create_coupon(
            title=std_decision.title,
            stake=50.0,
            legs=[p.model_dump() for p in std_decision.selected_picks],
            notes=f"{prof_norm.upper()} profili • {analyzed_count} maç analiz edildi",
            confidence_score=std_decision.confidence_score,
            council_summary=std_decision.council_summary,
            risk_mode="standard",
            details={"eliminated_matches": [e.model_dump() for e in std_decision.eliminated_matches], "analyzed_matches": analyzed_digest},
            is_mock=mock_llm,
            coupon_type="STANDART",
            coupon_date=target_date,
        )

        tracker.set_setting("auto_coupon_last_date", target_date)
        job["status"] = "completed"
        job["safe_coupon"] = safe_coupon
        job["standard_coupon"] = std_coupon
        job["coupon_id"] = safe_coupon["coupon_id"]
        job["coupon"] = safe_coupon
        _set_stage("Günün Güvenli (100 TL) ve Standart (50 TL) kuponları hazır.", 100)
    except Exception as exc:  # noqa: BLE001
        job["status"] = "failed"
        job["error"] = str(exc)
        _set_stage(f"Kupon hazırlanırken hata: {exc}", 100)
    finally:
        if llm_client is not None:
            await llm_client.aclose()


async def ensure_today_coupons(
    force: bool = False,
    profile: str | None = None,
    mock_llm: bool | None = None,
) -> dict[str, Any] | None:
    """Bugünün 2 kuponu henüz yoksa (veya force=True ise) tek iş olarak arka planda üretimi başlatır."""
    async with _pair_lock:
        today_str = datetime.now(TSI_TZ).strftime("%Y-%m-%d")
        running = next(
            (j for j in sorted(daily_coupon_jobs.values(), key=lambda x: x["created_at"], reverse=True) if j["status"] == "running"),
            None,
        )
        if running is not None:
            return running

        if not force and tracker.has_today_pair(today_str):
            return None

        resolved_profile = (profile or tracker.get_setting("auto_coupon_profile", "free") or "free").strip().lower()
        if mock_llm is None:
            resolved_mock = _resolve_default_mock_llm(resolved_profile)
        else:
            resolved_mock = bool(mock_llm)

        job_id = f"pair-{uuid.uuid4().hex[:8]}"
        job_obj = {
            "job_id": job_id,
            "status": "running",
            "target_date": today_str,
            "profile": resolved_profile,
            "mock_llm": resolved_mock,
            "stage": "8 model günün maçlarını tartışıp Güvenli ve Standart kuponları hazırlıyor...",
            "progress_pct": 4,
            "completed_matches": 0,
            "total_matches": 0,
            "elapsed_seconds": 0.0,
            "created_at": datetime.now(TSI_TZ).isoformat(),
            "safe_coupon": None,
            "standard_coupon": None,
            "coupon_id": None,
            "coupon": None,
            "error": None,
        }
        daily_coupon_jobs[job_id] = job_obj
        asyncio.create_task(_execute_daily_pair_job(job_id, today_str, resolved_profile, resolved_mock, force=force))
        return job_obj


async def _scheduled_daily_coupon_trigger() -> None:
    await ensure_today_coupons(force=False)


scheduler.daily_coupon_callback = _scheduled_daily_coupon_trigger


# --- Sağlık Kontrolü, PWA Kök Dosyaları ve Oturum Ekranı ---

@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/manifest.json")
async def pwa_manifest() -> FileResponse:
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/apple-touch-icon.png")
async def pwa_apple_touch_icon() -> FileResponse:
    return FileResponse(STATIC_DIR / "apple-touch-icon.png", media_type="image/png")


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if not is_auth_enabled() or verify_session_token(request.cookies.get(SESSION_COOKIE_NAME), get_panel_password()):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login")
async def login_submit(request: Request):
    if not is_auth_enabled():
        return RedirectResponse(url="/", status_code=303)

    expected = get_panel_password()
    content_type = request.headers.get("content-type", "").lower()
    raw_body = await request.body()
    is_json = "application/json" in content_type

    submitted = ""
    if is_json:
        try:
            payload = json.loads(raw_body.decode("utf-8") or "{}")
            submitted = str(payload.get("password") or "")
        except json.JSONDecodeError:
            submitted = ""
    else:
        parsed = parse_qs(raw_body.decode("utf-8", errors="ignore"))
        submitted = (parsed.get("password") or [""])[0]

    if not verify_password(submitted, expected):
        if is_json:
            return JSONResponse({"detail": "Hatalı şifre."}, status_code=401)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Hatalı şifre. Lütfen tekrar deneyin."},
            status_code=401,
        )

    token = create_session_token(expected)
    response = (
        JSONResponse({"status": "ok"})
        if is_json
        else RedirectResponse(url="/", status_code=303)
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )
    return response


@app.get("/logout")
@app.post("/logout")
async def logout() -> RedirectResponse:
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return response


# --- Harici Cron (Uykudan Uyandırma) Uç Noktaları ---

def _require_cron_secret(request: Request, secret: str | None) -> None:
    provided = request.headers.get("X-Cron-Secret") or request.headers.get("x-cron-secret") or secret
    if not verify_cron_secret(provided):
        raise HTTPException(status_code=401, detail="Geçersiz veya eksik CRON_SECRET.")


@app.post("/api/cron/daily-coupons")
@app.get("/api/cron/daily-coupons")
async def cron_daily_coupons(request: Request, secret: str | None = Query(None)) -> JSONResponse:
    _require_cron_secret(request, secret)
    today_str = datetime.now(TSI_TZ).strftime("%Y-%m-%d")
    if tracker.has_today_pair(today_str):
        return JSONResponse({"status": "already_exists", "date": today_str}, status_code=200)
    job = await ensure_today_coupons(force=False)
    return JSONResponse(
        {
            "status": "started",
            "date": today_str,
            "job_id": job["job_id"] if job else None,
        },
        status_code=202,
    )


@app.post("/api/cron/sync-scores")
@app.get("/api/cron/sync-scores")
async def cron_sync_scores(request: Request, secret: str | None = Query(None)) -> dict[str, Any]:
    _require_cron_secret(request, secret)
    sync_res = await scheduler.run_once(manual=True)
    bankroll = tracker.get_bankroll_summary()
    return {
        "status": sync_res.get("status", "ok"),
        "runs_settled": sync_res.get("runs_settled", 0),
        "legs_settled": sync_res.get("legs_settled", 0),
        "coupons_settled": sync_res.get("coupons_settled", 0),
        "live_updated": sync_res.get("live_updated", 0),
        "summary": sync_res.get("last_summary", ""),
        "bankroll": {
            "starting_bankroll_tl": bankroll["starting_bankroll_tl"],
            "current_bankroll_tl": bankroll["current_bankroll_tl"],
            "net_profit_tl": bankroll["net_profit_tl"],
            "total_staked_tl": bankroll["total_staked_tl"],
            "pending_stake_tl": bankroll["pending_stake_tl"],
            "pending_coupons": bankroll["pending_coupons"],
        },
    }


# --- HTML Sayfası ---

@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "index.html", {})


# --- REST API Uç Noktaları ---

@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    load_dotenv(BASE_DIR / ".env", override=False)
    providers = get_free_provider_keys()
    return {
        "status": "ok",
        "has_api_key": providers["openrouter"],
        "has_any_free_key": any(providers.values()),
        "free_providers": providers,
        "today_tsi": datetime.now(TSI_TZ).strftime("%Y-%m-%d"),
        "scheduler": scheduler.get_status(),
        "odds_status": odds_provider.get_status(),
    }


@app.get("/api/agents")
async def api_agents(profile: str = Query("free")) -> dict[str, Any]:
    try:
        cfg = load_council_config(CONFIG_PATH).for_profile(profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "profile": cfg.default_profile,
        "available_profiles": sorted(cfg.profiles.keys()),
        "agents": [a.model_dump() for a in cfg.agents],
    }


@app.get("/api/matches")
@app.get("/api/games")
async def api_matches(date: str | None = Query(None)) -> dict[str, Any]:
    target_date = date or datetime.now(TSI_TZ).strftime("%Y-%m-%d")
    errors: list[str] = []
    try:
        if date:
            games = await collector.list_games(date_str=target_date)
        else:
            games, errors = await collector.fetch_upcoming_games(hours_ahead=36)
        clean_games = [{k: v for k, v in g.items() if k != "_raw_event"} for g in games]
        return {
            "date": target_date,
            "games": clean_games,
            "errors": errors,
            "warning": "; ".join(errors) if errors else None,
            "odds_status": odds_provider.get_status(),
        }
    except Exception as exc:  # noqa: BLE001
        err_msg = f"ESPN bültenine ulaşılamadı: {exc}"
        return {
            "date": target_date,
            "games": [],
            "errors": [err_msg],
            "warning": err_msg,
            "odds_status": odds_provider.get_status(),
        }


@app.post("/api/daily-coupon/regenerate")
async def api_daily_coupon_regenerate(req: RegenerateRequest | None = None) -> dict[str, Any]:
    """Ayarlar sekmesindeki bakım butonu: bugünün 2 kuponunu tek seferde yeniden üretir."""
    prof = req.profile if req else None
    mock_llm = req.mock_llm if req else None
    if mock_llm is False and not _has_live_ai_key(prof):
        raise HTTPException(
            status_code=400,
            detail="Canlı AI tartışması için OPENROUTER_API_KEY (veya free profilinde GEMINI_API_KEY / GROQ_API_KEY) tanımlayın ya da Mock Mod'u açın.",
        )
    job = await ensure_today_coupons(force=True, profile=prof, mock_llm=mock_llm)
    return {"job_id": job["job_id"] if job else None, "status": "running"}


@app.get("/api/daily-coupon/job/{job_id}")
async def api_daily_coupon_job(job_id: str) -> dict[str, Any]:
    job = daily_coupon_jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Günlük kupon görevi bulunamadı.")
    return job


@app.get("/api/daily-coupon/today")
@app.get("/api/daily-coupon/latest")
async def api_daily_coupon_today() -> dict[str, Any]:
    today_str = datetime.now(TSI_TZ).strftime("%Y-%m-%d")
    active_job = await ensure_today_coupons(force=False)
    if active_job is None:
        active_job = next(
            (j for j in sorted(daily_coupon_jobs.values(), key=lambda x: x["created_at"], reverse=True) if j["status"] == "running"),
            None,
        )

    pair = tracker.get_today_coupons(today_str=today_str)
    upcoming_clean: list[dict[str, Any]] = []
    slate_errors: list[str] = []
    try:
        upcoming_raw, slate_errors = await collector.fetch_upcoming_games(hours_ahead=36)
        upcoming_clean = [{k: v for k, v in g.items() if k != "_raw_event"} for g in upcoming_raw]
    except Exception as exc:  # noqa: BLE001
        slate_errors = [f"ESPN bültenine ulaşılamadı: {exc}"]

    return {
        "today_date": today_str,
        "safe_coupon": pair["GUVENLI"],
        "standard_coupon": pair["STANDART"],
        "coupon": pair["GUVENLI"] or pair["STANDART"] or tracker.get_latest_coupon(),
        "active_job": active_job,
        "bankroll": tracker.get_bankroll_summary(today_str=today_str),
        "upcoming_count": len(upcoming_clean),
        "upcoming_games": upcoming_clean,
        "slate_errors": slate_errors,
    }


@app.get("/api/bankroll")
async def api_bankroll() -> dict[str, Any]:
    return tracker.get_bankroll_summary()


@app.patch("/api/coupons/legs/{leg_id}")
async def api_update_leg_odds(leg_id: int, req: UpdateLegOddsRequest) -> dict[str, Any]:
    try:
        coupon = tracker.update_coupon_leg_odds(
            leg_id=leg_id,
            odds=req.odds,
            line_value=req.line_value,
            selection=req.selection,
        )
        return {"coupon": coupon, "stats": tracker.get_coupon_stats(), "bankroll": tracker.get_bankroll_summary()}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/settings")
async def api_get_settings() -> dict[str, Any]:
    load_dotenv(BASE_DIR / ".env", override=False)
    _hydrate_saved_provider_keys()
    or_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    gem_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    providers = get_free_provider_keys()
    resolved_profile = (tracker.get_setting("auto_coupon_profile", "free") or "free").strip().lower()
    return {
        "has_openrouter_key": providers["openrouter"],
        "has_any_free_key": any(providers.values()),
        "free_providers": providers,
        "masked_openrouter_key": _mask_secret(or_key),
        "masked_gemini_key": _mask_secret(gem_key),
        "masked_groq_key": _mask_secret(groq_key),
        "panel_auth_enabled": is_auth_enabled(),
        "starting_bankroll_tl": float(tracker.get_setting("starting_bankroll_tl", "150.0") or "150.0"),
        "odds_status": odds_provider.get_status(),
        "scheduler": scheduler.get_status(),
        "auto_coupon": {
            "enabled": tracker.get_setting("auto_coupon_enabled", "true").lower() == "true",
            "time_tsi": tracker.get_setting("auto_coupon_time", "19:00"),
            "risk_mode": tracker.get_setting("auto_coupon_risk_mode", "safe"),
            "profile": resolved_profile,
            "mock_llm": _resolve_default_mock_llm(resolved_profile),
            "last_date": tracker.get_setting("auto_coupon_last_date", ""),
        },
    }


@app.post("/api/settings")
async def api_update_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
    for field_name, env_name, db_key in _PROVIDER_KEY_MAP:
        raw_val = getattr(req, field_name)
        if raw_val is not None:
            cleaned = raw_val.strip()
            if cleaned:
                os.environ[env_name] = cleaned
                tracker.set_setting(db_key, cleaned)
                try:
                    _upsert_env_var(BASE_DIR / ".env", env_name, cleaned)
                except OSError:
                    pass
                if req.auto_coupon_mock_llm is None:
                    tracker.set_setting("auto_coupon_mock_llm", "false")

    if req.odds_cache_ttl_minutes is not None:
        odds_provider.set_cache_ttl(req.odds_cache_ttl_minutes)
    if req.starting_bankroll_tl is not None:
        tracker.set_setting("starting_bankroll_tl", str(round(float(req.starting_bankroll_tl), 2)))

    if req.auto_coupon_enabled is not None:
        tracker.set_setting("auto_coupon_enabled", "true" if req.auto_coupon_enabled else "false")
    if req.auto_coupon_time is not None:
        tracker.set_setting("auto_coupon_time", req.auto_coupon_time.strip())
    if req.auto_coupon_risk_mode is not None:
        tracker.set_setting("auto_coupon_risk_mode", req.auto_coupon_risk_mode.strip())
    if req.auto_coupon_profile is not None:
        tracker.set_setting("auto_coupon_profile", req.auto_coupon_profile.strip())
    if req.auto_coupon_mock_llm is not None:
        tracker.set_setting("auto_coupon_mock_llm", "true" if req.auto_coupon_mock_llm else "false")

    return await api_get_settings()


@app.get("/api/odds/status")
async def api_odds_status() -> dict[str, Any]:
    return odds_provider.get_status()


@app.post("/api/odds/refresh")
async def api_odds_refresh() -> dict[str, Any]:
    res = await odds_provider.get_all_odds(force_refresh=True)
    return {
        "status": "ok" if not res.get("error") else "warning",
        **res,
        "odds_status": odds_provider.get_status(),
    }


@app.post("/api/odds/config")
async def api_odds_config(req: OddsConfigRequest) -> dict[str, Any]:
    return odds_provider.set_cache_ttl(req.cache_ttl_minutes)


@app.post("/api/analyze")
async def api_analyze(req: AnalyzeRequest) -> dict[str, Any]:
    # Hızlı doğrulama: API anahtarı yoksa ve mock değilse erken anlamlı hata dön
    if not req.mock:
        load_dotenv(BASE_DIR / ".env", override=False)
        key = os.getenv("OPENROUTER_API_KEY", "").strip()
        if not key or "BURAYA_API_ANAHTARINIZI_YAZIN" in key:
            raise HTTPException(
                status_code=400,
                detail="Canlı analiz için .env dosyasında geçerli OPENROUTER_API_KEY tanımlı olmalıdır (veya Mock Mod'u açın).",
            )
    try:
        load_council_config(CONFIG_PATH).for_profile(req.profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    job_id = f"job-{uuid.uuid4().hex[:8]}"
    analysis_jobs[job_id] = {
        "job_id": job_id,
        "status": "running",
        "matchup": f"{req.away_team.upper()} @ {req.home_team.upper()}",
        "profile": req.profile,
        "mock": req.mock,
        "stage": "Konsey görevi sıraya alındı...",
        "elapsed_seconds": 0.0,
        "created_at": datetime.now(TSI_TZ).isoformat(),
        "run_id": None,
        "report_path": None,
        "result": None,
        "error": None,
    }
    asyncio.create_task(_execute_analysis_job(job_id, req))
    return {"job_id": job_id, "status": "running"}


@app.get("/api/jobs")
async def api_jobs() -> dict[str, Any]:
    items = sorted(analysis_jobs.values(), key=lambda x: x["created_at"], reverse=True)[:15]
    compact = [{k: v for k, v in item.items() if k != "result"} for item in items]
    return {"jobs": compact}


@app.get("/api/jobs/{job_id}")
async def api_job_detail(job_id: str) -> dict[str, Any]:
    job = analysis_jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Analiz görevi bulunamadı.")
    return job


@app.get("/api/runs")
async def api_runs(
    include_mock: bool = Query(False),
    limit: int = Query(30, ge=1, le=200),
) -> dict[str, Any]:
    runs = tracker.get_recent_runs(limit=limit, include_mock=include_mock)
    summary = tracker.get_council_summary(include_mock=include_mock)
    return {"runs": runs, "summary": summary}


@app.get("/api/runs/{run_id}")
async def api_run_detail(run_id: str) -> dict[str, Any]:
    detail = tracker.get_run_detail(run_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Konsey kaydı bulunamadı.")
    return detail


@app.post("/api/runs/{run_id}/settle")
async def api_settle_run(run_id: str, req: SettleRunRequest) -> dict[str, Any]:
    try:
        outcome = tracker.record_result(run_id, away_score=req.away_score, home_score=req.home_score)
        return outcome
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/leaderboard")
async def api_leaderboard(include_mock: bool = Query(False)) -> dict[str, Any]:
    return {
        "summary": tracker.get_council_summary(include_mock=include_mock),
        "leaderboard": tracker.get_model_leaderboard(include_mock=include_mock),
    }


@app.get("/api/coupons")
async def api_list_coupons(status: str | None = Query(None)) -> dict[str, Any]:
    return {
        "coupons": tracker.list_coupons(status=status, limit=100),
        "stats": tracker.get_coupon_stats(),
        "bankroll": tracker.get_bankroll_summary(),
    }


@app.post("/api/coupons")
async def api_create_coupon(req: CreateCouponRequest) -> dict[str, Any]:
    try:
        coupon = tracker.create_coupon(
            title=req.title,
            stake=req.stake,
            legs=[leg.model_dump() for leg in req.legs],
            notes=req.notes,
        )
        return {"coupon": coupon, "stats": tracker.get_coupon_stats()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/coupons/legs/{leg_id}/settle")
async def api_settle_coupon_leg(leg_id: int, req: SettleLegRequest) -> dict[str, Any]:
    try:
        res = tracker.settle_coupon_leg(
            leg_id=leg_id,
            away_score=req.away_score,
            home_score=req.home_score,
            manual_status=req.manual_status,
        )
        return {"result": res, "stats": tracker.get_coupon_stats()}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/coupons/{coupon_id}")
async def api_delete_coupon(coupon_id: str) -> dict[str, Any]:
    deleted = tracker.delete_coupon(coupon_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Kupon bulunamadı.")
    return {"deleted": True, "coupon_id": coupon_id, "stats": tracker.get_coupon_stats()}


@app.get("/api/scheduler/status")
async def api_scheduler_status() -> dict[str, Any]:
    return scheduler.get_status()


@app.post("/api/scheduler/run-now")
async def api_scheduler_run_now() -> dict[str, Any]:
    return await scheduler.run_once(manual=True)


@app.post("/api/scheduler/toggle")
async def api_scheduler_toggle(req: SchedulerToggleRequest) -> dict[str, Any]:
    return scheduler.configure(enabled=req.enabled, interval_seconds=req.interval_seconds)
