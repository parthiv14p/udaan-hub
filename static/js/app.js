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

  // ---------- Theme Management ----------
  const themeBtn = document.getElementById("theme-toggle");
  function syncThemeIcon() {
    if (!themeBtn) return;
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    themeBtn.setAttribute("aria-label", isDark ? "Switch to light mode" : "Switch to dark mode");
    themeBtn.title = isDark ? "Light mode" : "Dark mode";
    const sun = themeBtn.querySelector("[data-icon-sun]");
    const moon = themeBtn.querySelector("[data-icon-moon]");
    if (sun && moon) {
      sun.hidden = !isDark;
      moon.hidden = isDark;
    }
  }
  syncThemeIcon();
  themeBtn?.addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    if (next === "dark") {
      document.documentElement.setAttribute("data-theme", "dark");
    } else {
      document.documentElement.removeAttribute("data-theme");
    }
    localStorage.setItem("udaan-theme", next);
    syncThemeIcon();
    initApexDashboardCharts();
  });

  // ---------- iOS More Sheet ----------
  const moreSheet = document.getElementById("more-sheet");
  const openMoreBtn = document.getElementById("open-more-sheet");
  const closeMoreBtn = document.getElementById("close-more-sheet");
  function toggleSheet(open) {
    if (!moreSheet) return;
    moreSheet.hidden = !open;
  }
  openMoreBtn?.addEventListener("click", () => toggleSheet(true));
  closeMoreBtn?.addEventListener("click", () => toggleSheet(false));
  moreSheet?.addEventListener("click", (e) => {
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
      const statusMatch = !activeStatusFilter || itemStatus === activeStatusFilter.toLowerCase();
      const textMatch = !query || (el.dataset.search || el.textContent || "").toLowerCase().includes(query);
      const show = statusMatch && textMatch;
      el.hidden = !show;
      if (show) visibleCount++;
    });

    const emptyNotice = document.querySelector("[data-filter-empty]");
    if (emptyNotice) emptyNotice.hidden = visibleCount > 0;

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
  function selectPaymentPane(paneId) {
    if (!paneId) return;
    document.querySelectorAll(".payment-pane").forEach((pane) => {
      pane.hidden = pane.id !== paneId;
    });
    document.querySelectorAll(".queue-item").forEach((btn) => {
      btn.classList.toggle("selected", btn.dataset.target === paneId);
    });
    sessionStorage.setItem("udaan-selected-pane", paneId);
  }

  document.addEventListener("click", (e) => {
    const qBtn = e.target.closest(".queue-item[data-target]");
    if (!qBtn) return;
    selectPaymentPane(qBtn.dataset.target);
  });

  function restorePaymentPane() {
    const saved = sessionStorage.getItem("udaan-selected-pane");
    const first = document.querySelector(".queue-item:not([hidden])");
    if (saved && document.getElementById(saved)) {
      selectPaymentPane(saved);
    } else if (first) {
      selectPaymentPane(first.dataset.target);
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

  // ---------- ApexCharts Pro Dashboard Engine (Slabs, Zones, Food, Zone x Food Matrix) ----------
  let activeApexCharts = [];

  function destroyApexCharts() {
    activeApexCharts.forEach((c) => {
      try {
        c.destroy();
      } catch {
        // Ignore already unmounted container.
      }
    });
    activeApexCharts = [];
  }

  function formatInr(n) {
    return "₹" + Number(n || 0).toLocaleString("en-IN");
  }

  function initApexDashboardCharts(attempt = 0) {
    const dataEl = document.getElementById("udaan-charts-data");
    if (!dataEl) {
      destroyApexCharts();
      return;
    }
    if (typeof window.ApexCharts === "undefined") {
      if (attempt < 15) {
        setTimeout(() => initApexDashboardCharts(attempt + 1), 150);
      }
      return;
    }

    let payload;
    try {
      payload = JSON.parse(dataEl.textContent || "{}");
    } catch {
      return;
    }

    destroyApexCharts();
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    const textColor = isDark ? "#cbd5e1" : "#334155";
    const mutedColor = isDark ? "#94a3b8" : "#64748b";
    const gridColor = isDark ? "rgba(255,255,255,0.08)" : "#e5e7eb";
    const fontFamily = '"Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, sans-serif';
    const themeMode = isDark ? "dark" : "light";

    // 1A. Slab Name Donut Chart
    const slabDonutEl = document.getElementById("apex-slab-donut");
    const activeSlabs = (payload.slabs || []).filter((s) => s.count > 0);
    if (slabDonutEl && activeSlabs.length) {
      const slabDonut = new window.ApexCharts(slabDonutEl, {
        chart: {
          type: "donut",
          height: 235,
          background: "transparent",
          fontFamily,
          events: {
            dataPointSelection: (_e, _ctx, cfg) => {
              const s = activeSlabs[cfg.dataPointIndex];
              if (s) window.location.href = `/registrations?slab=${encodeURIComponent(s.name)}`;
            },
          },
        },
        theme: { mode: themeMode },
        series: activeSlabs.map((s) => s.count),
        labels: activeSlabs.map((s) => s.name),
        colors: ["#4f46e5", "#0ea5e9", "#10b981", "#f59e0b", "#e11d48"],
        stroke: { width: 3, colors: [isDark ? "#11151f" : "#ffffff"] },
        plotOptions: {
          pie: {
            donut: {
              size: "70%",
              labels: {
                show: true,
                name: { show: true, fontSize: "12px", fontWeight: 700, color: mutedColor },
                value: {
                  show: true,
                  fontSize: "20px",
                  fontWeight: 800,
                  color: textColor,
                  formatter: (v) => `${v}`,
                },
                total: {
                  show: true,
                  label: "Collected",
                  fontSize: "11px",
                  fontWeight: 700,
                  color: mutedColor,
                  formatter: () => formatInr(payload.revenue),
                },
              },
            },
          },
        },
        legend: { show: false },
        dataLabels: { enabled: false },
        tooltip: {
          y: {
            formatter: (val, opts) => {
              const s = activeSlabs[opts.seriesIndex];
              return `${val} guests · ${formatInr(s ? s.revenue : 0)}`;
            },
          },
        },
      });
      slabDonut.render();
      activeApexCharts.push(slabDonut);
    }

    // 1B. Slab Name Horizontal Paid vs Pending Bar Chart
    const slabBarsEl = document.getElementById("apex-slab-bars");
    const allSlabs = payload.slabs || [];
    if (slabBarsEl && allSlabs.length && (payload.total || 0) > 0) {
      const slabBars = new window.ApexCharts(slabBarsEl, {
        chart: {
          type: "bar",
          height: 235,
          stacked: true,
          background: "transparent",
          fontFamily,
          toolbar: { show: false },
          events: {
            dataPointSelection: (_e, _ctx, cfg) => {
              const s = allSlabs[cfg.dataPointIndex];
              if (s) window.location.href = `/registrations?slab=${encodeURIComponent(s.name)}`;
            },
          },
        },
        theme: { mode: themeMode },
        series: [
          { name: "Verified Paid", data: allSlabs.map((s) => s.paid) },
          { name: "Pending", data: allSlabs.map((s) => s.pending) },
        ],
        colors: ["#10b981", "#f59e0b"],
        plotOptions: {
          bar: {
            horizontal: true,
            barHeight: "56%",
            borderRadius: 6,
            borderRadiusApplication: "end",
          },
        },
        dataLabels: {
          enabled: true,
          style: { fontSize: "11px", fontWeight: 700 },
          formatter: (v) => (v > 0 ? v : ""),
        },
        xaxis: {
          categories: allSlabs.map((s) => s.name),
          labels: { style: { colors: mutedColor, fontSize: "11px" } },
          axisBorder: { show: false },
          axisTicks: { show: false },
        },
        yaxis: {
          labels: { style: { colors: textColor, fontSize: "12px", fontWeight: 600 } },
        },
        grid: { borderColor: gridColor, strokeDashArray: 4 },
        legend: {
          position: "top",
          horizontalAlign: "right",
          fontSize: "11.5px",
          labels: { colors: mutedColor },
          markers: { size: 7, shape: "circle" },
        },
      });
      slabBars.render();
      activeApexCharts.push(slabBars);
    }

    // 2. Zone Breakdown Gradient Stacked Column Chart
    const zoneEl = document.getElementById("apex-zone-bars");
    const zones = payload.zones || [];
    if (zoneEl && zones.length) {
      const zoneChart = new window.ApexCharts(zoneEl, {
        chart: {
          type: "bar",
          height: 255,
          stacked: true,
          background: "transparent",
          fontFamily,
          toolbar: { show: false },
          events: {
            dataPointSelection: (_e, _ctx, cfg) => {
              const z = zones[cfg.dataPointIndex];
              if (z) window.location.href = `/registrations?zone=${encodeURIComponent(z.label)}`;
            },
          },
        },
        theme: { mode: themeMode },
        series: [
          { name: "Verified Paid", data: zones.map((z) => z.paid) },
          { name: "Pending", data: zones.map((z) => z.pending) },
        ],
        colors: ["#4f46e5", "#cbd5e1"],
        fill: {
          type: "gradient",
          gradient: {
            shade: isDark ? "dark" : "light",
            type: "vertical",
            shadeIntensity: 0.25,
            opacityFrom: 0.95,
            opacityTo: 0.85,
          },
        },
        plotOptions: {
          bar: {
            columnWidth: "44%",
            borderRadius: 8,
            borderRadiusApplication: "end",
            dataLabels: {
              total: {
                enabled: true,
                style: { fontSize: "12px", fontWeight: 800, color: textColor },
              },
            },
          },
        },
        dataLabels: { enabled: false },
        xaxis: {
          categories: zones.map((z) => z.label),
          labels: { style: { colors: textColor, fontSize: "12px", fontWeight: 700 } },
          axisBorder: { show: false },
          axisTicks: { show: false },
        },
        yaxis: {
          labels: { style: { colors: mutedColor, fontSize: "11px" }, formatter: (v) => Math.round(v) },
        },
        grid: { borderColor: gridColor, strokeDashArray: 4 },
        legend: {
          position: "top",
          horizontalAlign: "right",
          fontSize: "11.5px",
          labels: { colors: mutedColor },
          markers: { size: 7, shape: "circle" },
        },
      });
      zoneChart.render();
      activeApexCharts.push(zoneChart);
    }

    // 3. Food Preference Semi-Circle Catering Donut
    const foodEl = document.getElementById("apex-food-gauge");
    const foods = payload.foods || [];
    if (foodEl && foods.length) {
      const foodColors = foods.map((f, idx) => {
        const l = String(f.label || "").toLowerCase();
        if (l.includes("jain")) return "#f59e0b";
        if ((l.includes("veg") || l.includes("regular")) && !l.includes("non")) return "#10b981";
        if (l.includes("non")) return "#e11d48";
        return ["#0ea5e9", "#6366f1", "#64748b"][idx % 3];
      });
      const foodChart = new window.ApexCharts(foodEl, {
        chart: {
          type: "donut",
          height: 245,
          background: "transparent",
          fontFamily,
          events: {
            dataPointSelection: (_e, _ctx, cfg) => {
              const f = foods[cfg.dataPointIndex];
              if (f) window.location.href = `/registrations?food=${encodeURIComponent(f.label)}`;
            },
          },
        },
        theme: { mode: themeMode },
        series: foods.map((f) => f.total),
        labels: foods.map((f) => f.label),
        colors: foodColors,
        stroke: { width: 3, colors: [isDark ? "#11151f" : "#ffffff"] },
        plotOptions: {
          pie: {
            startAngle: -90,
            endAngle: 90,
            offsetY: 16,
            donut: {
              size: "70%",
              labels: {
                show: true,
                name: { show: true, offsetY: -10, fontSize: "12px", fontWeight: 700, color: mutedColor },
                value: { show: true, offsetY: -6, fontSize: "24px", fontWeight: 800, color: textColor },
                total: {
                  show: true,
                  label: "Total Plates",
                  fontSize: "11.5px",
                  fontWeight: 700,
                  color: mutedColor,
                  formatter: () => `${payload.total || 0}`,
                },
              },
            },
          },
        },
        grid: { padding: { bottom: -28 } },
        legend: { show: false },
        dataLabels: {
          enabled: true,
          style: { fontSize: "11.5px", fontWeight: 700 },
          dropShadow: { enabled: false },
        },
        tooltip: {
          y: {
            formatter: (val, opts) => {
              const f = foods[opts.seriesIndex];
              return `${val} plates (${f ? f.paid : 0} paid · ${f ? f.pending : 0} pending)`;
            },
          },
        },
      });
      foodChart.render();
      activeApexCharts.push(foodChart);
    }

    // 4. Zone x Food Interactive Heatmap Matrix
    const matrixEl = document.getElementById("apex-food-matrix");
    const matrixRows = payload.matrix || [];
    if (matrixEl && matrixRows.length && foods.length) {
      const heatmapSeries = [...matrixRows].reverse().map((row) => ({
        name: row.label,
        data: foods.map((f) => {
          const cell = (row.cells && row.cells[f.label]) || { total: 0, paid: 0, pending: 0 };
          return {
            x: f.label,
            y: cell.total,
            paid: cell.paid,
            pending: cell.pending,
          };
        }),
      }));

      let maxCell = 1;
      matrixRows.forEach((row) => {
        foods.forEach((f) => {
          const v = row.cells?.[f.label]?.total || 0;
          if (v > maxCell) maxCell = v;
        });
      });

      const lowMax = Math.max(1, Math.floor(maxCell / 2));
      const heatmapRanges = [
        { from: 0, to: 0, color: isDark ? "#171f30" : "#f1f5f9", name: "Empty" },
        { from: 1, to: lowMax, color: "#a5b4fc", name: "Active" },
      ];
      if (maxCell > lowMax) {
        heatmapRanges.push({ from: lowMax + 1, to: maxCell, color: "#4f46e5", name: "High" });
      }

      const matrixChart = new window.ApexCharts(matrixEl, {
        chart: {
          type: "heatmap",
          height: Math.max(230, matrixRows.length * 56 + 60),
          background: "transparent",
          fontFamily,
          toolbar: { show: false },
          events: {
            dataPointSelection: (_e, _ctx, cfg) => {
              const zRow = heatmapSeries[cfg.seriesIndex];
              const foodCol = foods[cfg.dataPointIndex];
              if (zRow && foodCol) {
                window.location.href = `/registrations?zone=${encodeURIComponent(zRow.name)}&food=${encodeURIComponent(foodCol.label)}`;
              }
            },
          },
        },
        theme: { mode: themeMode },
        series: heatmapSeries,
        plotOptions: {
          heatmap: {
            radius: 10,
            enableShades: false,
            colorScale: {
              ranges: heatmapRanges,
            },
          },
        },
        stroke: { width: 3, colors: [isDark ? "#11151f" : "#ffffff"] },
        dataLabels: {
          enabled: true,
          style: { colors: [isDark ? "#f8fafc" : "#0f172a"], fontSize: "13px", fontWeight: 800 },
        },
        xaxis: {
          labels: { style: { colors: textColor, fontSize: "12px", fontWeight: 700 } },
          axisBorder: { show: false },
          axisTicks: { show: false },
        },
        yaxis: {
          labels: { style: { colors: textColor, fontSize: "12px", fontWeight: 700 } },
        },
        legend: { show: false },
        tooltip: {
          custom: ({ seriesIndex, dataPointIndex }) => {
            const z = heatmapSeries[seriesIndex];
            const pt = z?.data?.[dataPointIndex];
            if (!z || !pt) return "";
            return `<div style="padding:8px 11px;font-family:${fontFamily};font-size:12px">
              <strong>${z.name} · ${pt.x}</strong><br>
              ${pt.y} total plates (${pt.paid} Paid · ${pt.pending} Pending)
            </div>`;
          },
        },
      });
      matrixChart.render();
      activeApexCharts.push(matrixChart);
    }
  }

  // ---------- Soft Page Refresh (Real-Time Cross-Device Sync) ----------
  let lastKnownVersion = null;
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
      const res = await fetch("/api/state", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      if (lastKnownVersion !== null && checkCatchup && data.version !== lastKnownVersion) {
        lastKnownVersion = data.version;
        await softRefreshView();
      } else {
        lastKnownVersion = data.version;
      }
      document.querySelectorAll("[data-badge-pending]").forEach((el) => {
        el.textContent = data.pending;
        el.hidden = !data.pending;
      });
      const syncText = document.getElementById("sidebar-sync-text");
      if (syncText && data.last_sync_message) {
        syncText.textContent = data.last_sync_message;
      }
    } catch {
      // Ignore transient offline error.
    }
  }

  async function softRefreshView() {
    if (isUserEditing()) return;
    const root = document.getElementById("live-view-root");
    if (!root) return;
    // Do not wipe create/edit registration form while user has it open.
    if (root.dataset.noAutoRefresh === "1") return;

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
      restorePaymentPane();
      initApexDashboardCharts();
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

  async function runBrowserOcr(imageUrl, postOcrUrl, submitBtn) {
    try {
      if (submitBtn) submitBtn.textContent = "Reading OCR…";
      showToast("Reading screenshot in browser…", "info");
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
      showToast(data.message || "OCR complete.", data.category === "error" ? "error" : "success");
    } catch (err) {
      showToast(`Browser OCR unavailable: ${err.message}`, "error");
    }
  }

  // ---------- AJAX Forms (Instant Zero-Reload Mutations) ----------
  document.addEventListener("submit", async (e) => {
    const form = e.target;
    if (!(form instanceof HTMLFormElement)) return;

    const confirmText = form.dataset.confirm;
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
    const submitBtn = e.submitter || form.querySelector('button[type="submit"], button:not([type])');
    const origHtml = submitBtn ? submitBtn.innerHTML : "";
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = "Working…";
    }

    try {
      const formData = new FormData(form);
      lastLocalActionAt = Date.now();
      const res = await fetch(form.action || window.location.href, {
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
        showToast(data.message || "Saved.", data.category === "error" ? "error" : "success");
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

    function connectStream() {
      const es = new EventSource("/api/stream");
      es.addEventListener("connected", () => {
        if (livePill) livePill.classList.remove("offline");
        if (liveText) liveText.textContent = "Live";
        refreshLiveBadges(true);
      });
      es.addEventListener("update", (evt) => {
        try {
          const data = JSON.parse(evt.data);
          if (typeof data.version === "number") lastKnownVersion = data.version;
          const fromSelf = Date.now() - lastLocalActionAt < 1400;
          if (!fromSelf && data.message) {
            showToast(data.message, "info");
          }
          scheduleRefresh(150);
        } catch {
          scheduleRefresh(250);
        }
      });
      es.onerror = () => {
        if (livePill) livePill.classList.add("offline");
        if (liveText) liveText.textContent = "Reconnecting";
      };
    }

    connectStream();
    refreshLiveBadges(false);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refreshLiveBadges(true);
    });
    window.addEventListener("focus", () => refreshLiveBadges(true));
    setInterval(() => {
      if (document.visibilityState === "visible") refreshLiveBadges(true);
    }, 20000);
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

  document.addEventListener("click", (e) => {
    if (e.target.closest("#start-qr-scan")) startCameraScanner();
    if (e.target.closest("#stop-qr-scan")) stopCameraScanner();
    const copyBtn = e.target.closest("[data-copy-text]");
    if (copyBtn) {
      const text = copyBtn.dataset.copyText || "";
      if (navigator.clipboard && text) {
        navigator.clipboard.writeText(text).then(
          () => showToast("Copied URL to clipboard.", "success"),
          () => showToast("Copy failed; select URL manually.", "error")
        );
      }
    }
  });

  // Initial setup on load.
  restorePaymentPane();
  applyFilters();
  initApexDashboardCharts();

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
