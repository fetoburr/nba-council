"""3 Turlu NBA Multi-Agent Konsey Tartışma Motoru."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from src.llm_client import OpenRouterClient
from src.schemas import (
    AgentConfig,
    AgentOpinion,
    CouncilConfig,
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
    SlateMatchRisk,
    SlatePairVerdict,
)

TSI_TZ = timezone(timedelta(hours=3))


def compute_weighted_consensus(
    agents_by_id: dict[str, AgentConfig],
    round1_opinions: list[AgentOpinion],
    round2_revisions: list[Revision],
) -> float:
    """Tur 2 revizyonları ve ajan ağırlıkları üzerinden ev sahibi kazanma olasılığını hesaplar."""
    rev_map = {r.agent_id: r for r in round2_revisions}
    weighted_sum = 0.0
    total_weight = 0.0

    for op in round1_opinions:
        cfg = agents_by_id.get(op.agent_id)
        base_weight = cfg.weight if cfg else 1.0
        rev = rev_map.get(op.agent_id)
        prob = rev.revised_home_win_probability if rev else op.home_win_probability
        conf = rev.revised_confidence if rev else op.confidence
        # Güven düzeyi (1-10) ile hafif ağırlık çarpanı
        effective_weight = base_weight * (0.7 + 0.06 * conf)
        weighted_sum += prob * effective_weight
        total_weight += effective_weight

    if total_weight == 0:
        return 50.0
    return round(weighted_sum / total_weight, 1)


class CouncilOrchestrator:
    """8 yapay zeka modelini 3 turda koordine eden paralel konsey yöneticisi."""

    def __init__(
        self,
        config: CouncilConfig,
        llm_client: OpenRouterClient,
        prompts_dir: Path,
    ) -> None:
        self.config = config
        self.llm_client = llm_client
        self.prompts_dir = prompts_dir
        self._prompt_cache: dict[str, str] = {}

    def _load_prompt(self, agent: AgentConfig) -> str:
        if agent.id not in self._prompt_cache:
            prompt_path = self.prompts_dir.parent / agent.prompt_file
            if not prompt_path.exists():
                prompt_path = self.prompts_dir / Path(agent.prompt_file).name
            self._prompt_cache[agent.id] = prompt_path.read_text(encoding="utf-8")
        return self._prompt_cache[agent.id]

    async def run(
        self,
        match_context: MatchContext,
        on_progress: Callable[[str], None] | None = None,
        is_mock: bool = False,
    ) -> CouncilResult:
        """Bir maç için 3 turlu konsey tartışmasını yürütür ve CouncilResult döndürür."""
        start_time = time.perf_counter()
        run_id = uuid.uuid4().hex[:10]
        timestamp_iso = datetime.now(TSI_TZ).isoformat()
        failed_agents: list[str] = []

        analysts = self.config.get_analysts()
        critic = self.config.get_critic()
        judge = self.config.get_judge()
        agents_by_id = {a.id: a for a in self.config.agents}

        match_json = match_context.model_dump_json(indent=2)

        # --- TUR 1: 6 Uzman Analist Paralel ---
        if on_progress:
            on_progress("Tur 1/3: 6 uzman analist paralel olarak maçı inceliyor...")

        async def _run_analyst_r1(agent: AgentConfig) -> AgentOpinion:
            sys_prompt = self._load_prompt(agent)
            user_prompt = (
                f"Aşağıdaki NBA maçı için Tur 1 uzman görüşünü `AgentOpinion` JSON şemasına uygun olarak üret.\n\n"
                f"MAÇ BAĞLAMI (MatchContext):\n{match_json}"
            )
            opinion, usage = await self.llm_client.complete_structured(
                agent=agent,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                response_model=AgentOpinion,
                mock_context={"match_context": match_context},
            )
            opinion.agent_id = agent.id
            opinion.agent_name = agent.name
            opinion.model = usage.model_used or agent.model
            opinion.usage = usage
            return opinion

        r1_raw = await asyncio.gather(*[_run_analyst_r1(a) for a in analysts], return_exceptions=True)
        round1_opinions: list[AgentOpinion] = []
        for agent, res in zip(analysts, r1_raw):
            if isinstance(res, Exception):
                failed_agents.append(f"Tur 1 - {agent.name} ({agent.model}): {res}")
            else:
                round1_opinions.append(res)

        if len(round1_opinions) < 2:
            raise RuntimeError(
                "Tur 1'de konsey için yeterli analist yanıtı alınamadı "
                f"({len(round1_opinions)}/{len(analysts)} başarılı). Hatalar: {'; '.join(failed_agents)}"
            )

        # --- TUR 2A: Şeytanın Avukatı Çapraz Denetim ---
        if on_progress:
            on_progress("Tur 2A/3: Şeytanın Avukatı Tur 1 görüşlerini çapraz sorguluyor...")

        r1_summary_json = json.dumps(
            [op.model_dump(exclude={"usage"}) for op in round1_opinions],
            ensure_ascii=False,
            indent=2,
        )
        try:
            critic_prompt = self._load_prompt(critic)
            critic_user = (
                f"Aşağıda maç bağlamı ve Tur 1'deki {len(round1_opinions)} uzman analistin görüşleri yer almaktadır.\n"
                f"Çapraz denetim yaparak `CritiqueReport` JSON şemasında rapor üret.\n\n"
                f"MAÇ BAĞLAMI:\n{match_json}\n\n"
                f"TUR 1 GÖRÜŞLERİ:\n{r1_summary_json}"
            )
            critique, critic_usage = await self.llm_client.complete_structured(
                agent=critic,
                system_prompt=critic_prompt,
                user_prompt=critic_user,
                response_model=CritiqueReport,
                mock_context={"match_context": match_context, "round1_opinions": round1_opinions},
            )
            critique.agent_id = critic.id
            critique.model = critic_usage.model_used or critic.model
            critique.usage = critic_usage
        except Exception as exc:  # noqa: BLE001
            failed_agents.append(f"Tur 2A - {critic.name} ({critic.model}): {exc}")
            critique = CritiqueReport(
                agent_id=critic.id,
                model=critic.model,
                consensus_summary="Şeytanın Avukatı çağrısı başarısız olduğu için otomatik ihtiyat modu devrede.",
                groupthink_detected=False,
                trap_game_risk=50,
                blind_spots=["Eleştirmen modeline ulaşılamadı; riskler Başantrenör tarafından manuel tartılmalıdır."],
                agent_challenges=[],
                contrarian_case="Eksik denetim nedeniyle karşıt senaryo payı yüksek tutulmalıdır.",
                recommended_caution="Eleştirmen yanıtı eksik olduğundan güven puanını muhafazakâr tutun.",
            )

        # --- TUR 2B: Analistlerin Savunma ve Revizyonları (Paralel) ---
        if on_progress:
            on_progress("Tur 2B/3: Analistler eleştirilere yanıt verip oylarını revize ediyor...")

        challenges_by_agent = {c.target_agent_id: c for c in critique.agent_challenges}
        critique_json = critique.model_dump_json(exclude={"usage"}, indent=2)

        async def _run_analyst_r2(opinion: AgentOpinion) -> Revision:
            agent = agents_by_id[opinion.agent_id]
            sys_prompt = self._load_prompt(agent)
            challenge = challenges_by_agent.get(agent.id)
            challenge_text = (
                f"SANA ÖZEL ELEŞTİRİ:\n- Tespit edilen açık: {challenge.flaw_identified}\n"
                f"- Karşı soru: {challenge.counter_question}\n"
                if challenge
                else "Sana özel doğrudan bir soru yöneltilmedi; ancak genel kör nokta ve karşıt senaryoyu yanıtla.\n"
            )
            user_prompt = (
                f"Tur 2B Revizyon Aşaması: Kendi Tur 1 görüşünü, diğer analist özetlerini ve "
                f"Şeytanın Avukatının raporunu değerlendirerek `Revision` JSON şemasına göre yanıt ver.\n\n"
                f"MAÇ BAĞLAMI:\n{match_json}\n\n"
                f"SENİN TUR 1 GÖRÜŞÜN:\n{opinion.model_dump_json(exclude={'usage'}, indent=2)}\n\n"
                f"{challenge_text}\n"
                f"ŞEYTANIN AVUKATI RAPORU:\n{critique_json}"
            )
            revision, usage = await self.llm_client.complete_structured(
                agent=agent,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                response_model=Revision,
                mock_context={"match_context": match_context, "original_opinion": opinion},
            )
            revision.agent_id = agent.id
            revision.agent_name = agent.name
            revision.model = usage.model_used or agent.model
            revision.original_winner = opinion.picked_winner
            revision.usage = usage
            return revision

        r2_raw = await asyncio.gather(*[_run_analyst_r2(op) for op in round1_opinions], return_exceptions=True)
        round2_revisions: list[Revision] = []
        for op, res in zip(round1_opinions, r2_raw):
            if isinstance(res, Exception):
                failed_agents.append(f"Tur 2B - {op.agent_name}: {res}")
                # Başarısız revizyonda Tur 1 görüşünü koruyan güvenli yedek oluştur
                round2_revisions.append(
                    Revision(
                        agent_id=op.agent_id,
                        agent_name=op.agent_name,
                        model=op.model,
                        changed_pick=False,
                        original_winner=op.picked_winner,
                        revised_winner=op.picked_winner,
                        revised_home_win_probability=op.home_win_probability,
                        revised_confidence=op.confidence,
                        revised_spread_lean=op.spread_lean,
                        revised_total_lean=op.total_lean,
                        response_to_critic="Tur 2 revizyon çağrısı zaman aşımına uğradığı için Tur 1 görüşü korundu.",
                        updated_rationale=op.summary,
                    )
                )
            else:
                round2_revisions.append(res)

        weighted_home_prob = compute_weighted_consensus(agents_by_id, round1_opinions, round2_revisions)

        # --- TUR 3: Başantrenör Nihai Kararı ---
        if on_progress:
            on_progress("Tur 3/3: Başantrenör tüm tartışmayı sentezleyip nihai kararı veriyor...")

        r2_summary_json = json.dumps(
            [rev.model_dump(exclude={"usage"}) for rev in round2_revisions],
            ensure_ascii=False,
            indent=2,
        )
        judge_prompt = self._load_prompt(judge)
        judge_user = (
            f"Aşağıdaki tüm verileri sentezleyerek `FinalVerdict` JSON şemasında nihai kararını ver.\n"
            f"Ağırlıklı Konsey Ev Sahibi Kazanma Olasılığı: %{weighted_home_prob}\n\n"
            f"MAÇ BAĞLAMI:\n{match_json}\n\n"
            f"TUR 1 GÖRÜŞLERİ:\n{r1_summary_json}\n\n"
            f"TUR 2A ŞEYTANIN AVUKATI RAPORU:\n{critique_json}\n\n"
            f"TUR 2B REVİZYONLAR:\n{r2_summary_json}"
        )
        verdict, judge_usage = await self.llm_client.complete_structured(
            agent=judge,
            system_prompt=judge_prompt,
            user_prompt=judge_user,
            response_model=FinalVerdict,
            mock_context={
                "match_context": match_context,
                "weighted_consensus_home_prob": weighted_home_prob,
            },
        )
        verdict.game_id = match_context.game_id
        verdict.matchup = match_context.matchup_label
        verdict.weighted_consensus_home_prob = weighted_home_prob
        verdict.model = judge_usage.model_used or judge.model
        verdict.usage = judge_usage

        # Toplam maliyet ve token hesapla
        all_usages = (
            [op.usage for op in round1_opinions if op.usage]
            + ([critique.usage] if critique.usage else [])
            + [rev.usage for rev in round2_revisions if rev.usage]
            + ([verdict.usage] if verdict.usage else [])
        )
        total_cost = round(sum(u.cost_usd for u in all_usages), 6)
        total_tokens = sum(u.total_tokens for u in all_usages)
        total_duration = round(time.perf_counter() - start_time, 2)

        return CouncilResult(
            run_id=run_id,
            timestamp_iso=timestamp_iso,
            match_context=match_context,
            round1_opinions=round1_opinions,
            critique=critique,
            round2_revisions=round2_revisions,
            final_verdict=verdict,
            total_cost_usd=total_cost,
            total_tokens=total_tokens,
            total_duration_seconds=total_duration,
            failed_agents=failed_agents,
            is_mock=is_mock,
        )

    async def synthesize_daily_coupon(
        self,
        results: list[CouncilResult],
        risk_mode: str = "safe",
    ) -> DailyCouponDecision:
        """Tüm maç konsey sonuçlarını tek masada değerlendirip ortak kombine kuponu oluşturur."""
        if not results:
            raise ValueError("Kombine oluşturmak için en az 1 analiz edilmiş maç gereklidir.")

        judge = self.config.get_judge()
        mode = "standard" if risk_mode == "standard" else "safe"
        pick_range = "2 ila 3" if mode == "safe" else "3 ila 4"

        digest_items: list[dict] = []
        by_game_id: dict[str, CouncilResult] = {}
        by_matchup: dict[str, CouncilResult] = {}

        for res in results:
            mc = res.match_context
            v = res.final_verdict
            by_game_id[mc.game_id] = res
            by_matchup[mc.matchup_label.upper()] = res
            r2_same = sum(1 for r in res.round2_revisions if r.revised_winner == v.picked_winner)
            digest_items.append(
                {
                    "game_id": mc.game_id,
                    "run_id": res.run_id,
                    "match_date": mc.date_str,
                    "matchup": mc.matchup_label,
                    "tipoff_tsi": mc.tipoff_tsi,
                    "away_team": mc.away_team.abbreviation,
                    "home_team": mc.home_team.abbreviation,
                    "picked_winner": v.picked_winner,
                    "home_win_probability": v.home_win_probability,
                    "confidence_score": v.confidence_score,
                    "trap_game_risk": res.critique.trap_game_risk,
                    "r2_agreement": f"{r2_same}/{len(res.round2_revisions)}",
                    "best_bet_type": v.best_bet_type,
                    "best_bet_pick": v.best_bet_pick,
                    "odds_decimal": {
                        "ms1_home": mc.odds.ms1_decimal,
                        "ms2_away": mc.odds.ms2_decimal,
                        "home_spread": mc.odds.home_spread,
                        "home_spread_odds": mc.odds.home_spread_odds,
                        "away_spread": mc.odds.away_spread,
                        "away_spread_odds": mc.odds.away_spread_odds,
                        "over_under": mc.odds.over_under,
                        "over_odds": mc.odds.over_odds,
                        "under_odds": mc.odds.under_odds,
                    },
                    "risk_warnings": v.risk_warnings,
                    "executive_summary": v.executive_summary,
                }
            )

        sys_prompt = (
            "Sen NBA Multi-Agent Council'in Başantrenörüsün (8. Ajan). "
            "Bugünkü tüm maçların 3 turlu konsey raporları tek masada önünde duruyor. "
            f"Görevin: Modellerin bölündüğü, sakatlık belirsizliği veya tuzak riski yüksek maçları ELEMEK ve "
            f"yalnızca en yüksek tutma olasılığına sahip {pick_range} maçı seçip TEK BİR ORTAK KOMBİNE KUPON oluşturmak.\n"
            "Kurallar:\n"
            "- Her seçilen maç için `MS`, `HANDIKAP` veya `ALT_UST` marketlerinden en mantıklı tek tercihi seç.\n"
            "- Oranları mutlaka verilen `odds_decimal` alanından birebir al (eksikse yaklaşık 1.70 koy).\n"
            "- `pick_side`: MS/HANDIKAP için `HOME` veya `AWAY`; ALT_UST için `OVER` veya `UNDER` olmalı.\n"
            "- Tüm açıklamaları kısa, net ve Türkçe yaz; yanıt olarak SADECE geçerli `DailyCouponDecision` JSON döndür."
        )
        user_prompt = (
            f"Risk Modu: {mode} (Hedef: {pick_range} maç; toplam maç sayısı: {len(results)})\n\n"
            f"ANALİZ EDİLEN MAÇ ÖZETLERİ:\n{json.dumps(digest_items, ensure_ascii=False, indent=2)}\n\n"
            "Beklenen JSON formatı:\n"
            "{\n"
            '  "title": "Günün Ortak Kuponu",\n'
            f'  "risk_mode": "{mode}",\n'
            '  "confidence_score": 80,\n'
            '  "selected_picks": [\n'
            "    {\n"
            '      "game_id": "...", "run_id": "...", "match_date": "YYYY-AA-GG", "matchup": "DEP @ EV",\n'
            '      "tipoff_tsi": "...", "away_team": "DEP", "home_team": "EV",\n'
            '      "market_type": "MS|HANDIKAP|ALT_UST", "selection": "BOS -4.5", "pick_side": "HOME|AWAY|OVER|UNDER",\n'
            '      "line_value": -4.5, "odds": 1.85, "consensus_score": 82, "short_reason": "Kısa gerekçe"\n'
            "    }\n"
            "  ],\n"
            '  "eliminated_matches": [{"matchup": "DEP @ EV", "reason": "Eleme gerekçesi"}],\n'
            '  "council_summary": "2-3 cümlelik konsey ortak özeti."\n'
            "}"
        )

        decision, _ = await self.llm_client.complete_structured(
            agent=judge,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            response_model=DailyCouponDecision,
            mock_context={"results": results, "risk_mode": mode},
        )

        # Seçilen bacakların kimliklerini ve tarihlerini gerçek analiz kayıtlarına sabitle
        for pick in decision.selected_picks:
            matched = by_game_id.get(pick.game_id) or by_matchup.get(pick.matchup.upper())
            if matched:
                mc = matched.match_context
                pick.game_id = mc.game_id
                pick.run_id = matched.run_id
                pick.match_date = mc.date_str
                pick.matchup = mc.matchup_label
                pick.tipoff_tsi = mc.tipoff_tsi
                pick.away_team = mc.away_team.abbreviation
                pick.home_team = mc.home_team.abbreviation

        return decision

    async def synthesize_daily_pair(
        self,
        results: list[CouncilResult],
    ) -> tuple[DailyCouponDecision, DailyCouponDecision]:
        """Aynı maç analiz havuzundan hem Güvenli (2-3 maç) hem Standart (3-4 maç) kuponları tek turda sentezler."""
        safe_decision, std_decision = await asyncio.gather(
            self.synthesize_daily_coupon(results, risk_mode="safe"),
            self.synthesize_daily_coupon(results, risk_mode="standard"),
        )
        if not safe_decision.title or "Güvenli" not in safe_decision.title:
            safe_decision.title = "Güvenli Kupon (100 TL)"
        if not std_decision.title or "Standart" not in std_decision.title:
            std_decision.title = "Standart Kupon (50 TL)"
        return safe_decision, std_decision

    async def run_batch(
        self,
        match_items: list[Any],
        context_fetcher: Callable[[Any], Awaitable[MatchContext]],
        max_parallel_matches: int = 4,
        is_mock: bool = False,
        on_match_complete: Callable[[int, int, MatchContext, CouncilResult], Awaitable[None] | None] | None = None,
        on_match_error: Callable[[int, int, Any, Exception], Awaitable[None] | None] | None = None,
    ) -> list[CouncilResult]:
        """Maç listesini asyncio.Semaphore(max_parallel_matches) ile paralel analiz eder."""
        total = len(match_items)
        if total == 0:
            return []

        sem = asyncio.Semaphore(max(1, int(max_parallel_matches)))
        progress_lock = asyncio.Lock()
        completed_count = 0
        ordered_results: list[CouncilResult | None] = [None] * total
        errors: list[Exception] = []

        async def _process_one(idx: int, item: Any) -> None:
            nonlocal completed_count
            async with sem:
                try:
                    mc = await context_fetcher(item)
                    res = await self.run(
                        match_context=mc,
                        on_progress=None,
                        is_mock=is_mock,
                    )
                    ordered_results[idx] = res
                    async with progress_lock:
                        completed_count += 1
                        if on_match_complete is not None:
                            maybe_coro = on_match_complete(completed_count, total, mc, res)
                            if inspect.isawaitable(maybe_coro):
                                await maybe_coro
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
                    async with progress_lock:
                        completed_count += 1
                        if on_match_error is not None:
                            maybe_coro = on_match_error(completed_count, total, item, exc)
                            if inspect.isawaitable(maybe_coro):
                                await maybe_coro

        await asyncio.gather(*[_process_one(i, item) for i, item in enumerate(match_items)])
        final_results = [r for r in ordered_results if r is not None]
        if not final_results and errors:
            raise errors[0]
        return final_results

    async def run_free_slate_council(
        self,
        upcoming_games: list[dict[str, Any]],
        is_mock: bool = False,
        on_progress: Callable[[str, int, int], None] | None = None,
    ) -> tuple[DailyCouponDecision, DailyCouponDecision, list[dict[str, Any]]]:
        """Ücretsiz (free) profil için tüm bülteni tek seferde toplam 8 API çağrısıyla analiz eder."""
        if not upcoming_games:
            raise ValueError("Toplu bülten analizi için en az 1 maç gereklidir.")

        analysts = self.config.get_analysts()
        critic = self.config.get_critic()
        judge = self.config.get_judge()

        slate_payload: list[dict[str, Any]] = []
        by_game_id: dict[str, dict[str, Any]] = {}
        by_matchup: dict[str, dict[str, Any]] = {}
        for g in upcoming_games:
            away_abbr = str(g.get("away_abbr") or "").upper()
            home_abbr = str(g.get("home_abbr") or "").upper()
            matchup = f"{away_abbr} @ {home_abbr}"
            gid = str(g.get("game_id") or f"{away_abbr}@{home_abbr}")
            od = g.get("odds_decimal") or {}
            entry = {
                "game_id": gid,
                "match_date": str(g.get("match_date") or ""),
                "matchup": matchup,
                "away_team": away_abbr,
                "home_team": home_abbr,
                "tipoff_tsi": str(g.get("tipoff_tsi") or ""),
                "away_record": str(g.get("away_record") or "-"),
                "home_record": str(g.get("home_record") or "-"),
                "spread": str(g.get("spread") or "-"),
                "over_under": g.get("over_under"),
                "odds_decimal": {
                    "ms1_home": od.get("ms1_decimal"),
                    "ms2_away": od.get("ms2_decimal"),
                    "home_spread": od.get("home_spread"),
                    "home_spread_odds": od.get("home_spread_odds"),
                    "away_spread": od.get("away_spread"),
                    "away_spread_odds": od.get("away_spread_odds"),
                    "over_under": od.get("over_under"),
                    "over_odds": od.get("over_odds"),
                    "under_odds": od.get("under_odds"),
                },
            }
            slate_payload.append(entry)
            by_game_id[gid] = g
            by_matchup[matchup.upper()] = g

        slate_json = json.dumps(slate_payload, ensure_ascii=False, indent=2)

        # --- TUR 1: 6 Uzman Analist (2'şerli gruplar halinde 6 çağrı, max_tokens=900) ---
        if on_progress:
            on_progress("Tur 1/3: 6 uzman analist günün tüm NBA bültenini inceliyor (0/6)...", 15, 0)

        analyst_reports: list[SlateAnalystReport] = []
        analyst_errors: list[str] = []

        async def _call_slate_analyst(agent: AgentConfig) -> SlateAnalystReport:
            sys_prompt = (
                f"{self._load_prompt(agent)}\n\n"
                "[TOPLU BÜLTEN MODU]: Bu turda tek bir maç yerine bugünün TÜM NBA bültenini inceliyorsun. "
                "Kendi uzmanlık alanına göre en güçlü bulduğun 4-5 maçı seçip `SlateAnalystReport` JSON şemasında döndür."
            )
            user_prompt = (
                f"GÜNÜN NBA BÜLTENİ ({len(slate_payload)} MAÇ):\n{slate_json}\n\n"
                "Beklenen JSON formatı:\n"
                "{\n"
                '  "top_picks": [{"matchup": "DEP @ EV", "picked_winner": "EV", "confidence": 8, "bet_lean": "EV Kazanır (MS)", "reason": "Kısa Türkçe gerekçe"}],\n'
                '  "avoid_matches": ["DEP2 @ EV2"],\n'
                '  "slate_note": "1-2 cümlelik genel bülten değerlendirmesi"\n'
                "}"
            )
            rep, usage = await self.llm_client.complete_structured(
                agent=agent,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                response_model=SlateAnalystReport,
                mock_context={"games": upcoming_games},
                max_tokens_override=900,
            )
            rep.agent_id = agent.id
            rep.agent_name = agent.name
            rep.model = usage.model_used or agent.model
            rep.usage = usage
            return rep

        for batch_start in range(0, len(analysts), 2):
            pair = analysts[batch_start : batch_start + 2]
            raw_pair = await asyncio.gather(*[_call_slate_analyst(ag) for ag in pair], return_exceptions=True)
            for ag, res in zip(pair, raw_pair):
                if isinstance(res, Exception):
                    analyst_errors.append(f"{ag.name}: {res}")
                else:
                    analyst_reports.append(res)
            pct = 15 + int(((batch_start + len(pair)) / max(1, len(analysts))) * 40)
            if on_progress:
                on_progress(
                    f"Tur 1/3: {len(analyst_reports)}/{len(analysts)} uzman bülten raporunu tamamladı...",
                    pct,
                    len(analyst_reports),
                )
            if not is_mock and batch_start + 2 < len(analysts):
                await asyncio.sleep(1.5)

        if not analyst_reports:
            raise RuntimeError(f"Toplu bülten analizinde uzman yanıtı alınamadı: {'; '.join(analyst_errors)}")

        # --- TUR 2: Şeytanın Avukatı (1 çağrı, max_tokens=900) ---
        if not is_mock:
            await asyncio.sleep(1.5)
        if on_progress:
            on_progress("Tur 2/3: Şeytanın Avukatı tuzak ve sakatlık risklerini denetliyor...", 68, len(analyst_reports))

        reports_json = json.dumps(
            [r.model_dump(exclude={"usage"}) for r in analyst_reports],
            ensure_ascii=False,
            indent=2,
        )
        try:
            critic_sys = (
                f"{self._load_prompt(critic)}\n\n"
                "[TOPLU BÜLTEN MODU]: 6 uzmanın bülten önerilerini çapraz denetle; tuzak, B2B veya sakatlık riski "
                "taşıyan maçları belirleyip `SlateCritiqueReport` JSON şemasında kısa ve net Türkçe döndür."
            )
            critic_user = (
                f"GÜNÜN BÜLTENİ:\n{slate_json}\n\n"
                f"6 UZMAN RAPORU:\n{reports_json}\n\n"
                "Beklenen JSON formatı:\n"
                "{\n"
                '  "trap_matches": [{"matchup": "DEP @ EV", "trap_risk": 75, "warning": "Tuzak veya sakatlık uyarısı"}],\n'
                '  "overrated_picks": ["DEP @ EV"],\n'
                '  "overall_warning": "Kısa genel risk özeti"\n'
                "}"
            )
            critique, crit_usage = await self.llm_client.complete_structured(
                agent=critic,
                system_prompt=critic_sys,
                user_prompt=critic_user,
                response_model=SlateCritiqueReport,
                mock_context={"games": upcoming_games},
                max_tokens_override=900,
            )
            critique.agent_id = critic.id
            critique.model = crit_usage.model_used or critic.model
            critique.usage = crit_usage
        except Exception:  # noqa: BLE001
            critique = SlateCritiqueReport(
                agent_id=critic.id,
                model=critic.model,
                trap_matches=[
                    SlateMatchRisk(
                        matchup=f"{g.get('away_abbr', '?')} @ {g.get('home_abbr', '?')}",
                        trap_risk=50,
                        warning="Eleştirmen yanıtı zaman aşımına uğradığı için ihtiyatlı risk puanı uygulandı.",
                    )
                    for g in upcoming_games[:4]
                ],
                overrated_picks=[],
                overall_warning="Şeytanın Avukatı erişilemediği için yüksek oranlı/yakın maçlarda temkinli olunmalıdır.",
            )

        # --- TUR 3: Başantrenör (1 çağrı, max_tokens=1200) ---
        if not is_mock:
            await asyncio.sleep(1.5)
        if on_progress:
            on_progress("Tur 3/3: Başantrenör Güvenli (100 TL) ve Standart (50 TL) kuponları kesinleştiriyor...", 84, len(analyst_reports))

        critique_json = critique.model_dump_json(exclude={"usage"}, indent=2)
        judge_sys = (
            f"{self._load_prompt(judge)}\n\n"
            "[TOPLU BÜLTEN NİHAİ KARAR MODU]: 6 uzmanın önerilerini ve Şeytanın Avukatının risk denetimini sentezle. "
            "Tek seferde İKİ ayrı ortak kupon üret:\n"
            "1) `safe_coupon`: En yüksek uzlaşıya sahip 2-3 maç (100 TL için)\n"
            "2) `standard_coupon`: İyi uzlaşı + değer oranlı 3-4 maç (50 TL için)\n"
            "Oranları mutlaka bültendeki `odds_decimal` alanından birebir al, `pick_side` için HOME/AWAY/OVER/UNDER kullan "
            "ve SADECE geçerli `SlatePairVerdict` JSON döndür."
        )
        judge_user = (
            f"GÜNÜN BÜLTENİ:\n{slate_json}\n\n"
            f"UZMAN RAPORLARI:\n{reports_json}\n\n"
            f"ŞEYTANIN AVUKATI DENETİMİ:\n{critique_json}\n\n"
            "Beklenen JSON formatı:\n"
            "{\n"
            '  "safe_coupon": {"title": "Güvenli Kupon (100 TL)", "risk_mode": "safe", "confidence_score": 82, "selected_picks": [{"game_id": "...", "match_date": "YYYY-AA-GG", "matchup": "DEP @ EV", "tipoff_tsi": "...", "away_team": "DEP", "home_team": "EV", "market_type": "MS|HANDIKAP|ALT_UST", "selection": "EV Kazanır (MS)", "pick_side": "HOME|AWAY|OVER|UNDER", "line_value": null, "odds": 1.65, "consensus_score": 82, "short_reason": "Kısa Türkçe gerekçe"}], "eliminated_matches": [], "council_summary": "Özet"},\n'
            '  "standard_coupon": {"title": "Standart Kupon (50 TL)", "risk_mode": "standard", "confidence_score": 74, "selected_picks": [...], "eliminated_matches": [], "council_summary": "Özet"},\n'
            '  "eliminated_matches": [{"matchup": "DEP @ EV", "reason": "Eleme gerekçesi"}]\n'
            "}"
        )

        pair_verdict, _ = await self.llm_client.complete_structured(
            agent=judge,
            system_prompt=judge_sys,
            user_prompt=judge_user,
            response_model=SlatePairVerdict,
            mock_context={"games": upcoming_games},
            max_tokens_override=1200,
        )

        safe_dec = pair_verdict.safe_coupon
        std_dec = pair_verdict.standard_coupon
        safe_dec.risk_mode = "safe"
        std_dec.risk_mode = "standard"
        safe_dec.title = "Güvenli Kupon (100 TL)"
        std_dec.title = "Standart Kupon (50 TL)"
        if pair_verdict.eliminated_matches:
            if not safe_dec.eliminated_matches:
                safe_dec.eliminated_matches = list(pair_verdict.eliminated_matches)
            if not std_dec.eliminated_matches:
                std_dec.eliminated_matches = list(pair_verdict.eliminated_matches)

        def _sync_picks(decision: DailyCouponDecision) -> None:
            for pick in decision.selected_picks:
                matched = by_game_id.get(pick.game_id) or by_matchup.get(pick.matchup.strip().upper())
                if matched is None:
                    pair_key = f"{pick.away_team.strip().upper()} @ {pick.home_team.strip().upper()}"
                    matched = by_matchup.get(pair_key)
                if matched:
                    away_abbr = str(matched.get("away_abbr") or pick.away_team).upper()
                    home_abbr = str(matched.get("home_abbr") or pick.home_team).upper()
                    pick.game_id = str(matched.get("game_id") or pick.game_id)
                    pick.match_date = str(matched.get("match_date") or pick.match_date)
                    pick.matchup = f"{away_abbr} @ {home_abbr}"
                    pick.tipoff_tsi = str(matched.get("tipoff_tsi") or pick.tipoff_tsi)
                    pick.away_team = away_abbr
                    pick.home_team = home_abbr

        _sync_picks(safe_dec)
        _sync_picks(std_dec)

        # Tartışma Detayları çekmecesi için mevcut formatla %100 uyumlu analyzed_digest üret
        risk_by_match = {r.matchup.strip().upper(): r for r in critique.trap_matches}
        votes_by_match: dict[str, list[dict[str, Any]]] = {}
        for rep in analyst_reports:
            for sp in rep.top_picks:
                m_key = sp.matchup.strip().upper()
                votes_by_match.setdefault(m_key, []).append(
                    {
                        "agent_name": rep.agent_name,
                        "model": rep.model,
                        "pick": sp.picked_winner,
                        "home_prob": 50.0,
                        "confidence": sp.confidence,
                        "rationale": sp.reason,
                    }
                )

        picks_by_match: dict[str, DailyCouponPick] = {}
        for p in std_dec.selected_picks + safe_dec.selected_picks:
            picks_by_match[p.matchup.strip().upper()] = p

        analyzed_digest: list[dict[str, Any]] = []
        for g in upcoming_games:
            away_abbr = str(g.get("away_abbr") or "").upper()
            home_abbr = str(g.get("home_abbr") or "").upper()
            m_key = f"{away_abbr} @ {home_abbr}"
            m_votes = votes_by_match.get(m_key, [])
            m_risk = risk_by_match.get(m_key)
            chosen = picks_by_match.get(m_key)
            if not m_votes and chosen is None and m_risk is None:
                continue
            picked_team = (
                (home_abbr if chosen.pick_side == "HOME" else away_abbr)
                if chosen
                else (m_votes[0]["pick"] if m_votes else home_abbr)
            )
            conf_score = (
                chosen.consensus_score
                if chosen
                else int(round((sum(v["confidence"] for v in m_votes) / max(1, len(m_votes))) * 10))
            )
            analyzed_digest.append(
                {
                    "run_id": "",
                    "matchup": m_key,
                    "tipoff_tsi": str(g.get("tipoff_tsi") or ""),
                    "picked_winner": picked_team,
                    "confidence_score": conf_score,
                    "trap_game_risk": m_risk.trap_risk if m_risk else 35,
                    "executive_summary": (
                        chosen.short_reason
                        if chosen
                        else (m_votes[0]["rationale"] if m_votes else "Toplu konsey taramasında değerlendirildi.")
                    ),
                    "contrarian_case": m_risk.warning if m_risk else critique.overall_warning,
                    "votes": m_votes,
                }
            )

        if on_progress:
            on_progress("Ücretsiz toplu bülten konseyi 8 modelle tamamlandı.", 90, len(analyst_reports))

        return safe_dec, std_dec, analyzed_digest
