/* NBA Multi-Agent Council — Tam Otomatik Çift Kupon & 100 TL Kasa SPA */

const state = {
  profile: localStorage.getItem("nba_profile") || "free",
  mockLlm: localStorage.getItem("nba_mock_llm") === "true",
  hasOpenRouterKey: false,
  activeJobId: null,
  pollTimer: null,
  couponsMap: {},
  editingLegId: null,
  chartFilter: "all",
  bankrollData: null,
  bankrollChart: null,
};

function escapeHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showToast(message, type = "info") {
  const container = document.getElementById("toast-container");
  const colors = {
    info: "border-slate-700 bg-slate-900 text-slate-100",
    success: "border-emerald-500/50 bg-emerald-950/90 text-emerald-100",
    error: "border-red-500/50 bg-red-950/90 text-red-100",
    warn: "border-amber-500/50 bg-amber-950/90 text-amber-100",
  };
  const el = document.createElement("div");
  el.className = `rounded-xl border px-4 py-3 text-xs font-medium shadow-xl backdrop-blur ${colors[type] || colors.info}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (resp.status === 401) {
    window.location.href = "/login";
    throw new Error("Oturum süresi doldu, giriş ekranına yönlendiriliyor.");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `İstek hatası (${resp.status})`);
  }
  return data;
}

function openModal(id) {
  const el = document.getElementById(id);
  el.classList.remove("hidden");
  el.classList.add("flex");
}

function closeModal(id) {
  const el = document.getElementById(id);
  el.classList.add("hidden");
  el.classList.remove("flex");
}

/* --- Sekme Yönetimi --- */

function switchTab(tabId) {
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === tabId);
  });

  if (tabId === "tab-today") loadTodayCoupons();
  if (tabId === "tab-history") loadHistoryAndBankroll();
  if (tabId === "tab-settings") {
    loadSettings();
    loadLeaderboard();
  }
}

function updateHeaderBadge() {
  const badge = document.getElementById("header-mode-badge");
  const modeTxt = state.mockLlm ? "AI Mock Mod" : "Canlı AI";
  badge.textContent = `${state.profile.toUpperCase()} • ${modeTxt}`;
}

/* --- Başlangıç --- */

async function initApp() {
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  try {
    const settings = await apiFetch("/api/settings");
    applySettingsToDom(settings);
  } catch (err) {
    showToast(`Sunucu bağlantı hatası: ${err.message}`, "error");
  }

  updateHeaderBadge();
  await loadTodayCoupons();

  setInterval(() => {
    const activeTab = document.querySelector(".tab-panel.active")?.id;
    if (activeTab === "tab-today" && !state.activeJobId) loadTodayCoupons();
    if (activeTab === "tab-history") loadHistoryAndBankroll();
  }, 30000);
}

/* --- Sekme 1: Günün Kuponları (Otomatik Çift Kupon) --- */

async function loadTodayCoupons() {
  try {
    const data = await apiFetch("/api/daily-coupon/today");
    renderBankrollStrip(data.bankroll);
    renderSlateAlertsAndSummary(data.upcoming_games || [], data.slate_errors || []);

    if (data.active_job && data.active_job.status === "running") {
      startPairJobPolling(data.active_job.job_id);
    }

    renderTodayPair(data.safe_coupon, data.standard_coupon);
  } catch (err) {
    renderSlateAlertsAndSummary([], [`Sunucu veya veri kaynağı hatası: ${err.message}`]);
    showToast(`Günün kuponları yüklenemedi: ${err.message}`, "error");
  }
}

function renderBankrollStrip(b) {
  if (!b) return;
  document.getElementById("strip-starting-tl").textContent = `${Number(b.starting_bankroll_tl).toFixed(2)} TL`;
  const curEl = document.getElementById("strip-current-tl");
  curEl.textContent = `${Number(b.current_bankroll_tl).toFixed(2)} TL`;
  curEl.className = `font-mono-num mt-0.5 text-sm font-bold ${b.current_bankroll_tl >= b.starting_bankroll_tl ? "text-emerald-400" : "text-red-400"}`;

  const netEl = document.getElementById("strip-net-tl");
  netEl.textContent = `${b.net_profit_tl >= 0 ? "+" : ""}${Number(b.net_profit_tl).toFixed(2)} TL`;
  netEl.className = `font-mono-num mt-0.5 text-sm font-bold ${b.net_profit_tl > 0 ? "text-emerald-400" : b.net_profit_tl < 0 ? "text-red-400" : "text-white"}`;

  document.getElementById("strip-today-stake").textContent = `${Number(b.today_staked_tl).toFixed(0)} TL`;
}

function renderSlateAlertsAndSummary(games, errors) {
  const errEl = document.getElementById("slate-error-alert");
  if (errors && errors.length) {
    errEl.innerHTML = `<strong class="font-bold text-red-300">Canlı Veri / Bülten Hatası:</strong> ${escapeHtml(errors.join(" | "))}`;
    errEl.classList.remove("hidden");
  } else {
    errEl.classList.add("hidden");
  }

  const titleEl = document.getElementById("upcoming-slate-title");
  const listEl = document.getElementById("upcoming-slate-list");
  titleEl.textContent = `Yaklaşan Gerçek NBA Bülteni (${games.length} Maç • TSİ & Avrupa Oranları) ▾`;

  if (!games.length) {
    listEl.innerHTML = `<div class="col-span-full text-slate-400">Yaklaşan 36 saat içinde maç bulunamadı veya veri kaynağına erişilemedi.</div>`;
    return;
  }

  listEl.innerHTML = games
    .map((g) => {
      const od = g.odds_decimal || {};
      const msTxt = od.ms1_decimal && od.ms2_decimal ? `MS1 ${Number(od.ms1_decimal).toFixed(2)} / MS2 ${Number(od.ms2_decimal).toFixed(2)}` : "Oran bekleniyor";
      const spTxt = od.home_spread !== null && od.home_spread !== undefined ? `Hnd ${Number(od.home_spread) > 0 ? "+" : ""}${od.home_spread} (${Number(od.home_spread_odds || 1.9).toFixed(2)})` : "";
      const ouTxt = od.over_under ? `A/Ü ${od.over_under}` : "";
      const liveBadge = g.state === "IN_PROGRESS" ? `<span class="rounded bg-sky-500/20 px-1.5 py-0.5 text-[10px] font-bold text-sky-300">CANLI</span>` : "";
      return `
        <div class="flex items-center justify-between gap-2 rounded-xl border border-slate-800 bg-slate-950/70 px-3 py-2">
          <div>
            <div class="font-bold text-white">${escapeHtml(g.away_abbr)} @ ${escapeHtml(g.home_abbr)} ${liveBadge}</div>
            <div class="text-[11px] text-slate-400">${escapeHtml(g.tipoff_tsi)}</div>
          </div>
          <div class="font-mono-num text-right text-[11px] text-orange-300">
            <div>${escapeHtml(msTxt)}</div>
            <div class="text-slate-400">${escapeHtml([spTxt, ouTxt].filter(Boolean).join(" • "))}</div>
          </div>
        </div>
      `;
    })
    .join("");
}

function couponBadgeInfo(coupon) {
  const hasLive = (coupon.legs || []).some((l) => l.status === "PENDING" && String(l.live_score || "").startsWith("CANLI"));
  if (coupon.status === "WON") return { cls: "badge-won", text: "TUTTU" };
  if (coupon.status === "LOST") return { cls: "badge-lost", text: "YATTI" };
  if (coupon.status === "VOID") return { cls: "badge-void", text: "İADE" };
  if (hasLive) return { cls: "bg-sky-500/20 text-sky-300 border border-sky-500/40", text: "CANLI" };
  return { cls: "badge-pending", text: "BEKLİYOR" };
}

function legStatusCell(leg) {
  if (leg.status === "WON") return { icon: "✅", cls: "text-emerald-400 font-semibold", label: "Tuttu" };
  if (leg.status === "LOST") return { icon: "❌", cls: "text-red-400 font-semibold", label: "Tutmadı" };
  if (leg.status === "PUSH") return { icon: "↩️", cls: "text-slate-300", label: "İade" };
  if (String(leg.live_score || "").startsWith("CANLI")) {
    return { icon: "🏀", cls: "text-sky-300 font-semibold", label: "Canlı" };
  }
  return { icon: "⏳", cls: "text-amber-300", label: "Bekliyor" };
}

function renderSingleCouponCard(c, accentColor) {
  if (!c) {
    return `
      <div class="glass-card flex min-h-[240px] items-center justify-center rounded-2xl p-6 text-center text-xs text-slate-400">
        Kupon otomatik olarak hazırlanıyor...
      </div>
    `;
  }

  state.couponsMap[c.coupon_id] = c;
  const badge = couponBadgeInfo(c);
  const stakeTl = Number(c.stake_tl || c.stake || 0);
  const payoutTl = Number(c.potential_payout_tl || c.potential_payout || 0);
  const isSafe = c.coupon_type === "GUVENLI";
  const borderCls = isSafe ? "border-emerald-500/30" : "border-orange-500/30";
  const tagCls = isSafe ? "bg-emerald-500/15 text-emerald-300" : "bg-orange-500/15 text-orange-300";
  const tagLabel = isSafe ? "GÜVENLİ KUPON" : "STANDART KUPON";

  const rowsHtml = (c.legs || [])
    .map((l) => {
      const st = legStatusCell(l);
      const scoreText = l.live_score ? escapeHtml(l.live_score) : "-";
      const canEdit = l.status === "PENDING";
      return `
        <tr class="border-b border-slate-800/70 last:border-0 hover:bg-slate-900/40">
          <td class="px-2.5 py-2.5 sm:px-3.5 sm:py-3">
            <div class="font-bold text-white">${escapeHtml(l.matchup)}</div>
            <div class="text-[11px] text-slate-400">${escapeHtml(l.tipoff_tsi || l.match_date)}</div>
            ${l.live_score ? `<div class="sm:hidden font-mono-num mt-0.5 text-[10px] text-sky-300">${scoreText}</div>` : ""}
          </td>
          <td class="px-2 py-2.5 sm:px-3.5 sm:py-3">
            <span class="inline-block rounded-md bg-slate-800 px-2 py-0.5 text-[11px] font-bold text-orange-300 sm:text-xs">${escapeHtml(l.selection)}</span>
          </td>
          <td class="px-2 py-2.5 text-center sm:px-3.5 sm:py-3">
            ${
              canEdit
                ? `<button onclick="openEditOddsModal(${l.id}, '${escapeHtml(l.matchup)}', ${Number(l.odds)}, '${escapeHtml(l.selection)}')"
                     title="iddaa.com oranıyla düzenlemek için tıkla"
                     class="font-mono-num whitespace-nowrap rounded-lg border border-slate-700 bg-slate-950 px-2 py-1 text-xs font-bold text-white hover:border-orange-500 hover:text-orange-300">
                     ${Number(l.odds).toFixed(2)} ✎
                   </button>`
                : `<span class="font-mono-num text-xs font-bold text-slate-200">${Number(l.odds).toFixed(2)}</span>`
            }
          </td>
          <td class="hidden sm:table-cell font-mono-num px-3 py-3 text-center text-[11px] text-slate-300">${scoreText}</td>
          <td class="px-2.5 py-2.5 text-right text-xs sm:px-3.5 sm:py-3 ${st.cls}">${st.icon}</td>
        </tr>
      `;
    })
    .join("");

  const hasDetails = Boolean(c.details && (c.details.analyzed_matches?.length || c.details.eliminated_matches?.length));

  return `
    <div class="glass-card flex flex-col justify-between overflow-hidden rounded-2xl ${borderCls} shadow-2xl">
      <div>
        <!-- Üst Şerit -->
        <div class="flex flex-wrap items-center justify-between gap-3 border-b border-slate-800 bg-slate-900/75 px-4 py-3.5">
          <div>
            <div class="flex items-center gap-2">
              <span class="rounded-md px-2 py-0.5 text-[10px] font-extrabold ${tagCls}">${tagLabel}</span>
              <span class="rounded-full px-2 py-0.5 text-[10px] font-bold ${badge.cls}">${badge.text}</span>
              <span class="font-mono-num text-[11px] text-slate-400">Güven: ${c.confidence_score || 0}/100</span>
            </div>
            <div class="mt-1.5 flex items-center gap-3 text-xs text-slate-300">
              <span>Oynanan: <strong class="font-mono-num text-white">${stakeTl.toFixed(0)} TL</strong></span>
              <span>•</span>
              <span>Olası Kazanç: <strong class="font-mono-num text-emerald-400">${payoutTl.toFixed(2)} TL</strong></span>
            </div>
          </div>

          <div class="rounded-xl border border-slate-700/80 bg-slate-950/90 px-3 py-1.5 text-right">
            <div class="text-[10px] uppercase text-slate-400">Toplam Oran</div>
            <div class="font-mono-num text-xl font-extrabold text-orange-400">${Number(c.total_odds).toFixed(2)}</div>
          </div>
        </div>

        <!-- Maçlar -->
        <div class="overflow-x-auto">
          <table class="w-full text-left text-xs">
            <thead class="border-b border-slate-800/80 bg-slate-950/50 text-[10px] uppercase text-slate-400">
              <tr>
                <th class="px-2.5 py-2 sm:px-3.5">Maç &amp; Saat</th>
                <th class="px-2 py-2 sm:px-3.5">Tahmin</th>
                <th class="px-2 py-2 text-center sm:px-3.5">Oran</th>
                <th class="hidden sm:table-cell px-3 py-2 text-center">Skor</th>
                <th class="px-2.5 py-2 text-right sm:px-3.5">Durum</th>
              </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
      </div>

      <!-- Konsey Özeti & Çekmece -->
      <div class="border-t border-slate-800 bg-slate-950/50 px-4 py-3.5 space-y-2.5">
        <p class="text-[11px] leading-relaxed text-slate-300">
          ${escapeHtml(c.council_summary || c.notes || "")}
        </p>
        ${
          hasDetails
            ? `<button onclick="openDetailsModal('${escapeHtml(c.coupon_id)}')"
                 class="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1 text-[11px] font-semibold text-slate-300 hover:border-orange-500/50 hover:text-white">
                 Tartışma Detaylarını Gör ▾
               </button>`
            : ""
        }
      </div>
    </div>
  `;
}

function renderTodayPair(safeCoupon, stdCoupon) {
  const grid = document.getElementById("today-coupons-grid");
  grid.innerHTML = renderSingleCouponCard(safeCoupon, "emerald") + renderSingleCouponCard(stdCoupon, "orange");
}

function startPairJobPolling(jobId) {
  state.activeJobId = jobId;
  if (state.pollTimer) clearInterval(state.pollTimer);

  const poll = async () => {
    try {
      const job = await apiFetch(`/api/daily-coupon/job/${jobId}`);
      const progBox = document.getElementById("daily-progress-box");
      progBox.classList.remove("hidden");
      document.getElementById("daily-progress-text").textContent = job.stage || "8 model günün maçlarını tartışıyor...";
      const pct = Number(job.progress_pct || 10);
      document.getElementById("daily-progress-pct").textContent = `%${pct}`;
      document.getElementById("daily-progress-bar").style.width = `${pct}%`;

      if (job.status === "completed") {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        state.activeJobId = null;
        setTimeout(() => progBox.classList.add("hidden"), 1500);
        await loadTodayCoupons();
        showToast("Günün Güvenli (100 TL) ve Standart (50 TL) kuponları hazır!", "success");
      } else if (job.status === "failed") {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        state.activeJobId = null;
        renderSlateAlertsAndSummary([], [job.error || "Kupon hazırlanırken hata oluştu."]);
        showToast(job.error || "Kupon üretilemedi.", "error");
      }
    } catch (err) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      state.activeJobId = null;
      showToast(`İlerleme kontrol hatası: ${err.message}`, "error");
    }
  };
  state.pollTimer = setInterval(poll, 1200);
  poll();
}

/* --- Satır İçi Oran Düzenleme --- */

function openEditOddsModal(legId, matchup, currentOdds, currentSelection) {
  state.editingLegId = legId;
  document.getElementById("edit-odds-matchup").textContent = matchup;
  document.getElementById("edit-odds-value").value = Number(currentOdds).toFixed(2);
  document.getElementById("edit-odds-selection").value = currentSelection;
  openModal("modal-edit-odds");
}

async function saveInlineLegOdds() {
  if (!state.editingLegId) return;
  const oddsVal = parseFloat(document.getElementById("edit-odds-value").value || "0");
  const selectionVal = document.getElementById("edit-odds-selection").value.trim();
  if (isNaN(oddsVal) || oddsVal < 1.01) {
    showToast("Oran en az 1.01 olmalıdır.", "warn");
    return;
  }

  try {
    await apiFetch(`/api/coupons/legs/${state.editingLegId}`, {
      method: "PATCH",
      body: JSON.stringify({ odds: oddsVal, selection: selectionVal || null }),
    });
    closeModal("modal-edit-odds");
    await Promise.all([loadTodayCoupons(), loadHistoryAndBankroll()]);
    showToast("Oran güncellendi ve olası TL kazancı yeniden hesaplandı.", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

/* --- Tartışma Detayları Modalı --- */

function openDetailsModal(couponId) {
  const c = state.couponsMap[couponId];
  if (!c || !c.details) return;

  document.getElementById("modal-details-title").textContent = `${c.title} — Konsey Tartışma Detayları`;
  const elim = c.details.eliminated_matches || [];
  const analyzed = c.details.analyzed_matches || [];

  const elimHtml = elim.length
    ? `<div class="rounded-xl border border-red-500/25 bg-red-950/20 p-4">
         <div class="mb-2 text-xs font-bold uppercase text-red-300">Kupon Dışı Bırakılan Maçlar</div>
         <ul class="space-y-1.5 text-xs text-slate-300">
           ${elim.map((e) => `<li>• <strong class="text-white">${escapeHtml(e.matchup)}:</strong> ${escapeHtml(e.reason)}</li>`).join("")}
         </ul>
       </div>`
    : "";

  const matchesHtml = analyzed
    .map(
      (m) => `
      <div class="rounded-xl border border-slate-800 bg-slate-950/70 p-4 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div>
            <span class="font-bold text-white">${escapeHtml(m.matchup)}</span>
            <span class="ml-2 text-[11px] text-slate-400">${escapeHtml(m.tipoff_tsi)}</span>
          </div>
          <div class="flex items-center gap-2 text-xs">
            <span class="rounded bg-emerald-500/15 px-2 py-0.5 font-semibold text-emerald-300">Tercih: ${escapeHtml(m.picked_winner)} (${m.confidence_score}/100)</span>
            <span class="rounded bg-amber-500/15 px-2 py-0.5 text-amber-300">Tuzak Riski: ${m.trap_game_risk}/100</span>
          </div>
        </div>
        <p class="text-xs text-slate-300">${escapeHtml(m.executive_summary)}</p>
        <p class="text-[11px] text-amber-200/90"><strong>Şeytanın Avukatı:</strong> ${escapeHtml(m.contrarian_case)}</p>
        <div class="grid grid-cols-2 gap-2 pt-1 sm:grid-cols-3">
          ${(m.votes || [])
            .map(
              (v) => `
            <div class="rounded-lg border border-slate-800/80 bg-slate-900/70 px-2.5 py-1.5 text-[11px]">
              <div class="font-semibold text-slate-200">${escapeHtml(v.agent_name)}</div>
              <div class="font-bold text-orange-300">${escapeHtml(v.pick)} <span class="font-normal text-slate-400">(${v.confidence}/10)</span></div>
            </div>
          `
            )
            .join("")}
        </div>
      </div>
    `
    )
    .join("");

  document.getElementById("modal-details-body").innerHTML = elimHtml + matchesHtml;
  openModal("modal-details");
}

/* --- Sekme 2: Geçmiş Kuponlar & 100 TL Kasa Grafiği --- */

function setChartFilter(mode) {
  state.chartFilter = mode;
  ["all", "safe", "standard"].forEach((k) => {
    const btn = document.getElementById(`chart-btn-${k}`);
    if (k === mode) {
      btn.className = "rounded-lg bg-orange-500 px-3 py-1.5 font-semibold text-white";
    } else {
      btn.className = "rounded-lg bg-slate-900 px-3 py-1.5 text-slate-300 hover:text-white";
    }
  });
  if (state.bankrollData) renderBankrollChart(state.bankrollData);
}

async function loadHistoryAndBankroll() {
  try {
    const data = await apiFetch("/api/coupons");
    const b = data.bankroll;
    state.bankrollData = b;

    if (b) {
      renderBankrollStrip(b);
      const curEl = document.getElementById("kpi-current-tl");
      curEl.textContent = `${Number(b.current_bankroll_tl).toFixed(2)} TL`;
      curEl.className = `font-mono-num mt-1 text-xl font-extrabold ${b.current_bankroll_tl >= b.starting_bankroll_tl ? "text-emerald-400" : "text-red-400"}`;

      document.getElementById("kpi-staked-tl").textContent = `${Number(b.total_staked_tl).toFixed(2)} TL`;
      const pendingEl = document.getElementById("kpi-pending-tl");
      if (pendingEl) {
        pendingEl.textContent = `Bekleyen: ${Number(b.pending_stake_tl || 0).toFixed(2)} TL`;
      }
      document.getElementById("kpi-returned-tl").textContent = `${Number(b.total_returned_tl).toFixed(2)} TL`;

      const netEl = document.getElementById("kpi-net-tl");
      netEl.textContent = `${b.net_profit_tl >= 0 ? "+" : ""}${Number(b.net_profit_tl).toFixed(2)} TL`;
      netEl.className = `font-mono-num mt-1 text-xl font-extrabold ${b.net_profit_tl > 0 ? "text-emerald-400" : b.net_profit_tl < 0 ? "text-red-400" : "text-white"}`;
      document.getElementById("kpi-roi-pct").textContent = `ROI: %${Number(b.roi_pct).toFixed(1)}`;
      document.getElementById("kpi-win-loss").textContent = `${b.won_coupons} / ${b.lost_coupons}`;
      document.getElementById("kpi-leg-hit").textContent = `Maç İsabet: %${Number(b.leg_hit_rate).toFixed(1)} (${b.won_legs}/${b.settled_legs})`;

      renderBankrollChart(b);
    }

    const listEl = document.getElementById("past-coupons-list");
    const coupons = data.coupons || [];
    if (!coupons.length) {
      listEl.innerHTML = `<div class="glass-card rounded-2xl p-8 text-center text-sm text-slate-400">Henüz kayıtlı kupon bulunmuyor.</div>`;
      return;
    }

    listEl.innerHTML = coupons
      .map((c) => {
        state.couponsMap[c.coupon_id] = c;
        const badge = couponBadgeInfo(c);
        const dateStr = c.coupon_date || String(c.created_at || "").slice(0, 10);
        const stakeTl = Number(c.stake_tl || c.stake || 0);
        const payoutTl = Number(c.potential_payout_tl || c.potential_payout || 0);
        const isSafe = c.coupon_type === "GUVENLI";
        const typeBadge = isSafe
          ? `<span class="rounded bg-emerald-500/15 px-2 py-0.5 text-[10px] font-bold text-emerald-300">GÜVENLİ (${stakeTl.toFixed(0)} TL)</span>`
          : `<span class="rounded bg-orange-500/15 px-2 py-0.5 text-[10px] font-bold text-orange-300">STANDART (${stakeTl.toFixed(0)} TL)</span>`;

        let netHtml = `<span class="font-mono-num font-semibold text-amber-300">-${stakeTl.toFixed(2)} TL</span> <span class="text-slate-500">•</span> <span class="font-mono-num text-slate-400">Olası: ${payoutTl.toFixed(2)} TL</span>`;
        if (c.status === "WON" || c.status === "LOST" || c.status === "VOID") {
          const netVal = c.net_profit_tl !== null && c.net_profit_tl !== undefined
            ? Number(c.net_profit_tl)
            : (c.status === "WON" ? payoutTl - stakeTl : c.status === "LOST" ? -stakeTl : 0);
          const netCls = netVal > 0 ? "text-emerald-400" : netVal < 0 ? "text-red-400" : "text-white";
          netHtml = `<span class="font-mono-num font-bold ${netCls}">${netVal >= 0 ? "+" : ""}${netVal.toFixed(2)} TL</span>`;
        }

        const legsHtml = (c.legs || [])
          .map((l) => {
            const st = legStatusCell(l);
            const rowBg =
              l.status === "WON"
                ? "border-emerald-500/30 bg-emerald-950/20"
                : l.status === "LOST"
                ? "border-red-500/30 bg-red-950/20"
                : "border-slate-800 bg-slate-950/70";
            return `
              <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2 text-xs ${rowBg}">
                <div>
                  <span class="font-bold text-white">${escapeHtml(l.matchup)}</span>
                  <span class="ml-2 rounded bg-slate-800 px-2 py-0.5 text-[11px] font-semibold text-orange-300">${escapeHtml(l.selection)}</span>
                </div>
                <div class="flex items-center gap-3">
                  <span class="font-mono-num text-slate-300">Oran: <strong>${Number(l.odds).toFixed(2)}</strong></span>
                  ${l.live_score ? `<span class="font-mono-num text-slate-300">${escapeHtml(l.live_score)}</span>` : ""}
                  <span class="${st.cls}">${st.icon} ${st.label}</span>
                </div>
              </div>
            `;
          })
          .join("");

        return `
          <div class="glass-card rounded-2xl p-4 sm:p-5 space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-mono-num text-xs text-slate-400">${escapeHtml(dateStr)}</span>
                ${typeBadge}
                <span class="rounded-full px-2.5 py-0.5 text-[10px] font-bold ${badge.cls}">${badge.text}</span>
              </div>
              <div class="flex items-center gap-3 text-xs">
                <span class="font-mono-num text-orange-400 font-bold">Oran: ${Number(c.total_odds).toFixed(2)}</span>
                ${netHtml}
                ${
                  c.details
                    ? `<button onclick="openDetailsModal('${escapeHtml(c.coupon_id)}')" class="rounded-lg bg-slate-800 px-2.5 py-1 text-slate-200 hover:bg-slate-700">Detay</button>`
                    : ""
                }
              </div>
            </div>
            <div class="space-y-1.5">${legsHtml}</div>
          </div>
        `;
      })
      .join("");
  } catch (err) {
    showToast(`Geçmiş verileri alınamadı: ${err.message}`, "error");
  }
}

function renderBankrollChart(b) {
  if (typeof Chart === "undefined") return;
  const canvas = document.getElementById("bankroll-chart");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");

  if (state.bankrollChart) state.bankrollChart.destroy();

  const series =
    state.chartFilter === "safe"
      ? b.series_safe
      : state.chartFilter === "standard"
      ? b.series_standard
      : b.series_all;

  const labels = (series || []).map((p) => p.label);
  const values = (series || []).map((p) => p.balance_tl);
  const startRef = labels.map(() => Number(b.starting_bankroll_tl || 150));
  const lineColor = state.chartFilter === "safe" ? "#10b981" : state.chartFilter === "standard" ? "#fb923c" : "#f97316";
  const fillColor = state.chartFilter === "safe" ? "rgba(16, 185, 129, 0.14)" : "rgba(249, 115, 22, 0.14)";

  state.bankrollChart = new Chart(ctx, {
    type: "line",
    data: {
      labels,
      datasets: [
        {
          label: "Kasa Bakiyesi (TL)",
          data: values,
          borderColor: lineColor,
          backgroundColor: fillColor,
          borderWidth: 2.5,
          pointRadius: 4,
          fill: true,
          tension: 0.25,
        },
        {
          label: `Başlangıç (${Number(b.starting_bankroll_tl).toFixed(0)} TL)`,
          data: startRef,
          borderColor: "rgba(148, 163, 184, 0.45)",
          borderDash: [6, 6],
          borderWidth: 1.5,
          pointRadius: 0,
          fill: false,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        y: {
          grid: { color: "rgba(148,163,184,0.1)" },
          ticks: {
            color: "#94a3b8",
            callback: (val) => `${val} TL`,
          },
        },
        x: { grid: { display: false }, ticks: { color: "#cbd5e1" } },
      },
      plugins: {
        legend: { labels: { color: "#e2e8f0" } },
      },
    },
  });
}

/* --- Sekme 3: Ayarlar & Modeller --- */

function applySettingsToDom(s) {
  if (!s) return;
  state.hasOpenRouterKey = Boolean(s.has_openrouter_key || s.has_any_free_key);
  if (s.auto_coupon) {
    state.profile = s.auto_coupon.profile || "free";
    state.mockLlm = Boolean(s.auto_coupon.mock_llm);
    localStorage.setItem("nba_profile", state.profile);
    localStorage.setItem("nba_mock_llm", String(state.mockLlm));
  }
  updateHeaderBadge();

  document.getElementById("set-openrouter-masked").textContent = s.masked_openrouter_key || "Tanımlı değil";
  const gemMaskEl = document.getElementById("set-gemini-masked");
  if (gemMaskEl) gemMaskEl.textContent = s.masked_gemini_key || "Tanımlı değil";
  const groqMaskEl = document.getElementById("set-groq-masked");
  if (groqMaskEl) groqMaskEl.textContent = s.masked_groq_key || "Tanımlı değil";
  document.getElementById("set-profile").value = state.profile;
  document.getElementById("set-mock-llm").checked = state.mockLlm;

  if (s.free_providers) {
    const provItems = [
      ["set-prov-openrouter", "OpenRouter", s.free_providers.openrouter],
      ["set-prov-gemini", "Gemini", s.free_providers.gemini],
      ["set-prov-groq", "Groq", s.free_providers.groq],
    ];
    for (const [elId, label, active] of provItems) {
      const el = document.getElementById(elId);
      if (!el) continue;
      if (active) {
        el.textContent = `${label}: Aktif`;
        el.className = "cursor-pointer rounded border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 font-semibold text-emerald-300 transition hover:brightness-110";
      } else {
        el.textContent = `${label}: Pasif`;
        el.className = "cursor-pointer rounded bg-slate-800 px-2 py-0.5 font-semibold text-slate-400 transition hover:text-white";
      }
    }
  }

  const authEl = document.getElementById("set-panel-auth-status");
  if (authEl) {
    if (s.panel_auth_enabled) {
      authEl.textContent = "🔒 Aktif (Şifre Korumalı)";
      authEl.className = "rounded-md border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-bold text-emerald-300";
    } else {
      authEl.textContent = "🔓 Pasif (Açık)";
      authEl.className = "rounded-md border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 text-[11px] font-bold text-amber-300";
    }
  }

  if (s.starting_bankroll_tl) {
    document.getElementById("set-starting-tl").value = String(Number(s.starting_bankroll_tl));
  }

  if (s.odds_status) {
    document.getElementById("set-odds-masked").textContent = s.odds_status.masked_key || "-";
    const rem = s.odds_status.requests_remaining;
    document.getElementById("set-odds-quota").textContent = rem !== null && rem !== undefined ? `${rem} / 500` : "- / 500";
    document.getElementById("set-odds-cache-info").textContent = `Önbellek: ${s.odds_status.cached_matches_count || 0} maç • Son: ${
      s.odds_status.last_fetched_at ? s.odds_status.last_fetched_at.slice(0, 16).replace("T", " ") : "Yok"
    }`;
    if (s.odds_status.cache_ttl_minutes) {
      document.getElementById("set-odds-ttl").value = String(s.odds_status.cache_ttl_minutes);
    }
  }

  if (s.auto_coupon) {
    document.getElementById("set-auto-enabled").checked = Boolean(s.auto_coupon.enabled);
    document.getElementById("set-auto-time").value = s.auto_coupon.time_tsi || "19:00";
  }

  if (s.scheduler) {
    const dot = document.getElementById("header-sched-dot");
    dot.className = `pulse-dot ${s.scheduler.enabled ? "active" : "paused"}`;
    document.getElementById("set-sched-summary").textContent = `Skor Motoru: ${s.scheduler.last_summary || "-"} (Son: ${
      s.scheduler.last_run_at || "Henüz yok"
    })`;
  }
}

async function loadSettings() {
  try {
    const s = await apiFetch("/api/settings");
    applySettingsToDom(s);
  } catch (err) {
    showToast(`Ayarlar yüklenemedi: ${err.message}`, "error");
  }
}

function onSettingsControlChange() {
  state.profile = document.getElementById("set-profile").value;
  state.mockLlm = document.getElementById("set-mock-llm").checked;
  localStorage.setItem("nba_profile", state.profile);
  localStorage.setItem("nba_mock_llm", String(state.mockLlm));
  updateHeaderBadge();
  loadLeaderboard();
  saveBankrollAndAutoSettings();
}

function focusProviderInput(provider) {
  const inputMap = {
    openrouter: "set-openrouter-input",
    gemini: "set-gemini-input",
    groq: "set-groq-input",
  };
  const el = document.getElementById(inputMap[provider]);
  if (el) el.focus();
}

async function saveProviderKey(provider) {
  const meta = {
    openrouter: { inputId: "set-openrouter-input", field: "openrouter_api_key", label: "OpenRouter" },
    gemini: { inputId: "set-gemini-input", field: "gemini_api_key", label: "Google Gemini" },
    groq: { inputId: "set-groq-input", field: "groq_api_key", label: "Groq" },
  }[provider];
  if (!meta) return;

  const inputEl = document.getElementById(meta.inputId);
  const key = inputEl ? inputEl.value.trim() : "";
  if (!key) {
    showToast(`Lütfen geçerli bir ${meta.label} API anahtarı girin.`, "warn");
    return;
  }
  try {
    const s = await apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify({ [meta.field]: key }),
    });
    inputEl.value = "";
    applySettingsToDom(s);
    showToast(`${meta.label} API anahtarı kaydedildi ve aktif edildi.`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function saveOpenRouterKey() {
  return saveProviderKey("openrouter");
}

async function saveOddsTtl() {
  const ttl = Number(document.getElementById("set-odds-ttl").value || "30");
  try {
    const s = await apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify({ odds_cache_ttl_minutes: ttl }),
    });
    applySettingsToDom(s);
    showToast(`Oran önbellek süresi ${ttl} dakika olarak kaydedildi.`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function refreshOddsNow() {
  try {
    showToast("The Odds API üzerinden güncel Avrupa oranları çekiliyor...", "info");
    const res = await apiFetch("/api/odds/refresh", { method: "POST" });
    await loadSettings();
    if (res.error) showToast(res.error, "warn");
    else showToast(`${res.matches_count} maçın oranları güncellendi. Kalan kota: ${res.requests_remaining ?? "-"}`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function saveBankrollAndAutoSettings() {
  const startingTl = parseFloat(document.getElementById("set-starting-tl").value || "150");
  try {
    const s = await apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        starting_bankroll_tl: startingTl >= 10 ? startingTl : 150,
        auto_coupon_enabled: document.getElementById("set-auto-enabled").checked,
        auto_coupon_time: document.getElementById("set-auto-time").value || "19:00",
        auto_coupon_profile: state.profile,
        auto_coupon_mock_llm: state.mockLlm,
      }),
    });
    applySettingsToDom(s);
    showToast("Kasa ve zamanlayıcı ayarları kaydedildi.", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function regenerateTodayCoupons() {
  try {
    showToast("Bugünün Güvenli (100 TL) ve Standart (50 TL) kuponları yeniden hazırlanıyor...", "info");
    const res = await apiFetch("/api/daily-coupon/regenerate", {
      method: "POST",
      body: JSON.stringify({ profile: state.profile, mock_llm: state.mockLlm }),
    });
    switchTab("tab-today");
    if (res.job_id) startPairJobPolling(res.job_id);
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function triggerSettlementNow() {
  try {
    showToast("ESPN skorları kontrol ediliyor...", "info");
    const res = await apiFetch("/api/scheduler/run-now", { method: "POST" });
    showToast(res.last_summary || "Skor kontrolü tamamlandı.", "success");
    await Promise.all([loadTodayCoupons(), loadHistoryAndBankroll()]);
  } catch (err) {
    showToast(`Skor kontrol hatası: ${err.message}`, "error");
  }
}

async function loadLeaderboard() {
  const includeMock = document.getElementById("lb-include-mock")?.checked || false;
  try {
    const [lbData, agData] = await Promise.all([
      apiFetch(`/api/leaderboard?include_mock=${includeMock}`),
      apiFetch(`/api/agents?profile=${encodeURIComponent(state.profile)}`),
    ]);

    const statsMap = Object.fromEntries((lbData.leaderboard || []).map((r) => [r.agent_id, r]));
    const rowsHtml = (agData.agents || [])
      .map((a) => {
        const st = statsMap[a.id];
        const settled = st ? st.settled_picks : 0;
        const r1 = st && settled > 0 ? `${st.r1_hits}/${settled} (%${st.r1_rate.toFixed(1)})` : "-";
        const r2 = st && settled > 0 ? `${st.r2_hits}/${settled} (%${st.r2_rate.toFixed(1)})` : "-";
        return `
          <tr class="hover:bg-slate-900/50">
            <td class="px-4 py-3 font-semibold text-white">${escapeHtml(a.name)}</td>
            <td class="font-mono-num px-4 py-3 text-xs text-orange-300">${escapeHtml(a.model)}</td>
            <td class="font-mono-num px-4 py-3 text-center">${settled}</td>
            <td class="font-mono-num px-4 py-3 text-center text-slate-300">${r1}</td>
            <td class="font-mono-num px-4 py-3 text-center font-bold text-emerald-400">${r2}</td>
            <td class="font-mono-num px-4 py-3 text-center text-slate-400">${Number(a.weight).toFixed(2)}</td>
          </tr>
        `;
      })
      .join("");
    document.getElementById("models-table-body").innerHTML = rowsHtml;
  } catch (err) {
    showToast(`Model karnesi yüklenemedi: ${err.message}`, "error");
  }
}

document.addEventListener("DOMContentLoaded", initApp);
