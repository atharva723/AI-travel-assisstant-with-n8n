/**
 * chat.js — Snami Travel concierge chat
 * Handles: message rendering, SSE streaming, profile display,
 *          markdown-to-HTML, auto-scroll, input auto-resize.
 */

(function () {
  "use strict";

  // ── DOM refs ────────────────────────────────────────────────
  const thread      = document.getElementById("thread");
  const input       = document.getElementById("chat-input");
  const sendBtn     = document.getElementById("chat-send");
  const clearBtn    = document.getElementById("btn-clear");
  const intro       = document.getElementById("chat-intro");
  const starters    = document.getElementById("starters");
  const sessionLabel = document.getElementById("session-label");
  const profileChip  = document.getElementById("profile-chip");
  const profileText  = document.getElementById("profile-chip-text");
  const toast        = document.getElementById("toast");

  // ── State ────────────────────────────────────────────────────
  const history  = [];  // [{role, content}]
  let streaming  = false;
  let cancelStream = null;

  // ── Init ─────────────────────────────────────────────────────
  function init() {
    const sid = API.getSessionId();
    sessionLabel.textContent = `Session ${sid.slice(0, 8)}`;

    // Load profile
    loadProfile();

    // Starter prompts
    document.querySelectorAll(".starter-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        sendMessage(btn.dataset.prompt);
      });
    });

    // Send on button click
    sendBtn.addEventListener("click", () => {
      const txt = input.value.trim();
      if (txt) sendMessage(txt);
    });

    // Send on Enter (Shift+Enter = newline)
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const txt = input.value.trim();
        if (txt && !streaming) sendMessage(txt);
      }
    });

    // Auto-resize textarea
    input.addEventListener("input", () => {
      input.style.height = "auto";
      input.style.height = Math.min(input.scrollHeight, 160) + "px";
    });

    // Clear conversation
    clearBtn.addEventListener("click", () => {
      if (!confirm("Clear conversation?")) return;
      history.length = 0;
      thread.innerHTML = "";
      intro.style.display = "";
      starters.style.display = "";
      API.clearSession();
      showToast("Conversation cleared");
    });
  }

  // ── Profile chip ─────────────────────────────────────────────
  async function loadProfile() {
    const data = await API.getProfile();
    if (!data || !data.entities || Object.keys(data.entities).length === 0) return;
    const e = data.entities;
    const parts = [];
    if (e.name)    parts.push(e.name);
    if (e.budget_usd) parts.push(`$${e.budget_usd.toLocaleString()}`);
    if (e.dietary_restrictions?.length) parts.push(e.dietary_restrictions[0]);
    if (parts.length) {
      profileText.textContent = parts.join(" · ");
      profileChip.style.display = "flex";
    }
  }

  // ── Message flow ──────────────────────────────────────────────
  function sendMessage(text) {
    if (streaming) return;

    // Hide intro / starters on first message
    if (history.length === 0) {
      intro.style.display = "none";
      starters.style.display = "none";
    }

    input.value = "";
    input.style.height = "auto";

    // Render user message
    appendMessage("user", text);
    history.push({ role: "user", content: text });

    // Start streaming AI reply
    streaming = true;
    sendBtn.disabled = true;
    const { bubble, bodyEl } = appendMessage("ai", "", true);
    let accumulated = "";
    let disclaimerHtml = "";

    cancelStream = API.streamChat(text, history.slice(0, -1), {
      onStatus(info) {
        // Transient indicator: which live tools are being consulted.
        const tools = (info.tools || []).join(" · ");
        const dest  = info.destination ? ` for ${info.destination}` : "";
        bodyEl.innerHTML = disclaimerHtml +
          `<div class="live-tools-indicator">🔧 Consulting live tools${dest}: ${tools}…</div>`;
        scrollToBottom();
      },
      onDisclaimer(info) {
        disclaimerHtml = `<div class="fallback-disclaimer">${(info.text || "")
          .replace(/</g, "&lt;")}</div>`;
        bodyEl.innerHTML = disclaimerHtml +
          (accumulated ? renderMarkdown(accumulated) : "");
        scrollToBottom();
      },
      onChunk(chunk) {
        accumulated += chunk;
        bodyEl.innerHTML = disclaimerHtml + renderMarkdown(accumulated) + '<span class="typing-cursor">▌</span>';
        scrollToBottom();
      },
      onDone() {
        // Remove cursor, finalise
        bodyEl.innerHTML = disclaimerHtml + renderMarkdown(accumulated);
        history.push({ role: "assistant", content: accumulated });
        streaming  = false;
        sendBtn.disabled = false;
        cancelStream = null;
        scrollToBottom();
        // Refresh profile (entity extraction may have run)
        setTimeout(loadProfile, 1500);
      },
      onError(err) {
        bodyEl.innerHTML = `<span style="color:rgba(220,100,60,0.8)">Connection error — is the backend running?<br><small style="opacity:0.6">${err.message}</small></span>`;
        streaming  = false;
        sendBtn.disabled = false;
        cancelStream = null;
      },
    });
  }

  // ── Render helpers ────────────────────────────────────────────
  function appendMessage(role, text, showTyping = false) {
    const isAi   = role === "ai" || role === "assistant";
    const msgEl  = document.createElement("div");
    msgEl.className = `msg msg--${isAi ? "ai" : "user"}`;

    const avatarEl = document.createElement("div");
    avatarEl.className = `msg-avatar msg-avatar--${isAi ? "ai" : "user"}`;
    avatarEl.textContent = isAi ? "AI" : "You";

    const bubbleEl = document.createElement("div");
    bubbleEl.className = "msg-bubble";

    const senderEl = document.createElement("div");
    senderEl.className = "msg-sender";
    senderEl.textContent = isAi ? "Concierge" : "You";

    const bodyEl = document.createElement("div");
    bodyEl.className = "msg-body";

    if (showTyping) {
      bodyEl.innerHTML = `
        <div class="typing-indicator">
          <div class="typing-dot"></div>
          <div class="typing-dot"></div>
          <div class="typing-dot"></div>
        </div>`;
    } else {
      bodyEl.innerHTML = renderMarkdown(text);
    }

    bubbleEl.appendChild(senderEl);
    bubbleEl.appendChild(bodyEl);

    if (isAi) {
      msgEl.appendChild(avatarEl);
      msgEl.appendChild(bubbleEl);
    } else {
      msgEl.appendChild(bubbleEl);
      msgEl.appendChild(avatarEl);
    }

    thread.appendChild(msgEl);
    scrollToBottom();

    return { bubble: bubbleEl, bodyEl };
  }

  function scrollToBottom() {
    thread.scrollTop = thread.scrollHeight;
  }

  // ── Basic markdown renderer ────────────────────────────────────
  function renderMarkdown(text) {
    if (!text) return "";

    // Escape HTML first
    let html = text
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;");

    // ### Headings → <h3>
    html = html.replace(/^### (.+)$/gm, "<h3>$1</h3>");
    // ## → h3 (style same)
    html = html.replace(/^## (.+)$/gm, "<h3>$1</h3>");

    // Bold **text**
    html = html.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");

    // Italic *text*
    html = html.replace(/\*(.+?)\*/g, "<em>$1</em>");

    // Inline code `code`
    html = html.replace(/`(.+?)`/g, "<code>$1</code>");

    // Bullet lists
    html = html.replace(/^[•\-\*] (.+)$/gm, "<li>$1</li>");
    html = html.replace(/(<li>.*<\/li>\n?)+/gs, (m) => `<ul>${m}</ul>`);

    // Numbered lists
    html = html.replace(/^\d+\. (.+)$/gm, "<li>$1</li>");

    // Blockquote (our RAG fallback note)
    html = html.replace(/^&gt; (.+)$/gm, '<p style="opacity:0.5;font-size:0.8em;font-style:italic;">$1</p>');

    // Double newline → paragraph break
    html = html.replace(/\n\n+/g, "</p><p>");
    html = "<p>" + html + "</p>";

    // Single newline → <br> inside paragraphs
    html = html.replace(/\n/g, "<br>");

    // Clean up empty paragraphs
    html = html.replace(/<p><\/p>/g, "");
    html = html.replace(/<p>\s*<\/p>/g, "");

    return html;
  }

  // ── Toast ─────────────────────────────────────────────────────
  function showToast(msg) {
    toast.textContent = msg;
    toast.classList.add("show");
    setTimeout(() => toast.classList.remove("show"), 3000);
  }

  // ── Cursor style ───────────────────────────────────────────────
  const style = document.createElement("style");
  style.textContent = `.typing-cursor { opacity: 0.7; animation: cursorBlink 0.8s step-end infinite; }
@keyframes cursorBlink { 0%,100%{opacity:0.7} 50%{opacity:0} }
.live-tools-indicator { font-size:0.85em; opacity:0.75; font-style:italic; display:flex; align-items:center; gap:6px; padding:2px 0; }
.fallback-disclaimer { font-size:0.82em; background:rgba(220,140,60,0.12); border-left:3px solid rgba(220,140,60,0.6); color:inherit; padding:6px 10px; border-radius:6px; margin-bottom:8px; }`;
  document.head.appendChild(style);

  // ── Boot ──────────────────────────────────────────────────────
  init();
})();
