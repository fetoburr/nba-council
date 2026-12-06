"""Pydantic v2 veri modelleri, ajan şemaları ve YAML konfigürasyon yükleyicisi."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


def _normalize_probability(value: float) -> float:
    """0-1 aralığındaki kesirli olasılıkları 0-100 ölçeğine normalize eder ve sınırlar."""
    if 0.0 < value < 1.0:
        value = value * 100.0
    return round(max(0.0, min(100.0, float(value))), 1)


def _clamp_int(value: int | float, minimum: int, maximum: int) -> int:
    """Sayısal değeri güvenli tam sayı aralığına sıkıştırır."""
    return max(minimum, min(maximum, int(round(float(value)))))


class CouncilDefaults(BaseModel):
    """Konsey genelindeki varsayılan istemci ayarları."""

    timeout_seconds: int = 90
    max_retries: int = 3
    max_tokens: int = 2048
    max_concurrency: int = 8


class AgentConfig(BaseModel):
    """Tek bir konsey ajanının OpenRouter ve rol tanımı."""

    id: str
    name: str
    phase: Literal["analyst", "critic", "judge"]
    model: str
    fallback_model: str | None = None
    fallback_models: list[str] = Field(default_factory=list)
    temperature: float = 0.3
    weight: float = 1.0
    prompt_file: str
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0


class ProfileAgentOverride(BaseModel):
    """Belirli bir profil (production/budget) için model ve maliyet geçersiz kılmaları."""

    model: str
    fallback_model: str | None = None
    fallback_models: list[str] | None = None
    input_cost_per_1m: float | None = None
    output_cost_per_1m: float | None = None


class CouncilConfig(BaseModel):
    """config/agents.yaml dosyasının doğrulanmış şeması."""

    defaults: CouncilDefaults = Field(default_factory=CouncilDefaults)
    default_profile: str = "free"
    profiles: dict[str, dict[str, ProfileAgentOverride]] = Field(default_factory=dict)
    agents: list[AgentConfig]

    def for_profile(self, profile_name: str | None = None) -> "CouncilConfig":
        """Seçilen profile göre ajan modellerini ve maliyetlerini uygulayarak yeni bir kopya döndürür."""
        target = (profile_name or self.default_profile).strip().lower()
        if not self.profiles:
            return self.model_copy(deep=True)
        if target not in self.profiles:
            available = ", ".join(sorted(self.profiles.keys()))
            raise ValueError(f"Geçersiz model profili: '{target}'. Kullanılabilir profiller: {available}")

        overrides = self.profiles[target]
        updated_agents: list[AgentConfig] = []
        for agent in self.agents:
            ov = overrides.get(agent.id)
            if ov is None:
                updated_agents.append(agent.model_copy(deep=True))
            else:
                fb_models = list(ov.fallback_models) if ov.fallback_models is not None else list(agent.fallback_models)
                fb_single = (
                    ov.fallback_model
                    if ov.fallback_model is not None
                    else (fb_models[0] if fb_models else agent.fallback_model)
                )
                updated_agents.append(
                    agent.model_copy(
                        update={
                            "model": ov.model,
                            "fallback_model": fb_single,
                            "fallback_models": fb_models,
                            "input_cost_per_1m": (
                                ov.input_cost_per_1m if ov.input_cost_per_1m is not None else agent.input_cost_per_1m
                            ),
                            "output_cost_per_1m": (
                                ov.output_cost_per_1m if ov.output_cost_per_1m is not None else agent.output_cost_per_1m
                            ),
                        }
                    )
                )
        return self.model_copy(update={"agents": updated_agents, "default_profile": target})

    def get_analysts(self) -> list[AgentConfig]:
        return [a for a in self.agents if a.phase == "analyst"]

    def get_critic(self) -> AgentConfig:
        for agent in self.agents:
            if agent.phase == "critic":
                return agent
        raise ValueError("Konfigürasyonda 'critic' fazında ajan bulunamadı.")

    def get_judge(self) -> AgentConfig:
        for agent in self.agents:
            if agent.phase == "judge":
                return agent
        raise ValueError("Konfigürasyonda 'judge' fazında ajan bulunamadı.")


def load_council_config(path: Path) -> CouncilConfig:
    """YAML konfigürasyon dosyasını okuyup doğrular."""
    if not path.exists():
        raise FileNotFoundError(f"Konfigürasyon dosyası bulunamadı: {path}")
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return CouncilConfig.model_validate(raw)


class RecentGame(BaseModel):
    """Bir takımın yakın dönem maç özeti."""

    date: str
    opponent: str
    home_or_away: Literal["Ev", "Deplasman"]
    result: Literal["G", "M"]
    team_score: int
    opponent_score: int


class InjuryEntry(BaseModel):
    """Takım sakatlık listesi kaydı."""

    player: str
    position: str = ""
    status: str
    detail: str = ""


class TeamInfo(BaseModel):
    """Maç analizine giren takımın yapılandırılmış profili."""

    id: str
    abbreviation: str
    name: str
    record: str = "Bilinmiyor"
    home_record: str = "Bilinmiyor"
    away_record: str = "Bilinmiyor"
    streak: str = "Bilinmiyor"
    avg_points_for: float | None = None
    avg_points_against: float | None = None
    rest_days: int | None = None
    is_back_to_back: bool = False
    injuries: list[InjuryEntry] = Field(default_factory=list)
    recent_games: list[RecentGame] = Field(default_factory=list)


class MarketOdds(BaseModel):
    """ESPN veya The Odds API üzerinden alınan Avrupa ondalık ve Amerikan maç oranları."""

    source: str = "ESPN"
    provider: str = "Bilinmiyor"
    bookmaker_count: int = 0
    spread_details: str = "Veri yok"
    home_spread: float | None = None
    home_spread_odds: float | None = None
    away_spread: float | None = None
    away_spread_odds: float | None = None
    over_under: float | None = None
    over_odds: float | None = None
    under_odds: float | None = None
    home_moneyline: int | None = None
    away_moneyline: int | None = None
    ms1_decimal: float | None = None
    ms2_decimal: float | None = None
    home_implied_prob: float | None = None
    away_implied_prob: float | None = None
    opening_ms1_decimal: float | None = None
    opening_ms2_decimal: float | None = None
    opening_home_spread: float | None = None
    opening_over_under: float | None = None
    line_movement: list[str] = Field(default_factory=list)
    snapshot_updated_at: str | None = None


class MatchContext(BaseModel):
    """Tüm konsey ajanlarına girdi olarak verilen maç bağlamı."""

    game_id: str
    date_str: str
    tipoff_utc: str
    tipoff_tsi: str
    venue: str = "Bilinmiyor"
    status_detail: str = "Planlandı"
    home_team: TeamInfo
    away_team: TeamInfo
    odds: MarketOdds = Field(default_factory=MarketOdds)
    head_to_head: list[str] = Field(default_factory=list)
    news_headlines: list[str] = Field(default_factory=list)
    data_warnings: list[str] = Field(default_factory=list)

    @property
    def matchup_label(self) -> str:
        return f"{self.away_team.abbreviation} @ {self.home_team.abbreviation}"


class TokenUsage(BaseModel):
    """Tek bir LLM çağrısının token, maliyet ve gecikme metriği."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    model_used: str = ""


