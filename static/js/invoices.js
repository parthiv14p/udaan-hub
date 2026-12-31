(() => {
  let assetsCache = { logo: null, qr: null };
  let fontsInjected = false;
  let pdfLibsPromise = null;
  let pdfJsPromise = null;
  let tessPromise = null;
  let currentInv = null;
  let resizeObs = null;
  let previewZoom100 = false;

  function esc(val) {
    return String(val ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function cleanContactStr(val) {
    const s = String(val ?? "").trim();
    if (!s) return "";
    if (/^(none|null|nan|n\/a|na|-|--)$/i.test(s)) return "";
    return s;
  }

  function inr(num) {
    const n = Number(num || 0);
    return "₹" + (Number.isInteger(n) ? n.toLocaleString("en-IN") : n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
  }

  function formatPdfFilename(inv) {
    const clean = String(inv.delegate_name || "Delegate")
      .replace(/[^\p{L}\p{M}\p{N}]+/gu, "_")
      .replace(/^_+|_+$/g, "")
      .slice(0, 28)
      .replace(/_+$/, "");
    return (clean || "Delegate") + "-Udaan.pdf";
  }

  function getCsrf() {
    return document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";
  }

  function toast(msg, kind = "info") {
    if (window.UDAAN && typeof window.UDAAN.toast === "function") {
      window.UDAAN.toast(msg, kind);
      return;
    }
    const stack = document.getElementById("toast-stack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.classList.add("fade-out");
      setTimeout(() => el.remove(), 220);
    }, 3600);
  }

  function fortSvg(color, opacity) {
    let s = `<svg viewBox="0 -24 1200 58" preserveAspectRatio="none" xmlns="http://www.w3.org/2000/svg"><g fill="${color}" fill-opacity="${opacity}"><rect x="0" y="22" width="1200" height="12"/>`;
    for (let x = 0; x < 1200; x += 10) s += `<rect x="${x}" y="17" width="6" height="6"/>`;
    for (let i = 0, x = 14; x < 1160; i++, x += 52 + ((i * 37) % 26)) {
      const y = [10, 0, 12, -6, 8, 2][i % 6];
      s += `<rect x="${x}" y="${y}" width="32" height="${23 - y}"/>`;
      for (let m = 0; m < 3; m++) s += `<rect x="${x + m * 13}" y="${y - 6}" width="6" height="6"/>`;
      s += `<path d="M${x + 10} ${y - 6}l6-12 6 12z"/>`;
    }
    return s + "</g></svg>";
  }

  function starsSvg() {
    let s = "<svg viewBox='0 0 794 70' xmlns='http://www.w3.org/2000/svg' style='position:absolute;left:0;top:0;width:794px;height:70px' fill='#fff'>";
    for (let i = 0; i < 34; i++) {
      s += `<circle cx='${(i * 211 + 37) % 794}' cy='${(i * 97 + 13) % 62}' r='${0.7 + (i % 3) * 0.45}' fill-opacity='${0.35 + (i % 4) * 0.18}'/>`;
    }
    return s + "</svg>";
  }

  function injectFontsOnce() {
    if (fontsInjected || document.getElementById("udaan-inv-fonts")) return;
    fontsInjected = true;
    const link = document.createElement("link");
    link.id = "udaan-inv-fonts";
    link.rel = "stylesheet";
    link.href = "https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600;700&family=Hind:wght@400;500;600&family=Bricolage+Grotesque:opsz,wght@12..96,700;12..96,800&display=swap";
    document.head.appendChild(link);
  }

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const existing = document.querySelector(`script[src="${src}"]`);
      if (existing && existing.dataset.loaded === "1") return resolve();
      const s = document.createElement("script");
      s.src = src;
      s.onload = () => {
        s.dataset.loaded = "1";
        resolve();
      };
      s.onerror = () => reject(new Error(`Could not load ${src}`));
      document.head.appendChild(s);
    });
  }

  async function ensurePdfLibs() {
    if (window.html2canvas && window.jspdf) return;
    if (!pdfLibsPromise) {
      pdfLibsPromise = Promise.all([
        loadScript("https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"),
        loadScript("https://cdnjs.cloudflare.com/ajax/libs/jspdf/2.5.1/jspdf.umd.min.js"),
      ]).catch((err) => {
        pdfLibsPromise = null;
        throw err;
      });
    }
    await pdfLibsPromise;
  }

  async function ensurePdfReader() {
    if (window.pdfjsLib) return window.pdfjsLib;
    if (!pdfJsPromise) {
      pdfJsPromise = loadScript("https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.min.js").then(() => {
        if (window.pdfjsLib) {
          window.pdfjsLib.GlobalWorkerOptions.workerSrc =
            "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js";
        }
        return window.pdfjsLib;
      }).catch((err) => {
        pdfJsPromise = null;
        throw err;
      });
    }
    return pdfJsPromise;
  }

  async function ensureTesseract() {
    if (window.Tesseract) return window.Tesseract;
    if (!tessPromise) {
      tessPromise = loadScript("https://cdn.jsdelivr.net/npm/tesseract.js@5/dist/tesseract.min.js").then(
        () => window.Tesseract
      ).catch((err) => {
        tessPromise = null;
        throw err;
      });
    }
    return tessPromise;
  }

  async function loadImageAsAsset(url) {
    const res = await fetch(url, { credentials: "same-origin", cache: "no-store" });
    if (!res.ok) throw new Error("Failed loading invoice image asset");
    const blob = await res.blob();
    const dataUrl = await new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result || ""));
      fr.onerror = reject;
      fr.readAsDataURL(blob);
    });
    const fmt = /^data:image\/(jpe?g)/i.test(dataUrl) ? "JPEG" : "PNG";
    return { data: dataUrl, fmt };
  }

  const FALLBACK_SVG_LOGO =
    "data:image/svg+xml;charset=utf-8," +
    encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 56"><rect width="180" height="56" rx="10" fill="#15183b"/><text x="90" y="34" text-anchor="middle" fill="#ffe28a" font-family="sans-serif" font-weight="800" font-size="18">UDAAN : HIGH FIVE</text></svg>');
  const FALLBACK_SVG_QR =
    "data:image/svg+xml;charset=utf-8," +
    encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180"><rect width="180" height="180" rx="12" fill="#f8fafc" stroke="#cbd5e1" stroke-width="2"/><text x="90" y="84" text-anchor="middle" fill="#334155" font-family="sans-serif" font-weight="700" font-size="14">UPI PAYMENT</text><text x="90" y="106" text-anchor="middle" fill="#64748b" font-family="sans-serif" font-size="11">Upload QR in Settings</text></svg>');

  async function ensureAssets(root) {
    const logoUrl = root?.dataset?.logoUrl || "/invoices/asset/logo";
    const qrUrl = root?.dataset?.qrUrl || "/invoices/asset/qr";
    if (!assetsCache.logo) {
      try {
        assetsCache.logo = await loadImageAsAsset(logoUrl);
      } catch {
        assetsCache.logo = { data: FALLBACK_SVG_LOGO, fmt: "PNG", isFallback: true };
      }
    }
    if (!assetsCache.qr) {
      try {
        assetsCache.qr = await loadImageAsAsset(qrUrl);
      } catch {
        assetsCache.qr = { data: FALLBACK_SVG_QR, fmt: "PNG", isFallback: true };
      }
    }
    return assetsCache;
  }

  function getCfg(root) {
    return {
      singleLabel: root.dataset.singleLabel || "Not Early Slab",
      singlePrice: Number(root.dataset.singlePrice || 6555),
      coupleLabel: root.dataset.coupleLabel || "Do Dil, Ek Bill",
      couplePrice: Number(root.dataset.couplePrice || 14555),
      upiVpa: root.dataset.upiVpa || "paytm.s2ueqzc@pty",
      upiPayee: root.dataset.upiPayee || "Paytm",
      organizer: root.dataset.organizer || "Rotaract Club of Patan",
      dates: root.dataset.dates || "8–10 January 2027",
      venue: root.dataset.venue || "SKK The Fern Jaisal, Jaisalmer, Rajasthan, India",
    };
  }

  function buildPendingMinimalInvoiceHtml(inv, cfg, assets, ctx) {
    const {
      name, isCouple, qty, amtHtml, unitHtml, dateTxt, regRef,
    } = ctx;
    const contactLine = [inv.phone, inv.email].filter(Boolean).map(esc).join(" · ") || "Contact details recorded in UDAAN HUB";
    const minSteps = [
      "Open GPay, PhonePe, Paytm, or any UPI app and scan the QR code.",
      `Enter exact payable amount ${inr(inv.total_amount)} (static QR).`,
      `Complete payment to ${cfg.upiVpa} (${cfg.upiPayee}).`,
      `Share screenshot + Invoice No. ${inv.invoice_no} on WhatsApp to confirm.`,
    ];
    const minFs = name.length <= 22 ? 28 : name.length <= 34 ? 23 : 19;
    return `
      <div class="inv-paper inv-min">
        <div class="inv-min-accent"></div>
        <div class="inv-pass-wm inv-min-wm" aria-hidden="true"><span>Parthiv Patel | AI &amp; Software Developer | Founder : @KAVIQ</span></div>

        <div class="inv-min-inner">
          <header class="inv-min-head">
            <div class="inv-min-brand">
              <img data-keep="logo" src="${assets.logo.data}" alt="UDAAN: HIGH FIVE logo">
              <div>
                <strong>UDAAN : HIGH FIVE</strong>
                <span>${esc(cfg.organizer)} · ${esc(cfg.dates)}</span>
                <small>${esc(cfg.venue)}</small>
              </div>
            </div>
            <div class="inv-min-meta">
              <span class="inv-min-tag">PAYMENT INVOICE</span>
              <div class="inv-min-no">${esc(inv.invoice_no)}</div>
              <div class="inv-min-date">Issued: ${dateTxt}</div>
            </div>
          </header>

          <section class="inv-min-billed">
            <div style="min-width:0">
              <small class="inv-min-k">Billed To</small>
              <h2 class="inv-min-name" style="font-size:${minFs}px">${esc(name)}</h2>
              <p class="inv-min-sub">${contactLine}</p>
            </div>
            <div class="inv-min-badge-col">
              <span class="inv-min-status">PAYMENT PENDING</span>
              <small>Ref: ${esc(regRef)}</small>
            </div>
          </section>

          <section class="inv-min-table-wrap">
            <table class="inv-min-table">
              <thead>
                <tr>
                  <th>Description &amp; Pass Allocation</th>
                  <th>Zone · Meal</th>
                  <th style="text-align:center">Qty</th>
                  <th style="text-align:right">Rate</th>
                  <th style="text-align:right">Amount</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>
                    <strong>${esc(inv.slab_label || cfg.singleLabel)}</strong>
                    <span>${isCouple ? "Couple Pass (2 Guests per entry)" : "Single Delegate Pass"}</span>
                  </td>
                  <td>${esc(inv.zone || "Zone 3")} · ${esc(inv.food || "Regular")}${inv.partner_food ? ` + ${esc(inv.partner_food)}` : ""}</td>
                  <td style="text-align:center"><b>${qty}</b></td>
                  <td style="text-align:right">${unitHtml}</td>
                  <td style="text-align:right"><b>${amtHtml}</b></td>
                </tr>
              </tbody>
            </table>

            <div class="inv-min-total-bar">
              <div>
                <small class="inv-min-k">Payable Before Confirmation</small>
                <span>Valid strictly for the delegate listed above</span>
              </div>
              <div class="inv-min-tot">${amtHtml}</div>
            </div>
          </section>

          <section class="inv-min-paybox">
            <div class="inv-min-qr">
              <img data-keep="qr" src="${assets.qr.data}" alt="UPI payment QR code">
              <small>Scan &amp; Pay Exact ${amtHtml}</small>
            </div>
            <div class="inv-min-payinfo" style="min-width:0">
              <div class="inv-min-k" style="margin-bottom:8px">UPI Payment Instructions</div>
              <div class="inv-min-upi-rows">
                <div><span>UPI ID</span><b class="mono">${esc(cfg.upiVpa)}</b></div>
                <div><span>Payee Name</span><b>${esc(cfg.upiPayee)}</b></div>
                <div><span>Exact Amount</span><b style="color:#4f46e5">${amtHtml}</b></div>
              </div>
              <ol class="inv-min-steps">
                ${minSteps.map((s, idx) => `<li><span>${idx + 1}</span>${esc(s)}</li>`).join("")}
              </ol>
              <div class="inv-min-note">
                Registration seats confirm in <strong>UDAAN HUB</strong> once payment is verified by the organising team.
              </div>
            </div>
          </section>

          <footer class="inv-min-foot">
            <div>
              <span>${esc(cfg.organizer)} · Payment Invoice (Not a Paid Receipt)</span>
              <div class="inv-min-wm-bar">Parthiv Patel | AI &amp; Software Developer | Founder : @KAVIQ</div>
            </div>
            <span class="mono">${esc(inv.invoice_no)}</span>
          </footer>
        </div>
      </div>
    `;
  }

  function buildBoardingPassHtml(inv, cfg, assets) {
    const name = String(inv.delegate_name || "Delegate");
    const fs = name.length <= 18 ? 50 : name.length <= 26 ? 42 : name.length <= 36 ? 33 : 26;
    const isPaid = String(inv.invoice_status || "Pending") === "Paid";
    const isCouple = String(inv.slab_key || "").includes("couple") || String(inv.slab_label || "").toLowerCase().includes("couple") || String(inv.slab_label || "").toLowerCase().includes("do dil");
    const qty = Math.max(1, Number(inv.entry_count || 1));
    const unitAmt = Number(inv.unit_price || inv.total_amount || 0);
    const totalAmt = Number(inv.total_amount || 0);
    const rs = '<span class="rs">₹</span>';
    const amtHtml = rs + inr(totalAmt).slice(1);
    const unitHtml = rs + unitAmt.toLocaleString("en-IN") + "/-";
    const dateTxt = esc(inv.created_at_ist || (inv.created_at || "").slice(0, 10));
    const regRef = inv.registration_id ? `UDAAN-${String(inv.registration_id).padStart(4, "0")}` : inv.invoice_no;

    const stubBody = isPaid
      ? `
        <div class="inv-pf"><i class="inv-nl"></i><i class="inv-nr"></i><span>✦ Official VIP Pass Receipt ✦</span></div>
        <div class="inv-ph" style="color:#047857">OFFICIAL SEAT LOCKED · NO PAYMENT DUE</div>
        <div class="inv-stub">
          <div class="inv-sa">
            <div class="inv-vip-seal-card">
              <div class="inv-vip-crest">
                <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z"/></svg>
              </div>
              <small style="font-size:10px;letter-spacing:.18em;text-transform:uppercase;color:#ffe28a">Official Pass ID</small>
              <div class="inv-vip-passid">${esc(regRef)}</div>
              <span class="inv-vip-pill">✓ Confirmed Delegate</span>
              <div style="width:100%;border-top:1px solid rgba(255,255,255,.16);padding-top:8px;margin-top:4px;font-size:11.5px;display:flex;justify-content:space-between">
                <span style="color:#a7f3d0">Settled</span>
                <b style="color:#ffe28a">${amtHtml}</b>
              </div>
              <div style="width:100%;font-size:11.5px;display:flex;justify-content:space-between">
                <span style="color:#a7f3d0">Mode</span>
                <b style="color:#ffffff">${esc(inv.payment_method || "UPI")}</b>
              </div>
            </div>
          </div>
          <div class="inv-pr">
            <div class="inv-vip-grid">
              <div class="inv-vip-tile"><small>Conference Zone</small><b>${esc(inv.zone || "Zone 3")} Access</b></div>
              <div class="inv-vip-tile"><small>Dining Preference</small><b>${esc(inv.food || "Regular")}${inv.partner_food ? ` + ${esc(inv.partner_food)}` : ""}</b></div>
              <div class="inv-vip-tile"><small>UTR / Ref No.</small><b>${esc(inv.utr_ref || "Admin Verified")}</b></div>
              <div class="inv-vip-tile"><small>Email Receipt</small><b>${esc(inv.emailed_to || inv.email || "Issued in Hub")}</b></div>
            </div>
            <div class="inv-vip-auth">
              <div>
                <strong style="display:block;font-size:12.5px;color:#052820">Verified &amp; Settled in Full · Ready for Jaisalmer Check-In</strong>
                <span>Carry a valid Photo ID &amp; quote Pass ID <b>${esc(regRef)}</b> at SKK The Fern Jaisal welcome desk.</span>
              </div>
              <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="#047857" stroke-width="2.2"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>
            </div>
          </div>
        </div>`
      : ``;

    if (!isPaid) {
      return buildPendingMinimalInvoiceHtml(inv, cfg, assets, {
        name, isCouple, qty, amtHtml, unitHtml, dateTxt, regRef,
      });
    }

    const noticeBar = isPaid
      ? `<div class="inv-nb paid"><i>“Welcome aboard UDAAN : HIGH FIVE, Jaisalmer! Your conference registration, stay zone &amp; hospitality pass are officially confirmed.”</i><b>Payment status: PAID IN FULL · VIP VERIFIED</b></div>`
      : `<div class="inv-nb"><i>“Please complete your payment using the QR code provided above. Your conference registration will be confirmed only after successful payment verification by the UDAAN organising team.”</i><b>Payment status: PENDING</b></div>`;

    return `
      <div class="inv-paper${isPaid ? " is-paid" : ""}">
        <div class="inv-sky">
          ${starsSvg()}
          <i class="inv-sun"></i>
          <div class="inv-fortbg">${fortSvg(isPaid ? "#041e19" : "#15183b", 1)}</div>
          <div class="inv-lgp"><img data-keep="logo" src="${assets.logo.data}" alt="UDAAN: HIGH FIVE logo"></div>
          <div class="inv-hr">
            <div class="inv-it">${isPaid ? "VIP Paid Receipt" : "Payment invoice"}</div>
            <div class="inv-kv"><span>${isPaid ? "Receipt no." : "Invoice no."}</span><b>${esc(inv.invoice_no)}</b></div>
            <div class="inv-kv"><span>${isPaid ? "Settled date" : "Invoice date"}</span><b>${dateTxt}</b></div>
          </div>
        </div>
        <div class="inv-pass">
          <div class="inv-pass-wm" aria-hidden="true"><span>Parthiv Patel · Founder @KAVIQ</span></div>
          <div class="inv-cap">
            <span>UDAAN: HIGH FIVE</span>
            <span>${isPaid ? "✦ Royal Edition · All-Access Pass ✦" : "Conference Delegate"}</span>
            <span>${esc(cfg.organizer)}</span>
          </div>
          <div class="inv-rt">
            <div class="inv-city">Patan</div>
            <svg class="inv-fp" viewBox="0 0 300 56" xmlns="http://www.w3.org/2000/svg">
              <path d="M6 50Q150 -18 294 50" fill="none" stroke="${isPaid ? "#d4a64a" : "#b9a98a"}" stroke-width="2.5" stroke-dasharray="2 7" stroke-linecap="round"/>
              <circle cx="6" cy="50" r="4.5" fill="${isPaid ? "#047857" : "#15183b"}"/>
              <circle cx="294" cy="50" r="4.5" fill="#e9a93a"/>
              <path transform="translate(172 17) rotate(6) scale(1.15)" fill="#e9a93a" d="M2 0L-8-3L-12-12H-16L-14-3L-22-2L-24-6H-27L-25 0L-27 6H-24L-22 2L-14 3L-16 12H-12L-8 3Z"/>
            </svg>
            <div class="inv-city">Jaisalmer</div>
          </div>
          <div class="inv-sub">
            <b>${esc(cfg.dates)}</b>
            <span>${esc(cfg.venue).replace(", Jaisalmer", "<br>Jaisalmer")}</span>
          </div>
          <div>
            <div class="inv-lab">${isCouple ? "Delegates" : "Delegate"}</div>
            <div class="inv-dn" style="font-size:${fs}px">${esc(name)}</div>
          </div>
          <div class="inv-sb">
            <div>
              <div class="inv-lab">${isPaid ? "Pass Category" : "Slab"}</div>
              <div class="inv-sx">${esc(inv.slab_label || cfg.singleLabel)}</div>
            </div>
            <div>
              <div class="inv-lab">${isPaid ? "Zone · Dining" : `Price${isCouple ? " per couple" : ""}`}</div>
              <div class="inv-sx">${isPaid ? `${esc(inv.zone || "Zone 3")} · ${esc(inv.food || "Regular")}` : unitHtml}</div>
            </div>
            <div>
              <div class="inv-lab">No. of entries</div>
              <div class="inv-enn"><b>${qty}</b><small>${isCouple ? (qty > 1 ? "couples" : "couple") : (qty > 1 ? "delegates" : "delegate")}</small></div>
            </div>
          </div>
          <div class="inv-amr">
            <div>
              <div class="inv-lab">${isPaid ? "Amount paid" : "Amount payable"}</div>
              <div class="inv-amn${isPaid ? " paid" : ""}">${amtHtml}</div>
            </div>
            <div class="inv-stamp${isPaid ? " paid" : ""}">
              <small>${isPaid ? "Official Status" : "Payment status"}</small>
              <b>${isPaid ? "✓ PAID IN FULL" : "PAYMENT PENDING"}</b>
            </div>
          </div>
          ${stubBody}
        </div>
        ${noticeBar}
        <div class="inv-ft2">
          <span>${esc(cfg.organizer)}</span>
          <span>${isPaid ? "Official VIP Paid Receipt · Valid for Conference Check-In" : "Payment invoice, not a payment receipt"}</span>
        </div>
        <div class="inv-wm-credit">Parthiv Patel | AI &amp; Software Developer | Founder : @KAVIQ</div>
      </div>
    `;
  }

  function checkPaperTight(stageEl) {
    const paper = stageEl?.firstElementChild;
    if (!paper) return;
    paper.classList.remove("tight");
    if (paper.scrollHeight > paper.clientHeight + 2) {
      paper.classList.add("tight");
    }
  }

  function syncZoomButtonState() {
    const btn = document.getElementById("inv-act-zoom");
    if (!btn) return;
    btn.textContent = previewZoom100 ? "Fit Sheet" : "100% Zoom";
    btn.classList.toggle("primary", previewZoom100);
  }

  function fitPreviewStage() {
    const pvb = document.getElementById("inv-pvb");
    const stage = document.getElementById("inv-stage");
    if (!pvb || !stage) return;
    const isPaid = String(currentInv?.invoice_status || "") === "Paid";
    pvb.classList.toggle("is-paid-bg", isPaid);
    pvb.classList.toggle("is-min-bg", !isPaid);

    const rectW = pvb.getBoundingClientRect().width;
    const parentW = pvb.parentElement ? pvb.parentElement.clientWidth - 4 : 0;
    const w = Math.max(240, rectW || pvb.clientWidth || parentW || Math.min(794, window.innerWidth - 36));
    if (previewZoom100 && w < 780) {
      pvb.classList.add("is-zoomed");
      stage.style.transform = "scale(1)";
      stage.style.marginBottom = "0px";
      pvb.style.height = "";
    } else {
      pvb.classList.remove("is-zoomed");
      const s = Math.min(1, w / 794);
      stage.style.transform = `scale(${s})`;
      stage.style.marginBottom = `-${Math.max(0, Math.round(1123 * (1 - s)))}px`;
      pvb.style.height = `${Math.max(300, Math.round(1123 * s))}px`;
    }
    const zoomBtn = document.getElementById("inv-act-zoom");
    if (zoomBtn) zoomBtn.hidden = w >= 780;
    syncZoomButtonState();
  }

  async function renderPreview(inv, scrollToIt = true) {
    const root = document.getElementById("invoice-desk-root");
    const card = document.getElementById("inv-preview-card");
    const emptyEl = document.getElementById("inv-preview-empty");
    const stage = document.getElementById("inv-stage");
    if (!root || !card || !stage) return;

    // Make sure Create tab is visible so preview stage fits cleanly
    const createTabBtn = root.querySelector('[data-inv-tab="create"]');
    if (createTabBtn && createTabBtn.getAttribute("aria-selected") !== "true") {
      createTabBtn.click();
    }

    currentInv = inv;
    sessionStorage.setItem("udaan-selected-invoice", String(inv.id || inv.invoice_no));
    const cfg = getCfg(root);
    const assets = await ensureAssets(root);

    const isPaid = String(inv.invoice_status || "Pending") === "Paid";
    document.getElementById("inv-preview-title").textContent = `${isPaid ? "VIP Receipt" : "Minimal Bill"} · ${inv.invoice_no}`;
    document.getElementById("inv-preview-sub").textContent = `${inv.delegate_name} · ${inv.invoice_status} · ${inr(inv.total_amount)} (${inv.zone || "Zone 3"} · ${inv.food || "Regular"})`;
    const pill = document.getElementById("inv-preview-pill");
    if (pill) {
      pill.textContent = isPaid ? "Paid VIP" : "Pending Bill";
      pill.className = `pill ${isPaid ? "paid" : "pending"}`;
    }
    const mailPrev = document.getElementById("inv-act-mail-preview");
    if (mailPrev) {
      mailPrev.href = inv.id ? `/invoices/email-preview?id=${encodeURIComponent(inv.id)}` : `/invoices/email-preview?status=${encodeURIComponent(inv.invoice_status || "Pending")}`;
    }
    stage.innerHTML = buildBoardingPassHtml(inv, cfg, assets);
    if (emptyEl) emptyEl.hidden = true;
    card.hidden = false;
    checkPaperTight(stage);
    fitPreviewStage();
    requestAnimationFrame(() => {
      checkPaperTight(stage);
      fitPreviewStage();
    });
    setTimeout(() => {
      checkPaperTight(stage);
      fitPreviewStage();
    }, 100);
    stage.querySelectorAll("img").forEach((im) => {
      im.decode?.().then(() => {
        checkPaperTight(stage);
        fitPreviewStage();
      }).catch(() => {});
    });
    if (scrollToIt) card.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function buildPdfBlob(inv, opts = {}) {
    const forEmail = Boolean(opts.forEmail);
    const root = document.getElementById("invoice-desk-root");
    const host = document.getElementById("inv-pdf-render-host");
    if (!root || !host) throw new Error("Invoice workspace missing");
    await ensurePdfLibs();
    try {
      const waitFonts = Promise.all([
        '800 40px "Bricolage Grotesque"',
        '700 40px "Cormorant Garamond"',
        '600 14px Hind',
        '400 14px Hind',
      ].map((f) => document.fonts.load(f))).then(() => document.fonts.ready);
      await Promise.race([waitFonts, new Promise((r) => setTimeout(r, 2500))]);
    } catch {}

    const isPaid = String(inv.invoice_status || "Pending") === "Paid";
    const cfg = getCfg(root);
    const assets = await ensureAssets(root);
    host.innerHTML = buildBoardingPassHtml(inv, cfg, assets);
    const el = host.firstElementChild;
    try {
      await Promise.all(Array.from(el.querySelectorAll("img")).map((i) => i.decode?.().catch(() => {})));
      if (el.scrollHeight > el.clientHeight + 1) el.classList.add("tight");
      const rr = el.getBoundingClientRect();
      const k = 210 / 794;
      const keeps = Array.from(el.querySelectorAll("[data-keep]")).map((node) => {
        const b = node.getBoundingClientRect();
        const asset = assets[node.dataset.keep];
        return {
          asset: asset && !asset.isFallback ? asset : null,
          x: (b.left - rr.left) * k,
          y: (b.top - rr.top) * k,
          w: b.width * k,
          h: b.height * k,
        };
      });
      const captureCanvas = async (scaleVal) => window.html2canvas(el, {
        scale: scaleVal,
        width: 794,
        height: 1123,
        windowWidth: 794,
        windowHeight: 1123,
        x: 0,
        y: 0,
        scrollX: 0,
        scrollY: 0,
        useCORS: true,
        backgroundColor: isPaid ? "#041e19" : "#ffffff",
        logging: false,
        onclone: (clonedDoc) => {
          const h = clonedDoc.getElementById("inv-pdf-render-host");
          if (h) {
            h.style.left = "0";
            h.style.top = "0";
            h.style.opacity = "1";
            h.style.position = "absolute";
            h.style.zIndex = "99999";
          }
          clonedDoc.querySelectorAll("[data-keep]").forEach((node) => {
            const key = node.dataset.keep;
            if (assets[key] && !assets[key].isFallback) node.style.visibility = "hidden";
          });
        },
      });
      let cv;
      try {
        cv = await captureCanvas(3);
      } catch {
        cv = await captureCanvas(2.25);
      }
      const makePdf = (mode) => {
        const pdf = new window.jspdf.jsPDF({ unit: "mm", format: "a4", compress: true });
        if (mode === "png") {
          pdf.addImage(cv.toDataURL("image/png"), "PNG", 0, 0, 210, 297, undefined, "FAST");
        } else {
          pdf.addImage(cv.toDataURL("image/jpeg", 0.98), "JPEG", 0, 0, 210, 297, undefined, "FAST");
        }
        keeps.forEach((o) => {
          if (o.asset?.data) pdf.addImage(o.asset.data, o.asset.fmt, o.x, o.y, o.w, o.h);
        });
        pdf.setProperties({ title: `UDAAN: HIGH FIVE invoice ${inv.invoice_no}`, author: cfg.organizer });
        return pdf.output("blob");
      };
      let blob = makePdf("png");
      if (forEmail && blob.size > 4_200_000) {
        blob = makePdf("jpeg");
      }
      return blob;
    } finally {
      host.innerHTML = "";
    }
  }

  async function downloadBlob(blob, filename) {
    const ua = navigator.userAgent || "";
    const isIos = /iPad|iPhone|iPod/i.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    const isStandalone = window.navigator.standalone === true || Boolean(window.matchMedia && window.matchMedia("(display-mode: standalone)").matches);
    const isTouchMobile = isIos || /Android/i.test(ua) || isStandalone;
    const file = new File([blob], filename, { type: "application/pdf" });
    if (isIos && navigator.share) {
      try {
        if (navigator.canShare && navigator.canShare({ files: [file] })) {
          await navigator.share({ files: [file], title: filename });
          toast(`Shared / saved ${filename}`, "success");
          return;
        }
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }
    }
    const url = URL.createObjectURL(blob);
    if (isIos && typeof window.__udaanOpenPreview === "function") {
      window.__udaanOpenPreview(url, filename, "pdf", {
        blob,
        blobUrl: url,
        file,
        filename,
        ownBlobUrl: true,
        hint: "Invoice PDF ready! Tap Save / Share to Save to Files or send on WhatsApp.",
      });
      return;
    }
    if (isIos) {
      window.open(url, "_blank", "noopener");
      toast(`Opened ${filename} — tap Share (↑) → Save to Files`, "info");
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      return;
    }
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.setAttribute("data-native-download", "1");
    document.body.appendChild(a);
    a.click();
    a.remove();
    if (isTouchMobile && typeof window.__udaanOpenPreview === "function") {
      window.__udaanOpenPreview(url, filename, "pdf", {
        blob,
        blobUrl: url,
        file,
        filename,
        ownBlobUrl: true,
        hint: "Invoice PDF downloading. You can also Share / Save or Download again below.",
      });
      return;
    }
    toast(`Saved ${filename}`, "success");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }

  async function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => {
        const str = String(fr.result || "");
        resolve(str.includes(",") ? str.split(",", 2)[1] : str);
      };
      fr.onerror = reject;
      fr.readAsDataURL(blob);
    });
  }

  async function shareInvoiceWhatsApp(inv, triggerBtn) {
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const blob = await buildPdfBlob(inv);
      const fn = formatPdfFilename(inv);
      const f = new File([blob], fn, { type: "application/pdf" });
      const amtTxt = inr(inv.total_amount);
      const msg = inv.invoice_status === "Paid"
        ? `Hello ${inv.delegate_name}, here is your UDAAN: HIGH FIVE Official Paid Invoice (${inv.invoice_no}) for ${amtTxt}. Thank you for confirming your seat!`
        : `Hello ${inv.delegate_name}, here is your UDAAN: HIGH FIVE payment invoice (No. ${inv.invoice_no}) for ${amtTxt}. Please pay using the UPI QR code on the invoice and share the payment screenshot with the UDAAN team.`;

      try {
        if (navigator.canShare && navigator.canShare({ files: [f] })) {
          await navigator.share({ files: [f], text: msg, title: `Invoice ${inv.invoice_no}` });
          return;
        }
      } catch (err) {
        if (err && err.name === "AbortError") return;
      }

      downloadBlob(blob, fn);
      const digits = String(inv.phone || "").replace(/\D+/g, "");
      const waDigits = digits.length === 10 ? "91" + digits : digits;
      const waUrl = waDigits
        ? `https://wa.me/${waDigits}?text=${encodeURIComponent(msg)}`
        : `https://wa.me/?text=${encodeURIComponent(msg)}`;
      window.open(waUrl, "_blank", "noopener");
      toast("PDF downloaded — attach it in WhatsApp!", "info");
    } catch (err) {
      toast(err?.message || "Could not prepare PDF for WhatsApp share.", "error");
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  async function downloadPdfWithVectorFallback(inv) {
    try {
      const blob = await buildPdfBlob(inv);
      await downloadBlob(blob, formatPdfFilename(inv));
      return;
    } catch (canvasErr) {
      const resp = await fetch(`/invoices/${inv.id}/pdf`, { headers: { Accept: "application/pdf" } });
      if (!resp.ok) throw canvasErr || new Error("Could not generate PDF.");
      const vecBlob = await resp.blob();
      await downloadBlob(vecBlob, formatPdfFilename(inv));
    }
  }

  async function emailInvoiceWithOptionalPdf(inv, triggerBtn, opts = {}) {
    const silent = Boolean(opts.silent);
    const skipPrompt = Boolean(opts.skipPrompt);
    let targetEmail = cleanContactStr(inv.email);
    if (!targetEmail || !targetEmail.includes("@")) {
      if (skipPrompt) {
        return { ok: false, skipped: true, error: "Delegate email address is missing." };
      }
      const entered = window.prompt(`Enter delegate email address to send Invoice ${inv.invoice_no}:`, "");
      const cleanEntered = cleanContactStr(entered);
      if (!cleanEntered || !cleanEntered.includes("@")) {
        toast("Cancelled — a valid email address is required.", "error");
        return { ok: false, cancelled: true };
      }
      targetEmail = cleanEntered;
    }

    const origHtml = triggerBtn ? triggerBtn.innerHTML : "";
    if (triggerBtn && !opts.keepButtonText) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "Mailing…";
    }

    try {
      const res = await fetch(`/invoices/${inv.id}/email`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest",
          "X-CSRF-Token": getCsrf(),
          Accept: "application/json",
        },
        body: JSON.stringify({
          email: targetEmail,
          pdf_filename: formatPdfFilename(inv),
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        const errMsg = data.error || "Could not email invoice.";
        if (!silent) toast(errMsg, "error");
        const isConfigErr = /app password|smtp|apps script|unauthorized|permission|authoriz/i.test(errMsg);
        return { ok: false, error: errMsg, isConfigErr };
      }
      inv.email = targetEmail;
      inv.emailed_to = data.emailed_to || targetEmail;
      inv.emailed_at = data.emailed_at || "sent";
      inv.emailed_at_ist = data.emailed_at_ist || "Just now";
      if (!opts.deferRender) {
        renderHistoryList();
        updateKpis();
      }
      if (!silent) toast(data.message || `Emailed invoice to ${targetEmail}`, "success");
      return { ok: true, data };
    } catch {
      const errMsg = "Network error while sending invoice mail.";
      if (!silent) toast(errMsg, "error");
      return { ok: false, error: errMsg, isConfigErr: false };
    } finally {
      if (triggerBtn && !opts.keepButtonText) {
        triggerBtn.disabled = false;
        triggerBtn.innerHTML = origHtml || (inv.id === currentInv?.id ? "Mail Invoice" : "Mail");
      }
    }
  }

  function getHistory() {
    return Array.isArray(window.__udaanInvHistory) ? window.__udaanInvHistory : [];
  }

  function setHistory(list) {
    window.__udaanInvHistory = list;
  }

  function updateKpis() {
    const hist = getHistory();
    const pending = hist.filter((x) => x.invoice_status !== "Paid");
    const paid = hist.filter((x) => x.invoice_status === "Paid");
    const sum = (arr) => arr.reduce((acc, x) => acc + Number(x.total_amount || 0), 0);
    const mailed = hist.filter((x) => Boolean((x.emailed_at || x.emailed_at_ist || "").trim())).length;
    const readyMail = hist.filter((x) => !(x.emailed_at || x.emailed_at_ist || "").trim() && cleanContactStr(x.email).includes("@")).length;
    const noEmail = hist.filter((x) => !cleanContactStr(x.email).includes("@")).length;
    const directCnt = hist.filter((x) => Boolean(x.registration_id)).length;

    const kTotal = document.getElementById("inv-kpi-total");
    const kDirect = document.getElementById("inv-kpi-direct");
    const kPend = document.getElementById("inv-kpi-pending");
    const kPendCnt = document.getElementById("inv-kpi-pending-cnt");
    const kPaid = document.getElementById("inv-kpi-paid");
    const kPaidCnt = document.getElementById("inv-kpi-paid-cnt");
    const kMail = document.getElementById("inv-kpi-emailed");
    const hCount = document.getElementById("inv-hist-count");
    const cUnsent = document.getElementById("inv-unsent-mail-cnt");
    const noEmailPill = document.getElementById("inv-no-email-pill");

    if (kTotal) kTotal.textContent = String(hist.length);
    if (kDirect) kDirect.textContent = `${directCnt} synced in Hub`;
    if (kPend) kPend.textContent = inr(sum(pending));
    if (kPendCnt) kPendCnt.textContent = `${pending.length} awaiting payment`;
    if (kPaid) kPaid.textContent = inr(sum(paid));
    if (kPaidCnt) kPaidCnt.textContent = `${paid.length} counted on Dashboard`;
    if (kMail) kMail.innerHTML = `${mailed} <span style="font-size:12px;font-weight:700;color:var(--muted)">sent</span>`;
    if (hCount) hCount.textContent = `(${hist.length})`;
    if (cUnsent) cUnsent.textContent = String(readyMail);
    if (noEmailPill) {
      noEmailPill.textContent = `${noEmail} missing email`;
      noEmailPill.hidden = noEmail === 0;
    }

    document.querySelectorAll("#inv-hist-chips button[data-inv-filter]").forEach((btn) => {
      const val = btn.dataset.invFilter || "";
      if (!val) btn.textContent = `All (${hist.length})`;
      else if (val === "Pending") btn.textContent = `Pending (${pending.length})`;
      else if (val === "Paid") btn.textContent = `Paid (${paid.length})`;
      else if (val === "ready_mail") btn.textContent = `Ready to Mail (${readyMail})`;
      else if (val === "no_email") btn.textContent = `Needs Email (${noEmail})`;
    });
  }

  function renderHistoryList() {
    const listEl = document.getElementById("inv-hist-list");
    if (!listEl) return;
    const hist = getHistory();
    const q = (document.getElementById("inv-hist-search")?.value || "").trim().toLowerCase();
    const activeChip = document.querySelector('#inv-hist-chips button[aria-pressed="true"]');
    const statusFilter = activeChip ? (activeChip.dataset.invFilter || "") : "";

    const filtered = hist.filter((item) => {
      const cleanEmail = cleanContactStr(item.email);
      const isMailed = Boolean((item.emailed_at || item.emailed_at_ist || "").trim());
      if (statusFilter === "ready_mail") {
        if (isMailed || !cleanEmail.includes("@")) return false;
      } else if (statusFilter === "no_email") {
        if (cleanEmail.includes("@")) return false;
      } else if (statusFilter && item.invoice_status !== statusFilter) {
        return false;
      }
      if (!q) return true;
      const hay = `${item.invoice_no} ${item.delegate_name} ${cleanEmail} ${cleanContactStr(item.phone)} ${item.slab_label} ${item.zone || ""} ${item.food || ""} ${item.utr_ref || ""}`.toLowerCase();
      return hay.includes(q);
    });

    if (!filtered.length) {
      listEl.innerHTML = `<div class="empty-state" style="padding:24px">${hist.length ? "No invoices match your filter." : "No invoices created yet. Create a Direct Entry or upload an existing PDF/image invoice above."}</div>`;
      return;
    }

    const ICONS = {
      check: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4"><polyline points="20 6 9 17 4 12"/></svg>',
      eye: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>',
      pdf: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
      mail: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22,6 12,13 2,6"/></svg>',
      trash: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>',
    };

    const rowsHtml = filtered.map((item, idx) => {
      const isPaid = item.invoice_status === "Paid";
      const cleanEmail = cleanContactStr(item.email);
      const hasValidEmail = cleanEmail.includes("@");
      const isCouple = String(item.slab_key || "").includes("couple") || String(item.slab_label || "").toLowerCase().includes("couple") || String(item.slab_label || "").toLowerCase().includes("do dil");
      const entryTxt = `${item.entry_count || 1} ${isCouple ? (item.entry_count > 1 ? "couples" : "couple") : (item.entry_count > 1 ? "delegates" : "delegate")}`;
      const initials = esc(String(item.delegate_name || "U").trim().split(/\s+/).slice(0, 2).map((w) => w[0] || "").join("").toUpperCase() || "U");
      const regTag = item.registration_id ? `UDAAN-${String(item.registration_id).padStart(4, "0")}` : "";
      const regLink = item.registration_id ? `<a class="pill neutral" style="text-decoration:none" href="/payments?selected=${item.registration_id}">${esc(regTag)}</a>` : "";
      const mailInfo = item.emailed_to ? `<span class="pill paid">Mailed</span>` : (!hasValidEmail ? `<span class="pill warning">No Email</span>` : "");
      const utrInfo = item.utr_ref ? `<span class="pill neutral mono">${esc(item.utr_ref)}</span>` : "";
      const fileLink = item.invoice_file ? `<a class="btn small" target="_blank" rel="noopener" href="/uploads/${encodeURIComponent(item.invoice_file)}">File ↗</a>` : "";
      const desktopActions = `
        <div class="actions-row inv-table-actions">
          ${isPaid
            ? `<button type="button" class="btn small ghost" data-inv-act="toggle">Set Pending</button>`
            : `<button type="button" class="btn small success inv-btn-icon" data-inv-act="approve">${ICONS.check} Approve Paid</button>`}
          <button type="button" class="btn small primary inv-btn-icon" data-inv-act="open">${ICONS.eye} Preview</button>
          <button type="button" class="btn small ghost" data-inv-act="edit">Edit</button>
          <button type="button" class="btn small inv-btn-icon" data-inv-act="dl">${ICONS.pdf} PDF</button>
          <button type="button" class="btn small" data-inv-act="wa">WhatsApp</button>
          <button type="button" class="btn small ${isPaid ? "success" : ""}" data-inv-act="mail">${ICONS.mail} ${item.emailed_to ? "Resend" : "Mail"}</button>
          ${fileLink}
          <button type="button" class="btn small danger inv-btn-icon" data-inv-act="del" title="Delete invoice">${ICONS.trash} Delete</button>
        </div>`;

      const mobileActions = `
        <div class="inv-card-actions">
          <div class="inv-card-act-primary">
            ${isPaid
              ? `<button type="button" class="btn small primary inv-btn-icon" data-inv-act="open">${ICONS.eye} Preview Receipt</button>
                 <button type="button" class="btn small inv-btn-icon" data-inv-act="dl">${ICONS.pdf} PDF</button>`
              : `<button type="button" class="btn small success inv-btn-icon" data-inv-act="approve">${ICONS.check} Approve Paid</button>
                 <button type="button" class="btn small primary inv-btn-icon" data-inv-act="open">${ICONS.eye} Preview</button>`}
          </div>
          <div class="inv-card-act-grid">
            ${isPaid
              ? `<button type="button" class="btn small ghost" data-inv-act="toggle">Reopen</button>`
              : `<button type="button" class="btn small" data-inv-act="dl">${ICONS.pdf} PDF</button>`}
            <button type="button" class="btn small" data-inv-act="edit">Edit</button>
            <button type="button" class="btn small" data-inv-act="wa">WhatsApp</button>
            <button type="button" class="btn small ${isPaid ? "success" : ""}" data-inv-act="mail">${ICONS.mail} ${item.emailed_to ? "Resend" : "Mail"}</button>
            ${fileLink}
            <button type="button" class="btn small danger" data-inv-act="del" title="Delete invoice">${ICONS.trash} Delete</button>
          </div>
        </div>`;

      return {
        tableRow: `
          <tr data-inv-id="${item.id}">
            <td>
              <div class="person-cell">
                <span class="avatar-badge tone-${(idx % 4) + 1}">${initials}</span>
                <div>
                  <strong>${esc(item.delegate_name)}</strong>
                  <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:2px">
                    <span class="sub-text mono" style="margin:0">${esc(item.invoice_no)}</span>
                    ${regLink}
                  </div>
                </div>
              </div>
            </td>
            <td>
              <span><strong>${esc(item.slab_label)}</strong> (${esc(entryTxt)})</span>
              <span class="sub-text">${esc(item.zone || "Zone 3")} · ${esc(item.food || "Regular")}${hasValidEmail ? ` · ${esc(cleanEmail)}` : ""}</span>
            </td>
            <td class="tnum"><strong>${esc(inr(item.total_amount))}</strong><span class="sub-text mono" style="font-size:11px">${esc(item.created_at_ist || item.created_at)}</span></td>
            <td>
              <div style="display:flex;gap:5px;flex-wrap:wrap">
                <span class="pill ${isPaid ? "paid" : "pending"}">${esc(item.invoice_status)}</span>
                ${mailInfo}
                ${utrInfo}
              </div>
            </td>
            <td>${desktopActions}</td>
          </tr>`,
        mobileCard: `
          <article class="inv-hist-row ${isPaid ? "is-paid" : ""}" data-inv-id="${item.id}">
            <div class="inv-hist-top">
              <div style="min-width:0">
                <strong style="font-size:15px">${esc(item.delegate_name)}</strong>
                <div class="sub-text mono" style="margin:2px 0 0">${esc(item.invoice_no)} · ${esc(item.slab_label)} (${esc(entryTxt)})</div>
                <div class="sub-text" style="margin:2px 0 0">${esc(item.zone || "Zone 3")} · ${esc(item.food || "Regular")}${hasValidEmail ? ` · ${esc(cleanEmail)}` : ""} · ${esc(item.created_at_ist || item.created_at)}</div>
              </div>
              <div style="text-align:right;flex-shrink:0">
                <div class="tnum" style="font-size:17px;font-weight:800">${esc(inr(item.total_amount))}</div>
                <span class="pill ${isPaid ? "paid" : "pending"}">${esc(item.invoice_status)}</span>
              </div>
            </div>
            ${(regLink || mailInfo || utrInfo) ? `<div style="display:flex;gap:6px;flex-wrap:wrap">${regLink}${mailInfo}${utrInfo}</div>` : ""}
            ${mobileActions}
          </article>`,
      };
    });

    listEl.innerHTML = `
      <div class="table-wrap desktop-table-wrap">
        <table>
          <thead>
            <tr>
              <th>Delegate &amp; Invoice No</th>
              <th>Slab · Zone · Food</th>
              <th>Amount · Time</th>
              <th>Status</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>${rowsHtml.map((r) => r.tableRow).join("")}</tbody>
        </table>
      </div>
      <div class="mobile-cards" style="gap:10px">${rowsHtml.map((r) => r.mobileCard).join("")}</div>
    `;
  }

  async function extractBrowserFileTextAndVisual(file, visualBox, statusEl) {
    const isPdf = file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
    let browserText = "";

    if (isPdf) {
      statusEl.textContent = "Rendering PDF page 1…";
      try {
        const pdfjs = await ensurePdfReader();
        const buf = await file.arrayBuffer();
        const pdfDoc = await pdfjs.getDocument({ data: buf }).promise;
        const page = await pdfDoc.getPage(1);

        try {
          const tc = await page.getTextContent();
          browserText = tc.items.map((it) => it.str || "").join(" ").trim();
        } catch {}

        const viewport = page.getViewport({ scale: 1.8 });
        const canvas = document.createElement("canvas");
        canvas.width = Math.round(viewport.width);
        canvas.height = Math.round(viewport.height);
        const ctx = canvas.getContext("2d");
        await page.render({ canvasContext: ctx, viewport }).promise;
        visualBox.innerHTML = "";
        visualBox.appendChild(canvas);

        if (browserText.length < 25) {
          statusEl.textContent = "Reading text from PDF image (OCR)…";
          const Tess = await ensureTesseract();
          const worker = await Tess.createWorker("eng");
          try {
            const ret = await worker.recognize(canvas);
            browserText = ret?.data?.text || "";
          } finally {
            await worker.terminate();
          }
        }
      } catch {
        // Ignore if CDN blocked; server parser still saves file & extracts filename/embedded text
      }
      return browserText;
    }

    // Standard image preview + optional OCR
    const objUrl = URL.createObjectURL(file);
    visualBox.innerHTML = `<img src="${objUrl}" alt="Uploaded invoice preview">`;
    return "";
  }

  function initInvoicesPage() {
    const root = document.getElementById("invoice-desk-root");
    if (!root) return;

    injectFontsOnce();
    assetsCache = { logo: null, qr: null };

    const heroFort = document.getElementById("inv-hero-fort");
    if (heroFort) heroFort.innerHTML = fortSvg("#15183b", 0.92);

    try {
      const histJson = document.getElementById("inv-history-json")?.textContent || "[]";
      setHistory(JSON.parse(histJson));
    } catch {
      setHistory([]);
    }

    let participants = [];
    try {
      const pJson = document.getElementById("inv-participants-json")?.textContent || "[]";
      participants = JSON.parse(pJson);
    } catch {
      participants = [];
    }

    // Tab switcher
    root.querySelectorAll("[data-inv-tab]").forEach((tabBtn) => {
      tabBtn.onclick = () => {
        const target = tabBtn.dataset.invTab;
        root.querySelectorAll("[data-inv-tab]").forEach((b) => b.setAttribute("aria-selected", b === tabBtn ? "true" : "false"));
        root.querySelectorAll("[data-inv-panel]").forEach((pnl) => {
          pnl.hidden = pnl.dataset.invPanel !== target;
        });
        fitPreviewStage();
      };
    });

    const cfg = getCfg(root);
    let selStatus = document.querySelector('[data-inv-status][aria-checked="true"]')?.dataset.invStatus || "Pending";
    let selSlab = document.querySelector('[data-inv-slab][aria-checked="true"]')?.dataset.invSlab || "single";

    function syncFormCalc() {
      const entriesWrap = document.getElementById("inv-entries-wrap");
      const customWrap = document.getElementById("inv-custom-slab-wrap");
      const paidWrap = document.getElementById("inv-paid-fields");
      const cntInput = document.getElementById("inv-entry-count");
      const nameLbl = document.getElementById("inv-name-label");
      const nameInp = document.getElementById("inv-delegate-name");
      const sumSlab = document.getElementById("inv-sum-slab");
      const sumSub = document.getElementById("inv-sum-sub");
      const sumTot = document.getElementById("inv-sum-total");
      const cnt = Math.max(1, Math.min(20, parseInt(cntInput?.value || "1", 10) || 1));

      if (paidWrap) paidWrap.hidden = selStatus !== "Paid";
      if (customWrap) customWrap.hidden = selSlab !== "custom";
      if (entriesWrap) entriesWrap.hidden = selSlab === "single";
      const pFoodWrap = document.getElementById("inv-partner-food-wrap");
      if (pFoodWrap) pFoodWrap.hidden = selSlab !== "couple";
      const foodRow = document.getElementById("inv-food-row");
      if (foodRow) foodRow.classList.toggle("is-couple", selSlab === "couple");

      const curZone = document.getElementById("inv-zone")?.value || "Zone 3";
      const curFood = document.getElementById("inv-food")?.value || "Regular";
      const curSync = document.getElementById("inv-sync-mode")?.value || "after_paid";
      const heroChip = document.getElementById("inv-hero-chip");
      if (heroChip) heroChip.textContent = `${selStatus === "Paid" ? "Paid VIP" : "Pending"} · ${curZone} · ${curFood}`;
      const advSum = document.getElementById("inv-adv-summary-txt");
      if (advSum) advSum.textContent = `${curZone} · ${curFood} Food · ${curSync === "immediate" ? "Add Now" : "Auto-Add Paid"}`;

      let label = cfg.singleLabel;
      let unit = cfg.singlePrice;
      const qty = selSlab === "single" ? 1 : cnt;
      if (selSlab === "couple") {
        label = cfg.coupleLabel;
        unit = cfg.couplePrice;
      } else if (selSlab === "custom") {
        label = (document.getElementById("inv-custom-slab-name")?.value || "").trim() || "Custom Pass";
        unit = Math.max(1, parseInt(document.getElementById("inv-custom-unit-price")?.value || String(cfg.singlePrice), 10) || cfg.singlePrice);
      }

      if (nameLbl) nameLbl.textContent = selSlab === "couple" ? "Delegate names (couple)" : "Delegate name";
      if (nameInp) nameInp.placeholder = selSlab === "couple" ? "Both delegates' names" : "Chintan Patel";
      if (document.getElementById("inv-entries-label")) {
        document.getElementById("inv-entries-label").textContent = selSlab === "couple" ? "Number of couples" : "Number of delegates";
      }
      if (sumSlab) sumSlab.textContent = `${label} · ${selStatus === "Paid" ? "PAID RECEIPT" : "PENDING BILL"} · ${curZone} · ${curFood}`;
      if (sumSub) {
        const unitLabel = selSlab === "couple" ? `per couple${qty > 1 ? `, ${qty} couples` : ""}` : "per delegate";
        sumSub.textContent = `${inr(unit)}/- ${unitLabel}`;
      }
      if (sumTot) sumTot.textContent = inr(unit * qty);
    }

    function setSlab(val) {
      selSlab = val;
      root.querySelectorAll("[data-inv-slab]").forEach((b) => {
        b.setAttribute("aria-checked", b.dataset.invSlab === val ? "true" : "false");
      });
      syncFormCalc();
    }

    function setStatus(val) {
      selStatus = val === "Paid" ? "Paid" : "Pending";
      root.querySelectorAll("[data-inv-status]").forEach((b) => {
        b.setAttribute("aria-checked", b.dataset.invStatus === selStatus ? "true" : "false");
      });
      syncFormCalc();
    }

    root.querySelectorAll("[data-inv-status]").forEach((btn) => {
      btn.onclick = () => setStatus(btn.dataset.invStatus);
    });
    root.querySelectorAll("[data-inv-slab]").forEach((btn) => {
      btn.onclick = () => setSlab(btn.dataset.invSlab);
    });
    root.querySelectorAll("[data-inv-zone]").forEach((btn) => {
      btn.onclick = () => {
        const val = btn.dataset.invZone || "Zone 3";
        const hid = document.getElementById("inv-zone");
        if (hid) hid.value = val;
        root.querySelectorAll("[data-inv-zone]").forEach((b) => b.setAttribute("aria-checked", b === btn ? "true" : "false"));
        syncFormCalc();
      };
    });
    root.querySelectorAll("[data-inv-food]").forEach((btn) => {
      btn.onclick = () => {
        const val = btn.dataset.invFood || "Regular";
        const hid = document.getElementById("inv-food");
        if (hid) hid.value = val;
        root.querySelectorAll("[data-inv-food]").forEach((b) => b.setAttribute("aria-checked", b === btn ? "true" : "false"));
        syncFormCalc();
      };
    });
    root.querySelectorAll("[data-inv-sync-mode]").forEach((btn) => {
      btn.onclick = () => {
        const val = btn.dataset.invSyncMode || "after_paid";
        const hid = document.getElementById("inv-sync-mode");
        if (hid) hid.value = val;
        root.querySelectorAll("[data-inv-sync-mode]").forEach((b) => b.setAttribute("aria-checked", b === btn ? "true" : "false"));
        syncFormCalc();
      };
    });

    const pickSel = document.getElementById("inv-participant-pick");
    if (pickSel) {
      pickSel.onchange = () => {
        const pid = parseInt(pickSel.value || "0", 10);
        const match = participants.find((p) => p.id === pid);
        if (!match) {
          document.getElementById("inv-reg-id").value = "";
          return;
        }
        document.getElementById("inv-reg-id").value = String(match.id);
        document.getElementById("inv-delegate-name").value = match.name || "";
        document.getElementById("inv-delegate-email").value = cleanContactStr(match.email);
        document.getElementById("inv-delegate-phone").value = cleanContactStr(match.phone);
        document.getElementById("inv-utr-ref").value = match.utr_ref || "";
        document.getElementById("inv-pay-mode").value = match.payment_method || "UPI";
        setStatus(match.payment_status === "Paid" ? "Paid" : "Pending");
        const stdUnit = match.slab_key === "couple" ? cfg.couplePrice : cfg.singlePrice;
        if (match.amount && match.amount !== stdUnit) {
          document.getElementById("inv-custom-slab-name").value = match.slab_name || "";
          document.getElementById("inv-custom-unit-price").value = String(match.amount);
          setSlab("custom");
        } else {
          setSlab(match.slab_key === "couple" ? "couple" : "single");
        }
      };
    }

    document.getElementById("inv-cnt-dec")?.addEventListener("click", () => {
      const inp = document.getElementById("inv-entry-count");
      if (inp) inp.value = String(Math.max(1, (parseInt(inp.value, 10) || 1) - 1));
      syncFormCalc();
    });
    document.getElementById("inv-cnt-inc")?.addEventListener("click", () => {
      const inp = document.getElementById("inv-entry-count");
      if (inp) inp.value = String(Math.min(20, (parseInt(inp.value, 10) || 1) + 1));
      syncFormCalc();
    });
    document.getElementById("inv-entry-count")?.addEventListener("input", syncFormCalc);
    document.getElementById("inv-custom-slab-name")?.addEventListener("input", syncFormCalc);
    document.getElementById("inv-custom-unit-price")?.addEventListener("input", syncFormCalc);

    async function createAndSaveInvoice(andMail = false) {
      const name = (document.getElementById("inv-delegate-name")?.value || "").replace(/\s+/g, " ").trim();
      if (!name) {
        document.getElementById("inv-delegate-name")?.focus();
        toast("Enter the delegate's name first.", "error");
        return;
      }
      const email = (document.getElementById("inv-delegate-email")?.value || "").trim();
      if (andMail && (!email || !email.includes("@"))) {
        document.getElementById("inv-delegate-email")?.focus();
        toast("Enter a valid delegate email address to mail the invoice.", "error");
        return;
      }

      const cnt = selSlab === "single" ? 1 : Math.max(1, Math.min(20, parseInt(document.getElementById("inv-entry-count")?.value || "1", 10) || 1));
      const syncMode = document.getElementById("inv-sync-mode")?.value || "after_paid";
      const syncImmediateOrPaid = syncMode === "immediate" || selStatus === "Paid";
      const payload = {
        registration_id: parseInt(document.getElementById("inv-reg-id")?.value || "0", 10) || null,
        delegate_name: name,
        email,
        phone: (document.getElementById("inv-delegate-phone")?.value || "").trim(),
        zone: document.getElementById("inv-zone")?.value || "Zone 3",
        food: document.getElementById("inv-food")?.value || "Regular",
        partner_food: selSlab === "couple" ? (document.getElementById("inv-partner-food")?.value || "") : "",
        sync_to_hub: syncImmediateOrPaid,
        invoice_status: selStatus,
        slab_key: selSlab,
        slab_label: selSlab === "couple"
          ? cfg.coupleLabel
          : selSlab === "custom"
            ? (document.getElementById("inv-custom-slab-name")?.value || "").trim() || "Custom Pass"
            : cfg.singleLabel,
        entry_count: cnt,
        unit_price: selSlab === "couple"
          ? cfg.couplePrice
          : selSlab === "custom"
            ? Math.max(1, parseInt(document.getElementById("inv-custom-unit-price")?.value || String(cfg.singlePrice), 10) || cfg.singlePrice)
            : cfg.singlePrice,
        payment_method: (document.getElementById("inv-pay-mode")?.value || "UPI").trim(),
        utr_ref: (document.getElementById("inv-utr-ref")?.value || "").trim(),
      };

      const genBtn = document.getElementById("inv-btn-generate");
      const mailBtn = document.getElementById("inv-btn-gen-mail");
      if (genBtn) genBtn.disabled = true;
      if (mailBtn) mailBtn.disabled = true;

      try {
        const res = await fetch("/invoices", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": getCsrf(),
            Accept: "application/json",
          },
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok || !data.invoice) {
          toast(data.error || "Could not create invoice.", "error");
          return;
        }
        const created = data.invoice;
        setHistory([created, ...getHistory().filter((x) => x.id !== created.id)]);
        updateKpis();
        renderHistoryList();
        toast(data.message || `Created ${created.invoice_no}`, "success");
        try {
          await renderPreview(created, true);
        } catch (previewErr) {
          toast("Invoice saved! Tap Preview below to view.", "info");
        }
        if (andMail) {
          await emailInvoiceWithOptionalPdf(created, mailBtn);
        }
      } catch {
        toast("Network error while saving invoice.", "error");
      } finally {
        if (genBtn) genBtn.disabled = false;
        if (mailBtn) {
          mailBtn.disabled = false;
          mailBtn.textContent = "Generate & Mail";
        }
      }
    }

    const form = document.getElementById("inv-create-form");
    if (form) {
      form.onsubmit = (e) => {
        e.preventDefault();
        createAndSaveInvoice(false);
      };
    }
    document.getElementById("inv-btn-gen-mail")?.addEventListener("click", () => createAndSaveInvoice(true));

    // Upload External Invoice (PDF / Image) -> Auto-Read & Direct Entry
    const upInput = document.getElementById("inv-upload-file");
    const upStatus = document.getElementById("inv-upload-status");
    const upVisual = document.getElementById("inv-upload-preview");
    const upSlab = document.getElementById("inv-up-slab");
    const upCustomWrap = document.getElementById("inv-up-custom-lbl-wrap");
    if (upSlab) {
      upSlab.onchange = () => {
        if (upCustomWrap) upCustomWrap.hidden = upSlab.value !== "custom";
        const ent = Math.max(1, parseInt(document.getElementById("inv-up-entries")?.value || "1", 10) || 1);
        const amtInp = document.getElementById("inv-up-amount");
        if (amtInp && upSlab.value !== "custom") {
          amtInp.value = String((upSlab.value === "couple" ? cfg.couplePrice : cfg.singlePrice) * ent);
        }
      };
    }

    if (upInput) {
      upInput.onchange = async () => {
        const file = upInput.files?.[0];
        if (!file) return;
        upStatus.textContent = "Uploading & scanning invoice…";

        const browserText = await extractBrowserFileTextAndVisual(file, upVisual, upStatus);
        const fd = new FormData();
        fd.append("_csrf", getCsrf());
        fd.append("invoice_file", file);
        if (browserText) fd.append("raw_text", browserText);

        try {
          const res = await fetch("/invoices/parse", {
            method: "POST",
            headers: { "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": getCsrf(), Accept: "application/json" },
            body: fd,
          });
          let data = await res.json().catch(() => ({}));
          if (!res.ok || !data.ok) {
            upStatus.textContent = data.error || "Could not parse uploaded file.";
            toast(upStatus.textContent, "error");
            return;
          }

          document.getElementById("inv-up-saved-file").value = data.saved_file || "";
          // For image uploads on cloud where server Tesseract is missing, run Tesseract.js in browser!
          if (!data.is_pdf && data.needs_browser_ocr && data.file_url) {
            upStatus.textContent = "Running browser OCR on invoice image…";
            try {
              const Tess = await ensureTesseract();
              const worker = await Tess.createWorker("eng");
              try {
                const ret = await worker.recognize(data.file_url);
                const imgText = ret?.data?.text || "";
                if (imgText.trim()) {
                  const reFd = new FormData();
                  reFd.append("_csrf", getCsrf());
                  reFd.append("saved_file", data.saved_file);
                  reFd.append("filename", file.name);
                  reFd.append("raw_text", imgText);
                  const reRes = await fetch("/invoices/parse", {
                    method: "POST",
                    headers: { "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": getCsrf(), Accept: "application/json" },
                    body: reFd,
                  });
                  const reData = await reRes.json().catch(() => ({}));
                  if (reRes.ok && reData.ok) data = reData;
                }
              } finally {
                await worker.terminate();
              }
            } catch {}
          }

          const ex = data.extracted || {};
          document.getElementById("inv-up-name").value = ex.delegate_name || "";
          document.getElementById("inv-up-no").value = ex.invoice_no || "";
          document.getElementById("inv-up-entries").value = String(ex.entry_count || 1);
          document.getElementById("inv-up-amount").value = String(ex.total_amount || cfg.singlePrice);
          document.getElementById("inv-up-status").value = ex.invoice_status === "Paid" ? "Paid" : "Pending";
          document.getElementById("inv-up-zone").value = "Zone 3";
          document.getElementById("inv-up-food").value = "Regular";
          if (ex.email) document.getElementById("inv-up-email").value = ex.email;
          if (ex.phone) document.getElementById("inv-up-phone").value = ex.phone;
          if (ex.utr_ref) document.getElementById("inv-up-utr").value = ex.utr_ref;
          if (upSlab) {
            upSlab.value = ex.slab_key === "couple" ? "couple" : ex.slab_key === "custom" ? "custom" : "single";
            if (upCustomWrap) upCustomWrap.hidden = upSlab.value !== "custom";
            if (upSlab.value === "custom") document.getElementById("inv-up-custom-label").value = ex.slab_label || "";
          }
          upStatus.textContent = `Extracted: ${ex.delegate_name || "Check Name"} · ${inr(ex.total_amount)} (${ex.invoice_status})`;
          toast("Invoice scanned! Review fields & click Import to add to Hub.", "success");
        } catch {
          upStatus.textContent = "Network error while reading invoice.";
        }
      };
    }

    const upForm = document.getElementById("inv-upload-form");
    if (upForm) {
      upForm.onsubmit = async (e) => {
        e.preventDefault();
        const name = (document.getElementById("inv-up-name")?.value || "").replace(/\s+/g, " ").trim();
        if (!name) {
          toast("Enter delegate name from the uploaded invoice.", "error");
          return;
        }
        const sk = document.getElementById("inv-up-slab")?.value || "single";
        const ent = Math.max(1, parseInt(document.getElementById("inv-up-entries")?.value || "1", 10) || 1);
        const totAmt = Math.max(1, parseInt(document.getElementById("inv-up-amount")?.value || String(cfg.singlePrice), 10) || cfg.singlePrice);
        const sLbl = sk === "couple"
          ? cfg.coupleLabel
          : sk === "custom"
            ? (document.getElementById("inv-up-custom-label")?.value || "").trim() || "Custom Pass"
            : cfg.singleLabel;

        const upStatus = document.getElementById("inv-up-status")?.value || "Pending";
        const upSyncMode = document.getElementById("inv-up-sync-mode")?.value || "after_paid";
        const upSyncFlag = upSyncMode === "immediate" || upStatus === "Paid";

        const btn = document.getElementById("inv-up-submit");
        if (btn) btn.disabled = true;
        try {
          const res = await fetch("/invoices", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-Requested-With": "XMLHttpRequest",
              "X-CSRF-Token": getCsrf(),
              Accept: "application/json",
            },
            body: JSON.stringify({
              delegate_name: name,
              invoice_no: (document.getElementById("inv-up-no")?.value || "").trim(),
              slab_key: sk,
              slab_label: sLbl,
              entry_count: ent,
              unit_price: Math.round(totAmt / ent),
              total_amount: totAmt,
              invoice_status: upStatus,
              zone: document.getElementById("inv-up-zone")?.value || "Zone 3",
              food: document.getElementById("inv-up-food")?.value || "Regular",
              partner_food: sk === "couple" ? (document.getElementById("inv-up-partner-food")?.value || "") : "",
              email: (document.getElementById("inv-up-email")?.value || "").trim(),
              phone: (document.getElementById("inv-up-phone")?.value || "").trim(),
              utr_ref: (document.getElementById("inv-up-utr")?.value || "").trim(),
              invoice_file: (document.getElementById("inv-up-saved-file")?.value || "").trim(),
              sync_to_hub: upSyncFlag,
            }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || !data.ok || !data.invoice) {
            toast(data.error || "Could not import invoice entry.", "error");
            return;
          }
          setHistory([data.invoice, ...getHistory().filter((x) => x.id !== data.invoice.id)]);
          updateKpis();
          renderHistoryList();
          upForm.reset();
          document.getElementById("inv-up-zone").value = "Zone 3";
          document.getElementById("inv-up-food").value = "Regular";
          document.getElementById("inv-upload-file").value = "";
          upStatus.textContent = "Imported into Hub! Upload another invoice anytime.";
          upVisual.innerHTML = '<span class="sub-text">Uploaded invoice preview cleared — ready for next file.</span>';
          toast(data.message || "Added uploaded invoice into UDAAN HUB!", "success");
        } finally {
          if (btn) btn.disabled = false;
        }
      };
    }

    document.getElementById("inv-act-dl")?.addEventListener("click", async (e) => {
      if (!currentInv) return;
      const btn = e.currentTarget;
      const origHtml = btn.innerHTML;
      btn.disabled = true;
      btn.textContent = "Building PDF…";
      try {
        await downloadPdfWithVectorFallback(currentInv);
      } catch (err) {
        toast(err?.message || "Could not generate PDF.", "error");
      } finally {
        btn.disabled = false;
        btn.innerHTML = origHtml;
      }
    });

    document.getElementById("inv-act-wa")?.addEventListener("click", (e) => {
      if (currentInv) shareInvoiceWhatsApp(currentInv, e.currentTarget);
    });

    document.getElementById("inv-act-mail")?.addEventListener("click", (e) => {
      if (currentInv) emailInvoiceWithOptionalPdf(currentInv, e.currentTarget);
    });

    document.getElementById("inv-act-print")?.addEventListener("click", () => {
      if (!currentInv) return;
      const stageHtml = document.getElementById("inv-stage")?.innerHTML || "";
      const win = window.open("", "_blank");
      if (!win) {
        window.print();
        return;
      }
      const cssHref = document.querySelector('link[href*="/static/css/app.css"]')?.getAttribute("href") || "/static/css/app.css?v=31";
      win.document.write(`<!doctype html><html><head><meta charset="utf-8"><title>${esc(currentInv.invoice_no)}</title><link rel="stylesheet" href="${esc(cssHref)}"><style>@page{size:A4;margin:0}body{margin:0;background:#fff;display:flex;justify-content:center}.inv-paper{box-shadow:none!important}</style></head><body>${stageHtml}<script>setTimeout(()=>{window.print();},450);<\/script></body></html>`);
      win.document.close();
    });

    function updateBatchStatsUi(bs) {
      if (!bs) return;
      const tot = Number(bs.missing_total || 0);
      const paid = Number(bs.missing_paid_count || 0);
      const pend = Number(bs.missing_pending_count || 0);
      const unsent = Number(bs.unsent_email_count || 0);
      const badge = document.getElementById("inv-missing-badge");
      if (badge) {
        badge.textContent = `${tot} need invoice (${paid} Paid · ${pend} Pending)`;
        badge.className = `pill ${tot ? "warning" : "paid"} tnum`;
      }
      const cAll = document.getElementById("inv-miss-all-cnt");
      const cPaid = document.getElementById("inv-miss-paid-cnt");
      const cPend = document.getElementById("inv-miss-pend-cnt");
      const cMail = document.getElementById("inv-unsent-mail-cnt");
      if (cAll) cAll.textContent = String(tot);
      if (cPaid) cPaid.textContent = String(paid);
      if (cPend) cPend.textContent = String(pend);
      if (cMail) cMail.textContent = String(unsent);
      root.querySelectorAll("[data-inv-create-missing]").forEach((b) => {
        const sc = b.dataset.invCreateMissing;
        b.disabled = sc === "Paid" ? paid <= 0 : sc === "Pending" ? pend <= 0 : tot <= 0;
      });
    }

    root.querySelectorAll("[data-inv-create-missing]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const scope = btn.dataset.invCreateMissing || "all";
        const origHtml = btn.innerHTML;
        btn.disabled = true;
        btn.textContent = "Creating…";
        try {
          const res = await fetch("/invoices/create-missing", {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-Requested-With": "XMLHttpRequest",
              "X-CSRF-Token": getCsrf(),
              Accept: "application/json",
            },
            body: JSON.stringify({ scope }),
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || !data.ok) {
            toast(data.error || "Could not batch create invoices.", "error");
            return;
          }
          if (Array.isArray(data.invoices) && data.invoices.length) {
            const added = data.invoices.slice().reverse();
            setHistory([...added, ...getHistory()]);
            updateKpis();
            renderHistoryList();
            renderPreview(data.invoices[0], false).catch(() => {});
          }
          if (data.batch_stats) updateBatchStatsUi(data.batch_stats);
          toast(data.message || "Batch invoice creation complete!", "success");
        } catch {
          toast("Network error while creating missing invoices.", "error");
        } finally {
          btn.innerHTML = origHtml;
          const cntMap = {
            all: Number(document.getElementById("inv-miss-all-cnt")?.textContent || 0),
            Paid: Number(document.getElementById("inv-miss-paid-cnt")?.textContent || 0),
            Pending: Number(document.getElementById("inv-miss-pend-cnt")?.textContent || 0),
          };
          btn.disabled = (cntMap[scope] || 0) <= 0;
        }
      });
    });

    function switchModeTab(target) {
      root.querySelectorAll("[data-inv-tab]").forEach((b) => b.setAttribute("aria-selected", b.dataset.invTab === target ? "true" : "false"));
      root.querySelectorAll("[data-inv-panel]").forEach((pnl) => {
        pnl.hidden = pnl.dataset.invPanel !== target;
      });
      fitPreviewStage();
    }

    document.getElementById("inv-quick-test-mail-btn")?.addEventListener("click", () => {
      switchModeTab("settings");
      const inp = document.getElementById("inv-test-email-to");
      if (inp) {
        inp.focus();
        inp.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    });

    document.getElementById("inv-btn-test-email")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const inp = document.getElementById("inv-test-email-to");
      const resBox = document.getElementById("inv-test-mail-result");
      const toEmail = cleanContactStr(inp?.value || "");
      const origHtml = btn.innerHTML;
      btn.disabled = true;
      btn.textContent = "Sending Test…";
      if (resBox) {
        resBox.hidden = true;
        resBox.className = "inv-test-mail-result";
        resBox.textContent = "";
      }
      try {
        const res = await fetch("/invoices/test-email", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": getCsrf(),
            Accept: "application/json",
          },
          body: JSON.stringify({ to_email: toEmail }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          const msg = data.error || "Test email failed.";
          if (resBox) {
            resBox.className = "inv-test-mail-result is-err";
            resBox.textContent = msg;
            resBox.hidden = false;
          }
          toast(msg, "error");
          return;
        }
        const okMsg = data.message || `Test email sent to ${data.emailed_to}!`;
        if (resBox) {
          resBox.className = "inv-test-mail-result is-ok";
          resBox.textContent = okMsg;
          resBox.hidden = false;
        }
        toast(okMsg, "success");
      } catch {
        const netMsg = "Network error while sending test email.";
        if (resBox) {
          resBox.className = "inv-test-mail-result is-err";
          resBox.textContent = netMsg;
          resBox.hidden = false;
        }
        toast(netMsg, "error");
      } finally {
        btn.disabled = false;
        btn.innerHTML = origHtml;
      }
    });

    async function runSequentialBulkMail(btn) {
      if (!btn) return;
      const eligible = getHistory().filter(
        (x) => !(x.emailed_at || x.emailed_at_ist || "").trim() && cleanContactStr(x.email).includes("@")
      );
      if (!eligible.length) {
        const noEmailCount = getHistory().filter((x) => !cleanContactStr(x.email).includes("@")).length;
        toast(
          noEmailCount
            ? `No unsent invoices with an email address (${noEmailCount} need an email added via Edit).`
            : "All invoices with an email address have already been mailed!",
          "info"
        );
        return;
      }
      const origHtml = btn.innerHTML;
      btn.disabled = true;
      let sent = 0;
      let failed = 0;
      let stopReason = "";
      try {
        for (let i = 0; i < eligible.length; i++) {
          const inv = eligible[i];
          btn.textContent = `Mailing ${i + 1}/${eligible.length}…`;
          const out = await emailInvoiceWithOptionalPdf(inv, btn, {
            silent: true,
            skipPrompt: true,
            keepButtonText: true,
            deferRender: true,
          });
          if (out.ok) {
            sent += 1;
          } else {
            failed += 1;
            if (!stopReason) stopReason = out.error || "Send error";
            if (out.isConfigErr) break;
          }
        }
        updateKpis();
        renderHistoryList();
        if (stopReason && sent === 0) {
          toast(`Mailing stopped: ${stopReason}`, "error");
        } else if (failed > 0) {
          toast(`Mailed ${sent} invoice(s), ${failed} failed (${stopReason})`, "error");
        } else {
          toast(`Mailed all ${sent} unsent invoice(s) with PDF attached!`, "success");
        }
      } finally {
        btn.disabled = false;
        btn.innerHTML = origHtml;
        updateKpis();
      }
    }

    document.getElementById("inv-bulk-mail-all")?.addEventListener("click", (e) => {
      runSequentialBulkMail(e.currentTarget);
    });

    document.getElementById("inv-copy-pending")?.addEventListener("click", async () => {
      const pend = getHistory().filter((x) => x.invoice_status !== "Paid");
      if (!pend.length) {
        toast("Zero pending bills left!", "info");
        return;
      }
      const tot = pend.reduce((acc, x) => acc + Number(x.total_amount || 0), 0);
      const lines = [
        `*UDAAN : HIGH FIVE — Pending Invoice Bills (${pend.length} · ${inr(tot)})*`,
        ...pend.slice(0, 30).map((x, idx) => `${idx + 1}. ${x.delegate_name} · ${x.invoice_no} · ${inr(x.total_amount)}`),
      ];
      try {
        await navigator.clipboard.writeText(lines.join("\n"));
        toast(`Copied ${pend.length} Pending bill(s) summary!`, "success");
      } catch {
        toast("Could not copy automatically.", "error");
      }
    });

    document.getElementById("inv-edit-close")?.addEventListener("click", () => {
      const m = document.getElementById("inv-edit-modal");
      if (m) m.hidden = true;
    });
    document.getElementById("inv-edit-modal")?.addEventListener("click", (e) => {
      if (e.target && e.target.id === "inv-edit-modal") e.target.hidden = true;
    });
    document.getElementById("inv-edit-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const iid = parseInt(document.getElementById("inv-edit-id")?.value || "0", 10);
      if (!iid) return;
      const saveBtn = document.getElementById("inv-edit-save");
      if (saveBtn) saveBtn.disabled = true;
      try {
        const res = await fetch(`/invoices/${iid}/update`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": getCsrf(),
            Accept: "application/json",
          },
          body: JSON.stringify({
            delegate_name: document.getElementById("inv-edit-name")?.value || "",
            total_amount: document.getElementById("inv-edit-amount")?.value || "",
            zone: document.getElementById("inv-edit-zone")?.value || "Zone 3",
            food: document.getElementById("inv-edit-food")?.value || "Regular",
            partner_food: document.getElementById("inv-edit-pfood")?.value || "",
            utr_ref: document.getElementById("inv-edit-utr")?.value || "",
            email: document.getElementById("inv-edit-email")?.value || "",
            phone: document.getElementById("inv-edit-phone")?.value || "",
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok || !data.invoice) {
          toast(data.error || "Could not update invoice.", "error");
          return;
        }
        setHistory(getHistory().map((x) => (Number(x.id) === iid ? data.invoice : x)));
        updateKpis();
        renderHistoryList();
        if (currentInv && Number(currentInv.id) === iid) renderPreview(data.invoice, false);
        const modal = document.getElementById("inv-edit-modal");
        if (modal) modal.hidden = true;
        toast(data.message || "Updated invoice.", "success");
      } finally {
        if (saveBtn) saveBtn.disabled = false;
      }
    });

    document.getElementById("inv-act-zoom")?.addEventListener("click", () => {
      previewZoom100 = !previewZoom100;
      fitPreviewStage();
    });

    document.getElementById("inv-empty-preview-latest")?.addEventListener("click", () => {
      const latest = getHistory()[0];
      if (latest) renderPreview(latest, true).catch(() => {});
    });

    document.getElementById("inv-act-close")?.addEventListener("click", () => {
      const card = document.getElementById("inv-preview-card");
      const emptyEl = document.getElementById("inv-preview-empty");
      if (card) card.hidden = true;
      if (emptyEl) emptyEl.hidden = false;
      sessionStorage.setItem("udaan-selected-invoice", "__closed__");
      currentInv = null;
    });

    document.getElementById("inv-hist-search")?.addEventListener("input", renderHistoryList);
    document.querySelectorAll("#inv-hist-chips button[data-inv-filter]").forEach((btn) => {
      btn.onclick = () => {
        document.querySelectorAll("#inv-hist-chips button[data-inv-filter]").forEach((b) => {
          b.setAttribute("aria-pressed", b === btn ? "true" : "false");
        });
        renderHistoryList();
      };
    });

    const histList = document.getElementById("inv-hist-list");
    if (histList) {
      histList.onclick = async (e) => {
        const btn = e.target.closest("button[data-inv-act]");
        if (!btn) return;
        const rowEl = btn.closest("[data-inv-id]");
        const iid = parseInt(rowEl?.dataset.invId || "0", 10);
        const inv = getHistory().find((x) => Number(x.id) === iid);
        if (!inv) return;

        const act = btn.dataset.invAct;
        if (act === "open") {
          await renderPreview(inv, true);
        } else if (act === "edit") {
          document.getElementById("inv-edit-id").value = String(inv.id);
          document.getElementById("inv-edit-name").value = inv.delegate_name || "";
          document.getElementById("inv-edit-amount").value = String(inv.total_amount || 0);
          document.getElementById("inv-edit-zone").value = inv.zone || "Zone 3";
          document.getElementById("inv-edit-food").value = inv.food || "Regular";
          document.getElementById("inv-edit-pfood").value = inv.partner_food || "";
          document.getElementById("inv-edit-utr").value = inv.utr_ref || "";
          document.getElementById("inv-edit-email").value = cleanContactStr(inv.email);
          document.getElementById("inv-edit-phone").value = cleanContactStr(inv.phone);
          const modal = document.getElementById("inv-edit-modal");
          if (modal) modal.hidden = false;
        } else if (act === "dl") {
          btn.disabled = true;
          try {
            await downloadPdfWithVectorFallback(inv);
          } catch (err) {
            toast(err?.message || "Could not build PDF.", "error");
          } finally {
            btn.disabled = false;
          }
        } else if (act === "wa") {
          await shareInvoiceWhatsApp(inv, btn);
        } else if (act === "mail") {
          await emailInvoiceWithOptionalPdf(inv, btn);
        } else if (act === "approve" || act === "toggle") {
          const nextStatus = act === "approve" ? "Paid" : (inv.invoice_status === "Paid" ? "Pending" : "Paid");
          btn.disabled = true;
          try {
            const res = await fetch(`/invoices/${inv.id}/status`, {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": getCsrf(),
                Accept: "application/json",
              },
              body: JSON.stringify({ status: nextStatus }),
            });
            const data = await res.json().catch(() => ({}));
            if (res.ok && data.ok) {
              inv.invoice_status = data.invoice_status;
              if (data.registration_id) inv.registration_id = data.registration_id;
              updateKpis();
              renderHistoryList();
              if (currentInv && currentInv.id === inv.id) renderPreview(inv, false);
              toast(data.message || `Updated to ${nextStatus}`, "success");
            } else {
              toast(data.error || "Could not update status.", "error");
            }
          } finally {
            btn.disabled = false;
          }
        } else if (act === "del") {
          if (!window.confirm(`Permanently delete invoice ${inv.invoice_no} (${inv.delegate_name})? Any direct Hub entry created by this invoice will also be removed.`)) return;
          btn.disabled = true;
          try {
            const res = await fetch(`/invoices/${inv.id}/delete`, {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": getCsrf(),
                Accept: "application/json",
              },
              body: JSON.stringify({ remove_entry: "1" }),
            });
            const data = await res.json().catch(() => ({}));
            if (res.ok && data.ok) {
              setHistory(getHistory().filter((x) => Number(x.id) !== iid));
              if (currentInv && currentInv.id === iid) {
                currentInv = null;
                document.getElementById("inv-preview-card").hidden = true;
                const emptyEl = document.getElementById("inv-preview-empty");
                if (emptyEl) emptyEl.hidden = false;
              }
              updateKpis();
              renderHistoryList();
              toast(data.message || "Invoice deleted.", "success");
            } else {
              toast(data.error || "Could not delete invoice.", "error");
            }
          } finally {
            btn.disabled = false;
          }
        }
      };
    }

    const pvb = document.getElementById("inv-pvb");
    if (pvb && "ResizeObserver" in window) {
      if (resizeObs) resizeObs.disconnect();
      resizeObs = new ResizeObserver(fitPreviewStage);
      resizeObs.observe(pvb);
    }
    if (!window.__udaanInvResizeBound) {
      window.__udaanInvResizeBound = true;
      window.addEventListener("resize", fitPreviewStage);
    }

    syncFormCalc();
    renderHistoryList();

    const histListAll = getHistory();
    const savedId = sessionStorage.getItem("udaan-selected-invoice");
    if (histListAll.length && (window.innerWidth > 900 || (savedId && savedId !== "__closed__"))) {
      const match = (savedId && histListAll.find((x) => String(x.id) === savedId || x.invoice_no === savedId)) || histListAll[0];
      if (match) renderPreview(match, false).catch(() => {});
    }
  }

  window.__udaanInitInvoicesPage = initInvoicesPage;
  document.addEventListener("DOMContentLoaded", initInvoicesPage);
})();
