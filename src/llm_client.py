"""OpenRouter Async LLM istemcisi: yeniden deneme, fallback, JSON doğrulama ve maliyet takibi."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, TypeVar

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, RateLimitError
from pydantic import BaseModel, ValidationError

from src.schemas import (
    AgentChallenge,
    AgentConfig,
    AgentOpinion,
    CouncilResult,
    CritiqueReport,
    DailyCouponDecision,
    DailyCouponPick,
    EliminatedMatch,
    FinalVerdict,
    MatchContext,
    Revision,
    SlateAnalystReport,
    SlateCritiqueReport,
    SlateMatchPick,
    SlateMatchRisk,
    SlatePairVerdict,
    TokenUsage,
)

T = TypeVar("T", bound=BaseModel)

logger = logging.getLogger(__name__)

GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GROQ_OPENAI_BASE_URL = "https://api.groq.com/openai/v1"

DEFAULT_SAFETY_FALLBACKS: tuple[str, ...] = (
    "google/gemini-2.5-flash-lite",
    "openai/gpt-4.1-mini",
    "openrouter/auto",
)

FREE_OPENROUTER_SAFETY_FALLBACKS: tuple[str, ...] = (
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
    "google/gemma-4-26b-a4b-it:free",
    "openrouter/free",
)


def _clean_provider_key(val: str | None) -> str:
    raw = str(val or "").strip()
    if not raw or "BURAYA_API_ANAHTARINIZI_YAZIN" in raw:
        return ""
    return raw


def is_free_openrouter_model(model_id: str) -> bool:
    """Yalnızca OpenRouter'ın $0 maliyetli (:free veya openrouter/free) modellerine izin verir."""
    mid = str(model_id or "").strip()
    return mid == "openrouter/free" or mid.endswith(":free")


def get_free_provider_keys() -> dict[str, bool]:
    """Tanımlı ücretsiz sağlayıcı API anahtarlarının durumunu döndürür."""
    return {
        "openrouter": bool(_clean_provider_key(os.getenv("OPENROUTER_API_KEY"))),
        "gemini": bool(_clean_provider_key(os.getenv("GEMINI_API_KEY"))),
        "groq": bool(_clean_provider_key(os.getenv("GROQ_API_KEY"))),
    }

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", flags=re.DOTALL | re.IGNORECASE)


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    """Reasoning tag'leri veya markdown kod blokları içinden ilk geçerli JSON nesnesini çıkarır."""
    cleaned = _THINK_BLOCK_RE.sub("", raw_text).strip()

    fence_match = _CODE_FENCE_RE.search(cleaned)
    if fence_match:
        candidate = fence_match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Dengeli süslü parantez taraması ile ilk JSON nesnesini bul
    start = cleaned.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escape = False
        for idx in range(start, len(cleaned)):
            ch = cleaned[idx]
            if escape:
                escape = False
                continue
            if ch == "\\" and in_string:
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if not in_string:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        snippet = cleaned[start : idx + 1]
                        try:
                            parsed = json.loads(snippet)
                            if isinstance(parsed, dict):
                                return parsed
                        except json.JSONDecodeError:
                            break
        start = cleaned.find("{", start + 1)

    raise ValueError(f"Model yanıtından geçerli JSON çıkarılamadı. İlk 200 karakter: {cleaned[:200]}")


