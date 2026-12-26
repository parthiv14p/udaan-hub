(() => {
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  let lastLocalActionAt = 0;
  let refreshTimer = null;

  // ---------- Toast Notifications ----------
  function showToast(message, variant = "info") {
    const stack = document.getElementById("toast-stack");
    if (!stack || !message) return;
    const item = document.createElement("div");
    item.className = `toast ${variant}`;
    item.textContent = message;
    stack.appendChild(item);
    setTimeout(() => {
      item.style.opacity = "0";
      item.style.transform = "translateY(6px)";
      item.style.transition = "opacity 0.2s ease, transform 0.2s ease";
      setTimeout(() => item.remove(), 220);
    }, 3600);
  }
  window.udaanToast = showToast;

  // ---------- Corbel Theme, Radial Wipe & 4-Palette Switcher ----------
  const PALETTES = ["pastel", "mono", "ocean", "sage"];
  const PALETTE_NAMES = { pastel: "Pastel", mono: "Mono", ocean: "Ocean", sage: "Sage" };

  function currentPalette() {
    const raw = document.documentElement.getAttribute("data-palette") || localStorage.getItem("udaan-palette") || "pastel";
    return PALETTES.includes(raw) ? raw : "pastel";
  }

  function syncThemeAndPaletteControls() {
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    const pal = currentPalette();
    document.documentElement.setAttribute("data-palette", pal);

    const themeBtn = document.getElementById("theme-toggle");
    if (themeBtn) {
      themeBtn.setAttribute("aria-label", isDark ? "Switch to light mode" : "Switch to dark mode");
      themeBtn.title = isDark ? "Light mode" : "Dark mode";
      const sun = themeBtn.querySelector("[data-icon-sun]");
      const moon = themeBtn.querySelector("[data-icon-moon]");
      if (sun && moon) {
        sun.hidden = !isDark;
        moon.hidden = isDark;
      }
    }

    document.querySelectorAll("[data-palette-name]").forEach((el) => {
      el.textContent = PALETTE_NAMES[pal] || "Pastel";
    });
    document.querySelectorAll("[data-set-palette]").forEach((btn) => {
      btn.setAttribute("aria-checked", btn.dataset.setPalette === pal ? "true" : "false");
    });
    document.querySelectorAll("[data-set-theme]").forEach((btn) => {
      btn.setAttribute("aria-selected", (btn.dataset.setTheme === (isDark ? "dark" : "light")) ? "true" : "false");
    });
  }

  function setThemeWithReveal(nextTheme, originEl) {
    const curDark = document.documentElement.getAttribute("data-theme") === "dark";
    const wantDark = nextTheme === "dark";
    if (curDark === wantDark) {
      syncThemeAndPaletteControls();
      return;
    }
    const apply = () => {
      if (wantDark) document.documentElement.setAttribute("data-theme", "dark");
      else document.documentElement.removeAttribute("data-theme");
      localStorage.setItem("udaan-theme", wantDark ? "dark" : "light");
      syncThemeAndPaletteControls();
      initApexDashboardCharts();
    };
    const prefersReduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (!document.startViewTransition || prefersReduced || !originEl) {
      apply();
      return;
    }
    try {
      const r = originEl.getBoundingClientRect();
      const x = r.left + r.width / 2;
      const y = r.top + r.height / 2;
      const end = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y));
      const vt = document.startViewTransition(apply);
      vt.ready.then(() => {
        document.documentElement.animate(
          { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${end}px at ${x}px ${y}px)`] },
          { duration: 540, easing: "cubic-bezier(0.65, 0, 0.35, 1)", pseudoElement: "::view-transition-new(root)" }
        );
      }).catch(() => {});
    } catch {
      apply();
    }
  }

  function setPaletteChoice(pal, silent = false) {
    if (!PALETTES.includes(pal)) return;
    document.documentElement.setAttribute("data-palette", pal);
    localStorage.setItem("udaan-palette", pal);
    syncThemeAndPaletteControls();
    initApexDashboardCharts();
    if (!silent) showToast(`Palette switched to ${PALETTE_NAMES[pal]}`, "info");
  }

  function syncCorbelNavInk(immediate = false) {
    const bar = document.querySelector(".sidebar-nav.cb-pillbar");
    const glider = document.getElementById("cb-ink-glider");
    if (!bar || !glider) return;
    const active = bar.querySelector(".sidebar-link.active");
    if (!active || !active.offsetWidth) {
      glider.style.opacity = "0";
      bar.classList.remove("has-glider");
      return;
    }
    bar.classList.add("has-glider");
    if (immediate) glider.style.transition = "none";
    glider.style.width = `${active.offsetWidth}px`;
    glider.style.transform = `translateX(${active.offsetLeft - 4}px)`;
    glider.style.opacity = "1";
    if (immediate) {
      void glider.offsetWidth;
      glider.style.transition = "";
    }
  }

  syncThemeAndPaletteControls();
  requestAnimationFrame(() => syncCorbelNavInk(true));
  window.addEventListener("resize", () => syncCorbelNavInk(true));

  document.addEventListener("click", (e) => {
    const themeToggle = e.target.closest("#theme-toggle, [data-theme-toggle]");
    if (themeToggle) {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      setThemeWithReveal(next, themeToggle);
      return;
    }
    const setThemeBtn = e.target.closest("[data-set-theme]");
    if (setThemeBtn) {
      setThemeWithReveal(setThemeBtn.dataset.setTheme, setThemeBtn);
      return;
    }
    const setPalBtn = e.target.closest("[data-set-palette]");
    if (setPalBtn) {
      setPaletteChoice(setPalBtn.dataset.setPalette);
      return;
    }
    const cyclePalBtn = e.target.closest("[data-palette-cycle]");
    if (cyclePalBtn) {
      const cur = currentPalette();
      const next = PALETTES[(PALETTES.indexOf(cur) + 1) % PALETTES.length];
      setPaletteChoice(next);
      return;
    }
    const topMoreBtn = e.target.closest("#cb-top-more-btn");
    const topMoreMenu = document.getElementById("cb-top-more-menu");
    if (topMoreBtn && topMoreMenu) {
      const open = topMoreMenu.hidden;
      topMoreMenu.hidden = !open;
      topMoreBtn.setAttribute("aria-expanded", open ? "true" : "false");
      return;
    }
    if (topMoreMenu && !topMoreMenu.hidden && !e.target.closest("#cb-top-more-menu")) {
      topMoreMenu.hidden = true;
      document.getElementById("cb-top-more-btn")?.setAttribute("aria-expanded", "false");
    }
    const notifMirror = e.target.closest("[data-notif-open]");
    if (notifMirror) {
      document.getElementById("admin-notif-btn")?.click();
    }
  });

  // ---------- iOS More Sheet (Delegated so soft-nav preserves handlers) ----------
  const moreSheet = document.getElementById("more-sheet");
  function toggleSheet(open) {
    if (!moreSheet) return;
    moreSheet.hidden = !open;
  }
  document.addEventListener("click", (e) => {
    if (e.target.closest("#open-more-sheet")) toggleSheet(true);
    if (e.target.closest("#close-more-sheet")) toggleSheet(false);
    if (e.target === moreSheet) toggleSheet(false);
  });

  // ---------- Lightbox Preview Modal ----------
  const modal = document.getElementById("preview-modal");
  const modalTitle = document.getElementById("preview-modal-title");
  const modalBody = document.getElementById("preview-modal-body");
  const modalDownload = document.getElementById("preview-modal-download");
  const modalClose = document.getElementById("preview-modal-close");

  function openPreview(url, title = "Preview", kind = "image") {
    if (!modal || !modalBody) return;
    modalTitle.textContent = title;
    modalBody.innerHTML = "";
    if (kind === "pdf" || kind === "html" || url.toLowerCase().endsWith(".pdf")) {
      const frame = document.createElement("iframe");
      frame.src = url;
      modalBody.appendChild(frame);
    } else {
      const img = document.createElement("img");
      img.src = url;
      img.alt = title;
      modalBody.appendChild(img);
    }
    if (modalDownload) {
      modalDownload.href = url;
      modalDownload.hidden = kind === "html";
    }
    modal.hidden = false;
  }

  function closePreview() {
    if (!modal) return;
    modal.hidden = true;
    if (modalBody) modalBody.innerHTML = "";
  }

  modalClose?.addEventListener("click", closePreview);
  modal?.addEventListener("click", (e) => {
    if (e.target === modal) closePreview();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closePreview();
      toggleSheet(false);
    }
  });

  document.addEventListener("click", (e) => {
    const trigger = e.target.closest("[data-preview-url]");
    if (!trigger) return;
    e.preventDefault();
    openPreview(
      trigger.dataset.previewUrl,
      trigger.dataset.previewTitle || "Document Preview",
      trigger.dataset.previewKind || "image"
    );
  });

  // ---------- Filtering & Live Search (Preserves Server Query!) ----------
  let activeStatusFilter = "";
  function applyFilters() {
    const chipBar = document.querySelector("[data-chips]");
    const searchInput = document.querySelector("[data-live-search]");
    const items = document.querySelectorAll("[data-filter-item]");
    if (!items.length) return;

    const query = (searchInput?.value || "").trim().toLowerCase();
    let visibleCount = 0;

    items.forEach((el) => {
      const itemStatus = (el.dataset.status || "").toLowerCase();
      const isDup = el.dataset.dup === "1";
      const hasPhone = el.dataset.hasPhone === "1";
      const noKit = el.dataset.kit === "0";
      const isPendingPay = (el.dataset.payment || "").toLowerCase() === "pending";
      const statusMatch =
        !activeStatusFilter ||
        (activeStatusFilter === "Duplicates"
          ? isDup
          : activeStatusFilter === "PendingPhone"
            ? (itemStatus === "pending" && hasPhone)
            : activeStatusFilter === "NoKit"
              ? noKit
              : activeStatusFilter === "PendingPay"
                ? isPendingPay
                : itemStatus === activeStatusFilter.toLowerCase());
      const textMatch = !query || (el.dataset.search || el.textContent || "").toLowerCase().includes(query);
      const show = statusMatch && textMatch;
      el.hidden = !show;
      if (show) visibleCount++;
    });

    const emptyNotice = document.querySelector("[data-filter-empty]");
    if (emptyNotice) emptyNotice.hidden = visibleCount > 0;

    // Keep Export Filtered CSV link in sync with current live search & status filter.
    document.querySelectorAll("[data-export-filtered-csv]").forEach((exportLink) => {
      try {
        const u = new URL(exportLink.href, window.location.origin);
        if (activeStatusFilter && activeStatusFilter !== "Duplicates" && activeStatusFilter !== "PendingPhone") u.searchParams.set("status", activeStatusFilter);
        else u.searchParams.delete("status");
        if (query) u.searchParams.set("q", query);
        else u.searchParams.delete("q");
        exportLink.href = u.pathname + u.search;
      } catch {
        // Ignore URL parsing error.
      }
    });

    // On Payment Review split view, auto-select first visible item if current selected is hidden.
    const selectedQueue = document.querySelector(".queue-item.selected");
    if (chipBar && document.querySelector(".queue-panel") && (!selectedQueue || selectedQueue.hidden)) {
      const firstVisible = document.querySelector(".queue-item:not([hidden])");
      if (firstVisible) selectPaymentPane(firstVisible.dataset.target);
    }
  }

  document.addEventListener("click", (e) => {
    const chip = e.target.closest("[data-chips] button[data-value]");
    if (!chip) return;
    activeStatusFilter = chip.dataset.value || "";
    const bar = chip.closest("[data-chips]");
    bar.querySelectorAll("button[data-value]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn === chip ? "true" : "false");
    });
    applyFilters();
  });

  document.addEventListener("input", (e) => {
    if (e.target.matches("[data-live-search]")) {
      applyFilters();
    }
  });

  // ---------- Payment Review Split Selection ----------
  function selectPaymentPane(paneId, scrollOnMobile = false) {
    if (!paneId) return;
    document.querySelectorAll(".payment-pane").forEach((pane) => {
      pane.hidden = pane.id !== paneId;
    });
    document.querySelectorAll(".queue-item").forEach((btn) => {
      btn.classList.toggle("selected", btn.dataset.target === paneId);
    });
    sessionStorage.setItem("udaan-selected-pane", paneId);
    if (scrollOnMobile && window.innerWidth <= 860) {
      const targetEl = document.getElementById(paneId);
      if (targetEl) {
        targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }
  }

  document.addEventListener("click", (e) => {
    const qBtn = e.target.closest(".queue-item[data-target]");
    if (!qBtn) return;
    selectPaymentPane(qBtn.dataset.target, true);
  });

  let openedSelectedHref = "";
  function restorePaymentPane() {
    // A ?selected=ID link opens that person once; later refreshes keep whatever the user picked since.
    const href = window.location.href;
    if (href !== openedSelectedHref && new URLSearchParams(window.location.search).has("selected")) {
      openedSelectedHref = href;
      const linked = document.querySelector(".queue-item.selected[data-target]");
      if (linked) {
        selectPaymentPane(linked.dataset.target, false);
        return;
      }
    }
    const saved = sessionStorage.getItem("udaan-selected-pane");
    const first = document.querySelector(".queue-item:not([hidden])");
    if (saved && document.getElementById(saved)) {
      selectPaymentPane(saved, false);
    } else if (first) {
      selectPaymentPane(first.dataset.target, false);
    }
  }

  function stepPaymentQueue(delta) {
    const visible = Array.from(document.querySelectorAll(".queue-item:not([hidden])"));
    if (!visible.length) return;
    const curIdx = visible.findIndex((el) => el.classList.contains("selected"));
    const nextIdx = curIdx === -1 ? 0 : Math.max(0, Math.min(visible.length - 1, curIdx + delta));
    const targetBtn = visible[nextIdx];
    if (targetBtn?.dataset.target) {
      selectPaymentPane(targetBtn.dataset.target);
      targetBtn.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  }

  document.addEventListener("click", (e) => {
    const stepBtn = e.target.closest("[data-queue-step]");
    if (!stepBtn) return;
    const delta = parseInt(stepBtn.dataset.queueStep || "1", 10);
    if (!Number.isNaN(delta)) stepPaymentQueue(delta);
  });

  document.addEventListener("keydown", (e) => {
    if (isUserEditing() || e.metaKey || e.ctrlKey || e.altKey) return;
    if (!document.querySelector(".queue-panel")) return;
    if (e.key === "j" || e.key === "ArrowDown") {
      e.preventDefault();
      stepPaymentQueue(1);
    } else if (e.key === "k" || e.key === "ArrowUp") {
      e.preventDefault();
      stepPaymentQueue(-1);
    }
  });

  // ---------- Corbel Native Interactive Charts: Lens Bars, Donut, Heatmap & Gauge ----------
  let activeAnalyticsTab = sessionStorage.getItem("udaan-analytics-tab") || "slab";
  let activeDistTab = sessionStorage.getItem("udaan-dist-tab") || "slab";
  let activeBarsTab = sessionStorage.getItem("udaan-bars-tab") || "revenue";
  let activeLedgerTab = sessionStorage.getItem("udaan-ledger-tab") || "regs";

  function destroyApexCharts() {
    // Native SVG/DOM Corbel charts manage their own DOM cleanly.
  }

  function formatInr(n) {
    return "₹" + Number(n || 0).toLocaleString("en-IN");
  }

  function formatCompactInr(n) {
    const abs = Math.abs(n);
    if (abs >= 100000) return `${n < 0 ? "-" : ""}₹${(abs / 100000).toFixed(1)}L`;
    if (abs >= 1000) return `${n < 0 ? "-" : ""}₹${Math.round(abs / 1000)}k`;
    return `${n < 0 ? "-" : ""}₹${Math.round(abs)}`;
  }

  function escHtml(val) {
    return String(val ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }

  function navigateFilterUrl(url) {
    if (!url) return;
    if (typeof softNavigate === "function") {
      softNavigate(url, true);
    } else {
      window.location.href = url;
    }
  }

  function parseChartPayload() {
    const dataEl = document.getElementById("udaan-charts-data");
    if (!dataEl) return null;
    try {
      return JSON.parse(dataEl.textContent || "{}");
    } catch {
      return null;
    }
  }

  function renderCorbelGauge() {
    const mount = document.getElementById("cb-gauge-mount");
    const ticksEl = document.getElementById("cb-gauge-ticks");
    const knobOut = document.getElementById("cb-gauge-knob-outer");
    const knobIn = document.getElementById("cb-gauge-knob-inner");
    const arc = document.getElementById("cb-gauge-arc");
    const scoreEl = document.getElementById("cb-gauge-score");
    if (!mount || !ticksEl) return;

    const targetScore = Math.max(0, Math.min(100, parseInt(mount.dataset.score || "0", 10) || 0));
    const totalTicks = 31;
    const litCutoff = targetScore > 0 ? Math.round((targetScore / 100) * (totalTicks - 1)) : -1;

    let ticksSvg = "";
    for (let i = 0; i < totalTicks; i++) {
      const a = Math.PI - (i / (totalTicks - 1)) * Math.PI;
      const r1 = 104;
      const r2 = i % 5 === 0 ? 113 : 109;
      const x1 = (120 + r1 * Math.cos(a)).toFixed(1);
      const y1 = (125 - r1 * Math.sin(a)).toFixed(1);
      const x2 = (120 + r2 * Math.cos(a)).toFixed(1);
      const y2 = (125 - r2 * Math.sin(a)).toFixed(1);
      const op = i <= litCutoff ? "0.86" : "0.15";
      ticksSvg += `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="var(--cb-primary)" stroke-width="2" stroke-linecap="round" style="opacity:${op}"/>`;
    }
    ticksEl.innerHTML = ticksSvg;

    const angle = Math.PI - (targetScore / 100) * Math.PI;
    const kx = (120 + 90 * Math.cos(angle)).toFixed(1);
    const ky = (125 - 90 * Math.sin(angle)).toFixed(1);
    if (knobOut) { knobOut.setAttribute("cx", kx); knobOut.setAttribute("cy", ky); }
    if (knobIn) { knobIn.setAttribute("cx", kx); knobIn.setAttribute("cy", ky); }
    if (arc) arc.setAttribute("stroke-dasharray", `${targetScore} 100`);
    if (scoreEl) scoreEl.textContent = String(targetScore);
  }

  function renderCorbelHatchedChart(containerId, items, options = {}) {
    const el = document.getElementById(containerId);
    if (!el) return;
    if (!items || !items.length) {
      el.innerHTML = `<div class="empty-state" style="padding:28px">No chart data recorded yet.</div>`;
      return;
    }

    const isCurrency = Boolean(options.isCurrency);
    const heightPx = options.height || 242;
    const plotH = heightPx - 30;
    const vals = items.map((it) => Math.max(0, Number(it.value || 0)));
    const rawMax = Math.max(1, ...vals);
    const topMax = isCurrency ? Math.max(1000, Math.ceil((rawMax * 1.16) / 1000) * 1000) : Math.max(4, Math.ceil(rawMax * 1.18));
    const avgVal = vals.reduce((a, b) => a + b, 0) / Math.max(1, vals.length);
    const avgTop = Math.max(8, Math.round(plotH * (1 - Math.min(1, avgVal / topMax))));

    let defaultIdx = 0;
    let bestV = -1;
    vals.forEach((v, idx) => {
      if (v >= bestV) { bestV = v; defaultIdx = idx; }
    });

    const yTicksHtml = [0, 1, 2, 3, 4].map((stepIdx) => {
      const tickVal = topMax * (1 - stepIdx / 4);
      const lbl = tickVal < 0.5 ? (isCurrency ? "₹0" : "0") : (isCurrency ? formatCompactInr(tickVal) : String(Math.round(tickVal)));
      return `<div class="cb-y-tick"><i></i><span class="tnum">${escHtml(lbl)}</span></div>`;
    }).join("");

    const colsHtml = items.map((it, idx) => {
      const pctH = Math.min(100, Math.max(4, Math.round((Math.max(0, Number(it.value || 0)) / topMax) * 100)));
      const yShift = 100 - pctH;
      return `
        <button type="button" class="cb-bar-btn ${idx === defaultIdx ? "is-active" : ""}" data-cb-bar-idx="${idx}" aria-label="${escHtml(it.label)}: ${escHtml(isCurrency ? formatInr(it.value) : String(it.value))}">
          <span class="cb-bar-track">
            <span class="cb-bar-hatch" style="transform:translateY(${yShift}%)"></span>
          </span>
          <span class="cb-bar-lbl">${escHtml(it.label)}</span>
        </button>
      `;
    }).join("");

    const nCols = items.length;
    el.innerHTML = `
      <div class="cb-chart-stage" style="height:${heightPx}px">
        <div class="cb-chart-plot" style="height:${plotH}px">
          <div class="cb-y-axis" aria-hidden="true">${yTicksHtml}</div>
          <div class="cb-avg-line" style="top:${avgTop}px" aria-hidden="true">
            <span class="cb-avg-tag tnum">avg ${escHtml(isCurrency ? formatCompactInr(avgVal) : avgVal.toFixed(1))}</span>
          </div>
          <div class="cb-bars-grid" style="grid-template-columns:repeat(${nCols}, minmax(0, 1fr))">
            <div class="cb-lens-wrap" style="width:${(100 / nCols).toFixed(4)}%;transform:translateX(${defaultIdx * 100}%)" aria-hidden="true">
              <div class="cb-lens-slot">
                <div class="cb-lens-bar"><span class="cb-lens-dot"></span></div>
              </div>
            </div>
            ${colsHtml}
            <div class="cb-lens-tip-anchor" style="width:${(100 / nCols).toFixed(4)}%;transform:translateX(${defaultIdx * 100}%)" aria-hidden="true">
              <div class="cb-tip"></div>
            </div>
          </div>
        </div>
      </div>
    `;

    const grid = el.querySelector(".cb-bars-grid");
    const lensWrap = el.querySelector(".cb-lens-wrap");
    const lensBar = el.querySelector(".cb-lens-bar");
    const tipAnchor = el.querySelector(".cb-lens-tip-anchor");
    const tipBox = el.querySelector(".cb-tip");
    let pinnedIdx = defaultIdx;

    function updateLens(idx) {
      const it = items[idx] || items[0];
      const v = Math.max(0, Number(it.value || 0));
      const pctH = Math.min(100, Math.max(6, Math.round((v / topMax) * 100)));
      const yShift = 100 - pctH;
      const barTop = (plotH * yShift) / 100;
      const tipY = Math.max(-8, Math.round(barTop - 88));
      const pctX = nCols <= 1 ? -50 : -(14 + (idx / (nCols - 1)) * 72);

      if (lensWrap) lensWrap.style.transform = `translateX(${idx * 100}%)`;
      if (lensBar) lensBar.style.transform = `translateY(${yShift}%)`;
      if (tipAnchor) tipAnchor.style.transform = `translate(${idx * 100}%, ${tipY}px)`;
      if (tipBox) {
        tipBox.style.transform = `translateX(${pctX}%)`;
        tipBox.innerHTML = `
          <div class="cb-tip-head"><span>${escHtml(it.label)}</span>${it.badge ? `<em style="font-style:normal;opacity:.8;font-size:10.5px">${escHtml(it.badge)}</em>` : ""}</div>
          <div class="cb-tip-row"><span>${escHtml(it.metricLabel || (isCurrency ? "Amount" : "Passes"))}</span><b class="tnum">${escHtml(isCurrency ? formatInr(it.value) : String(it.value))}</b></div>
          ${it.subLabel ? `<div class="cb-tip-row"><span>${escHtml(it.subTitle || "Details")}</span><b class="tnum">${escHtml(it.subLabel)}</b></div>` : ""}
        `;
      }
      grid?.querySelectorAll(".cb-bar-btn").forEach((b, bIdx) => {
        b.classList.toggle("is-active", bIdx === idx);
      });
    }

    updateLens(defaultIdx);

    grid?.querySelectorAll(".cb-bar-btn").forEach((btn) => {
      const idx = parseInt(btn.dataset.cbBarIdx || "0", 10);
      btn.addEventListener("pointerenter", (e) => {
        if (e.pointerType === "mouse") updateLens(idx);
      });
      btn.addEventListener("focus", () => updateLens(idx));
      btn.addEventListener("click", () => {
        if (pinnedIdx === idx && items[idx]?.href) {
          navigateFilterUrl(items[idx].href);
          return;
        }
        pinnedIdx = idx;
        updateLens(idx);
      });
    });
    grid?.addEventListener("pointerleave", (e) => {
      if (e.pointerType === "mouse") updateLens(pinnedIdx);
    });
  }

  function renderPrimaryExecChart(payload) {
    if (!payload) return;
    if (activeAnalyticsTab === "cashflow") {
      const rev = Number(payload.revenue || 0);
      const spon = Number(payload.spon_received || 0);
      const totalIn = Number(payload.total_income || (rev + spon));
      const expPaid = Number(payload.expenses_paid || 0);
      const expTotal = Number(payload.expenses_total || 0);
      const net = Math.max(0, Number(payload.net_balance || 0));
      const items = [
        { label: "Regs In", value: rev, subTitle: "Paid Passes", subLabel: `${payload.paid || 0} Paid` },
        { label: "Sponsors", value: spon, subTitle: "Pledged", subLabel: formatInr(payload.spon_pledged || 0) },
        { label: "Funds In", value: totalIn, subTitle: "Expected", subLabel: formatInr(payload.expected_revenue || 0) },
        { label: "Expenses", value: expTotal, subTitle: "Paid Out", subLabel: formatInr(expPaid) },
        { label: "Net", value: net, badge: payload.net_balance < 0 ? "Deficit" : "Surplus", subTitle: "Raw Net", subLabel: formatInr(payload.net_balance || 0) },
      ];
      renderCorbelHatchedChart("apex-exec-primary", items, { isCurrency: true, height: 256 });
      return;
    }

    if (activeAnalyticsTab === "zone") {
      const zones = payload.zones || [];
      const items = zones.map((z) => ({
        label: z.label,
        value: Number(z.total || 0),
        metricLabel: "Guests",
        subTitle: "Paid / Pend",
        subLabel: `${z.paid || 0} / ${z.pending || 0}`,
        href: `/registrations?zone=${encodeURIComponent(z.label)}`,
      }));
      renderCorbelHatchedChart("apex-exec-primary", items, { isCurrency: false, height: 256 });
      return;
    }

    if (activeAnalyticsTab === "food") {
      const foods = payload.foods || [];
      const items = foods.map((f) => ({
        label: f.label,
        value: Number(f.total || 0),
        metricLabel: "Plates",
        subTitle: "Paid / Pend",
        subLabel: `${f.paid || 0} / ${f.pending || 0}`,
        href: `/registrations?food=${encodeURIComponent(f.label)}`,
      }));
      renderCorbelHatchedChart("apex-exec-primary", items, { isCurrency: false, height: 256 });
      return;
    }

    const slabs = payload.slabs || [];
    const totalRev = slabs.reduce((acc, s) => acc + Number(s.revenue || 0), 0);
    const items = slabs.map((s) => ({
      label: s.name,
      value: totalRev > 0 ? Number(s.revenue || 0) : Number(s.count || 0),
      metricLabel: totalRev > 0 ? "Collected" : "Passes",
      subTitle: "Paid / Pend",
      subLabel: `${s.paid || 0} / ${s.pending || 0}`,
      href: `/registrations?slab=${encodeURIComponent(s.name)}`,
    }));
    renderCorbelHatchedChart("apex-exec-primary", items, { isCurrency: totalRev > 0, height: 256 });
  }

  function renderCorbelHeatmap(payload) {
    const el = document.getElementById("cb-zone-heatmap");
    if (!el || !payload) return;
    const matrix = payload.matrix || [];
    if (!matrix.length) return;

    const cols = [
      { key: "total", label: "Total" },
      { key: "paid", label: "Paid" },
      { key: "pending", label: "Pending" },
      { key: "regular", label: "Regular" },
      { key: "jain", label: "Jain" },
    ];
    const gridData = matrix.map((z) => {
      const cells = z.cells || {};
      const reg = cells.Regular || {};
      const jain = cells.Jain || {};
      const regTotal = Number(reg.total || 0);
      const jainTotal = Number(jain.total || 0);
      const paidTot = Number(reg.paid || 0) + Number(jain.paid || 0);
      const pendTot = Number(reg.pending || 0) + Number(jain.pending || 0);
      const total = regTotal + jainTotal;
      return { zone: z.label, vals: [total, paidTot, pendTot, regTotal, jainTotal] };
    });
    const maxVal = Math.max(1, ...gridData.flatMap((r) => r.vals));
    const levelOf = (v) => (v <= 0 ? 0 : Math.min(4, Math.max(1, Math.ceil((v / maxVal) * 4))));

    let html = `<div class="cb-heat-grid"><span></span>`;
    cols.forEach((c) => { html += `<span class="cb-heat-col-lbl">${escHtml(c.label)}</span>`; });
    gridData.forEach((row) => {
      html += `<span class="cb-heat-row-lbl">${escHtml(row.zone)}</span>`;
      row.vals.forEach((val, ci) => {
        const lvl = levelOf(val);
        html += `<a class="cb-heat-cell ${lvl >= 3 ? "is-dark-lvl" : ""}" style="background:var(--cb-heat-${lvl})" href="/registrations?zone=${encodeURIComponent(row.zone)}" data-heat-tip="${escHtml(row.zone)} · ${escHtml(cols[ci].label)}: ${val} guest${val === 1 ? "" : "s"}">${val}</a>`;
      });
    });
    html += `<div id="cb-heat-pop" class="cb-heat-tooltip" hidden></div></div>`;
    el.innerHTML = html;

    const wrap = el.querySelector(".cb-heat-grid");
    const pop = el.querySelector("#cb-heat-pop");
    wrap?.querySelectorAll("[data-heat-tip]").forEach((cell) => {
      cell.addEventListener("pointerenter", () => {
        if (!pop || !wrap) return;
        const wr = wrap.getBoundingClientRect();
        const cr = cell.getBoundingClientRect();
        pop.textContent = cell.dataset.heatTip || "";
        pop.style.left = `${cr.left - wr.left + cr.width / 2}px`;
        pop.style.top = `${cr.top - wr.top}px`;
        pop.hidden = false;
      });
    });
    wrap?.addEventListener("pointerleave", () => {
      if (pop) pop.hidden = true;
    });
  }

  function renderDistDonutChart(payload) {
    const el = document.getElementById("apex-exec-donut");
    if (!el || !payload) return;

    let items = [];
    let filterParam = "slab";
    if (activeDistTab === "zone") {
      items = (payload.zones || []).map((z) => ({ label: z.label, value: Number(z.total || 0), paid: z.paid || 0, pending: z.pending || 0 }));
      filterParam = "zone";
    } else if (activeDistTab === "food") {
      items = (payload.foods || []).map((f) => ({ label: f.label, value: Number(f.total || 0), paid: f.paid || 0, pending: f.pending || 0 }));
      filterParam = "food";
    } else {
      items = (payload.slabs || []).map((s) => ({ label: s.name, value: Number(s.count || 0), paid: s.paid || 0, pending: s.pending || 0 }));
      filterParam = "slab";
    }
    const activeItems = items.filter((x) => x.value > 0);
    if (activeItems.length) items = activeItems;
    const tot = items.reduce((a, b) => a + b.value, 0);
    if (!items.length || tot === 0) {
      el.innerHTML = `<div class="empty-state" style="padding:24px">No distribution data yet.</div>`;
      return;
    }

    const r = 62;
    const circ = 2 * Math.PI * r;
    const gapPct = items.length > 1 ? 1.4 : 0;
    let accPct = 0;
    let bigIdx = 0;
    items.forEach((it, idx) => {
      if (it.value > items[bigIdx].value) bigIdx = idx;
    });

    const segsSvg = items.map((it, idx) => {
      const sharePct = (it.value / tot) * 100;
      const drawPct = Math.max(0.5, sharePct - gapPct);
      const dash = ((drawPct / 100) * circ).toFixed(2);
      const rot = (-90 + (accPct + gapPct / 2) * 3.6).toFixed(2);
      accPct += sharePct;
      const colorVar = `var(--cb-c${(idx % 5) + 1})`;
      return `<circle cx="80" cy="80" r="${r}" fill="none" stroke="${colorVar}" stroke-width="20" stroke-dasharray="${dash} ${circ.toFixed(2)}" transform="rotate(${rot} 80 80)" data-cb-seg="${idx}" style="cursor:pointer;transform-origin:80px 80px;transition:opacity .22s ease, transform .28s cubic-bezier(.22,1,.36,1)"/>`;
    }).join("");

    const rowsHtml = items.map((it, idx) => {
      const colorVar = `var(--cb-c${(idx % 5) + 1})`;
      return `
        <li>
          <button type="button" class="cb-donut-row" data-cb-legend="${idx}" aria-label="${escHtml(it.label)}: ${it.value}">
            <span class="cb-donut-dot" style="background:${colorVar}"></span>
            <span class="cb-donut-name">${escHtml(it.label)}</span>
            <b class="cb-donut-val tnum">${it.value}</b>
          </button>
        </li>
      `;
    }).join("");

    el.innerHTML = `
      <div class="cb-donut-layout">
        <div style="min-width:0">
          <p class="cb-donut-total tnum">${tot}</p>
          <span class="cb-faint" style="font-size:12px">${activeDistTab === "food" ? "Total plates" : (activeDistTab === "zone" ? "Zone guests" : "Active passes")}</span>
          <ul class="cb-donut-list">${rowsHtml}</ul>
        </div>
        <div class="cb-donut-svg-wrap">
          <svg viewBox="0 0 160 160" role="img" aria-label="Distribution chart">
            <circle cx="80" cy="80" r="${r}" fill="none" stroke="var(--cb-well)" stroke-width="20"/>
            ${segsSvg}
          </svg>
          <div class="cb-donut-center">
            <b class="tnum" id="cb-donut-pct">${Math.round((items[bigIdx].value / tot) * 100)}%</b>
            <small id="cb-donut-lbl">${escHtml(items[bigIdx].label)}</small>
          </div>
        </div>
      </div>
    `;

    const pctEl = el.querySelector("#cb-donut-pct");
    const lblEl = el.querySelector("#cb-donut-lbl");
    const segEls = el.querySelectorAll("[data-cb-seg]");
    const rowEls = el.querySelectorAll("[data-cb-legend]");

    function focusSlice(idx) {
      const k = idx < 0 ? bigIdx : idx;
      if (pctEl) pctEl.textContent = `${Math.round((items[k].value / tot) * 100)}%`;
      if (lblEl) lblEl.textContent = items[k].label;
      segEls.forEach((s, i) => {
        s.style.opacity = idx < 0 || i === idx ? "1" : "0.32";
      });
      rowEls.forEach((row, i) => {
        row.classList.toggle("is-focus", i === idx);
        row.classList.toggle("is-dim", idx >= 0 && i !== idx);
      });
    }

    segEls.forEach((s, i) => {
      s.addEventListener("pointerenter", () => focusSlice(i));
      s.addEventListener("pointerleave", () => focusSlice(-1));
      s.addEventListener("click", () => {
        navigateFilterUrl(`/registrations?${filterParam}=${encodeURIComponent(items[i].label)}`);
      });
    });
    rowEls.forEach((rBtn, i) => {
      rBtn.addEventListener("pointerenter", () => focusSlice(i));
      rBtn.addEventListener("pointerleave", () => focusSlice(-1));
      rBtn.addEventListener("click", () => {
        navigateFilterUrl(`/registrations?${filterParam}=${encodeURIComponent(items[i].label)}`);
      });
    });
  }

  function renderVerticalBarsChart(payload) {
    if (!payload) return;
    let items = [];
    if (activeBarsTab === "expenses" && Array.isArray(payload.expense_categories) && payload.expense_categories.length) {
      items = payload.expense_categories.slice(0, 7).map((c) => ({
        label: c.category,
        value: Number(c.total || 0),
        metricLabel: "Spent",
        href: "/expenses",
      }));
    } else if (activeBarsTab === "expenses") {
      items = [{ label: "No Expenses", value: 0, metricLabel: "Spent" }];
    } else {
      items = (payload.slabs || []).map((s) => ({
        label: s.name,
        value: Number(s.revenue || 0),
        metricLabel: "Collected",
        subTitle: "Paid",
        subLabel: `${s.paid || 0} Passes`,
        href: `/registrations?slab=${encodeURIComponent(s.name)}`,
      }));
    }
    renderCorbelHatchedChart("apex-exec-bars", items, { isCurrency: true, height: 236 });
  }

  function applyBarsTab(tabName) {
    activeBarsTab = tabName || "revenue";
    sessionStorage.setItem("udaan-bars-tab", activeBarsTab);
    document.querySelectorAll("[data-bars-tab]").forEach((btn) => {
      btn.setAttribute("aria-selected", btn.dataset.barsTab === activeBarsTab ? "true" : "false");
    });
    const payload = parseChartPayload();
    if (payload) renderVerticalBarsChart(payload);
  }

  function applyAnalyticsTab(tabName) {
    activeAnalyticsTab = tabName || "slab";
    sessionStorage.setItem("udaan-analytics-tab", activeAnalyticsTab);
    document.querySelectorAll("[data-analytics-tab]").forEach((btn) => {
      btn.setAttribute("aria-selected", btn.dataset.analyticsTab === activeAnalyticsTab ? "true" : "false");
    });
    const payload = parseChartPayload();
    if (payload) renderPrimaryExecChart(payload);
  }

  function applyDistTab(tabName) {
    activeDistTab = tabName || "slab";
    sessionStorage.setItem("udaan-dist-tab", activeDistTab);
    document.querySelectorAll("[data-dist-tab]").forEach((btn) => {
      btn.setAttribute("aria-selected", btn.dataset.distTab === activeDistTab ? "true" : "false");
    });
    const payload = parseChartPayload();
    if (payload) renderDistDonutChart(payload);
  }

  function applyLedgerTab(tabName) {
    activeLedgerTab = tabName || "regs";
    sessionStorage.setItem("udaan-ledger-tab", activeLedgerTab);
    document.querySelectorAll("[data-ledger-tab]").forEach((btn) => {
      btn.setAttribute("aria-selected", btn.dataset.ledgerTab === activeLedgerTab ? "true" : "false");
    });
    document.querySelectorAll("[data-ledger-panel]").forEach((panel) => {
      panel.hidden = panel.dataset.ledgerPanel !== activeLedgerTab;
    });
  }

  function initApexDashboardCharts() {
    renderCorbelGauge();
    const payload = parseChartPayload();
    if (!payload) return;
    applyLedgerTab(activeLedgerTab);
    applyAnalyticsTab(activeAnalyticsTab);
    renderCorbelHeatmap(payload);
    applyDistTab(activeDistTab);
    applyBarsTab(activeBarsTab);
  }

  // ---------- Bulk Approve Selection State ----------
  function syncBulkSelection() {
    const bulkBar = document.querySelector("[data-bulk-bar]");
    if (!bulkBar) return;
    const countEl = bulkBar.querySelector("[data-bulk-count]");
    const inputsBox = bulkBar.querySelector("[data-bulk-inputs]");
    const selectedSet = new Set();
    document.querySelectorAll("[data-bulk-check]:checked").forEach((cb) => {
      if (cb.value) selectedSet.add(String(cb.value));
    });
    const ids = Array.from(selectedSet);
    if (countEl) countEl.textContent = String(ids.length);
    if (inputsBox) {
      inputsBox.innerHTML = "";
      ids.forEach((id) => {
        const inp = document.createElement("input");
        inp.type = "hidden";
        inp.name = "rids";
        inp.value = id;
        inputsBox.appendChild(inp);
      });
    }
    bulkBar.hidden = ids.length === 0;
  }

  document.addEventListener("change", (e) => {
    if (e.target && e.target.id === "bulk-select-all") {
      const checked = e.target.checked;
      document.querySelectorAll("tr[data-filter-item]").forEach((row) => {
        const cb = row.querySelector("[data-bulk-check]");
        if (cb) cb.checked = row.hidden ? false : checked;
      });
      // Mirror to mobile cards by value
      const checkedVals = new Set(
        Array.from(document.querySelectorAll("tr[data-filter-item] [data-bulk-check]:checked")).map((c) => c.value)
      );
      document.querySelectorAll(".mobile-cards [data-bulk-check]").forEach((cb) => {
        cb.checked = checkedVals.has(cb.value);
      });
      syncBulkSelection();
      return;
    }
    if (e.target && e.target.matches("[data-bulk-check]")) {
      const val = e.target.value;
      const state = e.target.checked;
      document.querySelectorAll("[data-bulk-check]").forEach((cb) => {
        if (cb.value === val) cb.checked = state;
      });
      syncBulkSelection();
    }
  });

  document.addEventListener("click", (e) => {
    const tabBtn = e.target.closest("[data-analytics-tab]");
    if (tabBtn) {
      applyAnalyticsTab(tabBtn.dataset.analyticsTab);
      return;
    }
    const distBtn = e.target.closest("[data-dist-tab]");
    if (distBtn) {
      applyDistTab(distBtn.dataset.distTab);
      return;
    }
    const barsBtn = e.target.closest("[data-bars-tab]");
    if (barsBtn) {
      applyBarsTab(barsBtn.dataset.barsTab);
      return;
    }
    const ledgerBtn = e.target.closest("[data-ledger-tab]");
    if (ledgerBtn) {
      applyLedgerTab(ledgerBtn.dataset.ledgerTab);
      return;
    }
    if (e.target.closest("[data-bulk-clear]")) {
      document.querySelectorAll("[data-bulk-check], #bulk-select-all").forEach((cb) => {
        cb.checked = false;
      });
      syncBulkSelection();
      return;
    }
  });

  // ---------- Soft Page Refresh (Real-Time Cross-Device Sync) ----------
  let lastKnownVersion = null;
  let lastKnownAuditId = null;
  function isUserEditing() {
    const active = document.activeElement;
    if (!active) return false;
    if (active.matches("input, textarea, select") && !active.matches("[data-live-search]")) {
      return true;
    }
    return false;
  }

  async function refreshLiveBadges(checkCatchup = false) {
    try {
      const res = await fetch("/api/state?light=1", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      const onActivity = Boolean(document.querySelector("[data-activity-page]"));
      const versionChanged = lastKnownVersion !== null && data.version !== lastKnownVersion;
      const auditChanged =
        onActivity &&
        lastKnownAuditId !== null &&
        typeof data.latest_audit_id === "number" &&
        data.latest_audit_id > lastKnownAuditId;
      lastKnownVersion = data.version;
      if (typeof data.latest_audit_id === "number") {
        lastKnownAuditId = data.latest_audit_id;
      }
      if (checkCatchup && (versionChanged || auditChanged)) {
        await softRefreshView();
      }
      document.querySelectorAll("[data-badge-pending]").forEach((el) => {
        el.textContent = data.pending;
        el.hidden = !data.pending;
      });
      const syncText = document.getElementById("sidebar-sync-text");
      if (syncText && data.last_sync_message) {
        syncText.textContent = data.last_sync_message;
      }
      if (checkCatchup && typeof window.__udaanPollAdminAlerts === "function") {
        window.__udaanPollAdminAlerts();
      }
    } catch {
      // Ignore transient offline error.
    }
  }

  async function softRefreshView() {
    if (isUserEditing()) return;
    const root = document.getElementById("live-view-root");
    if (!root) return;
    // Do not wipe create/edit registration form or dirty Invoice Desk inputs while user is entering details.
    if (root.dataset.noAutoRefresh === "1") return;
    if (document.getElementById("invoice-desk-root")) {
      const invEditOpen = !document.getElementById("inv-edit-modal")?.hidden;
      const invDirty = ["inv-delegate-name", "inv-delegate-phone", "inv-delegate-email", "inv-up-name", "inv-upload-file"]
        .some((id) => Boolean((document.getElementById(id)?.value || "").trim()));
      if (invEditOpen || invDirty) return;
    }

    const searchInput = document.querySelector("[data-live-search]");
    const wasSearchFocused = searchInput && document.activeElement === searchInput;
    const selStart = wasSearchFocused ? searchInput.selectionStart : null;
    const selEnd = wasSearchFocused ? searchInput.selectionEnd : null;
    const savedSearch = searchInput ? searchInput.value : null;
    const scrollY = window.scrollY;

    try {
      const res = await fetch(window.location.href, {
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!res.ok) return;
      const html = await res.text();
      const doc = new DOMParser().parseFromString(html, "text/html");
      const fresh = doc.getElementById("live-view-root");
      if (!fresh) return;

      root.innerHTML = fresh.innerHTML;
      const freshHdr = doc.querySelector(".page-header-row");
      const curHdr = document.querySelector(".page-header-row");
      if (freshHdr && curHdr) curHdr.innerHTML = freshHdr.innerHTML;

      // Restore search query, focus & filter chips cleanly.
      const newSearch = document.querySelector("[data-live-search]");
      if (newSearch && savedSearch !== null) {
        newSearch.value = savedSearch;
        if (wasSearchFocused) {
          newSearch.focus({ preventScroll: true });
          if (selStart !== null && selEnd !== null) {
            newSearch.setSelectionRange(selStart, selEnd);
          }
        }
      }
      if (activeStatusFilter) {
        document.querySelectorAll("[data-chips] button[data-value]").forEach((btn) => {
          btn.setAttribute("aria-pressed", (btn.dataset.value || "") === activeStatusFilter ? "true" : "false");
        });
      }
      applyFilters();
      syncBulkSelection();
      restorePaymentPane();
      initApexDashboardCharts();
      if (typeof window.__udaanInitInvoicesPage === "function") window.__udaanInitInvoicesPage();
      window.scrollTo({ top: scrollY });
    } catch {
      // Ignore transient network hiccup.
    }
  }

  function scheduleRefresh(delayMs = 180) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => {
      refreshLiveBadges();
      softRefreshView();
    }, delayMs);
  }

  // ---------- In-Browser OCR Fallback (when server Tesseract binary is absent) ----------
  let tesseractPromise = null;
  function loadTesseractJs() {
    if (window.Tesseract) return Promise.resolve(window.Tesseract);
    if (!tesseractPromise) {
      tesseractPromise = new Promise((resolve, reject) => {
        const s = document.createElement("script");
        s.src = "https://cdn.jsdelivr.net/npm/tesseract.js@5/dist/tesseract.min.js";
        s.onload = () => (window.Tesseract ? resolve(window.Tesseract) : reject(new Error("Tesseract.js failed")));
        s.onerror = () => reject(new Error("Could not load Tesseract.js from CDN"));
        document.head.appendChild(s);
      });
    }
    return tesseractPromise;
  }

  async function preprocessImageForOcr(imageUrl) {
    const img = new Image();
    img.crossOrigin = "anonymous";
    await new Promise((res, rej) => {
      img.onload = res;
      img.onerror = rej;
      img.src = imageUrl;
    });
    const scale = img.width < 1100 ? Math.min(3, 1400 / Math.max(1, img.width)) : 1;
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(img.width * scale);
    canvas.height = Math.round(img.height * scale);
    const ctx = canvas.getContext("2d");
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);

    const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const d = imgData.data;
    let sumLuma = 0;
    for (let i = 0; i < d.length; i += 16) {
      sumLuma += 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
    }
    const avgLuma = sumLuma / Math.max(1, d.length / 16);
    const invert = avgLuma < 120;
    for (let i = 0; i < d.length; i += 4) {
      let g = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
      if (invert) g = 255 - g;
      d[i] = d[i + 1] = d[i + 2] = g;
    }
    ctx.putImageData(imgData, 0, 0);
    return canvas;
  }

  async function runBrowserOcr(imageUrl, postOcrUrl, submitBtn, silentToast = false) {
    try {
      if (submitBtn) submitBtn.textContent = "Reading OCR…";
      if (!silentToast) showToast("Reading screenshot in browser…", "info");
      const Tesseract = await loadTesseractJs();
      const source = await preprocessImageForOcr(imageUrl).catch(() => imageUrl);
      const result = await Tesseract.recognize(source, "eng");
      const text = result?.data?.text || "";

      const res = await fetch(postOcrUrl, {
        method: "POST",
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
          "Content-Type": "application/json",
          "X-CSRF-Token": csrf,
        },
        body: JSON.stringify({ ocr_text: text }),
      });
      const data = await res.json().catch(() => ({}));
      if (!silentToast) {
        showToast(data.message || "OCR complete.", data.category === "error" ? "error" : "success");
      }
      return data;
    } catch (err) {
      if (!silentToast) showToast(`Browser OCR unavailable: ${err.message}`, "error");
      return { ok: false };
    }
  }

  async function runBatchOcr(btn) {
    const url = btn.dataset.url;
    if (!url) return;
    const origHtml = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "Scanning…";
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
          "X-CSRF-Token": csrf,
        },
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(data.error || "Batch OCR failed.", "error");
        return;
      }
      if (data.mode === "server") {
        showToast(data.message || "Batch OCR completed.", "success");
        await refreshLiveBadges();
        await softRefreshView();
        return;
      }
      const tasks = data.tasks || [];
      if (!tasks.length) {
        showToast(data.message || "No unscanned image proofs found.", "info");
        return;
      }
      for (let i = 0; i < tasks.length; i++) {
        btn.textContent = `OCR ${i + 1}/${tasks.length}…`;
        await runBrowserOcr(tasks[i].image_url, tasks[i].post_ocr_url, null, true);
      }
      showToast(`Finished OCR on ${tasks.length} payment proof(s).`, "success");
      await refreshLiveBadges();
      await softRefreshView();
    } catch {
      showToast("Network error running batch OCR.", "error");
    } finally {
      if (document.body.contains(btn)) {
        btn.disabled = false;
        btn.innerHTML = origHtml;
      }
    }
  }

  function applyUnclaimedUi(checked) {
    const nameEl = document.getElementById("f-name");
    const phoneEl = document.getElementById("f-phone");
    const allowClosedEl = document.getElementById("f-allow-closed");
    if (nameEl) nameEl.required = !checked;
    if (phoneEl) phoneEl.required = !checked;
    if (checked && allowClosedEl) allowClosedEl.checked = true;
  }

  document.addEventListener("change", (e) => {
    if (e.target && e.target.id === "f-unclaimed") {
      applyUnclaimedUi(e.target.checked);
      return;
    }
    if (e.target && e.target.id === "f-slab") {
      const opt = e.target.selectedOptions?.[0];
      const guestsEl = document.getElementById("f-guests");
      if (opt && guestsEl) {
        const sName = (opt.dataset.name || "").toLowerCase();
        guestsEl.value = sName.includes("couple") ? "2" : "1";
      }
      if (opt && opt.dataset.open === "0") {
        const allowClosedEl = document.getElementById("f-allow-closed");
        if (allowClosedEl) allowClosedEl.checked = true;
      }
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && !isUserEditing() && !e.metaKey && !e.ctrlKey && !e.altKey) {
      const searchEl = document.querySelector("[data-live-search]");
      if (searchEl) {
        e.preventDefault();
        searchEl.focus();
        searchEl.select?.();
      }
    }
  });

  // ---------- AJAX Forms (Instant Zero-Reload Mutations) ----------
  document.addEventListener("submit", async (e) => {
    const form = e.target;
    if (!(form instanceof HTMLFormElement)) return;

    const submitBtn = e.submitter || form.querySelector('button[type="submit"], button:not([type])');
    const confirmText = (submitBtn && submitBtn.dataset && submitBtn.dataset.confirm) || form.dataset.confirm;
    if (confirmText && !window.confirm(confirmText)) {
      e.preventDefault();
      return;
    }

    if (!form.matches("[data-ajax]")) {
      // Normal form submit: temporarily indicate working without permanent stuck state.
      if (!e.defaultPrevented && e.submitter && !e.submitter.hasAttribute("data-no-disable")) {
        const btn = e.submitter;
        btn.dataset.origHtml = btn.innerHTML;
        setTimeout(() => {
          btn.disabled = true;
        }, 0);
      }
      return;
    }

    e.preventDefault();
    const actionUrl = (submitBtn && submitBtn.getAttribute("formaction")) || form.action || window.location.href;
    const origHtml = submitBtn ? submitBtn.innerHTML : "";
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = "Working…";
    }

    try {
      const formData = new FormData(form);
      lastLocalActionAt = Date.now();
      const res = await fetch(actionUrl, {
        method: (form.method || "POST").toUpperCase(),
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
          "X-CSRF-Token": csrf,
        },
        body: formData,
      });
      const data = await res.json().catch(() => ({}));
      if (data.fallback === "browser_ocr" && data.image_url) {
        await runBrowserOcr(data.image_url, form.dataset.ocrUrl || form.action, submitBtn);
        await refreshLiveBadges();
        await softRefreshView();
      } else if (!res.ok || data.ok === false) {
        showToast(data.error || data.message || "Action could not be completed.", "error");
        await softRefreshView();
      } else {
        navPrefetchCache.clear();
        showToast(data.message || "Saved.", data.category === "error" ? "error" : "success");
        document.querySelectorAll("[data-bulk-check], #bulk-select-all").forEach((cb) => {
          cb.checked = false;
        });
        await refreshLiveBadges();
        await softRefreshView();
      }
    } catch {
      showToast("Network error while contacting server.", "error");
    } finally {
      if (submitBtn && document.body.contains(submitBtn)) {
        submitBtn.disabled = false;
        submitBtn.innerHTML = origHtml;
      }
    }
  });

  // Restore any disabled buttons on browser Back/Forward cache (iOS Safari).
  window.addEventListener("pageshow", () => {
    document.querySelectorAll("button[disabled][data-orig-html]").forEach((btn) => {
      btn.disabled = false;
      btn.innerHTML = btn.dataset.origHtml;
    });
  });

  // ---------- Real-Time SSE Connection + iOS Resume Catch-Up ----------
  if (document.body.dataset.authenticated === "1" && "EventSource" in window) {
    const livePill = document.getElementById("live-status-pill");
    const liveText = document.getElementById("live-status-text");
    let activeEs = null;
    let reconnectTimer = null;

    function connectStream(force = false) {
      if (activeEs && !force && activeEs.readyState !== 2) return;
      if (activeEs) {
        try {
          activeEs.close();
        } catch {}
        activeEs = null;
      }
      const es = new EventSource("/api/stream");
      activeEs = es;
      es.addEventListener("connected", () => {
        if (livePill) livePill.classList.remove("offline");
        if (liveText) liveText.textContent = "Live";
        clearTimeout(reconnectTimer);
        refreshLiveBadges(true);
      });
      es.addEventListener("update", (evt) => {
        try {
          const data = JSON.parse(evt.data);
          if (typeof data.version === "number") lastKnownVersion = data.version;
          navPrefetchCache.clear();
          const fromSelf = Date.now() - lastLocalActionAt < 1400;
          if (!fromSelf && data.message) {
            showToast(data.message, data.is_warn ? "error" : "info");
          }
          if (data.type === "admin_alert" && document.body.dataset.role === "admin") {
            if (typeof window.__udaanHandleAdminPush === "function") {
              window.__udaanHandleAdminPush(data, fromSelf);
            }
          }
          scheduleRefresh(150);
        } catch {
          scheduleRefresh(250);
        }
      });
      es.onerror = () => {
        if (livePill) livePill.classList.add("offline");
        if (liveText) liveText.textContent = "Reconnecting";
        clearTimeout(reconnectTimer);
        if (es.readyState === 2) {
          reconnectTimer = setTimeout(() => {
            if (document.visibilityState === "visible") connectStream(true);
          }, 3200);
        }
      };
    }

    function ensureStreamAlive() {
      if (document.visibilityState !== "visible") return;
      if (!activeEs || activeEs.readyState === 2) connectStream(true);
      refreshLiveBadges(true);
    }

    connectStream();
    refreshLiveBadges(false);
    document.addEventListener("visibilitychange", ensureStreamAlive);
    window.addEventListener("focus", ensureStreamAlive);
    window.addEventListener("online", () => connectStream(true));
    setInterval(ensureStreamAlive, 20000);
    setInterval(() => {
      if (document.visibilityState === "visible" && document.querySelector("[data-activity-page]")) {
        refreshLiveBadges(true);
      }
    }, 4500);
  }

  // ---------- Desk Camera QR Scanner (Native BarcodeDetector + iOS jsQR Fallback) ----------
  let scannerStream = null;
  let scannerRaf = null;
  let jsQrPromise = null;

  function loadJsQr() {
    if (window.jsQR) return Promise.resolve(window.jsQR);
    if (!jsQrPromise) {
      jsQrPromise = new Promise((resolve, reject) => {
        const s = document.createElement("script");
        s.src = "https://cdn.jsdelivr.net/npm/jsqr@1.4.0/dist/jsQR.min.js";
        s.onload = () => (window.jsQR ? resolve(window.jsQR) : reject(new Error("jsQR load failed")));
        s.onerror = () => reject(new Error("Offline — could not load iOS QR decoder"));
        document.head.appendChild(s);
      });
    }
    return jsQrPromise;
  }

  async function stopCameraScanner() {
    if (scannerRaf) {
      cancelAnimationFrame(scannerRaf);
      scannerRaf = null;
    }
    if (scannerStream) {
      scannerStream.getTracks().forEach((t) => t.stop());
      scannerStream = null;
    }
    const video = document.getElementById("qr-video");
    const box = document.getElementById("scanner-container");
    if (video) video.srcObject = null;
    if (box) box.hidden = true;
  }

  async function handleDecodedQr(raw) {
    const match = String(raw || "").match(/\/checkin\/([A-Za-z0-9_-]+)/);
    await stopCameraScanner();
    if (match) {
      window.location.href = `/checkin/${match[1]}`;
      return true;
    }
    showToast("QR scanned: not a UDAAN pass link.", "error");
    return false;
  }

  async function startCameraScanner() {
    const msgEl = document.getElementById("scanner-status");
    const box = document.getElementById("scanner-container");
    const video = document.getElementById("qr-video");
    if (!video || !box) return;

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      if (msgEl) {
        msgEl.textContent =
          "Live camera scanning requires HTTPS (open via Render URL or HTTPS Tunnel). Use instant search below on HTTP.";
        msgEl.hidden = false;
      }
      return;
    }

    let detector = null;
    let jsQrFn = null;
    if ("BarcodeDetector" in window) {
      detector = new BarcodeDetector({ formats: ["qr_code"] });
    } else {
      try {
        jsQrFn = await loadJsQr();
      } catch (err) {
        if (msgEl) {
          msgEl.textContent =
            "Camera QR decoder could not be loaded offline. Use iPhone Camera app directly to scan pass QR or search below.";
          msgEl.hidden = false;
        }
        return;
      }
    }

    try {
      scannerStream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: "environment" },
      });
      video.srcObject = scannerStream;
      await video.play();
      box.hidden = false;
      if (msgEl) msgEl.hidden = true;

      const scanCanvas = document.createElement("canvas");
      const scanCtx = scanCanvas.getContext("2d", { willReadFrequently: true });
      let lastScanTs = 0;

      const tick = async (ts = 0) => {
        if (!scannerStream) return;
        if (detector) {
          try {
            const codes = await detector.detect(video);
            if (codes.length > 0 && codes[0].rawValue) {
              await handleDecodedQr(codes[0].rawValue);
              return;
            }
          } catch {
            // Keep scanning frames.
          }
        } else if (jsQrFn && scanCtx && ts - lastScanTs > 130 && video.readyState >= 2 && video.videoWidth > 0) {
          lastScanTs = ts;
          const w = Math.min(540, video.videoWidth);
          const h = Math.round((w / video.videoWidth) * video.videoHeight);
          if (scanCanvas.width !== w || scanCanvas.height !== h) {
            scanCanvas.width = w;
            scanCanvas.height = h;
          }
          scanCtx.drawImage(video, 0, 0, w, h);
          const img = scanCtx.getImageData(0, 0, w, h);
          const code = jsQrFn(img.data, w, h, { inversionAttempts: "dontInvert" });
          if (code && code.data) {
            await handleDecodedQr(code.data);
            return;
          }
        }
        scannerRaf = requestAnimationFrame(tick);
      };
      scannerRaf = requestAnimationFrame(tick);
    } catch (err) {
      if (msgEl) {
        msgEl.textContent = `Camera permission blocked or unavailable (${err.message}). On iPhone, allow camera access in Safari or scan with iOS Camera app.`;
        msgEl.hidden = false;
      }
    }
  }

  // ---------- Instant Zero-Reload Navigation + Hover Prefetch (Keeps CSS, Charts & SSE Warm) ----------
  const navPrefetchCache = new Map();
  let activeNavController = null;

  function isFastNavEligible(link) {
    if (!link || document.body.dataset.authenticated !== "1") return false;
    if (link.hasAttribute("download") || link.hasAttribute("data-preview-url")) return false;
    const target = (link.getAttribute("target") || "").toLowerCase();
    if (target && target !== "_self") return false;
    let url;
    try {
      url = new URL(link.href, window.location.origin);
    } catch {
      return false;
    }
    if (url.origin !== window.location.origin) return false;
    const p = url.pathname;
    if (
      p === "/logout" ||
      p === "/reports.csv" ||
      p === "/backup.zip" ||
      p.endsWith(".pdf") ||
      p.endsWith(".csv") ||
      p.startsWith("/uploads/") ||
      p.startsWith("/qr/") ||
      p.startsWith("/api/")
    ) {
      return false;
    }
    return true;
  }

  async function fetchPageHtml(url, usePrefetch = true) {
    if (usePrefetch) {
      const cached = navPrefetchCache.get(url);
      if (cached && Date.now() - cached.ts < 4000) {
        navPrefetchCache.delete(url);
        return cached.html;
      }
    }
    if (activeNavController) activeNavController.abort();
    activeNavController = new AbortController();
    const res = await fetch(url, {
      headers: { "X-Requested-With": "XMLHttpRequest" },
      signal: activeNavController.signal,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    if (res.redirected && res.url.includes("/login")) {
      window.location.href = res.url;
      return null;
    }
    return await res.text();
  }

  function setNavProgress(active) {
    const bar = document.getElementById("nav-progress");
    if (!bar) return;
    bar.classList.toggle("active", Boolean(active));
  }

  async function softNavigate(url, pushHistory = true) {
    setNavProgress(true);
    try {
      const html = await fetchPageHtml(url, true);
      if (!html) return;
      const doc = new DOMParser().parseFromString(html, "text/html");
      const freshCss = doc.querySelector('link[rel="stylesheet"][href*="/static/css/app.css"]');
      const curCss = document.querySelector('link[rel="stylesheet"][href*="/static/css/app.css"]');
      if (freshCss && curCss && freshCss.getAttribute("href") !== curCss.getAttribute("href")) {
        window.location.href = url;
        return;
      }
      const freshMain = doc.querySelector("main.main-content");
      if (!freshMain) {
        window.location.href = url;
        return;
      }

      const applyDomSwap = () => {
        const curBand = document.querySelector(".sapphire-band");
        const freshBand = doc.querySelector(".sapphire-band");
        if (curBand && freshBand) curBand.className = freshBand.className;

        const curHero = document.querySelector(".hero-inner");
        const freshHero = doc.querySelector(".hero-inner");
        if (curHero && freshHero) curHero.innerHTML = freshHero.innerHTML;

        const curMain = document.querySelector("main.main-content");
        if (curMain) {
          curMain.className = freshMain.className;
          curMain.innerHTML = freshMain.innerHTML;
          curMain.classList.remove("view-enter");
          void curMain.offsetWidth;
          curMain.classList.add("view-enter");
        }

        const freshSidebarNav = doc.querySelector(".sidebar-nav");
        const curSidebarNav = document.querySelector(".sidebar-nav");
        if (freshSidebarNav && curSidebarNav) curSidebarNav.innerHTML = freshSidebarNav.innerHTML;

        const freshDock = doc.querySelector("#app-sidebar");
        const curDock = document.querySelector("#app-sidebar");
        if (freshDock && curDock) curDock.innerHTML = freshDock.innerHTML;

        const freshMorePop = doc.querySelector("#cb-top-more-menu");
        const curMorePop = document.querySelector("#cb-top-more-menu");
        if (freshMorePop && curMorePop) {
          curMorePop.innerHTML = freshMorePop.innerHTML;
          curMorePop.hidden = true;
        }
        document.getElementById("cb-top-more-btn")?.setAttribute("aria-expanded", "false");

        const freshTopNav = doc.querySelector(".top-nav");
        const curTopNav = document.querySelector(".top-nav");
        if (freshTopNav && curTopNav) curTopNav.innerHTML = freshTopNav.innerHTML;

        const freshMobileNav = doc.querySelector(".mobile-tabbar");
        const curMobileNav = document.querySelector(".mobile-tabbar");
        if (freshMobileNav && curMobileNav) curMobileNav.innerHTML = freshMobileNav.innerHTML;

        const freshProfilePill = doc.querySelector(".profile-nav-pill");
        const curProfilePill = document.querySelector(".profile-nav-pill");
        if (freshProfilePill && curProfilePill) curProfilePill.className = freshProfilePill.className;

        document.querySelector(".workspace-shell")?.classList.remove("mobile-sidebar-open");

        if (doc.title) document.title = doc.title;
        if (pushHistory && url !== window.location.href) {
          history.pushState({ udaanNav: true }, "", url);
        }

        activeStatusFilter = "";
        openedSelectedHref = "";
        toggleSheet(false);
        closePreview();
        const mergeModalEl = document.getElementById("merge-modal");
        if (mergeModalEl) mergeModalEl.hidden = true;
        const profModalEl = document.getElementById("profile-edit-modal");
        if (profModalEl) profModalEl.hidden = true;
        const notifModalEl = document.getElementById("admin-notif-modal");
        if (notifModalEl) notifModalEl.hidden = true;
        const cmdkEl = document.getElementById("cmdk-modal");
        if (cmdkEl) cmdkEl.hidden = true;
        restorePaymentPane();
        applyFilters();
        syncBulkSelection();
        syncThemeAndPaletteControls();
        requestAnimationFrame(() => syncCorbelNavInk(false));
        initApexDashboardCharts();
        if (typeof window.__udaanInitInvoicesPage === "function") window.__udaanInitInvoicesPage();
        window.scrollTo({ top: 0, behavior: "auto" });
      };

      const prefersReduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (document.startViewTransition && !prefersReduced) {
        await document.startViewTransition(applyDomSwap).finished.catch(() => {});
      } else {
        applyDomSwap();
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      window.location.href = url;
    } finally {
      setNavProgress(false);
    }
  }

  function prefetchHref(link) {
    if (!link || !isFastNavEligible(link)) return;
    if (new URL(link.href, window.location.origin).pathname === "/activity") return;
    const href = link.href;
    if (href === window.location.href) return;
    const prev = navPrefetchCache.get(href);
    if (prev && Date.now() - prev.ts < 4000) return;
    fetch(href, { headers: { "X-Requested-With": "XMLHttpRequest" } })
      .then((r) => (r.ok ? r.text() : null))
      .then((html) => {
        if (html) navPrefetchCache.set(href, { ts: Date.now(), html });
      })
      .catch(() => {});
  }

  document.addEventListener("pointerenter", (e) => {
    const link = e.target.closest?.(".sidebar-link, .top-nav-link, .tab-item, .dist-pill, .kpi-card, .sheet-link");
    prefetchHref(link);
  }, true);

  document.addEventListener("touchstart", (e) => {
    const link = e.target.closest?.("a[href]");
    prefetchHref(link);
  }, { passive: true, capture: true });

  document.addEventListener("click", (e) => {
    const gsBtn = e.target.closest("[data-gs-inspect]");
    if (gsBtn) {
      const box = document.getElementById("gs-inspect-results");
      if (!box) return;
      const sourceKey = gsBtn.dataset.gsInspect || "all";
      const origTxt = gsBtn.textContent;
      gsBtn.disabled = true;
      gsBtn.textContent = "Checking Sheet…";
      const escTxt = (val) => String(val ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));

      fetch("/google-sync/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf, Accept: "application/json" },
        body: JSON.stringify({ source_key: sourceKey }),
      })
        .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
          if (!ok || !d.ok) {
            showToast(d.error || "Could not inspect Google Sheet.", "error");
            return;
          }
          box.hidden = false;
          const cards = (d.results || []).map((item) => {
            if (!item.ok) {
              return `<div class="flash error" style="margin-bottom:10px"><strong>${escTxt(item.slab_name)}:</strong> ${escTxt(item.error || "Connection failed")}</div>`;
            }
            const fieldOrder = [
              ["name", "Name"],
              ["phone", "Phone"],
              ["email", "Email"],
              ["home_club", "Club"],
              ["zone", "Zone"],
              ["food", "Food"],
              ["payment_url", "Proof"],
              ["utr_ref", "UTR"],
              ...(item.is_couple ? [["partner_name", "Partner Name"], ["partner_food", "Partner Food"]] : []),
            ];
            const chips = fieldOrder.map(([k, lbl]) => {
              const found = Boolean(item.detected && item.detected[k]);
              return `<span class="pill ${found ? "paid" : "pending"}">${found ? "✓" : "!"} ${escTxt(lbl)}</span>`;
            }).join(" ");
            const rowsHtml = (item.previews || []).map((p) => `
              <tr>
                <td class="mono">#${escTxt(p.row_number)}</td>
                <td><strong>${escTxt(p.name || "—")}</strong>${p.partner_name ? ` &amp; ${escTxt(p.partner_name)}` : ""}<span class="sub-text mono">${escTxt(p.phone || "No phone")}</span></td>
                <td>${escTxt(p.zone || "Unassigned")} · ${escTxt(p.food || "Unspecified")}${p.partner_food ? ` + ${escTxt(p.partner_food)}` : ""}</td>
                <td class="tnum">${p.amount != null ? `₹${Number(p.amount).toLocaleString("en-IN")}` : "TBD"} (${escTxt(p.guest_count)}G)</td>
                <td><span class="pill ${p.synced ? "paid" : (p.deleted ? "warning" : "pending")}">${escTxt(p.state)}</span></td>
              </tr>`).join("") || '<tr><td colspan="5" class="empty-state">Sheet has headers only — submit a test form row to verify parsing.</td></tr>';
            const delBanner = item.deleted_count
              ? `<div class="flash warning" style="margin:8px 0;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
                  <span><strong>${item.deleted_count} row(s) blocked</strong> because a matching registration was deleted earlier in UDAAN HUB.</span>
                  <button type="button" class="btn small primary" data-gs-reset-deleted>Allow Deleted &amp; Re-Sync Now</button>
                </div>`
              : "";
            const hdrList = Array.isArray(item.headers) && item.headers.length
              ? `<p class="sub-text" style="margin:0 0 8px">Sheet columns: <span class="mono">${escTxt(item.headers.join(" · "))}</span></p>`
              : "";
            return `
              <div style="margin-bottom:16px">
                <div class="card-header" style="margin-bottom:8px">
                  <div>
                    <h4 class="card-title">${escTxt(item.slab_name)} · Connection Verified ✓</h4>
                    <p class="card-subtitle">${item.total_rows} Sheet row(s) · ${item.synced_count} in Hub${item.deleted_count ? ` (${item.deleted_count} deleted-skipped)` : ""} · ${item.pending_sync_count} ready to import${item.incomplete_count ? ` · ${item.incomplete_count} incomplete` : ""}</p>
                  </div>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">${chips}</div>
                ${hdrList}
                ${delBanner}
                <div class="table-wrap">
                  <table>
                    <thead><tr><th>Row</th><th>Delegate &amp; Partner</th><th>Zone &amp; Food</th><th>Rate</th><th>Hub Status</th></tr></thead>
                    <tbody>${rowsHtml}</tbody>
                  </table>
                </div>
              </div>`;
          }).join("");
          box.innerHTML = `<div class="card-header"><h3 class="card-title">Live Google Sheet Field &amp; Sync Check</h3></div>${cards}`;
          box.scrollIntoView({ behavior: "smooth", block: "nearest" });
          showToast("Verified Google Sheet headers & sync state!", "success");
        })
        .catch(() => showToast("Network error inspecting Google Sheet.", "error"))
        .finally(() => {
          gsBtn.disabled = false;
          gsBtn.textContent = origTxt;
        });
      return;
    }
    const gsResetBtn = e.target.closest("[data-gs-reset-deleted]");
    if (gsResetBtn) {
      gsResetBtn.disabled = true;
      gsResetBtn.textContent = "Re-Syncing…";
      fetch("/google-sync/reset-deleted", {
        method: "POST",
        headers: { "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf, Accept: "application/json" },
      })
        .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
        .then(({ ok, d }) => {
          showToast(d.message || d.error || "Finished re-sync.", ok ? "success" : "error");
          if (ok) setTimeout(() => window.location.reload(), 650);
        })
        .catch(() => showToast("Network error clearing deleted blocklist.", "error"))
        .finally(() => {
          gsResetBtn.disabled = false;
          gsResetBtn.textContent = "Allow Deleted & Re-Sync Now";
        });
      return;
    }
    const batchBtn = e.target.closest("[data-batch-ocr]");
    if (batchBtn) {
      runBatchOcr(batchBtn);
      return;
    }
    if (e.target.closest("#quick-unclaimed-og")) {
      const unclaimedEl = document.getElementById("f-unclaimed");
      const allowClosedEl = document.getElementById("f-allow-closed");
      const slabEl = document.getElementById("f-slab");
      const nameEl = document.getElementById("f-name");
      const phoneEl = document.getElementById("f-phone");
      const amtEl = document.getElementById("f-amount");
      const statusEl = document.getElementById("f-status");
      const methEl = document.getElementById("f-method");
      const notesEl = document.getElementById("f-notes");
      if (unclaimedEl) unclaimedEl.checked = true;
      if (allowClosedEl) allowClosedEl.checked = true;
      applyUnclaimedUi(true);
      if (slabEl) {
        const ogOpt = Array.from(slabEl.options).find((o) => (o.dataset.name || "").toLowerCase().includes("og"));
        if (ogOpt) slabEl.value = ogOpt.value;
      }
      if (nameEl) nameEl.value = "Unclaimed Payment";
      if (phoneEl) phoneEl.value = "";
      if (amtEl) amtEl.value = "6255";
      if (statusEl) statusEl.value = "Paid";
      if (methEl) methEl.value = "UPI";
      if (notesEl && !notesEl.value) notesEl.value = "Paid ₹6,255 into OG Gang — awaiting name/details.";
      document.getElementById("f-utr")?.focus();
      showToast("Prefilled Unclaimed OG Gang (₹6,255 · Paid). Click Save registration.", "success");
      return;
    }
    if (e.target.closest("#start-qr-scan")) startCameraScanner();
    if (e.target.closest("#stop-qr-scan")) stopCameraScanner();
    const copyBtn = e.target.closest("[data-copy-text]");
    if (copyBtn) {
      const text = copyBtn.dataset.copyText || "";
      const toastMsg = copyBtn.dataset.copyToast || "Copied to clipboard.";
      if (navigator.clipboard && text) {
        navigator.clipboard.writeText(text).then(
          () => showToast(toastMsg, "success"),
          () => showToast("Copy failed; select text manually.", "error")
        );
      }
      return;
    }

    if (e.target.closest("[data-print-page]")) {
      window.print();
      return;
    }

    // ---------- 1-Tap Preview Image Share (iOS / Android Share Sheet + Desktop fallback) ----------
    const previewTrigger = e.target.closest("[data-preview-url]");
    if (previewTrigger) {
      const pUrl = previewTrigger.dataset.previewUrl || "";
      const pTitle = previewTrigger.dataset.previewTitle || "UDAAN HUB Pass";
      const pKind = previewTrigger.dataset.previewKind || "";
      const pShareText = previewTrigger.dataset.shareText || pTitle;
      const shareBtn = document.getElementById("preview-modal-share");
      if (shareBtn) {
        if (pKind === "image" && pUrl) {
          shareBtn.hidden = false;
          const lowerT = pTitle.toLowerCase();
          shareBtn.textContent = lowerT.includes("upi") ? "Share QR" : (lowerT.includes("pass") ? "Share Pass" : "Share Image");
          shareBtn.dataset.shareUrl = pUrl;
          shareBtn.dataset.shareTitle = pTitle;
          shareBtn.dataset.shareText = pShareText;
          window.__udaanShareBlobPromise = fetch(pUrl, { credentials: "same-origin" })
            .then((resp) => (resp.ok ? resp.blob() : null))
            .catch(() => null);
        } else {
          shareBtn.hidden = true;
          window.__udaanShareBlobPromise = null;
        }
      }
    }

    if (e.target.closest("#preview-modal-share")) {
      const shareBtn = document.getElementById("preview-modal-share");
      const sUrl = shareBtn?.dataset.shareUrl || "";
      const sTitle = shareBtn?.dataset.shareTitle || "UDAAN : HIGH FIVE";
      const sText = shareBtn?.dataset.shareText || sTitle;
      const fileSlug = sTitle.toLowerCase().includes("upi") ? "udaan-upi-qr.png" : "udaan-pass.png";
      (async () => {
        try {
          const blob = window.__udaanShareBlobPromise ? await window.__udaanShareBlobPromise : await fetch(sUrl).then((r) => r.blob());
          if (blob && navigator.share) {
            const file = new File([blob], fileSlug, { type: blob.type || "image/png" });
            if (navigator.canShare && navigator.canShare({ files: [file] })) {
              await navigator.share({ files: [file], title: sTitle, text: sText });
              return;
            }
            await navigator.share({ title: sTitle, text: sText, url: new URL(sUrl, window.location.origin).href });
            return;
          }
        } catch (err) {
          if (err && err.name === "AbortError") return;
        }
        const dl = document.getElementById("preview-modal-download");
        if (dl && dl.href && dl.href !== "#") {
          dl.click();
          showToast("Downloaded PNG — attach directly in WhatsApp.", "info");
        }
      })();
      return;
    }

    // ---------- Merge Duplicate / Claim Unclaimed Payment Modal ----------
    const mergeOpenBtn = e.target.closest("[data-merge-open]");
    if (mergeOpenBtn) {
      const mModal = document.getElementById("merge-modal");
      const mForm = document.getElementById("merge-modal-form");
      const dropInput = document.getElementById("merge-drop-id");
      const donorBox = document.getElementById("merge-donor-summary");
      const keepSelect = document.getElementById("merge-keep-select");
      const searchBox = document.getElementById("merge-target-search");
      const nextInput = document.getElementById("merge-next-input");
      const titleEl = document.getElementById("merge-modal-title");
      if (!mModal || !mForm || !dropInput || !keepSelect) return;

      const dropId = parseInt(mergeOpenBtn.dataset.dropId || "0", 10);
      const dropName = mergeOpenBtn.dataset.dropName || "";
      const dropMeta = mergeOpenBtn.dataset.dropMeta || "";
      const isClaim = mergeOpenBtn.dataset.isUnclaimed === "1";

      let targets = [];
      dropInput.value = String(dropId);
      if (nextInput) nextInput.value = window.location.pathname + window.location.search;
      if (titleEl) titleEl.textContent = isClaim ? "Claim Unclaimed Payment to Participant" : "Merge Duplicate Registrations";
      if (donorBox) {
        donorBox.innerHTML = "";
        const lbl = document.createElement("div");
        lbl.innerHTML = `<strong>Absorbing &amp; Removing:</strong>`;
        const detail = document.createElement("div");
        detail.className = "sub-text mono";
        detail.style.marginTop = "2px";
        detail.textContent = `UDAAN-${String(dropId).padStart(4, "0")} · ${dropName}${dropMeta ? " · " + dropMeta : ""}`;
        donorBox.appendChild(lbl);
        donorBox.appendChild(detail);
      }

      const populateKeepOptions = (filterText = "") => {
        const q = filterText.trim().toLowerCase();
        keepSelect.innerHTML = "";
        const candidates = targets.filter((t) => {
          if (t.id === dropId) return false;
          if (!q) return true;
          const hay = `udaan-${String(t.id).padStart(4, "0")} ${t.name} ${t.phone} ${t.slab_name} ${t.ocr_reference}`.toLowerCase();
          return hay.includes(q);
        });
        if (!candidates.length) {
          const opt = document.createElement("option");
          opt.value = "";
          opt.textContent = targets.length ? "No matching registration found" : "Loading participants...";
          keepSelect.appendChild(opt);
          mForm.action = `/registrations/${dropId}/merge`;
          return;
        }
        candidates.forEach((t) => {
          const opt = document.createElement("option");
          opt.value = String(t.id);
          const amtStr = t.amount != null ? `₹${Number(t.amount).toLocaleString("en-IN")}` : "TBD";
          const idTag = `UDAAN-${String(t.id).padStart(4, "0")}`;
          opt.textContent = `${t.name} (${idTag} · ${t.phone || "No phone"} · ${t.slab_name} · ${t.payment_status} ${amtStr})`;
          keepSelect.appendChild(opt);
        });
        mForm.action = `/registrations/${keepSelect.value}/merge`;
      };

      if (searchBox) searchBox.value = "";
      populateKeepOptions("");
      mModal.hidden = false;

      fetch("/api/merge-targets", { credentials: "same-origin" })
        .then((r) => (r.ok ? r.json() : { targets: [] }))
        .then((res) => {
          targets = Array.isArray(res.targets) ? res.targets : [];
          populateKeepOptions(searchBox?.value || "");
        })
        .catch(() => {
          showToast("Failed to load participant list for merge.", "error");
        });

      searchBox.oninput = () => populateKeepOptions(searchBox.value);
      keepSelect.onchange = () => {
        if (keepSelect.value) mForm.action = `/registrations/${keepSelect.value}/merge`;
      };
      return;
    }

    if (e.target.closest("#merge-modal-close") || e.target.id === "merge-modal") {
      const mModal = document.getElementById("merge-modal");
      if (mModal) mModal.hidden = true;
      return;
    }

    // ---------- Instagram-Style Profile Tabs & Edit Modal ----------
    const profTab = e.target.closest("[data-profile-tab]");
    if (profTab) {
      const targetTab = profTab.dataset.profileTab || "activity";
      document.querySelectorAll("[data-profile-tab]").forEach((btn) => {
        btn.setAttribute("aria-selected", btn === profTab ? "true" : "false");
      });
      document.querySelectorAll("[data-profile-panel]").forEach((panel) => {
        panel.hidden = panel.dataset.profilePanel !== targetTab;
      });
      return;
    }

    const profJump = e.target.closest("[data-profile-tab-jump]");
    if (profJump) {
      const dest = profJump.dataset.profileTabJump || "activity";
      const matchTab = document.querySelector(`[data-profile-tab="${dest}"]`);
      if (matchTab) {
        matchTab.click();
        matchTab.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
      return;
    }

    if (e.target.closest("[data-profile-edit-open]")) {
      const pm = document.getElementById("profile-edit-modal");
      if (pm) pm.hidden = false;
      return;
    }

    if (e.target.closest("#profile-edit-close") || e.target.id === "profile-edit-modal") {
      const pm = document.getElementById("profile-edit-modal");
      if (pm) pm.hidden = true;
      return;
    }

    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const navLink = e.target.closest("a[href]");
    if (navLink && isFastNavEligible(navLink)) {
      e.preventDefault();
      softNavigate(navLink.href, true);
    }
  });

  document.addEventListener("change", (e) => {
    if (e.target && e.target.id === "f-prof-avatar" && e.target.files?.[0]) {
      const file = e.target.files[0];
      const box = document.getElementById("profile-avatar-preview");
      if (box && file.type.startsWith("image/")) {
        const reader = new FileReader();
        reader.onload = () => {
          box.innerHTML = "";
          const img = document.createElement("img");
          img.src = String(reader.result || "");
          img.alt = "Selected profile photo";
          box.appendChild(img);
        };
        reader.readAsDataURL(file);
      }
    }
  });

  window.addEventListener("popstate", () => {
    if (document.body.dataset.authenticated === "1") {
      softNavigate(window.location.href, false);
    }
  });

  // Initial setup on load.
  restorePaymentPane();
  applyFilters();
  syncBulkSelection();
  initApexDashboardCharts();

  // ---------- Admin-Only Live Desktop + iPhone Notification Engine ----------
  if (document.body.dataset.authenticated === "1" && document.body.dataset.role === "admin") {
    const READ_KEY = "udaan-admin-read-audit-id";
    const NOTIFIED_KEY = "udaan-admin-notified-audit-id";
    let adminAlertsCache = [];
    let adminLatestId = 0;

    function getReadId() {
      return parseInt(localStorage.getItem(READ_KEY) || "0", 10) || 0;
    }

    function getNotifiedId() {
      return parseInt(localStorage.getItem(NOTIFIED_KEY) || "0", 10) || 0;
    }

    function syncOsPermissionLabel() {
      const btn = document.getElementById("enable-os-alerts-btn");
      if (!btn) return;
      if (!("Notification" in window)) {
        btn.textContent = window.pywebview ? "Desktop Tray Active ✓" : "Popups Unavailable";
        btn.disabled = true;
        return;
      }
      if (Notification.permission === "granted") {
        btn.textContent = "Phone / Desktop Popups Active ✓";
        btn.classList.remove("primary");
      } else if (Notification.permission === "denied") {
        btn.textContent = "Popups Blocked in Browser Settings";
      } else {
        btn.textContent = "Enable Phone / Desktop Popups";
        btn.classList.add("primary");
      }
    }

    function fireOsAdminNotification(title, body, url = "/activity", isWarn = false, auditId = 0) {
      if (auditId && auditId <= getNotifiedId()) return;
      if (auditId) localStorage.setItem(NOTIFIED_KEY, String(auditId));

      try {
        if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.notify_desktop === "function") {
          window.pywebview.api.notify_desktop(title, body, !!isWarn);
        }
      } catch {}

      if ("Notification" in window && Notification.permission === "granted") {
        const opts = {
          body,
          tag: auditId ? `udaan-audit-${auditId}` : "udaan-admin-alert",
          icon: "/static/icons/udaan-192.png?v=16",
          badge: "/static/icons/udaan-180.png?v=16",
          data: { url },
        };
        if ("serviceWorker" in navigator) {
          navigator.serviceWorker.ready
            .then((reg) => reg.showNotification(title, opts))
            .catch(() => {
              try {
                new Notification(title, opts);
              } catch {}
            });
        } else {
          try {
            const n = new Notification(title, opts);
            n.onclick = () => {
              window.focus();
              window.location.href = url;
            };
          } catch {}
        }
      }
    }

    function renderAdminNotifList() {
      const badge = document.getElementById("admin-notif-badge");
      const list = document.getElementById("admin-notif-list");
      const readId = getReadId();
      const unreadCount = adminAlertsCache.filter((a) => a.id > readId).length;
      if (badge) {
        badge.textContent = unreadCount > 99 ? "99+" : String(unreadCount);
        badge.hidden = unreadCount === 0;
      }
      if (!list) return;
      if (!adminAlertsCache.length) {
        list.innerHTML = '<div class="empty-state" style="padding:20px">No Admin alerts recorded yet.</div>';
        return;
      }
      list.innerHTML = "";
      adminAlertsCache.forEach((a) => {
        const el = document.createElement("a");
        el.href = a.url || "/activity";
        el.className = `notif-item${a.id > readId ? " unread" : ""}${a.is_warn ? " warn" : ""}`;
        const head = document.createElement("div");
        head.className = "notif-item-head";
        const strong = document.createElement("strong");
        strong.textContent = a.title;
        const ts = document.createElement("span");
        ts.className = "sub-text mono";
        ts.style.margin = "0";
        ts.textContent = a.created_at_display || (a.created_at || "").replace("T", " ").slice(0, 19);
        head.appendChild(strong);
        head.appendChild(ts);

        const body = document.createElement("div");
        body.className = "notif-item-body";
        body.textContent = a.body;

        el.appendChild(head);
        el.appendChild(body);
        list.appendChild(el);
      });
    }

    async function pollAdminAlerts(notifyMissed = true) {
      try {
        const prevNotified = getNotifiedId();
        const res = await fetch(`/api/admin/notifications?since_id=${prevNotified}`, { headers: { Accept: "application/json" } });
        if (!res.ok) return;
        const data = await res.json();
        adminAlertsCache = Array.isArray(data.alerts) ? data.alerts : [];
        adminLatestId = data.latest_id || (adminAlertsCache[0]?.id || 0);

        if (!localStorage.getItem(READ_KEY) && adminLatestId > 0) {
          localStorage.setItem(READ_KEY, String(adminLatestId));
        }
        if (!localStorage.getItem(NOTIFIED_KEY) && adminLatestId > 0) {
          localStorage.setItem(NOTIFIED_KEY, String(adminLatestId));
        } else if (notifyMissed && Array.isArray(data.new_alerts) && data.new_alerts.length) {
          data.new_alerts.slice(0, 3).reverse().forEach((a) => {
            fireOsAdminNotification(a.title, a.body, a.url, a.is_warn, a.id);
          });
        }

        const topicInput = document.getElementById("admin-ntfy-topic");
        if (topicInput && document.activeElement !== topicInput && typeof data.notify_topic === "string") {
          topicInput.value = data.notify_topic;
        }
        renderAdminNotifList();
      } catch {}
    }

    window.__udaanPollAdminAlerts = () => pollAdminAlerts(true);
    window.__udaanHandleAdminPush = (data, fromSelf) => {
      if (data.alert) {
        adminAlertsCache = [data.alert, ...adminAlertsCache.filter((x) => x.id !== data.alert.id)].slice(0, 35);
        adminLatestId = Math.max(adminLatestId, data.alert.id || 0);
        renderAdminNotifList();
      }
      if (!fromSelf || data.action === "Test Admin Alert" || (data.title || "").includes("Test Alert")) {
        fireOsAdminNotification(data.title || "UDAAN HUB Alert", data.body || data.message || "", data.url || "/activity", !!data.is_warn, data.audit_id || 0);
      }
    };

    document.addEventListener("click", (e) => {
      if (e.target.closest("#admin-notif-btn")) {
        const modalEl = document.getElementById("admin-notif-modal");
        syncOsPermissionLabel();
        pollAdminAlerts(false);
        if (modalEl) modalEl.hidden = false;
        return;
      }
      if (e.target.closest("#admin-notif-close") || e.target.id === "admin-notif-modal") {
        const modalEl = document.getElementById("admin-notif-modal");
        if (modalEl) modalEl.hidden = true;
        return;
      }
      if (e.target.closest("#mark-admin-notifs-read")) {
        if (adminLatestId > 0) localStorage.setItem(READ_KEY, String(adminLatestId));
        renderAdminNotifList();
        return;
      }
      if (e.target.closest("#enable-os-alerts-btn")) {
        if ("Notification" in window) {
          Notification.requestPermission().then((perm) => {
            syncOsPermissionLabel();
            if (perm === "granted") {
              fireOsAdminNotification("UDAAN HUB Alerts Enabled", "You will now receive live Admin alerts on this device.", "/activity", false, 0);
              showToast("Notifications enabled on this device!", "success");
            } else {
              showToast("Notifications blocked — enable them in Safari/Browser Settings.", "error");
            }
          });
        }
        return;
      }
      if (e.target.closest("#test-admin-alert-btn")) {
        fetch("/api/admin/notifications/test", {
          method: "POST",
          headers: { "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf, Accept: "application/json" },
        })
          .then((r) => r.json())
          .then((res) => {
            if (res.ok) {
              showToast(res.message || "Test alert sent!", "success");
              fireOsAdminNotification("UDAAN HUB · Test Alert", "Live Desktop & iPhone notification check succeeded!", "/activity", false, 0);
              pollAdminAlerts(false);
            }
          })
          .catch(() => showToast("Could not send test notification.", "error"));
        return;
      }
      if (e.target.closest("#admin-ntfy-gen")) {
        fetch("/api/admin/notifications/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf, Accept: "application/json" },
          body: JSON.stringify({ generate: "1" }),
        })
          .then((r) => r.json())
          .then((res) => {
            const inp = document.getElementById("admin-ntfy-topic");
            if (inp && res.notify_topic) inp.value = res.notify_topic;
            showToast(`Generated iPhone Push topic: ${res.notify_topic}`, "success");
          })
          .catch(() => showToast("Failed to generate push topic.", "error"));
        return;
      }
      if (e.target.closest("#admin-ntfy-save")) {
        const inp = document.getElementById("admin-ntfy-topic");
        fetch("/api/admin/notifications/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": csrf, Accept: "application/json" },
          body: JSON.stringify({ notify_topic: inp ? inp.value.trim() : "" }),
        })
          .then((r) => r.json())
          .then((res) => {
            showToast(res.notify_topic ? `Saved iPhone Push topic: ${res.notify_topic}` : "Cleared external push topic.", "success");
          })
          .catch(() => showToast("Failed to save push settings.", "error"));
        return;
      }
    });

    pollAdminAlerts(false);
    syncOsPermissionLabel();
  }

  // ---------- Smooth Back-to-Top Floating Button & Quick Jump (Ctrl+K) ----------
  const scrollTopBtn = document.getElementById("scroll-top-btn");
  if (scrollTopBtn) {
    let stTick = false;
    window.addEventListener("scroll", () => {
      if (stTick) return;
      stTick = true;
      requestAnimationFrame(() => {
        scrollTopBtn.hidden = window.scrollY < 340;
        stTick = false;
      });
    }, { passive: true });
    scrollTopBtn.addEventListener("click", () => {
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  const cmdkModal = document.getElementById("cmdk-modal");
  const cmdkInput = document.getElementById("cmdk-input");
  const cmdkSearchReg = document.getElementById("cmdk-search-reg");
  const cmdkSearchLink = document.getElementById("cmdk-search-reg-link");

  function openCmdk() {
    if (!cmdkModal) return;
    cmdkModal.hidden = false;
    if (cmdkInput) {
      cmdkInput.value = "";
      cmdkInput.dispatchEvent(new Event("input"));
      setTimeout(() => cmdkInput.focus(), 20);
    }
  }

  function closeCmdk() {
    if (cmdkModal) cmdkModal.hidden = true;
  }

  document.addEventListener("click", (e) => {
    if (e.target.closest("#cmdk-open-btn")) {
      openCmdk();
      return;
    }
    if (e.target.closest("#cmdk-close") || e.target === cmdkModal) {
      closeCmdk();
    }
  });

  if (cmdkInput) {
    cmdkInput.addEventListener("input", () => {
      const q = cmdkInput.value.trim().toLowerCase();
      document.querySelectorAll("#cmdk-list .cmdk-item").forEach((el) => {
        el.hidden = Boolean(q) && !el.textContent.toLowerCase().includes(q);
      });
      if (cmdkSearchReg && cmdkSearchLink) {
        cmdkSearchReg.hidden = !q;
        if (q) {
          cmdkSearchLink.href = `/registrations?q=${encodeURIComponent(cmdkInput.value.trim())}`;
          cmdkSearchLink.textContent = `Search "${cmdkInput.value.trim()}" in Registrations →`;
        }
      }
    });
    cmdkInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const firstPage = document.querySelector("#cmdk-list .cmdk-item:not([hidden])");
        if (firstPage && (!cmdkInput.value.trim() || firstPage.querySelector("strong")?.textContent.toLowerCase().startsWith(cmdkInput.value.trim().toLowerCase()))) {
          softNavigate(firstPage.href, true);
        } else if (cmdkSearchLink && cmdkInput.value.trim()) {
          softNavigate(cmdkSearchLink.href, true);
        }
        closeCmdk();
      }
    });
  }

  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if (cmdkModal && !cmdkModal.hidden) closeCmdk();
      else openCmdk();
    } else if (e.key === "Escape") {
      closeCmdk();
    }
  });

  // Register Service Worker on HTTPS or localhost.
  if (
    "serviceWorker" in navigator &&
    (location.protocol === "https:" ||
      location.hostname === "localhost" ||
      location.hostname === "127.0.0.1")
  ) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/service-worker.js").catch(() => {});
    });
  }
})();