class AgentOpinion(BaseModel):
    """Tur 1: Uzman analistin ilk görüş çıktısı."""

    agent_id: str = ""
    agent_name: str = ""
    model: str = ""
    picked_winner: str
    home_win_probability: float
    confidence: int
    projected_home_score: int
    projected_away_score: int
    spread_lean: str
    total_lean: str
    key_arguments: list[str] = Field(default_factory=list)
    risk_flags: list[str] = Field(default_factory=list)
    summary: str
    usage: TokenUsage | None = None

    @field_validator("picked_winner")
    @classmethod
    def _clean_winner(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("home_win_probability", mode="before")
    @classmethod
    def _validate_prob(cls, v: Any) -> float:
        return _normalize_probability(float(v))

    @field_validator("confidence", mode="before")
    @classmethod
    def _validate_conf(cls, v: Any) -> int:
        return _clamp_int(v, 1, 10)


class AgentChallenge(BaseModel):
    """Şeytanın Avukatının belirli bir analiste yönelttiği eleştiri."""

    target_agent_id: str
    flaw_identified: str
    counter_question: str


class CritiqueReport(BaseModel):
    """Tur 2A: Şeytanın Avukatı çapraz denetim raporu."""

    agent_id: str = "devils_advocate"
    model: str = ""
    consensus_summary: str
    groupthink_detected: bool
    trap_game_risk: int
    blind_spots: list[str] = Field(default_factory=list)
    agent_challenges: list[AgentChallenge] = Field(default_factory=list)
    contrarian_case: str
    recommended_caution: str
    usage: TokenUsage | None = None

    @field_validator("trap_game_risk", mode="before")
    @classmethod
    def _validate_trap_risk(cls, v: Any) -> int:
        return _clamp_int(v, 0, 100)


class Revision(BaseModel):
    """Tur 2B: Analistin eleştiriye verdiği yanıt ve revizyonu."""

    agent_id: str = ""
    agent_name: str = ""
    model: str = ""
    changed_pick: bool
    original_winner: str
    revised_winner: str
    revised_home_win_probability: float
    revised_confidence: int
    revised_spread_lean: str
    revised_total_lean: str
    response_to_critic: str
    updated_rationale: str
    usage: TokenUsage | None = None

    @field_validator("original_winner", "revised_winner")
    @classmethod
    def _clean_winners(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("revised_home_win_probability", mode="before")
    @classmethod
    def _validate_rev_prob(cls, v: Any) -> float:
        return _normalize_probability(float(v))

    @field_validator("revised_confidence", mode="before")
    @classmethod
    def _validate_rev_conf(cls, v: Any) -> int:
        return _clamp_int(v, 1, 10)


class FinalVerdict(BaseModel):
    """Tur 3: Başantrenörün konsey adına verdiği nihai karar."""

    game_id: str = ""
    matchup: str = ""
    picked_winner: str
    home_win_probability: float
    away_win_probability: float
    confidence_score: int
    confidence_tier: Literal["DÜŞÜK", "ORTA", "YÜKSEK", "ÇOK YÜKSEK"]
    projected_score: str
    best_bet_type: str
    best_bet_pick: str
    spread_verdict: str
    total_verdict: str
    weighted_consensus_home_prob: float = 50.0
    decisive_factors: list[str] = Field(default_factory=list)
    dissenting_opinions: list[str] = Field(default_factory=list)
    risk_warnings: list[str] = Field(default_factory=list)
    executive_summary: str
    model: str = ""
    usage: TokenUsage | None = None

    @field_validator("picked_winner")
    @classmethod
    def _clean_final_winner(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("home_win_probability", "away_win_probability", mode="before")
    @classmethod
    def _validate_probs(cls, v: Any) -> float:
        return _normalize_probability(float(v))

    @field_validator("confidence_score", mode="before")
    @classmethod
    def _validate_score(cls, v: Any) -> int:
        return _clamp_int(v, 1, 100)

    @field_validator("confidence_tier", mode="before")
    @classmethod
    def _normalize_tier(cls, v: Any) -> str:
        text = str(v).strip().upper()
        mapping = {
            "DUSUK": "DÜŞÜK",
            "LOW": "DÜŞÜK",
            "ORTA": "ORTA",
            "MEDIUM": "ORTA",
            "YUKSEK": "YÜKSEK",
            "HIGH": "YÜKSEK",
            "COK YUKSEK": "ÇOK YÜKSEK",
            "ÇOK YUKSEK": "ÇOK YÜKSEK",
            "COK YÜKSEK": "ÇOK YÜKSEK",
            "VERY HIGH": "ÇOK YÜKSEK",
        }
        return mapping.get(text, text if text in {"DÜŞÜK", "ORTA", "YÜKSEK", "ÇOK YÜKSEK"} else "ORTA")

    @model_validator(mode="after")
    def _balance_probabilities(self) -> "FinalVerdict":
        total = self.home_win_probability + self.away_win_probability
        if abs(total - 100.0) > 0.2:
            self.away_win_probability = round(max(0.0, 100.0 - self.home_win_probability), 1)
        return self


class CouncilResult(BaseModel):
    """Bir maç için 3 turlu konsey tartışmasının tam çıktısı."""

    run_id: str
    timestamp_iso: str
    match_context: MatchContext
    round1_opinions: list[AgentOpinion]
    critique: CritiqueReport
    round2_revisions: list[Revision]
    final_verdict: FinalVerdict
    total_cost_usd: float = 0.0
    total_tokens: int = 0
    total_duration_seconds: float = 0.0
    failed_agents: list[str] = Field(default_factory=list)
    is_mock: bool = False


class DailyCouponPick(BaseModel):
    """Final Kombine Masası tarafından ortak kupona seçilen tek maç tercihi."""

    game_id: str
    run_id: str = ""
    match_date: str
    matchup: str
    tipoff_tsi: str = ""
    away_team: str
    home_team: str
    market_type: Literal["MS", "HANDIKAP", "ALT_UST"] = "MS"
    selection: str
    pick_side: Literal["HOME", "AWAY", "OVER", "UNDER"] = "HOME"
    line_value: float | None = None
    odds: float = 1.65
    consensus_score: int = 70
    short_reason: str = ""

    @field_validator("odds", mode="before")
    @classmethod
    def _validate_odds(cls, v: Any) -> float:
        try:
            val = float(v)
        except (TypeError, ValueError):
            return 1.65
        return round(max(1.01, val), 2)

    @field_validator("consensus_score", mode="before")
    @classmethod
    def _validate_consensus(cls, v: Any) -> int:
        return _clamp_int(v, 1, 100)


class EliminatedMatch(BaseModel):
    """Riskli veya bölünmüş olduğu için kombine dışında bırakılan maç."""

    matchup: str
    reason: str


class DailyCouponDecision(BaseModel):
    """8. ajanın (Başantrenör) tüm maçlar arasından ürettiği nihai ortak kombine kupon kararı."""

    title: str = "Günün Ortak NBA Kombinesi"
    risk_mode: Literal["safe", "standard"] = "safe"
    confidence_score: int = 75
    selected_picks: list[DailyCouponPick] = Field(default_factory=list)
    eliminated_matches: list[EliminatedMatch] = Field(default_factory=list)
    council_summary: str

    @field_validator("confidence_score", mode="before")
    @classmethod
    def _validate_conf_score(cls, v: Any) -> int:
        return _clamp_int(v, 1, 100)


class SlateMatchPick(BaseModel):
    """Toplu bülten analizinde uzman ajanın seçtiği tek maç önerisi."""

    matchup: str
    picked_winner: str
    confidence: int = 7
    bet_lean: str = ""
    reason: str = ""

    @field_validator("picked_winner")
    @classmethod
    def _clean_slate_winner(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("confidence", mode="before")
    @classmethod
    def _validate_slate_conf(cls, v: Any) -> int:
        return _clamp_int(v, 1, 10)


class SlateAnalystReport(BaseModel):
    """Tur 1 (Toplu Bülten): Tek çağrıda uzman ajanın tüm gece değerlendirmesi."""

    agent_id: str = ""
    agent_name: str = ""
    model: str = ""
    top_picks: list[SlateMatchPick] = Field(default_factory=list)
    avoid_matches: list[str] = Field(default_factory=list)
    slate_note: str = ""
    usage: TokenUsage | None = None


class SlateMatchRisk(BaseModel):
    """Şeytanın Avukatının toplu bültende tespit ettiği maç riski."""

    matchup: str
    trap_risk: int = 50
    warning: str = ""

    @field_validator("trap_risk", mode="before")
    @classmethod
    def _validate_slate_trap(cls, v: Any) -> int:
        return _clamp_int(v, 0, 100)


class SlateCritiqueReport(BaseModel):
    """Tur 2 (Toplu Bülten): Şeytanın Avukatı eleştiri raporu."""

    agent_id: str = "devils_advocate"
    model: str = ""
    trap_matches: list[SlateMatchRisk] = Field(default_factory=list)
    overrated_picks: list[str] = Field(default_factory=list)
    overall_warning: str = ""
    usage: TokenUsage | None = None


class SlatePairVerdict(BaseModel):
    """Tur 3 (Toplu Bülten): Başantrenörün tek çağrıda ürettiği Güvenli + Standart kupon çifti."""

    safe_coupon: DailyCouponDecision
    standard_coupon: DailyCouponDecision
    eliminated_matches: list[EliminatedMatch] = Field(default_factory=list)
    usage: TokenUsage | None = None
