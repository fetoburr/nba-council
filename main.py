"""NBA Multi-Agent Council CLI giriş noktası (Typer + Rich)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Optional

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.llm_client import OpenRouterClient
from src.nba_data import NBADataCollector
from src.orchestrator import CouncilOrchestrator
from src.reporter import MarkdownReporter
from src.schemas import CouncilResult, load_council_config
from src.tracker import PredictionTracker, get_data_dir, get_db_path

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)

CONFIG_PATH = BASE_DIR / "config" / "agents.yaml"
PROMPTS_DIR = BASE_DIR / "prompts"
DATA_DIR = get_data_dir(BASE_DIR)
_raw_data_dir = os.getenv("DATA_DIR", "").strip()
OUTPUTS_DIR = (DATA_DIR / "outputs") if (_raw_data_dir and _raw_data_dir != "data") else (BASE_DIR / "outputs")
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = get_db_path(BASE_DIR)

app = typer.Typer(
    name="nba-council",
    help="8 farklı yapay zeka modelinin 3 turlu konsey tartışmasıyla NBA maç analiz aracı.",
    add_completion=False,
)
console = Console()


def _render_council_result(result: CouncilResult, report_path: Path | None) -> None:
    """Konsey analiz sonucunu Rich tabloları ve paneli ile terminale basar."""
    mc = result.match_context
    v = result.final_verdict
    c = result.critique
    rev_map = {r.agent_id: r for r in result.round2_revisions}

    mode_badge = " [yellow](MOCK)[/yellow]" if result.is_mock else ""
    console.print()
    console.print(
        Panel.fit(
            f"[bold cyan]{mc.matchup_label}[/bold cyan]{mode_badge}\n"
            f"Tarih/Saat: [white]{mc.tipoff_tsi}[/white] | Salon: [white]{mc.venue}[/white]\n"
            f"Deplasman ({mc.away_team.abbreviation}): [white]{mc.away_team.record}[/white] (Seri: {mc.away_team.streak})  |  "
            f"Ev Sahibi ({mc.home_team.abbreviation}): [white]{mc.home_team.record}[/white] (Seri: {mc.home_team.streak})\n"
            f"Piyasa: [white]{mc.odds.spread_details}[/white] | Alt/Üst: [white]{mc.odds.over_under or 'Veri yok'}[/white]",
            title="NBA Maç Özeti",
            border_style="cyan",
        )
    )

    vote_table = Table(title="Konsey Oylama Tablosu (Tur 1 → Tur 2)", show_lines=True)
    vote_table.add_column("Uzman Ajan", style="bold")
    vote_table.add_column("Model", style="dim")
    vote_table.add_column("Tur 1", justify="center")
    vote_table.add_column("Tur 1 Ev %", justify="center")
    vote_table.add_column("Tur 2", justify="center")
    vote_table.add_column("Tur 2 Ev %", justify="center")
    vote_table.add_column("Değişim", justify="center")

    for op in result.round1_opinions:
        rev = rev_map.get(op.agent_id)
        r2_pick = rev.revised_winner if rev else op.picked_winner
        r2_prob = f"%{rev.revised_home_win_probability:.1f} ({rev.revised_confidence}/10)" if rev else "-"
        changed_txt = "[yellow]EVET[/yellow]" if (rev and rev.changed_pick) else "Hayır"
        vote_table.add_row(
            op.agent_name,
            op.model,
            f"[bold]{op.picked_winner}[/bold]",
            f"%{op.home_win_probability:.1f} ({op.confidence}/10)",
            f"[bold green]{r2_pick}[/bold green]",
            r2_prob,
            changed_txt,
        )
    console.print(vote_table)

    console.print(
        Panel(
            f"[bold]Sürü Psikolojisi:[/bold] {'EVET' if c.groupthink_detected else 'Hayır'}  |  "
            f"[bold]Tuzak Maç Riski:[/bold] {c.trap_game_risk}/100\n"
            f"[bold]Karşıt Senaryo:[/bold] {c.contrarian_case}\n"
            f"[bold]İhtiyat Önerisi:[/bold] {c.recommended_caution}",
            title=f"Tur 2A — Şeytanın Avukatı ({c.model})",
            border_style="yellow",
        )
    )

    factors_txt = "\n".join(f"• {f}" for f in v.decisive_factors) or "• Belirtilmedi"
    warnings_txt = "\n".join(f"⚠ {w}" for w in v.risk_warnings) or "• Ek kritik uyarı yok"
    console.print(
        Panel(
            f"[bold green]NİHAİ TERCİH: {v.picked_winner}[/bold green]  |  "
            f"[bold]Güven:[/bold] {v.confidence_score}/100 ({v.confidence_tier})\n"
            f"[bold]Olasılık:[/bold] {mc.home_team.abbreviation} %{v.home_win_probability:.1f}  -  "
            f"{mc.away_team.abbreviation} %{v.away_win_probability:.1f} "
            f"(Ağırlıklı Uzlaşı Ev: %{v.weighted_consensus_home_prob:.1f})\n"
            f"[bold]Skor Projeksiyonu:[/bold] {v.projected_score}\n"
            f"[bold]En İyi Bahis:[/bold] {v.best_bet_type} → [bold cyan]{v.best_bet_pick}[/bold cyan]\n"
            f"[bold]Handikap / Toplam:[/bold] {v.spread_verdict} | {v.total_verdict}\n\n"
            f"[bold]Yönetici Özeti:[/bold]\n{v.executive_summary}\n\n"
            f"[bold]Belirleyici Faktörler:[/bold]\n{factors_txt}\n\n"
            f"[bold]Risk Uyarıları:[/bold]\n{warnings_txt}",
            title=f"Tur 3 — Başantrenör Nihai Kararı ({v.model})",
            border_style="green",
        )
    )

    meta_parts = [
        f"Çalıştırma ID: [bold]{result.run_id}[/bold]",
        f"Süre: {result.total_duration_seconds:.1f} sn",
        f"Token: {result.total_tokens}",
        f"Tahmini Maliyet: ${result.total_cost_usd:.4f}",
    ]
    if report_path:
        meta_parts.append(f"Rapor: [cyan]{report_path}[/cyan]")
    console.print(" | ".join(meta_parts))

    if result.failed_agents:
        console.print("[yellow]Uyarı - Hata alan veya yedeğe düşen çağrılar:[/yellow]")
        for fa in result.failed_agents:
            console.print(f"  [dim]- {fa}[/dim]")


@app.command("maclar")
def cmd_maclar(
    tarih: Optional[str] = typer.Option(None, "--tarih", help="Maç tarihi (YYYY-AA-GG). Boş bırakılırsa yaklaşan 36 saatlik bülten."),
) -> None:
    """Yaklaşan 36 saatlik veya belirtilen tarihin gerçek NBA maç bültenini listeler."""
    collector = NBADataCollector()
    with console.status("[cyan]ESPN ve The Odds API üzerinden gerçek NBA bülteni çekiliyor...[/cyan]"):
        try:
            if tarih:
                games = asyncio.run(collector.list_games(date_str=tarih))
            else:
                games, _ = asyncio.run(collector.fetch_upcoming_games(hours_ahead=36))
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Hata:[/red] Maç listesi alınamadı: {exc}")
            raise typer.Exit(code=1)

    if not games:
        console.print("[yellow]Belirtilen tarih için NBA maçı bulunamadı.[/yellow]")
        return

    table = Table(title=f"NBA Maç Bülteni ({tarih or 'Bugün'})", show_lines=True)
    table.add_column("Maç ID", style="dim")
    table.add_column("Deplasman", style="bold")
    table.add_column("Ev Sahibi", style="bold")
    table.add_column("Başlangıç (TSİ)")
    table.add_column("Handikap")
    table.add_column("Alt/Üst", justify="center")
    table.add_column("Durum")

    for g in games:
        away_txt = f"{g['away_abbr']} ({g['away_record']})"
        home_txt = f"{g['home_abbr']} ({g['home_record']})"
        ou_txt = str(g["over_under"]) if g.get("over_under") is not None else "-"
        table.add_row(
            g["game_id"],
            away_txt,
            home_txt,
            g["tipoff_tsi"],
            g.get("spread") or "-",
            ou_txt,
            g["status"],
        )

    console.print(table)
    console.print("[dim]Analiz başlatmak için: python main.py analiz <DEP> <EV>[/dim]")


@app.command("analiz")
def cmd_analiz(
    takim1: str = typer.Argument(..., help="İlk takım adı/kısaltması veya 'LAL @ BOS' formatında eşleşme."),
    takim2: Optional[str] = typer.Argument(None, help="İkinci takım adı veya kısaltması (opsiyonel)."),
    tarih: Optional[str] = typer.Option(None, "--tarih", help="Maç tarihi (YYYY-AA-GG)."),
    profile: str = typer.Option("production", "--profile", "--profil", help="Model profili (production veya budget)."),
    mock: bool = typer.Option(False, "--mock", help="OpenRouter/ESPN çağrısı yapmadan simülasyon modunda çalıştır."),
    kaydet: bool = typer.Option(True, "--kaydet/--kaydetme", help="Markdown raporunu ve SQLite kaydını sakla."),
) -> None:
    """Seçilen NBA maçı için 8 ajanlı 3 turlu konsey analizi çalıştırır."""
    try:
        config = load_council_config(CONFIG_PATH).for_profile(profile)
    except ValueError as exc:
        console.print(f"[red]Profil Hatası:[/red] {exc}")
        raise typer.Exit(code=1)
    collector = NBADataCollector()

    try:
        llm_client = OpenRouterClient(
            timeout_seconds=config.defaults.timeout_seconds,
            max_retries=config.defaults.max_retries,
            max_tokens=config.defaults.max_tokens,
            max_concurrency=config.defaults.max_concurrency,
            mock_mode=mock,
        )
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Yapılandırma Hatası:[/red] {exc}")
        raise typer.Exit(code=1)

    async def _run_pipeline() -> CouncilResult:
        try:
            with console.status("[cyan]Gerçek maç verileri toplanıyor...[/cyan]") as status:
                match_context = await collector.fetch_match_context(
                    team1=takim1,
                    team2=takim2,
                    date_str=tarih,
                )
                orchestrator = CouncilOrchestrator(
                    config=config,
                    llm_client=llm_client,
                    prompts_dir=PROMPTS_DIR,
                )
                return await orchestrator.run(
                    match_context=match_context,
                    on_progress=lambda msg: status.update(f"[cyan]{msg}[/cyan]"),
                    is_mock=mock,
                )
        finally:
            await llm_client.aclose()

    try:
        result = asyncio.run(_run_pipeline())
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Analiz Başarısız:[/red] {exc}")
        raise typer.Exit(code=1)

    report_path: Path | None = None
    if kaydet:
        reporter = MarkdownReporter(OUTPUTS_DIR)
        report_path, _ = reporter.save_report(result)
        tracker = PredictionTracker(DB_PATH)
        tracker.save_run(result, str(report_path))

    _render_council_result(result, report_path)


@app.command("gunluk")
def cmd_gunluk(
    tarih: Optional[str] = typer.Option(None, "--tarih", help="Maç tarihi (YYYY-AA-GG)."),
    limit: int = typer.Option(3, "--limit", min=1, max=15, help="Analiz edilecek maksimum maç sayısı."),
    profile: str = typer.Option("production", "--profile", "--profil", help="Model profili (production veya budget)."),
    mock: bool = typer.Option(False, "--mock", help="Simülasyon modunda çalıştır."),
) -> None:
    """Bültendeki maçları sırayla konsey analizinden geçirip günlük özet tablosu üretir."""
    try:
        config = load_council_config(CONFIG_PATH).for_profile(profile)
    except ValueError as exc:
        console.print(f"[red]Profil Hatası:[/red] {exc}")
        raise typer.Exit(code=1)
    collector = NBADataCollector()

    try:
        llm_client = OpenRouterClient(
            timeout_seconds=config.defaults.timeout_seconds,
            max_retries=config.defaults.max_retries,
            max_tokens=config.defaults.max_tokens,
            max_concurrency=config.defaults.max_concurrency,
            mock_mode=mock,
        )
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Yapılandırma Hatası:[/red] {exc}")
        raise typer.Exit(code=1)

    reporter = MarkdownReporter(OUTPUTS_DIR)
    tracker = PredictionTracker(DB_PATH)

    async def _run_batch() -> list[tuple[CouncilResult, Path]]:
        results: list[tuple[CouncilResult, Path]] = []
        try:
            if tarih:
                games = await collector.list_games(date_str=tarih)
            else:
                games, _ = await collector.fetch_upcoming_games(hours_ahead=36)
            selected = games[:limit]
            if not selected:
                return []

            orchestrator = CouncilOrchestrator(config=config, llm_client=llm_client, prompts_dir=PROMPTS_DIR)
            for idx, game in enumerate(selected, start=1):
                label = f"{game['away_abbr']} @ {game['home_abbr']}"
                with console.status(f"[cyan]({idx}/{len(selected)}) {label} konsey analizi yapılıyor...[/cyan]") as st:
                    mc = await collector.fetch_match_context(
                        team1=game["away_abbr"],
                        team2=game["home_abbr"],
                        date_str=game.get("match_date") or tarih,
                    )
                    res = await orchestrator.run(
                        match_context=mc,
                        on_progress=lambda msg, lbl=label: st.update(f"[cyan]{lbl} — {msg}[/cyan]"),
                        is_mock=mock,
                    )
                    rep_path, _ = reporter.save_report(res)
                    tracker.save_run(res, str(rep_path))
                    results.append((res, rep_path))
            return results
        finally:
            await llm_client.aclose()

    try:
        batch_results = asyncio.run(_run_batch())
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Toplu Analiz Hatası:[/red] {exc}")
        raise typer.Exit(code=1)

    if not batch_results:
        console.print("[yellow]Analiz edilecek maç bulunamadı.[/yellow]")
        return

    summary_table = Table(title="Günlük NBA Konsey Özeti", show_lines=True)
    summary_table.add_column("Run ID", style="dim")
    summary_table.add_column("Eşleşme", style="bold")
    summary_table.add_column("Nihai Tercih", justify="center", style="bold green")
    summary_table.add_column("Güven", justify="center")
    summary_table.add_column("En İyi Bahis")
    summary_table.add_column("Maliyet", justify="right")

    for res, _ in batch_results:
        v = res.final_verdict
        summary_table.add_row(
            res.run_id,
            res.match_context.matchup_label,
            v.picked_winner,
            f"{v.confidence_score}/100 ({v.confidence_tier})",
            f"{v.best_bet_type}: {v.best_bet_pick}",
            f"${res.total_cost_usd:.4f}",
        )
    console.print(summary_table)


@app.command("sonuc")
def cmd_sonuc(
    kimlik: str = typer.Argument(..., help="Konsey Run ID (veya öneki) ya da ESPN Game ID."),
    deplasman_skor: int = typer.Argument(..., help="Deplasman takımının maç sonu skoru."),
    ev_skor: int = typer.Argument(..., help="Ev sahibi takımın maç sonu skoru."),
) -> None:
    """Bir tahminin gerçekleşen maç skorunu manuel girerek isabet karnesini günceller."""
    tracker = PredictionTracker(DB_PATH)
    try:
        outcome = tracker.record_result(kimlik, away_score=deplasman_skor, home_score=ev_skor)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]Hata:[/red] {exc}")
        raise typer.Exit(code=1)

    badge = "[bold green]TUTTU[/bold green]" if outcome["is_correct"] else "[bold red]YATTI[/bold red]"
    console.print(
        f"Sonuç işlendi ({outcome['run_id']}): [bold]{outcome['matchup']}[/bold] | "
        f"Skor: {outcome['score']} | Konsey Tahmini: {outcome['picked_winner']} → {badge}"
    )


@app.command("sonuclari-guncelle")
def cmd_sonuclari_guncelle(
    tarih: Optional[str] = typer.Option(None, "--tarih", help="Kontrol edilecek tarih (YYYY-AA-GG)."),
) -> None:
    """Sonucu girilmemiş tahminleri ESPN canlı skorlarıyla otomatik eşleştirip kapatır."""
    tracker = PredictionTracker(DB_PATH)
    pending = tracker.get_pending_runs(date_str=tarih, include_mock=False)
    if not pending:
        console.print("[yellow]Kapatılmayı bekleyen canlı (gerçek) tahmin kaydı bulunamadı.[/yellow]")
        return

    collector = NBADataCollector()
    dates_to_fetch = sorted({r["match_date"] for r in pending})
    settled_count = 0

    async def _fetch_all() -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for d in dates_to_fetch:
            out[d] = await collector.fetch_completed_scores(d)
        return out

    try:
        with console.status("[cyan]ESPN tamamlanan maç skorları kontrol ediliyor...[/cyan]"):
            scores_by_date = asyncio.run(_fetch_all())
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]ESPN Skor Hatası:[/red] {exc}")
        raise typer.Exit(code=1)

    for run in pending:
        completed = scores_by_date.get(run["match_date"], [])
        match = next(
            (
                g
                for g in completed
                if g["game_id"] == run["game_id"]
                or (g["away_abbr"] == run["away_team"] and g["home_abbr"] == run["home_team"])
            ),
            None,
        )
        if match:
            outcome = tracker.record_result(run["run_id"], match["away_score"], match["home_score"])
            settled_count += 1
            durum = "[green]TUTTU[/green]" if outcome["is_correct"] else "[red]YATTI[/red]"
            console.print(f"• {outcome['matchup']} ({outcome['score']}) → {durum}")

    console.print(f"[cyan]Toplam {settled_count} tahmin sonucu güncellendi.[/cyan]")


@app.command("karne")
def cmd_karne(
    mock_dahil: bool = typer.Option(False, "--mock-dahil", help="Mock simülasyon kayıtlarını karneye dahil et."),
    limit: int = typer.Option(15, "--limit", min=1, max=100, help="Gösterilecek son tahmin sayısı."),
) -> None:
    """Konsey ve 6 analist modelinin tarihsel isabet karnesini gösterir."""
    tracker = PredictionTracker(DB_PATH)
    summary = tracker.get_council_summary(include_mock=mock_dahil)
    leaderboard = tracker.get_model_leaderboard(include_mock=mock_dahil)
    recent = tracker.get_recent_runs(limit=limit, include_mock=mock_dahil)

    console.print(
        Panel.fit(
            f"[bold]Toplam Analiz:[/bold] {summary['total_runs']}  |  "
            f"[bold]Sonuçlanan:[/bold] {summary['settled_runs']}  |  "
            f"[bold]Bekleyen:[/bold] {summary['pending_runs']}\n"
            f"[bold]Konsey İsabeti:[/bold] [green]{summary['correct_runs']}/{summary['settled_runs']} "
            f"(%{summary['hit_rate']:.1f})[/green]\n"
            f"[bold]Toplam Token:[/bold] {summary['total_tokens']}  |  "
            f"[bold]Toplam Maliyet:[/bold] ${summary['total_cost_usd']:.4f}",
            title="NBA Konsey Genel Karnesi",
            border_style="cyan",
        )
    )

    if leaderboard:
        lb_table = Table(title="Model & Ajan İsabet Sıralaması (Tur 1 vs Tur 2)", show_lines=True)
        lb_table.add_column("Ajan", style="bold")
        lb_table.add_column("Model", style="dim")
        lb_table.add_column("Sonuçlanan", justify="center")
        lb_table.add_column("Tur 1 İsabet", justify="center")
        lb_table.add_column("Tur 2 İsabet", justify="center")
        lb_table.add_column("Oy Değişimi", justify="center")
        lb_table.add_column("Ort. Güven", justify="center")

        for row in leaderboard:
            lb_table.add_row(
                row["agent_name"],
                row["model"],
                str(row["settled_picks"]),
                f"{row['r1_hits']}/{row['settled_picks']} (%{row['r1_rate']:.1f})",
                f"{row['r2_hits']}/{row['settled_picks']} (%{row['r2_rate']:.1f})",
                str(row["pick_changes"]),
                f"{row['avg_confidence']:.1f}/10",
            )
        console.print(lb_table)

    if recent:
        rec_table = Table(title=f"Son {len(recent)} Konsey Tahmini", show_lines=True)
        rec_table.add_column("Run ID", style="dim")
        rec_table.add_column("Tarih")
        rec_table.add_column("Maç", style="bold")
        rec_table.add_column("Tahmin", justify="center")
        rec_table.add_column("Güven", justify="center")
        rec_table.add_column("Gerçek Skor", justify="center")
        rec_table.add_column("Durum", justify="center")

        for r in recent:
            if r["actual_winner"] is None:
                skor_txt = "-"
                durum_txt = "[yellow]BEKLİYOR[/yellow]"
            else:
                skor_txt = f"{r['away_team']} {r['actual_away_score']} - {r['home_team']} {r['actual_home_score']}"
                durum_txt = "[bold green]TUTTU[/bold green]" if r["is_correct"] else "[bold red]YATTI[/bold red]"
            mock_mark = " (M)" if r["is_mock"] else ""
            rec_table.add_row(
                r["run_id"],
                r["match_date"],
                f"{r['matchup']}{mock_mark}",
                r["picked_winner"],
                f"{r['confidence_score']}/100",
                skor_txt,
                durum_txt,
            )
        console.print(rec_table)
    else:
        console.print("[dim]Henüz kayıtlı tahmin bulunmuyor.[/dim]")


@app.command("ajanlar")
def cmd_ajanlar(
    profile: str = typer.Option("production", "--profile", "--profil", help="Model profili (production veya budget)."),
) -> None:
    """config/agents.yaml içindeki 8 konsey ajanını ve seçili profilin model yapılandırmasını listeler."""
    try:
        config = load_council_config(CONFIG_PATH).for_profile(profile)
    except ValueError as exc:
        console.print(f"[red]Profil Hatası:[/red] {exc}")
        raise typer.Exit(code=1)
    phase_labels = {
        "analyst": "Tur 1 & 2B (Analist)",
        "critic": "Tur 2A (Eleştirmen)",
        "judge": "Tur 3 (Nihai Hakem)",
    }

    table = Table(title=f"NBA Multi-Agent Council — 8 Ajan Yapılandırması (Profil: {config.default_profile})", show_lines=True)
    table.add_column("ID", style="dim")
    table.add_column("Rol Adı", style="bold")
    table.add_column("Faz")
    table.add_column("Birincil Model", style="cyan")
    table.add_column("Yedek Model", style="dim")
    table.add_column("Temp", justify="center")
    table.add_column("Ağırlık", justify="center")

    for agent in config.agents:
        table.add_row(
            agent.id,
            agent.name,
            phase_labels.get(agent.phase, agent.phase),
            agent.model,
            agent.fallback_model or "-",
            f"{agent.temperature:.2f}",
            f"{agent.weight:.2f}",
        )
    console.print(table)


if __name__ == "__main__":
    app()
