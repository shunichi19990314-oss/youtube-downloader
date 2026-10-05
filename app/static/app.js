/* YouTube Downloader — front-end (vanilla, no build step, no CDN) */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

  const state = {
    config: null,
    kind: "mp4",
    jobs: new Map(), // id -> { job, el, timer }
    token: localStorage.getItem("ytdl_token") || "",
  };

  // ---------------------------------------------------------------- token --
  const params = new URLSearchParams(location.search);
  if (params.get("token")) {
    state.token = params.get("token");
    localStorage.setItem("ytdl_token", state.token);
    params.delete("token");
    const qs = params.toString();
    history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
  }

  const authHeaders = () => {
    const h = { "Content-Type": "application/json" };
    if (state.token) h["Authorization"] = "Bearer " + state.token;
    return h;
  };
  const withToken = (url) =>
    state.token ? url + (url.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(state.token) : url;

  async function api(path, options = {}) {
    const res = await fetch(path, { headers: authHeaders(), ...options });
    if (res.status === 401) {
      toast("アクセストークンが無効です。ページを再読み込みしてください。", true);
      throw new Error("unauthorized");
    }
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(body.detail || body.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.retryAfter = res.headers.get("Retry-After");
      throw err;
    }
    return body;
  }

  // ---------------------------------------------------------------- toast --
  let toastEl = null;
  let toastTimer = null;
  function toast(message, isError = false) {
    if (!toastEl) {
      toastEl = document.createElement("div");
      toastEl.className = "toast";
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = message;
    toastEl.classList.toggle("error", isError);
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("show"), 4200);
  }

  // --------------------------------------------------------------- format --
  const fmtSize = (bytes) => {
    if (!bytes && bytes !== 0) return "";
    const units = ["B", "KB", "MB", "GB"];
    let n = bytes, i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + " " + units[i];
  };
  const fmtSpeed = (bps) => (bps > 1024 ? fmtSize(bps) + "/s" : "");
  const fmtEta = (sec) => {
    if (sec == null || !isFinite(sec)) return "";
    if (sec <= 0) return "まもなく完了";
    const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
    return m > 0 ? `残り ${m}分${s}秒` : `残り ${s}秒`;
  };
  const fmtDuration = (sec) => {
    if (!sec) return "";
    sec = Math.round(sec);
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`
             : `${m}:${String(s).padStart(2, "0")}`;
  };
  const fmtClock = (sec) => {
    if (sec == null) return "";
    const m = Math.floor(sec / 60), s = sec % 60;
    return m > 0 ? `あと ${m}分${s}秒` : `あと ${s}秒`;
  };

  // ----------------------------------------------------------------- form --
  function buildKindSelector() {
    const seg = $("#kind-seg");
    seg.innerHTML = "";
    (state.config.kinds || []).forEach((k, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = k.label;
      btn.dataset.kind = k.id;
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", String(idx === 0));
      btn.addEventListener("click", () => selectKind(k.id));
      seg.appendChild(btn);
    });
    selectKind(state.config.kinds[0]?.id || "mp4");
  }

  function selectKind(kind) {
    state.kind = kind;
    $$("#kind-seg button").forEach((b) =>
      b.setAttribute("aria-checked", String(b.dataset.kind === kind))
    );
    buildQualityOptions();
  }

  function buildQualityOptions() {
    const select = $("#quality");
    const field = $("#quality-field");
    const label = $("#quality-label");
    select.innerHTML = "";

    if (state.kind === "mp4") {
      label.textContent = "画質（上限）";
      field.hidden = false;
      (state.config.heights || [1080, 720, 480]).forEach((h) => {
        const opt = document.createElement("option");
        opt.value = String(h);
        opt.textContent = h >= 2160 ? "4K (2160p)" : h >= 1440 ? "1440p" : `${h}p`;
        if (h === state.config.default_height) opt.selected = true;
        select.appendChild(opt);
      });
      if (!select.value) select.value = String(state.config.default_height || 1080);
    } else if (state.kind === "mp3") {
      label.textContent = "ビットレート";
      field.hidden = false;
      (state.config.audio_bitrates || ["128", "192", "320"]).forEach((b) => {
        const opt = document.createElement("option");
        opt.value = b;
        opt.textContent = `${b} kbps`;
        if (b === "192") opt.selected = true;
        select.appendChild(opt);
      });
      if (!select.value) select.value = "192";
    } else {
      field.hidden = true; // m4a: original quality, no options
    }
  }

  // ----------------------------------------------------------------- jobs --
  function createJobCard(job) {
    const tpl = $("#tpl-job");
    const el = tpl.content.firstElementChild.cloneNode(true);
    el.dataset.id = job.id;
    $(".cancel", el).addEventListener("click", () => cancelJob(job.id));
    $(".download", el).addEventListener("click", () => watchExpiry(job.id));
    $(".retry", el).addEventListener("click", () => resubmit(job));
    $("#jobs").prepend(el);
    const entry = { job, el, timer: null, watch: null, expiresAt: null };
    state.jobs.set(job.id, entry);
    render(entry);
    startPolling(job.id);
    return entry;
  }

  /** The server deletes a file once it has been fully delivered, so follow the
   *  job until it flips to "expired" and offer a one-click re-download. */
  function watchExpiry(id) {
    const entry = state.jobs.get(id);
    if (!entry || entry.watch) return;
    let tries = 0;
    entry.watch = setInterval(async () => {
      if (++tries > 120) return stopWatch(id);
      let job;
      try {
        job = await api(`/api/jobs/${id}`);
      } catch (err) {
        if (err.message === "unauthorized") return stopWatch(id);
        return;
      }
      entry.job = job;
      if (job.status === "expired" || job.status === "error" || job.status === "cancelled") {
        stopWatch(id);
        render(entry);
      }
    }, 2000);
  }

  function stopWatch(id) {
    const entry = state.jobs.get(id);
    if (entry && entry.watch) { clearInterval(entry.watch); entry.watch = null; }
  }

  async function resubmit(job) {
    try {
      const created = await api("/api/jobs", {
        method: "POST",
        body: JSON.stringify({
          url: job.url, kind: job.kind, height: job.height, bitrate: job.bitrate,
        }),
      });
      const entry = state.jobs.get(job.id);
      if (entry) { stopWatch(job.id); stopPolling(job.id); entry.el.remove(); state.jobs.delete(job.id); }
      createJobCard(created);
    } catch (err) {
      toast(err.message || "再取得に失敗しました", true);
    }
  }

  function render(entry) {
    const { job, el } = entry;
    const cfg = state.config;
    const kindMeta = (cfg.kinds || []).find((k) => k.id === job.kind) || { label: job.kind };

    $(".title", el).textContent = job.title || job.url;
    const img = $(".thumb img", el);
    const thumb = /^https?:\/\//i.test(job.thumbnail || "") ? job.thumbnail : "";
    if (thumb) { img.src = thumb; img.style.display = ""; }
    else { img.removeAttribute("src"); img.style.display = "none"; }

    const bits = [];
    if (job.uploader) bits.push(job.uploader);
    if (job.duration) bits.push(fmtDuration(job.duration));
    $(".byline", el).textContent = bits.join(" ・ ");

    $(".tag.kind", el).textContent =
      kindMeta.label + (job.kind === "mp4" && job.height ? ` ≤${job.height}p` : "") +
      (job.kind === "mp3" && job.bitrate ? ` ${job.bitrate}kbps` : "");
    $(".tag.size", el).textContent = job.filesize
      ? fmtSize(job.filesize)
      : job.est_size ? `推定 ${fmtSize(job.est_size)}` : "";
    $(".tag.size", el).hidden = !$(".tag.size", el).textContent;

    const fill = $(".fill", el);
    const pct = $(".pct", el);
    const detail = $(".detail", el);
    const err = $(".error", el);
    const actions = $(".actions", el);
    const cancelBtn = $(".cancel", el);
    const downloadBtn = $(".download", el);
    const retryBtn = $(".retry", el);

    el.classList.remove("done", "failed", "indeterminate");
    err.hidden = true;
    actions.hidden = true;
    cancelBtn.hidden = false;
    downloadBtn.hidden = true;
    retryBtn.hidden = true;

    const active = ["queued", "metadata", "downloading", "processing"].includes(job.status);

    if (job.status === "ready") {
      el.classList.add("done");
      fill.style.width = "100%";
      pct.textContent = "100%";
      detail.textContent = `${fmtSize(job.filesize)} ・ 準備完了`;
      const link = downloadBtn;
      link.href = withToken(`/api/jobs/${job.id}/stream`);
      link.setAttribute("download", job.filename || "");
      link.hidden = false;
      actions.hidden = false;
      cancelBtn.hidden = true;
      entry.expiresAt = job.expires_in != null ? Date.now() + job.expires_in * 1000 : null;
      updateExpiry(entry);
    } else if (job.status === "error") {
      el.classList.add("failed");
      fill.style.width = "100%";
      pct.textContent = "失敗";
      detail.textContent = "";
      err.textContent = job.error || "ダウンロードに失敗しました";
      err.hidden = false;
      cancelBtn.hidden = true;
    } else if (job.status === "cancelled") {
      el.classList.add("failed");
      fill.style.width = "0%";
      pct.textContent = "キャンセル";
      detail.textContent = "";
      cancelBtn.hidden = true;
    } else if (job.status === "expired") {
      el.classList.add("failed");
      fill.style.width = "100%";
      pct.textContent = "期限切れ";
      detail.textContent = "";
      err.textContent = "サーバー上のファイルは削除されました（配信完了または有効期限切れ）。必要なら再取得できます。";
      err.hidden = false;
      cancelBtn.hidden = true;
      retryBtn.hidden = false;
      actions.hidden = false;
      entry.expiresAt = null;
      updateExpiry(entry);
    } else {
      if (job.status === "downloading" && job.progress > 0) {
        fill.style.width = (job.progress * 100).toFixed(1) + "%";
        pct.textContent = (job.progress * 100).toFixed(0) + "%";
        const parts = [job.stage, fmtSpeed(job.speed), fmtEta(job.eta)].filter(Boolean);
        detail.textContent = parts.join(" ・ ");
      } else {
        el.classList.add("indeterminate");
        pct.textContent = "…";
        detail.textContent = job.stage || "待機中";
      }
    }
    return active;
  }

  function updateExpiry(entry) {
    const span = $(".expire", entry.el);
    if (!entry.expiresAt) { span.textContent = ""; return; }
    const left = Math.max(0, Math.round((entry.expiresAt - Date.now()) / 1000));
    span.textContent = left > 0 ? `${fmtClock(left)}で自動削除` : "まもなく自動削除されます";
  }

  function startPolling(id) {
    const entry = state.jobs.get(id);
    if (!entry || entry.timer) return;
    let misses = 0;

    const tick = async () => {
      let job;
      try {
        job = await api(`/api/jobs/${id}`);
        misses = 0;
      } catch (err) {
        if (err.message === "unauthorized") return stopPolling(id);
        if (++misses >= 4) {
          stopPolling(id);
          $(".pct", entry.el).textContent = "切断";
          $(".detail", entry.el).textContent = "サーバーと通信できません";
          return;
        }
        return;
      }
      entry.job = job;
      const stillActive = render(entry);
      if (!stillActive) stopPolling(id);
    };

    tick();
    entry.timer = setInterval(tick, 900);
  }

  function stopPolling(id) {
    const entry = state.jobs.get(id);
    if (entry && entry.timer) { clearInterval(entry.timer); entry.timer = null; }
  }

  async function cancelJob(id) {
    stopPolling(id);
    stopWatch(id);
    try {
      await api(`/api/jobs/${id}`, { method: "DELETE" });
      toast("キャンセルしました");
    } catch (_) { /* ignore */ }
    const entry = state.jobs.get(id);
    if (entry) {
      entry.el.style.opacity = ".55";
      setTimeout(() => {
        entry.el.remove();
        state.jobs.delete(id);
      }, 900);
    }
  }

  // ---------------------------------------------------------------- submit --
  async function onSubmit(event) {
    event.preventDefault();
    const url = $("#url").value.trim();
    if (!url) return;

    const btn = $("#submit");
    btn.disabled = true;
    $(".btn-label", btn).textContent = "送信中…";

    try {
      const payload = { url, kind: state.kind };
      if (state.kind === "mp4") payload.height = parseInt($("#quality").value, 10) || 1080;
      if (state.kind === "mp3") payload.bitrate = $("#quality").value || "192";

      const job = await api("/api/jobs", { method: "POST", body: JSON.stringify(payload) });
      createJobCard(job);
      $("#url").value = "";
      $("#url").focus();
    } catch (err) {
      toast(err.message || "送信に失敗しました", true);
      if (err.status === 429 && err.retryAfter) {
        setTimeout(() => (btn.disabled = false), 1500);
      }
    } finally {
      btn.disabled = false;
      $(".btn-label", btn).textContent = "ダウンロード";
    }
  }

  // ---------------------------------------------------------------- paste --
  async function onPaste() {
    try {
      const text = await navigator.clipboard.readText();
      if (text) { $("#url").value = text.trim(); $("#url").focus(); }
    } catch (_) {
      toast("クリップボードにアクセスできません。手動で貼り付けてください。", true);
    }
  }

  // ---------------------------------------------------------------- stats --
  async function refreshStats() {
    try {
      const s = await api("/api/stats");
      const disk = s.disk || {};
      $("#stats").textContent =
        `v${s.version} ・ 処理中 ${s.active_jobs} / 同時実行数 ${s.max_concurrent}` +
        ` ・ 一時領域 空き ${disk.free_human || "—"}`;
    } catch (_) { /* ignore */ }
  }

  // ----------------------------------------------------------------- init --
  async function init() {
    try {
      state.config = await api("/api/config");
    } catch (err) {
      toast("設定を読み込めませんでした: " + err.message, true);
      state.config = { kinds: [{ id: "mp4", label: "動画 (MP4)" }], heights: [1080, 720, 480],
                       default_height: 1080, audio_bitrates: ["192"], max_file_mb: 0 };
    }

    if (state.config.app_name) {
      $("#app-title").textContent = state.config.app_name;
      document.title = state.config.app_name;
    }

    const hint = [];
    if (state.config.max_file_mb) hint.push(`1ファイル上限 ${state.config.max_file_mb}MB`);
    if (state.config.max_duration_sec) hint.push(`長さ上限 ${Math.round(state.config.max_duration_sec / 60)}分`);
    if (!state.config.allow_any_site && state.config.allowed_domains?.length) {
      hint.push("対応: " + state.config.allowed_domains.join(" / "));
    }
    $("#domain-hint").textContent = hint.join(" ・ ");

    buildKindSelector();
    $("#form").addEventListener("submit", onSubmit);
    $("#paste").addEventListener("click", onPaste);

    // Ctrl/Cmd+V into the URL field is native; this just primes focus.
    $("#url").focus();

    refreshStats();
    setInterval(refreshStats, 15000);
    setInterval(() => {
      state.jobs.forEach((entry) => { if (entry.expiresAt) updateExpiry(entry); });
    }, 1000);
  }

  document.addEventListener("DOMContentLoaded", init);
})();
