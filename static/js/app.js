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

  // ---------- Soft Page Refresh (Real-Time Cross-Device Sync) ----------
  function isUserEditing() {
    const active = document.activeElement;
    if (!active) return false;
    if (active.matches("input, textarea, select") && !active.matches("[data-live-search]")) {
      return true;
    }
    return false;
  }

  async function refreshLiveBadges() {
    try {
      const res = await fetch("/api/state", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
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

  // ---------- Real-Time SSE Connection ----------
  if (document.body.dataset.authenticated === "1" && "EventSource" in window) {
    const livePill = document.getElementById("live-status-pill");
    const liveText = document.getElementById("live-status-text");

    function connectStream() {
      const es = new EventSource("/api/stream");
      es.addEventListener("connected", () => {
        if (livePill) livePill.classList.remove("offline");
        if (liveText) liveText.textContent = "Live";
      });
      es.addEventListener("update", (evt) => {
        try {
          const data = JSON.parse(evt.data);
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
  }

  // ---------- Desk Camera QR Scanner & Token Lookup ----------
  let scannerStream = null;
  let scannerRaf = null;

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

  async function startCameraScanner() {
    const msgEl = document.getElementById("scanner-status");
    const box = document.getElementById("scanner-container");
    const video = document.getElementById("qr-video");
    if (!video || !box) return;

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      if (msgEl) {
        msgEl.textContent =
          "Live camera scanning requires HTTPS (e.g. Cloudflare/ngrok Tunnel URL in Account & Remote). Use instant search below on HTTP Wi-Fi.";
        msgEl.hidden = false;
      }
      return;
    }

    if (!("BarcodeDetector" in window)) {
      if (msgEl) {
        msgEl.textContent =
          "This browser does not support native BarcodeDetector. Use iOS Camera app directly to scan the pass QR (it opens the check-in page), or search below.";
        msgEl.hidden = false;
      }
      return;
    }

    try {
      scannerStream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: "environment" },
      });
      video.srcObject = scannerStream;
      await video.play();
      box.hidden = false;
      if (msgEl) msgEl.hidden = true;

      const detector = new BarcodeDetector({ formats: ["qr_code"] });
      const tick = async () => {
        if (!scannerStream) return;
        try {
          const codes = await detector.detect(video);
          if (codes.length > 0 && codes[0].rawValue) {
            const raw = codes[0].rawValue;
            const match = raw.match(/\/checkin\/([A-Za-z0-9_-]+)/);
            await stopCameraScanner();
            if (match) {
              window.location.href = `/checkin/${match[1]}`;
              return;
            }
            showToast("QR scanned: not a UDAAN pass link.", "error");
          }
        } catch {
          // Keep scanning frames.
        }
        scannerRaf = requestAnimationFrame(tick);
      };
      scannerRaf = requestAnimationFrame(tick);
    } catch (err) {
      if (msgEl) {
        msgEl.textContent = `Camera permission blocked or unavailable (${err.message}). On iPhone, use the HTTPS Tunnel URL or scan directly with the iOS Camera app.`;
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
