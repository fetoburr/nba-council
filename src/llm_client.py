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
    TokenUsage,
)

T = TypeVar("T", bound=BaseModel)

logger = logging.getLogger(__name__)

DEFAULT_SAFETY_FALLBACKS: tuple[str, ...] = (
    "google/gemini-2.5-flash-lite",
    "openai/gpt-4.1-mini",
    "openrouter/auto",
)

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
    ) -> None:
        self.mock_mode = mock_mode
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

        resolved_key = api_key or os.getenv("OPENROUTER_API_KEY", "").strip()
        resolved_base = base_url or os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
        app_name = os.getenv("OPENROUTER_APP_NAME", "NBA Multi-Agent Council").strip()
        site_url = os.getenv("OPENROUTER_SITE_URL", "https://github.com/local/nba-council").strip()

        if not self.mock_mode and (not resolved_key or "BURAYA_API_ANAHTARINIZI_YAZIN" in resolved_key):
            raise RuntimeError(
                "OPENROUTER_API_KEY bulunamadı veya örnek değer olarak bırakılmış. "
                "Canlı mod için .env dosyasına geçerli OpenRouter anahtarınızı ekleyin ya da --mock kullanın."
            )

        self._client: AsyncOpenAI | None = None
        if not self.mock_mode:
            self._client = AsyncOpenAI(
                api_key=resolved_key,
                base_url=resolved_base,
                timeout=float(self.timeout_seconds),
                default_headers={
                    "HTTP-Referer": site_url,
                    "X-Title": app_name,
                },
            )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()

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

    async def complete_structured(
        self,
        agent: AgentConfig,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        mock_context: dict[str, Any] | None = None,
    ) -> tuple[T, TokenUsage]:
        """Belirtilen ajanı çağırır ve 404/429/503 hatalarında otomatik yedek modellere geçer."""
        if self.mock_mode:
            return self._generate_mock_response(agent, response_model, mock_context or {})

        models_to_try = self._build_model_chain(agent)
        last_error: Exception | None = None
        for idx, model_name in enumerate(models_to_try):
            has_fallback = idx < len(models_to_try) - 1
            try:
                return await self._invoke_with_retries(
                    agent=agent,
                    model_name=model_name,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    response_model=response_model,
                    has_fallback=has_fallback,
                )
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if has_fallback:
                    logger.warning(
                        "Ajan '%s' modeli (%s) hata verdi (%s). Yedek modele geçiliyor: %s",
                        agent.id,
                        model_name,
                        exc,
                        models_to_try[idx + 1],
                    )

        raise RuntimeError(f"Ajan '{agent.id}' ({agent.name}) başarısız oldu: {last_error}") from last_error

    async def _invoke_with_retries(
        self,
        agent: AgentConfig,
        model_name: str,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        has_fallback: bool = False,
    ) -> tuple[T, TokenUsage]:
        assert self._client is not None
        use_json_mode = True
        repair_note = ""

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
                "max_tokens": self.max_tokens,
            }
            if use_json_mode:
                kwargs["response_format"] = {"type": "json_object"}

            try:
                async with self.semaphore:
                    completion = await asyncio.wait_for(
                        self._client.chat.completions.create(**kwargs),
                        timeout=float(self.timeout_seconds),
                    )

                latency_ms = int((time.perf_counter() - start_ts) * 1000)
                content = completion.choices[0].message.content or ""
                usage = self._build_usage(agent, model_name, completion.usage, latency_ms)

                payload = extract_json_payload(content)
                validated = response_model.model_validate(payload)
                return validated, usage

            except APIStatusError as exc:
                # Bazı reasoning modelleri response_format={"type":"json_object"} parametresini reddeder
                if exc.status_code == 400 and use_json_mode:
                    use_json_mode = False
                    continue
                # 404 veya yedek model varken 429/500/502/503/504 için beklemeden anında yedek modele geç
                if exc.status_code == 404 or (has_fallback and exc.status_code in (429, 500, 502, 503, 504)):
                    raise
                if exc.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    await asyncio.sleep(min(2**attempt, 8))
                    continue
                raise
            except (APITimeoutError, asyncio.TimeoutError, TimeoutError, APIConnectionError, RateLimitError):
                if has_fallback:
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

        raise RuntimeError(f"Model '{model_name}' için maksimum deneme sayısı aşıldı.")

    @staticmethod
    def _build_usage(agent: AgentConfig, model_name: str, raw_usage: Any, latency_ms: int) -> TokenUsage:
        prompt_tokens = int(getattr(raw_usage, "prompt_tokens", 0) or 0) if raw_usage else 0
        completion_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0) if raw_usage else 0
        total_tokens = int(getattr(raw_usage, "total_tokens", prompt_tokens + completion_tokens) or 0)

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

        raise ValueError(f"Desteklenmeyen mock şeması: {response_model}")