class OpenRouterClient:
    """8 farklı model için OpenRouter tabanlı asenkron yapılandırılmış çıktı istemcisi."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout_seconds: int | None = None,
        max_retries: int = 3,
        max_tokens: int = 2048,
        max_concurrency: int | None = None,
        mock_mode: bool = False,
        free_only: bool = False,
    ) -> None:
        self.mock_mode = mock_mode
        self.free_only = free_only
        self.timeout_seconds = (
            int(timeout_seconds)
            if timeout_seconds is not None
            else int(os.getenv("DEFAULT_TIMEOUT_SECONDS", "60"))
        )
        self.max_retries = int(os.getenv("MAX_RETRIES", str(max_retries)))
        self.max_tokens = max_tokens
        resolved_conc = (
            int(max_concurrency)
            if max_concurrency is not None
            else int(os.getenv("MAX_CONCURRENCY", "24"))
        )
        self.semaphore = asyncio.Semaphore(max(1, resolved_conc))

        or_key = _clean_provider_key(api_key) if api_key else _clean_provider_key(os.getenv("OPENROUTER_API_KEY"))
        gem_key = _clean_provider_key(os.getenv("GEMINI_API_KEY"))
        groq_key = _clean_provider_key(os.getenv("GROQ_API_KEY"))

        resolved_base = base_url or os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
        app_name = os.getenv("OPENROUTER_APP_NAME", "NBA Multi-Agent Council").strip()
        site_url = os.getenv("OPENROUTER_SITE_URL", "https://github.com/local/nba-council").strip()

        self._clients: dict[str, AsyncOpenAI] = {}
        if not self.mock_mode:
            if or_key:
                self._clients["openrouter"] = AsyncOpenAI(
                    api_key=or_key,
                    base_url=resolved_base,
                    timeout=float(self.timeout_seconds),
                    default_headers={
                        "HTTP-Referer": site_url,
                        "X-Title": app_name,
                    },
                )
            if gem_key:
                self._clients["gemini"] = AsyncOpenAI(
                    api_key=gem_key,
                    base_url=GEMINI_OPENAI_BASE_URL,
                    timeout=float(self.timeout_seconds),
                )
            if groq_key:
                self._clients["groq"] = AsyncOpenAI(
                    api_key=groq_key,
                    base_url=GROQ_OPENAI_BASE_URL,
                    timeout=float(self.timeout_seconds),
                )

            if self.free_only and not self._clients:
                raise RuntimeError(
                    "Ücretsiz (free) profil için OPENROUTER_API_KEY, GEMINI_API_KEY veya GROQ_API_KEY "
                    "anahtarlarından en az biri tanımlı olmalıdır."
                )
            if not self.free_only and "openrouter" not in self._clients:
                raise RuntimeError(
                    "OPENROUTER_API_KEY bulunamadı veya örnek değer olarak bırakılmış. "
                    "Canlı mod için .env dosyasına geçerli OpenRouter anahtarınızı ekleyin ya da --mock kullanın."
                )

        self._client: AsyncOpenAI | None = self._clients.get("openrouter")

    async def aclose(self) -> None:
        closed_ids: set[int] = set()
        for cl in list(self._clients.values()) + ([self._client] if self._client is not None else []):
            if cl is not None and id(cl) not in closed_ids:
                closed_ids.add(id(cl))
                await cl.close()

    @staticmethod
    def _build_model_chain(agent: AgentConfig) -> list[str]:
        """Birincil model + ajana özel fallback_models + emniyet zincirini tekilleştirilmiş sırayla üretir."""
        chain: list[str] = []
        candidates: list[str] = [agent.model]
        candidates.extend(agent.fallback_models or [])
        if agent.fallback_model:
            candidates.append(agent.fallback_model)
        candidates.extend(DEFAULT_SAFETY_FALLBACKS)
        for item in candidates:
            cleaned = str(item or "").strip()
            if cleaned and cleaned not in chain:
                chain.append(cleaned)
        return chain

    def _build_provider_chain(self, agent: AgentConfig) -> list[tuple[str, str]]:
        """Sağlayıcı + model çiftlerinden oluşan yedekli yönlendirme zincirini üretir."""
        if not self.free_only:
            return [("openrouter", m) for m in self._build_model_chain(agent)]

        has_or = "openrouter" in self._clients
        has_gem = "gemini" in self._clients
        has_groq = "groq" in self._clients

        chain: list[tuple[str, str]] = []

        def _add(provider: str, model_id: str) -> None:
            mid = str(model_id or "").strip()
            if not mid:
                return
            if provider == "openrouter":
                if not has_or or not is_free_openrouter_model(mid):
                    return
            elif provider == "gemini" and not has_gem:
                return
            elif provider == "groq" and not has_groq:
                return
            pair = (provider, mid)
            if pair not in chain:
                chain.append(pair)

        # Gemini ve/veya Groq tanımlıysa 8 ajanı ücretsiz sağlayıcılar arasında dengeli dağıt
        gemini_preferred = {
            "injury_scout": "gemini-2.5-flash",
            "tactics_expert": "gemini-2.5-flash-lite",
            "head_coach": "gemini-2.5-flash",
        }
        groq_preferred = {
            "stats_analyst": "llama-3.3-70b-versatile",
            "market_reader": "qwen/qwen3-32b",
            "devils_advocate": "llama-3.3-70b-versatile",
        }

        if has_gem and agent.id in gemini_preferred:
            _add("gemini", gemini_preferred[agent.id])
        if has_groq and agent.id in groq_preferred:
            _add("groq", groq_preferred[agent.id])

        # OpenRouter :free modelleri (yalnızca $0 maliyetli olanlar)
        for candidate in [agent.model, *(agent.fallback_models or []), agent.fallback_model, *FREE_OPENROUTER_SAFETY_FALLBACKS]:
            if candidate and is_free_openrouter_model(str(candidate)):
                _add("openrouter", str(candidate))

        # Ek ücretsiz sağlayıcı yedekleri
        if has_gem:
            _add("gemini", "gemini-2.5-flash-lite")
            _add("gemini", "gemini-2.5-flash")
        if has_groq:
            _add("groq", "llama-3.3-70b-versatile")
            _add("groq", "llama-3.1-8b-instant")

        if not chain and has_or:
            _add("openrouter", "openrouter/free")
        return chain

    async def complete_structured(
        self,
        agent: AgentConfig,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        mock_context: dict[str, Any] | None = None,
        max_tokens_override: int | None = None,
    ) -> tuple[T, TokenUsage]:
        """Belirtilen ajanı çağırır ve 402/404/429/503 hatalarında otomatik yedek modellere geçer."""
        if self.mock_mode:
            return self._generate_mock_response(agent, response_model, mock_context or {})

        chain = self._build_provider_chain(agent)
        last_error: Exception | None = None
        for idx, (provider, model_name) in enumerate(chain):
            has_fallback = idx < len(chain) - 1
            try:
                return await self._invoke_with_retries(
                    agent=agent,
                    provider=provider,
                    model_name=model_name,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    response_model=response_model,
                    has_fallback=has_fallback,
                    max_tokens_override=max_tokens_override,
                )
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if has_fallback:
                    nxt_prov, nxt_model = chain[idx + 1]
                    logger.warning(
                        "Ajan '%s' (%s/%s) hata verdi (%s). Yedeğe geçiliyor: %s/%s",
                        agent.id,
                        provider,
                        model_name,
                        exc,
                        nxt_prov,
                        nxt_model,
                    )

        raise RuntimeError(f"Ajan '{agent.id}' ({agent.name}) başarısız oldu: {last_error}") from last_error

    async def _invoke_with_retries(
        self,
        agent: AgentConfig,
        provider: str,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        has_fallback: bool = False,
        max_tokens_override: int | None = None,
    ) -> tuple[T, TokenUsage]:
        client = self._client if (provider == "openrouter" and self._client is not None) else self._clients.get(provider)
        assert client is not None
        use_json_mode = True
        repair_note = ""
        req_max_tokens = int(max_tokens_override or self.max_tokens)

        for attempt in range(1, self.max_retries + 1):
            start_ts = time.perf_counter()
            messages: list[dict[str, str]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt + repair_note},
            ]
            kwargs: dict[str, Any] = {
                "model": model_name,
                "messages": messages,
                "temperature": agent.temperature,
                "max_tokens": req_max_tokens,
            }
            if use_json_mode:
                kwargs["response_format"] = {"type": "json_object"}

            try:
                async with self.semaphore:
                    completion = await asyncio.wait_for(
                        client.chat.completions.create(**kwargs),
                        timeout=float(self.timeout_seconds),
                    )

                latency_ms = int((time.perf_counter() - start_ts) * 1000)
                content = completion.choices[0].message.content or ""
                display_model = model_name if provider == "openrouter" else f"{provider}/{model_name}"
                usage = self._build_usage(agent, display_model, completion.usage, latency_ms, force_zero_cost=self.free_only)

                payload = extract_json_payload(content)
                validated = response_model.model_validate(payload)
                return validated, usage

            except APIStatusError as exc:
                if exc.status_code == 400 and use_json_mode:
                    use_json_mode = False
                    continue
                # 402 (yetersiz bakiye) veya 404 (model yok) için beklemeden hemen sıradaki ücretsiz yedeğe geç
                if exc.status_code in (402, 404):
                    raise
                if exc.status_code in (429, 500, 502, 503, 504):
                    if has_fallback:
                        if self.free_only:
                            await asyncio.sleep(2.0)
                        raise
                    if attempt < self.max_retries:
                        await asyncio.sleep(min(2**attempt, 8))
                        continue
                raise
            except (APITimeoutError, asyncio.TimeoutError, TimeoutError, APIConnectionError, RateLimitError):
                if has_fallback:
                    if self.free_only:
                        await asyncio.sleep(2.0)
                    raise
                if attempt < self.max_retries:
                    await asyncio.sleep(min(2**attempt, 8))
                    continue
                raise
            except (ValueError, ValidationError) as exc:
                if attempt < self.max_retries:
                    repair_note = (
                        "\n\n[ONARIM UYARISI]: Önceki yanıtın JSON şemasına uymadı "
                        f"({str(exc)[:180]}). Lütfen SADECE geçerli ve şemaya tam uyumlu JSON döndür."
                    )
                    continue
                raise

        raise RuntimeError(f"Model '{provider}/{model_name}' için maksimum deneme sayısı aşıldı.")

    @staticmethod
    def _build_usage(
        agent: AgentConfig,
        model_name: str,
        raw_usage: Any,
        latency_ms: int,
        force_zero_cost: bool = False,
    ) -> TokenUsage:
        prompt_tokens = int(getattr(raw_usage, "prompt_tokens", 0) or 0) if raw_usage else 0
        completion_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0) if raw_usage else 0
        total_tokens = int(getattr(raw_usage, "total_tokens", prompt_tokens + completion_tokens) or 0)

        if force_zero_cost:
            cost_usd = 0.0
        else:
            explicit_cost: float | None = None
            if raw_usage is not None:
                raw_dict = raw_usage.model_dump() if hasattr(raw_usage, "model_dump") else {}
                if isinstance(raw_dict, dict) and raw_dict.get("cost") is not None:
                    try:
                        explicit_cost = float(raw_dict["cost"])
                    except (TypeError, ValueError):
                        explicit_cost = None

            if explicit_cost is None:
                estimated = (prompt_tokens / 1_000_000) * agent.input_cost_per_1m + (
                    completion_tokens / 1_000_000
                ) * agent.output_cost_per_1m
                cost_usd = round(estimated, 6)
            else:
                cost_usd = round(explicit_cost, 6)

        return TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            model_used=model_name,
        )

    @staticmethod
    def _generate_mock_response(
        agent: AgentConfig,
        response_model: type[T],
        mock_context: dict[str, Any],
    ) -> tuple[T, TokenUsage]:
        """--mock modunda gerçekçi, maç bağlamına duyarlı Türkçe konsey çıktıları üretir."""
        mc: MatchContext | None = mock_context.get("match_context")
        home = mc.home_team.abbreviation if mc else "BOS"
        away = mc.away_team.abbreviation if mc else "LAL"
        home_ppg = mc.home_team.avg_points_for or 116.0 if mc else 116.0
        away_ppg = mc.away_team.avg_points_for or 112.0 if mc else 112.0
        base_total = round(home_ppg + away_ppg - 2.0, 1)

        usage = TokenUsage(
            prompt_tokens=850,
            completion_tokens=340,
            total_tokens=1190,
            cost_usd=0.0,
            latency_ms=45,
            model_used=f"{agent.model} (mock)",
        )

        if response_model is AgentOpinion:
            profiles: dict[str, dict[str, Any]] = {
                "injury_scout": {
                    "winner": home,
                    "prob": 62.0,
                    "conf": 8,
                    "h_pts": int(round(home_ppg)),
                    "a_pts": int(round(away_ppg - 3)),
                    "spread": f"{home} -4.5",
                    "total": f"{base_total - 1.5} Alt",
                    "args": [
                        f"{away} cephesindeki rotasyon eksikleri savunma geçişlerini zayıflatıyor.",
                        f"{home} evinde tam kadroya yakın rotasyonla 2. beş üstünlüğü kuruyor.",
                    ],
                    "flags": [f"{away} yıldız oyuncusunun maç saati (GTD) durumu takip edilmeli."],
                    "summary": f"Kadro sağlığı ve kenar derinliği açısından {home} belirgin biçimde önde.",
                },
                "stats_analyst": {
                    "winner": home,
                    "prob": 59.5,
                    "conf": 7,
                    "h_pts": int(round(home_ppg + 1)),
                    "a_pts": int(round(away_ppg - 2)),
                    "spread": f"{home} -4.5",
                    "total": f"{base_total} Üst",
                    "args": [
                        f"{home} sezon genelinde daha yüksek net sayı farkı ve iç saha verimliliği üretiyor.",
                        f"Son 5 maçta {home} savunması boyalı alan yüzdesini aşağı çekti.",
                    ],
                    "flags": ["Deplasman ekibinin son maçlardaki üçlük yüzdesi ortalamanın üzerinde dalgalanıyor."],
                    "summary": f"İstatistiksel projeksiyon {home} lehine yaklaşık 5-6 sayılık net fark öngörüyor.",
                },
                "tactics_expert": {
                    "winner": away,
                    "prob": 47.0,
                    "conf": 6,
                    "h_pts": int(round(home_ppg - 4)),
                    "a_pts": int(round(away_ppg + 2)),
                    "spread": f"{away} +5.5",
                    "total": f"{base_total - 2.5} Alt",
                    "args": [
                        f"{away} ikili oyun ve boyalı alan zorlamalarıyla {home} savunmasını faul problemine sokabilir.",
                        "Yarı saha temposunun düşmesi deplasman takımının eşleşme planına hizmet eder.",
                    ],
                    "flags": [f"{away} kenar şutörleri ritim bulamazsa hücum tıkanabilir."],
                    "summary": f"Taktik eşleşmelerde {away} boyalı alan baskısıyla sürpriz yapabilecek silahlara sahip.",
                },
                "schedule_fatigue": {
                    "winner": home,
                    "prob": 64.0,
                    "conf": 8,
                    "h_pts": int(round(home_ppg)),
                    "a_pts": int(round(away_ppg - 4)),
                    "spread": f"{home} -5.5",
                    "total": f"{base_total - 3.5} Alt",
                    "args": [
                        f"{home} dinlenme avantajına sahipken {away} yoğun fikstür ve seyahat yüküyle geliyor.",
                        "Son periyotta taze bacak avantajı ev sahibi savunma sertliğini artıracaktır.",
                    ],
                    "flags": ["Ev sahibinin bir sonraki güçlü rakip öncesi rehavet (lookahead) ihtimali sınırlı da olsa mevcut."],
                    "summary": f"Dinlenme günü farkı ve fikstür ritmi {home} tarafında güçlü bir avantaj yaratıyor.",
                },
                "market_reader": {
                    "winner": home,
                    "prob": 60.0,
                    "conf": 7,
                    "h_pts": int(round(home_ppg)),
                    "a_pts": int(round(away_ppg - 2)),
                    "spread": f"{home} -4.5",
                    "total": f"{base_total - 0.5} Alt",
                    "args": [
                        f"Piyasa baremleri {home} galibiyetini ~%60 seviyesinde fiyatlıyor ve temel verilerle uyumlu.",
                        "Toplam sayı baremi mevcut tempo projeksiyonuna göre hafif yüksek açılmış görünüyor.",
                    ],
                    "flags": ["Maç saatine doğru sakatlık haberi gelirse çizgi hızlı kayabilir."],
                    "summary": f"Oran yapısı {home} galibiyetini doğruluyor; handikap yerine taraf/alt tarafı daha güvenli.",
                },
                "momentum_news": {
                    "winner": home,
                    "prob": 56.5,
                    "conf": 6,
                    "h_pts": int(round(home_ppg + 1)),
                    "a_pts": int(round(away_ppg - 1)),
                    "spread": f"{home} -3.5",
                    "total": f"{base_total + 1.5} Üst",
                    "args": [
                        f"{home} iç saha taraftar desteği ve galibiyet serisi ivmesiyle maça yüksek moralle çıkıyor.",
                        f"{away} son deplasmanlarda skor üretse de kritik anlarda top kaybı yaşıyor.",
                    ],
                    "flags": ["Rekabet geçmişi yüksek olduğu için maç beklenenden daha sert ve yakın geçebilir."],
                    "summary": f"Moral ve saha içi enerji dengesi az farkla {home} lehine görünüyor.",
                },
            }
            prof = profiles.get(agent.id, profiles["stats_analyst"])
            model_obj = AgentOpinion(
                agent_id=agent.id,
                agent_name=agent.name,
                model=agent.model,
                picked_winner=prof["winner"],
                home_win_probability=prof["prob"],
                confidence=prof["conf"],
                projected_home_score=prof["h_pts"],
                projected_away_score=prof["a_pts"],
                spread_lean=prof["spread"],
                total_lean=prof["total"],
                key_arguments=prof["args"],
                risk_flags=prof["flags"],
                summary=prof["summary"],
                usage=usage,
            )
            return model_obj, usage  # type: ignore[return-value]

        if response_model is CritiqueReport:
            opinions: list[AgentOpinion] = mock_context.get("round1_opinions", [])
            challenges = [
                AgentChallenge(
                    target_agent_id=op.agent_id,
                    flaw_identified=(
                        f"{op.agent_name} görüşü {op.picked_winner} lehine fazla pürüzsüz bir senaryo varsayıyor."
                    ),
                    counter_question=(
                        f"Eğer {away} ilk çeyrekte dış şut ritmi yakalayıp {home} savunmasını açarsa "
                        f"öngördüğün %{op.home_win_probability:.0f} ev sahibi olasılığını nasıl savunursun?"
                    ),
                )
                for op in opinions
            ]
            critique = CritiqueReport(
                agent_id=agent.id,
                model=agent.model,
                consensus_summary=f"Tur 1'de konseyin büyük bölümü {home} tarafında toplandı; yalnızca taktik eksende {away} şansı vurgulandı.",
                groupthink_detected=True,
                trap_game_risk=46,
                blind_spots=[
                    f"{away} takımının boyalı alan faul aldırma potansiyeli ve yavaş tempoda maçı kilitleme şansı hafife alınıyor.",
                    "Yüksek handikap beklentisi, 4. çeyrekte erken rotasyon (garbage time) riskini artırıyor.",
                ],
                agent_challenges=challenges,
                contrarian_case=(
                    f"{away} ilk yarıda ribaundları dengeler ve {home} takımının dış şut yüzdesi %33'ün altında kalırsa "
                    "deplasman ekibi son 2 dakikaya kafa kafaya girip sürpriz galibiyet çıkarabilir."
                ),
                recommended_caution="Agresif handikap yerine güvenli Maç Sonucu (MS) veya alternatif düşük handikap tercih edilmeli.",
                usage=usage,
            )
            return critique, usage  # type: ignore[return-value]

        if response_model is Revision:
            orig: AgentOpinion | None = mock_context.get("original_opinion")
            orig_winner = orig.picked_winner if orig else home
            orig_prob = orig.home_win_probability if orig else 58.0
            orig_conf = orig.confidence if orig else 7
            # Eleştiri sonrası ihtiyatlı küçük kalibrasyon
            rev_prob = round(max(40.0, min(75.0, orig_prob - 1.5)), 1)
            rev_conf = max(5, orig_conf - (1 if orig_conf >= 8 else 0))
            rev = Revision(
                agent_id=agent.id,
                agent_name=agent.name,
                model=agent.model,
                changed_pick=False,
                original_winner=orig_winner,
                revised_winner=orig_winner,
                revised_home_win_probability=rev_prob,
                revised_confidence=rev_conf,
                revised_spread_lean=orig.spread_lean if orig else f"{home} -4.5",
                revised_total_lean=orig.total_lean if orig else f"{base_total - 1.5} Alt",
                response_to_critic=(
                    f"Şeytanın Avukatının {away} direnci uyarısı haklı; bu nedenle kazanma olasılığımı "
                    f"bir miktar aşağı çektim ancak temel eşleşme üstünlüğü hala {orig_winner} tarafında."
                ),
                updated_rationale=f"Eleştiri sonrası risk payı düşülerek {orig_winner} tercihi daha temkinli güven puanıyla korundu.",
                usage=usage,
            )
            return rev, usage  # type: ignore[return-value]

        if response_model is FinalVerdict:
            weighted_prob = float(mock_context.get("weighted_consensus_home_prob", 58.5))
            # Gerçek piyasa oranları varsa olasılık ve güven skorunu maçın gerçek dengesine göre kalibre et
            if mc and mc.odds.home_implied_prob is not None:
                weighted_prob = round(0.55 * weighted_prob + 0.45 * float(mc.odds.home_implied_prob), 1)
            picked = home if weighted_prob >= 50.0 else away
            away_prob = round(100.0 - weighted_prob, 1)
            edge = abs(weighted_prob - 50.0)
            conf_score = int(min(92, max(58, round(58 + edge * 1.1))))
            tier = "ÇOK YÜKSEK" if conf_score >= 82 else "YÜKSEK" if conf_score >= 70 else "ORTA"
            verdict = FinalVerdict(
                game_id=mc.game_id if mc else "mock-game",
                matchup=mc.matchup_label if mc else f"{away} @ {home}",
                picked_winner=picked,
                home_win_probability=weighted_prob,
                away_win_probability=away_prob,
                confidence_score=conf_score,
                confidence_tier=tier,
                projected_score=f"{home} {int(round(home_ppg))} - {away} {int(round(away_ppg - 3))}",
                best_bet_type="Maç Sonucu (MS)",
                best_bet_pick=f"{picked} Kazanır",
                spread_verdict=f"{mc.odds.spread_details if mc else f'{home} -3.5'}",
                total_verdict=f"{mc.odds.over_under if (mc and mc.odds.over_under) else base_total - 0.5} Alt/Üst dengesi",
                weighted_consensus_home_prob=weighted_prob,
                decisive_factors=[
                    f"{home} iç saha performansı, dinlenme avantajı ve kadro derinliği.",
                    "Tur 2 revizyonlarında analistlerin büyük çoğunluğunun aynı tarafta birleşmesi.",
                    "Piyasa Avrupa ondalık oranlarının konsey öngörüsüyle uyumlu olması.",
                ],
                dissenting_opinions=[
                    f"Taktik & Eşleşme Uzmanı ({away}), eşleşme temposunun maçı yakın tutabileceğini savundu."
                ],
                risk_warnings=[
                    "Maç öncesi son sakatlık raporu (GTD listesi) takip edilmelidir.",
                ],
                executive_summary=(
                    f"Üç turlu konsey tartışması sonucunda {picked} kadro sağlığı, istatistiksel verimlilik ve "
                    f"piyasa sinyalleri açısından öne çıktı. Şeytanın Avukatının risk uyarısı sonrası olasılık "
                    f"kalibre edildi ve ağırlıklı uzlaşı {picked} lehine (%{max(weighted_prob, away_prob):.1f}) şekillendi."
                ),
                model=agent.model,
                usage=usage,
            )
            return verdict, usage  # type: ignore[return-value]

        if response_model is DailyCouponDecision:
            results: list[CouncilResult] = mock_context.get("results", [])
            risk_mode: str = str(mock_context.get("risk_mode", "safe"))
            target_count = 2 if risk_mode == "safe" else 4
            if len(results) >= 3 and risk_mode == "safe":
                target_count = 3
            target_count = min(len(results), target_count)

            scored: list[tuple[float, CouncilResult]] = []
            for res in results:
                v = res.final_verdict
                r2_same = sum(1 for r in res.round2_revisions if r.revised_winner == v.picked_winner)
                r2_ratio = r2_same / max(1, len(res.round2_revisions))
                score = float(v.confidence_score) + (r2_ratio * 20.0) - (float(res.critique.trap_game_risk) * 0.35)
                scored.append((score, res))

            scored.sort(key=lambda item: item[0], reverse=True)
            chosen = [item[1] for item in scored[:target_count]]
            eliminated = [item[1] for item in scored[target_count:]]

            picks: list[DailyCouponPick] = []
            for res in chosen:
                mctx = res.match_context
                v = res.final_verdict
                od = mctx.odds
                home_abbr = mctx.home_team.abbreviation
                away_abbr = mctx.away_team.abbreviation
                is_home_pick = v.picked_winner == home_abbr

                # Gerçek Avrupa ondalık oranları üzerinden profil riskine uygun tercihi seç
                ms_odds = od.ms1_decimal if is_home_pick else od.ms2_decimal
                spread_line = od.home_spread if is_home_pick else od.away_spread
                spread_odds = od.home_spread_odds if is_home_pick else od.away_spread_odds
                use_handicap = (
                    (risk_mode == "safe" and ms_odds and ms_odds < 1.18)
                    or (risk_mode == "standard" and ms_odds and ms_odds < 1.50)
                )

                if use_handicap and spread_line is not None and spread_odds:
                    market_type = "HANDIKAP"
                    pick_side = "HOME" if is_home_pick else "AWAY"
                    line_val = float(spread_line)
                    chosen_odds = float(spread_odds)
                    selection = f"{v.picked_winner} {line_val:+.1f}"
                elif ms_odds:
                    market_type = "MS"
                    pick_side = "HOME" if is_home_pick else "AWAY"
                    line_val = None
                    chosen_odds = float(ms_odds)
                    selection = f"{v.picked_winner} Kazanır (MS)"
                elif od.over_under is not None and (od.over_odds or od.under_odds):
                    market_type = "ALT_UST"
                    pick_side = "UNDER"
                    line_val = float(od.over_under)
                    chosen_odds = float(od.under_odds or od.over_odds or 1.88)
                    selection = f"{line_val} Alt"
                else:
                    market_type = "MS"
                    pick_side = "HOME" if is_home_pick else "AWAY"
                    line_val = None
                    chosen_odds = 1.72
                    selection = f"{v.picked_winner} Kazanır (MS)"

                r2_same = sum(1 for r in res.round2_revisions if r.revised_winner == v.picked_winner)
                picks.append(
                    DailyCouponPick(
                        game_id=mctx.game_id,
                        run_id=res.run_id,
                        match_date=mctx.date_str,
                        matchup=mctx.matchup_label,
                        tipoff_tsi=mctx.tipoff_tsi,
                        away_team=away_abbr,
                        home_team=home_abbr,
                        market_type=market_type,  # type: ignore[arg-type]
                        selection=selection,
                        pick_side=pick_side,  # type: ignore[arg-type]
                        line_value=line_val,
                        odds=round(chosen_odds, 2),
                        consensus_score=v.confidence_score,
                        short_reason=f"8 modelden {r2_same}/{len(res.round2_revisions)} analist aynı tarafta; güven {v.confidence_score}/100.",
                    )
                )

            elim_list = [
                EliminatedMatch(
                    matchup=res.match_context.matchup_label,
                    reason=(
                        f"Tuzak riski ({res.critique.trap_game_risk}/100) veya güven skoru "
                        f"({res.final_verdict.confidence_score}/100) diğer maçlara kıyasla daha düşük olduğu için elendi."
                    ),
                )
                for res in eliminated
            ]

            avg_conf = int(round(sum(p.consensus_score for p in picks) / max(1, len(picks))))
            mode_label = "Güvenli Kupon (100 TL)" if risk_mode == "safe" else "Standart Kupon (50 TL)"
            summary = (
                f"Konsey yaklaşan {len(results)} gerçek NBA maçını 3 turda tartıştı; "
                f"en yüksek uzlaşıya sahip {len(picks)} maç ({', '.join(p.matchup for p in picks)}) ortak kupona alındı. "
                + (
                    f"Sakatlık/tuzak riski daha yüksek görülen {len(elim_list)} maç ({', '.join(e.matchup for e in elim_list[:2])}) ise kupon dışı bırakıldı."
                    if elim_list
                    else "Tüm uygun maçlar yüksek uzlaşıyla kupona dahil edildi."
                )
            )
            decision = DailyCouponDecision(
                title=mode_label,
                risk_mode=risk_mode,  # type: ignore[arg-type]
                confidence_score=avg_conf,
                selected_picks=picks,
                eliminated_matches=elim_list,
                council_summary=summary,
            )
            return decision, usage  # type: ignore[return-value]

        if response_model is SlateAnalystReport:
            games = mock_context.get("games") or []
            top_picks: list[SlateMatchPick] = []
            for g in games[:4]:
                h = str(g.get("home_abbr") or "BOS")
                a = str(g.get("away_abbr") or "LAL")
                od = g.get("odds_decimal") or {}
                ms1 = float(od.get("ms1_decimal") or 1.65)
                ms2 = float(od.get("ms2_decimal") or 2.25)
                fav = h if ms1 <= ms2 else a
                top_picks.append(
                    SlateMatchPick(
                        matchup=f"{a} @ {h}",
                        picked_winner=fav,
                        confidence=8 if ms1 < 1.7 else 7,
                        bet_lean=f"{fav} Kazanır (MS)",
                        reason=f"{agent.name} değerlendirmesinde {fav} tarafı öne çıkıyor.",
                    )
                )
            avoid = [f"{g.get('away_abbr', '?')} @ {g.get('home_abbr', '?')}" for g in games[4:5]]
            rep = SlateAnalystReport(
                agent_id=agent.id,
                agent_name=agent.name,
                model=usage.model_used,
                top_picks=top_picks,
                avoid_matches=avoid,
                slate_note=f"{agent.name} toplu bültende {len(top_picks)} öne çıkan eşleşme belirledi.",
                usage=usage,
            )
            return rep, usage  # type: ignore[return-value]

        if response_model is SlateCritiqueReport:
            games = mock_context.get("games") or []
            traps = [
                SlateMatchRisk(
                    matchup=f"{g.get('away_abbr', '?')} @ {g.get('home_abbr', '?')}",
                    trap_risk=72 if idx >= 2 else 28,
                    warning="Rotasyon veya yakın oran nedeniyle dikkatli olunmalı." if idx >= 2 else "Makul favori riski.",
                )
                for idx, g in enumerate(games[:5])
            ]
            crit = SlateCritiqueReport(
                agent_id=agent.id,
                model=usage.model_used,
                trap_matches=traps,
                overrated_picks=[],
                overall_warning="Sakatlık belirsizliği olan maçları Güvenli kupon dışında bırakın.",
                usage=usage,
            )
            return crit, usage  # type: ignore[return-value]

        if response_model is SlatePairVerdict:
            games = mock_context.get("games") or []
            def _to_pick(g: dict[str, Any], prefer_ms: bool = True) -> DailyCouponPick:
                h = str(g.get("home_abbr") or "BOS")
                a = str(g.get("away_abbr") or "LAL")
                od = g.get("odds_decimal") or {}
                ms1 = float(od.get("ms1_decimal") or 1.65)
                ms2 = float(od.get("ms2_decimal") or 2.25)
                is_home = ms1 <= ms2
                fav = h if is_home else a
                chosen_odds = ms1 if is_home else ms2
                return DailyCouponPick(
                    game_id=str(g.get("game_id") or f"{a}@{h}"),
                    run_id="",
                    match_date=str(g.get("match_date") or ""),
                    matchup=f"{a} @ {h}",
                    tipoff_tsi=str(g.get("tipoff_tsi") or ""),
                    away_team=a,
                    home_team=h,
                    market_type="MS",
                    selection=f"{fav} Kazanır (MS)",
                    pick_side="HOME" if is_home else "AWAY",
                    line_value=None,
                    odds=round(max(1.05, chosen_odds), 2),
                    consensus_score=84 if prefer_ms else 76,
                    short_reason=f"Toplu bülten değerlendirmesinde {fav} öne çıktı.",
                )
            safe_picks = [_to_pick(g, True) for g in games[: min(2, len(games))]]
            std_picks = [_to_pick(g, False) for g in games[: min(3, len(games))]]
            elims = [
                EliminatedMatch(matchup=f"{g.get('away_abbr', '?')} @ {g.get('home_abbr', '?')}", reason="Risk skoru daha yüksek.")
                for g in games[min(3, len(games)) : min(5, len(games))]
            ]
            pair_verdict = SlatePairVerdict(
                safe_coupon=DailyCouponDecision(
                    title="Güvenli Kupon (100 TL)",
                    risk_mode="safe",
                    confidence_score=84,
                    selected_picks=safe_picks,
                    eliminated_matches=elims,
                    council_summary="Ücretsiz toplu bülten konseyi 8 modelle en güvenli seçimleri bir araya getirdi.",
                ),
                standard_coupon=DailyCouponDecision(
                    title="Standart Kupon (50 TL)",
                    risk_mode="standard",
                    confidence_score=76,
                    selected_picks=std_picks,
                    eliminated_matches=elims,
                    council_summary="Orta-yüksek oranlı kombine önerisi toplu bülten analizinden oluşturuldu.",
                ),
                eliminated_matches=elims,
                usage=usage,
            )
            return pair_verdict, usage  # type: ignore[return-value]

        raise ValueError(f"Desteklenmeyen mock şeması: {response_model}")
