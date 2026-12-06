"""Zengin Türkçe Markdown maç raporu ve JSON çıktı üreticisi."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.schemas import CouncilResult

TSI_TZ = timezone(timedelta(hours=3))


class MarkdownReporter:
    """Konsey tartışma sonuçlarını tarihli klasörlere raporlar."""

    def __init__(self, outputs_dir: Path) -> None:
        self.outputs_dir = outputs_dir

    def save_report(self, result: CouncilResult) -> tuple[Path, Path]:
        """rapor.md ve konsey_verisi.json dosyalarını oluşturur; dosya yollarını döndürür."""
        mc = result.match_context
        date_folder = mc.date_str or datetime.now(TSI_TZ).strftime("%Y-%m-%d")
        time_stamp = datetime.now(TSI_TZ).strftime("%H%M%S")
        folder_name = f"{mc.away_team.abbreviation}_vs_{mc.home_team.abbreviation}_{time_stamp}"
        target_dir = self.outputs_dir / date_folder / folder_name
        target_dir.mkdir(parents=True, exist_ok=True)

        report_path = target_dir / "rapor.md"
        json_path = target_dir / "konsey_verisi.json"
        context_path = target_dir / "match_context.json"

        report_path.write_text(self.render_markdown(result), encoding="utf-8")
        json_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        context_path.write_text(mc.model_dump_json(indent=2), encoding="utf-8")
        return report_path, json_path

    @staticmethod
    def render_markdown(result: CouncilResult) -> str:
        """CouncilResult nesnesini okunaklı Türkçe Markdown raporuna dönüştürür."""
        mc = result.match_context
        v = result.final_verdict
        c = result.critique
        rev_map = {r.agent_id: r for r in result.round2_revisions}

        lines: list[str] = []
        mode_tag = " [MOCK SİMÜLASYON]" if result.is_mock else ""
        lines.append(f"# NBA Multi-Agent Council Maç Raporu: {mc.matchup_label}{mode_tag}")
        lines.append("")
        lines.append(f"- **Çalıştırma ID:** `{result.run_id}`")
        lines.append(f"- **Tarih / Saat (TSİ):** {mc.tipoff_tsi}")
        lines.append(f"- **Salon:** {mc.venue}")
        lines.append(f"- **ESPN Maç ID:** `{mc.game_id}`")
        lines.append(f"- **Toplam Maliyet / Token / Süre:** `${result.total_cost_usd:.4f}` | `{result.total_tokens}` token | `{result.total_duration_seconds:.1f} sn`")
        lines.append("")

        # Başantrenör Nihai Karar Özeti
        lines.append("## 1. Başantrenör Nihai Kararı (Tur 3)")
        lines.append("")
        lines.append(f"> **Nihai Tercih:** **{v.picked_winner}** | **Güven:** `{v.confidence_score}/100 ({v.confidence_tier})`")
        lines.append("> ")
        lines.append(f"> **Önerilen En İyi Bahis:** `{v.best_bet_type}` → **{v.best_bet_pick}**")
        lines.append("")
        lines.append(f"- **Ev Sahibi ({mc.home_team.abbreviation}) Kazanma Olasılığı:** `%{v.home_win_probability:.1f}` (Ağırlıklı Uzlaşı: `%{v.weighted_consensus_home_prob:.1f}`)")
        lines.append(f"- **Deplasman ({mc.away_team.abbreviation}) Kazanma Olasılığı:** `%{v.away_win_probability:.1f}`")
        lines.append(f"- **Skor Projeksiyonu:** `{v.projected_score}`")
        lines.append(f"- **Handikap Değerlendirmesi:** {v.spread_verdict}")
        lines.append(f"- **Toplam Sayı Değerlendirmesi:** {v.total_verdict}")
        lines.append("")
        lines.append(f"**Yönetici Özeti:** {v.executive_summary}")
        lines.append("")

        if v.decisive_factors:
            lines.append("### Kararı Belirleyen Ana Faktörler")
            for factor in v.decisive_factors:
                lines.append(f"- {factor}")
            lines.append("")

        if v.dissenting_opinions:
            lines.append("### Azınlık / Karşıt Görüşler")
            for dissent in v.dissenting_opinions:
                lines.append(f"- {dissent}")
            lines.append("")

        if v.risk_warnings:
            lines.append("### Maç Öncesi Risk Uyarıları")
            for warn in v.risk_warnings:
                lines.append(f"- ⚠️ {warn}")
            lines.append("")

        # Maç Bağlamı Özeti
        lines.append("## 2. Maç Verisi & Piyasa Özeti")
        lines.append("")
        lines.append("| Metrik | Deplasman (" + mc.away_team.abbreviation + ") | Ev Sahibi (" + mc.home_team.abbreviation + ") |")
        lines.append("| :--- | :--- | :--- |")
        lines.append(f"| Takım | {mc.away_team.name} | {mc.home_team.name} |")
        lines.append(f"| Genel Derece | {mc.away_team.record} | {mc.home_team.record} |")
        lines.append(f"| İç / Dış Saha | Deplasman: {mc.away_team.away_record} | İç Saha: {mc.home_team.home_record} |")
        lines.append(f"| Seri | {mc.away_team.streak} | {mc.home_team.streak} |")
        lines.append(
            f"| Maç Başına Atılan / Yenen | {mc.away_team.avg_points_for or '-'} / {mc.away_team.avg_points_against or '-'} | "
            f"{mc.home_team.avg_points_for or '-'} / {mc.home_team.avg_points_against or '-'} |"
        )
        lines.append(
            f"| Dinlenme / B2B | {mc.away_team.rest_days if mc.away_team.rest_days is not None else '-'} gün "
            f"({'EVET (B2B)' if mc.away_team.is_back_to_back else 'Hayır'}) | "
            f"{mc.home_team.rest_days if mc.home_team.rest_days is not None else '-'} gün "
            f"({'EVET (B2B)' if mc.home_team.is_back_to_back else 'Hayır'}) |"
        )
        lines.append("")
        lines.append(
            f"- **Piyasa Oranları ({mc.odds.provider}):** "
            f"MS 1 (`{mc.home_team.abbreviation}`): `{mc.odds.ms1_decimal or '-'}` | "
            f"MS 2 (`{mc.away_team.abbreviation}`): `{mc.odds.ms2_decimal or '-'}` | "
            f"Handikap `{mc.odds.spread_details}` (Ev: `{mc.odds.home_spread_odds or '-'}` / Dep: `{mc.odds.away_spread_odds or '-'}`) | "
            f"Alt/Üst `{mc.odds.over_under or 'Veri yok'}` (Üst: `{mc.odds.over_odds or '-'}` / Alt: `{mc.odds.under_odds or '-'}`)"
        )
        if mc.odds.line_movement:
            lines.append(f"- **Oran Hareketleri (Açılış → Güncel):** {' | '.join(mc.odds.line_movement)}")
        lines.append("")

        if mc.home_team.injuries or mc.away_team.injuries:
            lines.append("### Sakatlık Raporu")
            for label, inj_list in [
                (mc.away_team.abbreviation, mc.away_team.injuries),
                (mc.home_team.abbreviation, mc.home_team.injuries),
            ]:
                if inj_list:
                    lines.append(f"- **{label}:**")
                    for inj in inj_list:
                        pos = f" ({inj.position})" if inj.position else ""
                        det = f" — {inj.detail}" if inj.detail else ""
                        lines.append(f"  - `{inj.status}` {inj.player}{pos}{det}")
            lines.append("")

        if mc.data_warnings:
            lines.append("### Veri Uyarıları")
            for dw in mc.data_warnings:
                lines.append(f"- {dw}")
            lines.append("")

        # Tur 1 vs Tur 2 Oylama Tablosu
        lines.append("## 3. Konsey Oylaması (Tur 1 → Tur 2)")
        lines.append("")
        lines.append("| Uzman Ajan | Model | Tur 1 Seçim | Tur 1 Ev % (Güven) | Tur 2 Seçim | Tur 2 Ev % (Güven) | Değişim |")
        lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: |")
        for op in result.round1_opinions:
            rev = rev_map.get(op.agent_id)
            r2_pick = rev.revised_winner if rev else op.picked_winner
            r2_prob = f"%{rev.revised_home_win_probability:.1f}" if rev else f"%{op.home_win_probability:.1f}"
            r2_conf = f"{rev.revised_confidence}/10" if rev else f"{op.confidence}/10"
            changed = "EVET" if (rev and rev.changed_pick) else "Hayır"
            lines.append(
                f"| {op.agent_name} | `{op.model}` | **{op.picked_winner}** | "
                f"%{op.home_win_probability:.1f} ({op.confidence}/10) | **{r2_pick}** | "
                f"{r2_prob} ({r2_conf}) | {changed} |"
            )
        lines.append("")

        # Tur 1 Uzman Raporları
        lines.append("## 4. Tur 1 — Uzman Analist Görüşleri")
        lines.append("")
        for op in result.round1_opinions:
            lines.append(f"### {op.agent_name} (`{op.model}`)")
            lines.append(
                f"- **Tahmin:** **{op.picked_winner}** | **Tahmini Skor:** {mc.home_team.abbreviation} {op.projected_home_score} - "
                f"{mc.away_team.abbreviation} {op.projected_away_score} | **Handikap:** `{op.spread_lean}` | **Toplam:** `{op.total_lean}`"
            )
            lines.append(f"- **Özet:** {op.summary}")
            for arg in op.key_arguments:
                lines.append(f"  - ✓ {arg}")
            for flag in op.risk_flags:
                lines.append(f"  - ⚑ Risk: {flag}")
            lines.append("")

        # Tur 2A Şeytanın Avukatı
        lines.append("## 5. Tur 2A — Şeytanın Avukatı Çapraz Denetimi")
        lines.append("")
        lines.append(f"- **Model:** `{c.model}`")
        lines.append(f"- **Sürü Psikolojisi (Groupthink) Tespiti:** {'EVET' if c.groupthink_detected else 'Hayır'}")
        lines.append(f"- **Tuzak Maç Riski:** `{c.trap_game_risk}/100`")
        lines.append(f"- **Uzlaşı Özeti:** {c.consensus_summary}")
        lines.append(f"- **Karşıt Senaryo (Contrarian Case):** {c.contrarian_case}")
        lines.append(f"- **İhtiyat Önerisi:** {c.recommended_caution}")
        if c.blind_spots:
            lines.append("- **Tespit Edilen Kör Noktalar:**")
            for bs in c.blind_spots:
                lines.append(f"  - {bs}")
        if c.agent_challenges:
            lines.append("- **Ajanlara Yöneltilen Karşı Sorular:**")
            for ch in c.agent_challenges:
                lines.append(f"  - **`{ch.target_agent_id}`:** {ch.flaw_identified} → *Soru:* {ch.counter_question}")
        lines.append("")

        # Tur 2B Savunma ve Revizyonlar
        lines.append("## 6. Tur 2B — Analist Savunmaları ve Revizyonlar")
        lines.append("")
        for rev in result.round2_revisions:
            lines.append(f"### {rev.agent_name} (`{rev.model}`)")
            lines.append(f"- **Karar:** {rev.original_winner} → **{rev.revised_winner}** (`%{rev.revised_home_win_probability:.1f}`, Güven `{rev.revised_confidence}/10`)")
            lines.append(f"- **Eleştiriye Yanıt:** {rev.response_to_critic}")
            lines.append(f"- **Güncel Gerekçe:** {rev.updated_rationale}")
            lines.append("")

        # Maliyet ve Performans Tablosu
        lines.append("## 7. Model Maliyet ve Performans Dökümü")
        lines.append("")
        lines.append("| Tur / Ajan | Kullanılan Model | Token | Gecikme (ms) | Tahmini Maliyet (USD) |")
        lines.append("| :--- | :--- | :---: | :---: | :---: |")
        for op in result.round1_opinions:
            if op.usage:
                lines.append(
                    f"| Tur 1: {op.agent_name} | `{op.usage.model_used}` | {op.usage.total_tokens} | {op.usage.latency_ms} | `${op.usage.cost_usd:.5f}` |"
                )
        if c.usage:
            lines.append(
                f"| Tur 2A: Şeytanın Avukatı | `{c.usage.model_used}` | {c.usage.total_tokens} | {c.usage.latency_ms} | `${c.usage.cost_usd:.5f}` |"
            )
        for rev in result.round2_revisions:
            if rev.usage:
                lines.append(
                    f"| Tur 2B: {rev.agent_name} | `{rev.usage.model_used}` | {rev.usage.total_tokens} | {rev.usage.latency_ms} | `${rev.usage.cost_usd:.5f}` |"
                )
        if v.usage:
            lines.append(
                f"| Tur 3: Başantrenör | `{v.usage.model_used}` | {v.usage.total_tokens} | {v.usage.latency_ms} | `${v.usage.cost_usd:.5f}` |"
            )
        lines.append("")

        if result.failed_agents:
            lines.append("### Hata Alan / Yedeğe Düşen Ajanlar")
            for fa in result.failed_agents:
                lines.append(f"- {fa}")
            lines.append("")

        return "\n".join(lines)
