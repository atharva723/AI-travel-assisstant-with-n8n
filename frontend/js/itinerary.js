/**
 * itinerary.js — Snami Travel journey builder
 * Phase 1: elegant fullscreen form
 * Phase 2: destination video bg + premium itinerary overlay
 */

(function () {
  "use strict";

  // ── Video map — add your own mp4 files to frontend/videos/ ──────────────────
  // Fallback videos from Coverr (free, no key needed)
  const VIDEO_MAP = {
    bangkok:    "videos/bangkok.mp4",
    tokyo:      "videos/tokyo.mp4",
    paris:      "https://cdn.coverr.co/videos/coverr-outdoor-dining-in-paris-1635/1080p.mp4",
    london:     "videos/london.mp4",
    "new york": "videos/new_york.mp4",
    nyc:        "videos/new_york.mp4",
    rome:       "videos/rome.mp4",
    barcelona:  "videos/barcelona.mp4",
    dubai:      "videos/dubai.mp4",
    singapore:  "videos/singapore.mp4",
    sydney:     "videos/sydney.mp4",
    // Default fallback — Paris from Coverr (already used in index.html)
    _default:   "https://cdn.coverr.co/videos/coverr-outdoor-dining-in-paris-1635/1080p.mp4",
  };

  // ── State ────────────────────────────────────────────────────────────────────
  let selectedPace    = "moderate";
  let selectedStyles  = ["food"];
  let selectedDietary = [];
  let cancelGenerate  = null;
  let currentItin     = null;

  // ── DOM refs ─────────────────────────────────────────────────────────────────
  const formPhase   = document.getElementById("form-phase");
  const resultPhase = document.getElementById("result-phase");
  const bgVideo     = document.getElementById("bg-video");
  const appHeader   = document.getElementById("app-header");

  const destInput   = document.getElementById("destination");
  const startInput  = document.getElementById("start-date");
  const endInput    = document.getElementById("end-date");
  const travelersEl = document.getElementById("travelers");
  const budgetSlider= document.getElementById("budget");
  const budgetDisp  = document.getElementById("budget-display");
  const btnGen      = document.getElementById("btn-gen");
  const btnLabel    = document.getElementById("btn-label");

  const agentSection= document.getElementById("agent-section");
  const agentEntries= document.getElementById("agent-entries");
  const agentPulse  = document.getElementById("agent-pulse");

  const resultDest  = document.getElementById("result-dest");
  const resultDates = document.getElementById("result-dates");
  const resultStats = document.getElementById("result-stats");
  const scrollCue   = document.getElementById("scroll-cue");

  const featuresGrid = document.getElementById("features-grid");
  const costBar      = document.getElementById("cost-bar");
  const costBarInner = document.getElementById("cost-bar-inner");
  const violationsNote = document.getElementById("violations-note");
  const violationsInner= document.getElementById("violations-inner");
  const itinSection  = document.getElementById("itin-section");
  const itinDayCount = document.getElementById("itin-day-count");
  const dayCards     = document.getElementById("day-cards");
  const resultFooter = document.getElementById("result-footer");

  const btnReplan    = document.getElementById("btn-replan");
  const btnExport    = document.getElementById("btn-export");
  const toast        = document.getElementById("toast");

  // ── Init ─────────────────────────────────────────────────────────────────────
  function init() {
    // Default dates
    const d = new Date();
    d.setDate(d.getDate() + 30);
    startInput.value = d.toISOString().slice(0, 10);
    d.setDate(d.getDate() + 7);
    endInput.value = d.toISOString().slice(0, 10);

    // Budget
    budgetSlider.addEventListener("input", () => {
      budgetDisp.textContent = "$" + parseInt(budgetSlider.value).toLocaleString();
    });

    // Pill groups
    initPills("pace-group", true, (v) => { selectedPace = v; });
    initPills("style-group", false, (v) => toggle(selectedStyles, v));
    initPills("dietary-group", false, (v) => toggle(selectedDietary, v));

    // Generate
    btnGen.addEventListener("click", generate);
    destInput.addEventListener("keydown", (e) => { if (e.key === "Enter") generate(); });

    // Footer buttons
    btnReplan.addEventListener("click", resetToForm);
    btnExport.addEventListener("click", () => {
      if (currentItin) { API.exportItinerary(currentItin); showToast("Downloading…"); }
    });

    // Header opacity on result scroll
    resultPhase.addEventListener("scroll", () => {
      appHeader.classList.toggle("scrolled", resultPhase.scrollTop > 60);
    });

    // Pre-fill from session profile
    loadProfile();
  }

  function initPills(groupId, single, onChange) {
    const group = document.getElementById(groupId);
    if (!group) return;
    group.addEventListener("click", (e) => {
      const pill = e.target.closest(".pill");
      if (!pill) return;
      if (single) {
        group.querySelectorAll(".pill").forEach((p) => p.classList.remove("on"));
        pill.classList.add("on");
      } else {
        pill.classList.toggle("on");
      }
      onChange(pill.dataset.v, pill);
    });
  }

  function toggle(arr, v) {
    const i = arr.indexOf(v);
    if (i === -1) arr.push(v);
    else arr.splice(i, 1);
  }

  async function loadProfile() {
    const data = await API.getProfile();
    if (!data?.entities) return;
    const e = data.entities;
    if (e.budget_usd) {
      budgetSlider.value = Math.min(e.budget_usd, 20000);
      budgetDisp.textContent = "$" + parseInt(budgetSlider.value).toLocaleString();
    }
    if (e.pace) {
      document.querySelectorAll("#pace-group .pill").forEach((p) =>
        p.classList.toggle("on", p.dataset.v === e.pace)
      );
      selectedPace = e.pace;
    }
    if (e.dietary_restrictions?.length) {
      selectedDietary = [...e.dietary_restrictions];
      document.querySelectorAll("#dietary-group .pill").forEach((p) => {
        if (selectedDietary.includes(p.dataset.v)) p.classList.add("on");
      });
    }
    if (e.travel_style?.length) {
      selectedStyles = [...e.travel_style];
      document.querySelectorAll("#style-group .pill").forEach((p) => {
        if (selectedStyles.includes(p.dataset.v)) p.classList.add("on");
      });
    }
  }

  // ── Generate ──────────────────────────────────────────────────────────────────
  function generate() {
    const dest = destInput.value.trim();
    if (!dest) { destInput.focus(); showToast("Enter a destination first"); return; }
    if (!startInput.value || !endInput.value) { showToast("Select travel dates"); return; }
    if (new Date(endInput.value) <= new Date(startInput.value)) { showToast("Return must be after departure"); return; }

    // Lock form
    btnGen.disabled = true;
    btnGen.classList.add("loading");
    btnLabel.textContent = "Planning…";

    // Transition to result phase
    transitionToResult(dest);

    // Start pipeline
    const numTrav = parseInt(travelersEl.value, 10);
    const request = {
      destination:   dest,
      start_date:    startInput.value,
      end_date:      endInput.value,
      num_travelers: numTrav,
      preferences: {
        budget_usd:              parseInt(budgetSlider.value, 10),
        pace:                    selectedPace,
        travel_style:            [...selectedStyles],
        dietary_restrictions:    [...selectedDietary],
        preferred_accommodation: resolveAccom(parseInt(budgetSlider.value, 10), daysFromDates()),
        companion_type:          numTrav === 1 ? "solo" : numTrav === 2 ? "couple" : "group",
      },
    };

    cancelGenerate = API.streamItinerary(request, {
      onAgentLog(text)    { appendLog(text); },
      onResult(data)      { renderResult(data); },
      onClarification(q)  { showClarification(q); },
      onDone()            { finishLoading(); },
      onError(err)        {
        appendLog(`Error: ${err.message}`);
        showToast("Generation failed — check backend");
        finishLoading();
      },
    });
  }

  function daysFromDates() {
    const diff = new Date(endInput.value) - new Date(startInput.value);
    return Math.max(1, Math.round(diff / 86400000));
  }

  function resolveAccom(budget, days) {
    const daily = budget / days;
    if (daily < 80) return "budget";
    if (daily < 250) return "mid";
    return "luxury";
  }

  // ── Phase transition ──────────────────────────────────────────────────────────
  function transitionToResult(dest) {
    // Set video
    const key = dest.toLowerCase().trim();
    const src = VIDEO_MAP[key] || VIDEO_MAP._default;
    bgVideo.src = src;
    bgVideo.load();
    bgVideo.play().catch(() => {});

    // Show destination hero immediately
    resultDest.innerHTML = dest.split(" ").map((w, i) =>
      i % 2 === 0 ? w : `<em>${w}</em>`
    ).join(" ");

    const s = new Date(startInput.value);
    const e = new Date(endInput.value);
    const days = daysFromDates();
    resultDates.textContent = `${fmtDate(s)} — ${fmtDate(e)} · ${days} Days`;

    // Show agent log area
    agentSection.style.display = "block";

    // Activate result phase
    resultPhase.classList.add("active");

    // Slide form out
    formPhase.classList.add("exit");
    setTimeout(() => { formPhase.style.display = "none"; }, 800);
  }

  function resetToForm() {
    if (cancelGenerate) { cancelGenerate(); cancelGenerate = null; }
    resultPhase.classList.remove("active");
    formPhase.style.display = "flex";
    setTimeout(() => formPhase.classList.remove("exit"), 50);
    bgVideo.pause(); bgVideo.src = "";

    // Reset result areas
    agentSection.style.display = "none";
    agentEntries.innerHTML = "";
    featuresGrid.style.display = "none";
    featuresGrid.innerHTML = "";
    costBar.style.display = "none";
    violationsNote.style.display = "none";
    itinSection.style.display = "none";
    dayCards.innerHTML = "";
    resultFooter.style.display = "none";
    resultStats.innerHTML = "";
    appHeader.classList.remove("scrolled");

    finishLoading();
  }

  function finishLoading() {
    btnGen.disabled = false;
    btnGen.classList.remove("loading");
    btnLabel.textContent = "Generate Itinerary";
    // Stop pulse
    if (agentPulse) agentPulse.style.animation = "none";
  }

  // ── Agent log ─────────────────────────────────────────────────────────────────
  function appendLog(text) {
    const prev = agentEntries.querySelector(".current");
    if (prev) prev.classList.remove("current");

    const el = document.createElement("div");
    el.className = "agent-log-entry current";
    el.textContent = text;
    agentEntries.appendChild(el);
    agentEntries.scrollTop = agentEntries.scrollHeight;
  }

  // ── Render result ─────────────────────────────────────────────────────────────
  function renderResult(data) {
    agentSection.style.display = "none";
    const days       = data.days || [];
    const total      = data.total_cost_usd || 0;
    const breakdown  = data.cost_breakdown  || {};
    const violations = data.violations      || [];
    currentItin      = data.itinerary_id;

    // Stats row
    const budget = parseInt(budgetSlider.value, 10);
    resultStats.innerHTML = `
      <div class="stat-cell"><span class="stat-label">Days</span><span class="stat-value">${days.length}</span></div>
      <div class="stat-cell"><span class="stat-label">Est. Cost</span><span class="stat-value">${fmt(total)}</span></div>
      <div class="stat-cell"><span class="stat-label">Per Day</span><span class="stat-value">${fmt(total / Math.max(days.length,1))}</span></div>
      <div class="stat-cell"><span class="stat-label">Budget</span><span class="stat-value">${fmt(budget)}</span></div>`;

    // Features grid — extract highlights from first 2 days
    buildFeaturesGrid(days, selectedStyles, selectedDietary, selectedPace);

    // Cost breakdown
    costBarInner.innerHTML = `
      <div class="cost-cell-v"><div class="ccv-label">Total Estimated</div><div class="ccv-val accent">${fmt(total)}</div></div>
      <div class="cost-cell-v"><div class="ccv-label">Accommodation</div><div class="ccv-val">${fmt(breakdown.accommodation || 0)}</div></div>
      <div class="cost-cell-v"><div class="ccv-label">Food & Dining</div><div class="ccv-val">${fmt(breakdown.food || 0)}</div></div>
      <div class="cost-cell-v"><div class="ccv-label">Activities</div><div class="ccv-val">${fmt(breakdown.activities || 0)}</div></div>`;
    costBar.style.display = "block";

    // Violations
    if (violations.length) {
      violationsInner.innerHTML = `<strong>Note:</strong> ` + violations.slice(0, 2).join("<br>• ");
      violationsNote.style.display = "block";
    }

    // Day cards
    itinDayCount.textContent = `${days.length} Days`;
    days.forEach((day, i) => {
      const card = buildDayCard(day, i);
      dayCards.appendChild(card);
      card.style.animationDelay = `${i * 0.06}s`;
    });
    // Open first day
    if (dayCards.firstChild) dayCards.firstChild.classList.add("open");

    itinSection.style.display = "block";
    resultFooter.style.display = "flex";

    // Scroll cue auto-hide after 4s
    setTimeout(() => {
      if (scrollCue) scrollCue.style.opacity = "0";
    }, 4000);

    // Scroll gently to features
    setTimeout(() => {
      featuresGrid.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 600);
  }

  function buildFeaturesGrid(days, styles, dietary, pace) {
    const features = [
      { title: "Personalised Itinerary", sub: `${days.length}-day bespoke plan` },
      { title: "Curated Dining",         sub: dietary.length ? `${dietary.join(", ")} friendly` : "Local & authentic cuisine" },
      { title: "Handpicked Activities",  sub: styles.length ? styles.join(", ") : "Culture, food & exploration" },
      { title: "Daily Weather Brief",    sub: "Adapted to local forecast" },
      { title: "Accommodation",          sub: `\${resolveAccom(parseInt(budgetSlider.value),daysFromDates())} tier, curated picks` },
      { title: "Paced for You",          sub: `\${pace.charAt(0).toUpperCase()+pace.slice(1)} — \${pace === "relaxed" ? "2-3" : pace === "moderate" ? "4-5" : "6+"} activities/day` },
    ];

    featuresGrid.innerHTML = features.map(f => `
      <div class="feature-cell">
        <div class="feature-check">
          <svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="2 6 5 9 10 3"/>
          </svg>
        </div>
        <div class="feature-body">
          <div class="feature-title">${f.title}</div>
          <div class="feature-sub">${f.sub}</div>
        </div>
      </div>`).join("");
    featuresGrid.style.display = "grid";
  }

  function showClarification(question) {
    agentSection.style.display = "none";
    const el = document.createElement("div");
    el.style.cssText = "max-width:860px;margin:0 auto 2rem;padding:0 clamp(1.25rem,6vw,5rem);width:100%;";
    el.innerHTML = `<div style="padding:1.5rem 1.75rem;background:rgba(5,5,5,0.5);backdrop-filter:blur(14px);border:1px solid rgba(191,167,122,0.2);">
      <div style="font-family:var(--font-sans);font-size:0.5rem;letter-spacing:0.3em;text-transform:uppercase;color:var(--color-sand);margin-bottom:0.75rem;">Clarification Needed</div>
      <div style="font-family:var(--font-sans);font-size:0.9375rem;font-weight:300;line-height:1.7;color:rgba(247,244,239,0.7);">${question.replace(/\n/g,"<br>")}</div>
    </div>`;
    document.querySelector(".result-content").insertBefore(
      el, document.getElementById("itin-section")
    );
  }

  // ── Day card builder ──────────────────────────────────────────────────────────
  function buildDayCard(day, index) {
    const card = document.createElement("div");
    card.className = "day-card";

    const activities = day.activities || [];
    const meals      = day.meals      || [];
    const allItems   = [...activities, ...meals].sort((a, b) =>
      (a.time || "00:00").localeCompare(b.time || "00:00")
    );

    const accomHtml = day.accommodation ? `
      <div class="accom-strip">
        <div>
          <div class="accom-label">Accommodation</div>
          <div class="accom-name">${day.accommodation.name || "Hotel"}${day.accommodation.area ? ` · ${day.accommodation.area}` : ""}</div>
        </div>
        <div class="accom-rate">${fmt(day.accommodation.cost_per_night_usd || 0)}<span style="font-family:var(--font-sans);font-size:0.55rem;opacity:0.5;">/night</span></div>
      </div>` : "";

    card.innerHTML = `
      <div class="day-card-content">
        <div class="day-header">
          <div class="day-meta">
            <div class="day-num">Day ${day.day_number} · ${fmtDate(new Date(day.date + "T00:00:00"))}</div>
            <div class="day-theme">${day.theme || "Exploration"}</div>
          </div>
          <div class="day-right">
            <span class="day-weather">${day.weather_emoji || "⛅"} ${(day.weather_summary||"").replace(/^[^ ]+ /,"")}</span>
            <span class="day-cost">${fmt(day.estimated_cost_usd || 0)}</span>
            <svg class="day-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>
          </div>
        </div>
        <div class="day-body">
          <div class="timeline" id="tl-${index}"></div>
          ${accomHtml}
        </div>
      </div>`;

    // Toggle
    card.querySelector(".day-header").addEventListener("click", () => {
      card.classList.toggle("open");
    });

    card.appendChild(document.createElement("div")); // spacer for animation

    // Build timeline rows after insert
    setTimeout(() => {
      const tl = card.querySelector(`#tl-${index}`);
      if (!tl) return;
      allItems.forEach((item, j) => {
        const isMeal = item.category === "food";
        const isFree = !item.cost_usd || item.cost_usd === 0;
        const isLast = j === allItems.length - 1;
        const row = document.createElement("div");
        row.className = "t-row";
        row.innerHTML = `
          <span class="t-time">${item.time || ""}</span>
          <div class="t-dot-col">
            <div class="t-dot ${isMeal ? "food" : ""}"></div>
            ${!isLast ? '<div class="t-line"></div>' : ""}
          </div>
          <div class="t-body">
            <div class="t-title">${item.title || ""}</div>
            ${item.description ? `<div class="t-desc">${item.description}</div>` : ""}
            ${item.location ? `<div class="t-loc">
              <svg width="9" height="9" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>
              ${item.location}${item.area ? ` · ${item.area}` : ""}
            </div>` : ""}
          </div>
          <span class="t-cost ${isFree ? "free" : ""}">${isFree ? "Free" : fmt(item.cost_usd)}</span>`;
        tl.appendChild(row);
      });
    }, 0);

    return card;
  }

  // ── Helpers ───────────────────────────────────────────────────────────────────
  function fmt(n) {
    if (!n && n !== 0) return "—";
    return "$" + Math.round(n).toLocaleString();
  }

  function fmtDate(d) {
    if (!(d instanceof Date) || isNaN(d)) return "";
    return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
  }

  function showToast(msg) {
    toast.textContent = msg;
    toast.classList.add("show");
    setTimeout(() => toast.classList.remove("show"), 3000);
  }

  // ── Boot ──────────────────────────────────────────────────────────────────────
  init();
})();