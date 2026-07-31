/**
 * api.js — Snami Travel AI backend client
 * All communication with http://localhost:8000
 */

const API = (() => {
  "use strict";

  // Relative base — works when frontend is served by FastAPI on port 8000.
  // If opened via file:// or Live Server, point to the backend running on port 8000.
  // Use 127.0.0.1 instead of localhost to prevent IPv6 [::1] connection refused errors.
  const host = (!window.location.hostname || window.location.hostname === "localhost") ? "127.0.0.1" : window.location.hostname;
  const BASE = window.location.port === "8000" ? "" : `http://${host}:8000`;
  // ── Session management ──────────────────────────────────────
  function getSessionId() {
    let id = sessionStorage.getItem("snami_session_id");
    if (!id) {
      id = crypto.randomUUID();
      sessionStorage.setItem("snami_session_id", id);
    }
    return id;
  }

  function clearSession() {
    const id = getSessionId();
    sessionStorage.removeItem("snami_session_id");
    fetch(`${BASE}/chat/${id}`, { method: "DELETE" }).catch(() => {});
  }

  // ── Health ──────────────────────────────────────────────────
  async function health() {
    const r = await fetch(`${BASE}/health`);
    return r.json();
  }

  // ── Chat (SSE streaming) ────────────────────────────────────
  /**
   * Stream a chat message.
   * @param {string} message
   * @param {Array}  history  — [{role,content}]
   * @param {object} callbacks — { onChunk(text), onDone(), onError(err) }
   * @returns {Function} cancel — call to abort the stream
   */
  function streamChat(message, history, callbacks = {}) {
    const sessionId = getSessionId();
    const ctrl = new AbortController();

    fetch(`${BASE}/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        session_id: sessionId,
        message,
        history: history.map((m) => ({
          role: m.role,
          content: m.content,
        })),
        use_rag: true,
      }),
      signal: ctrl.signal,
    })
      .then(async (res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          const lines = buf.split("\n");
          buf = lines.pop(); // keep incomplete line

          for (const line of lines) {
            if (!line.trim() || line.startsWith(":")) continue;
            if (line.startsWith("data: ")) {
              try {
                const payload = JSON.parse(line.slice(6));
                if (payload.type === "status") {
                  callbacks.onStatus?.(payload);
                  continue;
                }
                if (payload.type === "disclaimer") {
                  callbacks.onDisclaimer?.(payload);
                  continue;
                }
                if (payload.done) {
                  callbacks.onDone?.();
                  return;
                }
                if (payload.content) {
                  callbacks.onChunk?.(payload.content);
                }
              } catch {}
            }
          }
        }
        callbacks.onDone?.();
      })
      .catch((err) => {
        if (err.name === "AbortError") return;
        callbacks.onError?.(err);
      });

    return () => ctrl.abort();
  }

  // ── Memory / profile ────────────────────────────────────────
  async function getProfile() {
    const id = getSessionId();
    try {
      const r = await fetch(`${BASE}/memory/${id}/entities`);
      return r.ok ? r.json() : null;
    } catch {
      return null;
    }
  }

  async function getHistory() {
    const id = getSessionId();
    try {
      const r = await fetch(`${BASE}/chat/history/${id}`);
      return r.ok ? r.json() : null;
    } catch {
      return null;
    }
  }

  // ── Tools ───────────────────────────────────────────────────
  async function getWeather(city, days = 7) {
    const r = await fetch(
      `${BASE}/tools/weather?city=${encodeURIComponent(city)}&days=${days}`
    );
    return r.json();
  }

  async function getCurrency(from, to, amount = 1) {
    const r = await fetch(
      `${BASE}/tools/currency?from_currency=${from}&to_currency=${to}&amount=${amount}`
    );
    return r.json();
  }

  async function getEvents(city, startDate, endDate) {
    let url = `${BASE}/tools/events?city=${encodeURIComponent(city)}&max_results=8`;
    if (startDate) url += `&start_date=${startDate}`;
    if (endDate)   url += `&end_date=${endDate}`;
    const r = await fetch(url);
    return r.json();
  }

  async function getHotels(city, opts = {}) {
    const params = new URLSearchParams({ city, ...opts });
    const r = await fetch(`${BASE}/tools/hotels?${params}`);
    return r.json();
  }

  async function getRestaurants(city, opts = {}) {
    const params = new URLSearchParams({ city, ...opts });
    const r = await fetch(`${BASE}/tools/restaurants?${params}`);
    return r.json();
  }

  // ── Itinerary (SSE streaming) ───────────────────────────────
  /**
   * Generate a full itinerary via the agent pipeline.
   * @param {object} request — destination, dates, preferences, etc.
   * @param {object} callbacks — { onAgentLog(text), onResult(data), onClarification(q), onError(e), onDone() }
   * @returns {Function} cancel
   */
  function streamItinerary(request, callbacks = {}) {
    const sessionId = getSessionId();
    const ctrl = new AbortController();

    // Pre-flight: confirm backend is reachable before opening the stream
    fetch(`${BASE}/health/ready`, { signal: ctrl.signal })
      .then((r) => {
        if (!r.ok) throw new Error(`Backend not ready (HTTP ${r.status})`);
        return r.json();
      })
      .then((health) => {
        if (!health.ready) throw new Error("Ollama is not reachable — run: ollama serve");
        _doStream(sessionId, ctrl, request, callbacks);
      })
      .catch((err) => {
        if (err.name === "AbortError") return;
        callbacks.onError?.(new Error(
          err.message.includes("fetch") || err.message.includes("network")
            ? "Cannot reach backend — make sure uvicorn is running on port 8000"
            : err.message
        ));
      });

    return () => ctrl.abort();
  }

  function _doStream(sessionId, ctrl, request, callbacks) {
    fetch(`${BASE}/itinerary/generate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sessionId, ...request }),
      signal: ctrl.signal,
    })
      .then(async (res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const reader  = res.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          const lines = buf.split("\n");
          buf = lines.pop();

          for (const line of lines) {
            if (!line.trim() || line.startsWith(":")) continue;
            if (!line.startsWith("data: ")) continue;
            try {
              const payload = JSON.parse(line.slice(6));
              switch (payload.type) {
                case "agent_log":
                  callbacks.onAgentLog?.(payload.content);
                  break;
                case "result":
                  callbacks.onResult?.(payload);
                  break;
                case "clarification_needed":
                  callbacks.onClarification?.(payload.question);
                  break;
                case "done":
                  callbacks.onDone?.();
                  return;
                case "error":
                  callbacks.onError?.(new Error(payload.content));
                  return;
              }
            } catch {}
          }
        }
        callbacks.onDone?.();
      })
      .catch((err) => {
        if (err.name === "AbortError") return;
        callbacks.onError?.(err);
      });

  }

  async function getItinerary(id) {
    const r = await fetch(`${BASE}/itinerary/${id}`);
    return r.ok ? r.json() : null;
  }

  async function exportItinerary(id) {
    const r = await fetch(`${BASE}/itinerary/${id}/export?fmt=json`);
    if (!r.ok) return null;
    const blob = await r.blob();
    const url  = URL.createObjectURL(blob);
    const a    = document.createElement("a");
    a.href     = url;
    a.download = `itinerary_${id}.json`;
    a.click();
    URL.revokeObjectURL(url);
  }

  // ── Diagnose ────────────────────────────────────────────────
  async function diagnose(query = "best ramen in tokyo") {
    const r = await fetch(
      `${BASE}/chat/diagnose?query=${encodeURIComponent(query)}`
    );
    return r.json();
  }

  return {
    getSessionId,
    clearSession,
    health,
    streamChat,
    getProfile,
    getHistory,
    getWeather,
    getCurrency,
    getEvents,
    getHotels,
    getRestaurants,
    streamItinerary,
    getItinerary,
    exportItinerary,
    diagnose,
  };
})();