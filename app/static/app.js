// AnnaLedger behaviour. Every screen works without this file; it adds live editing,
// loading and offline states, toasts, dialogs and the dropzone.
(function () {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));

  // ---------------------------------------------------------------- theme
  function setTheme(t, save) {
    document.documentElement.dataset.theme = t;
    if (save) localStorage.setItem("theme", t);
    $$("[data-theme-icon]").forEach((el) => (el.hidden = el.dataset.themeIcon === t));
    $$("[data-theme-label]").forEach((el) => (el.textContent = t === "dark" ? "Light mode" : "Dark mode"));
    document.dispatchEvent(new CustomEvent("themechange"));
  }
  setTheme(document.documentElement.dataset.theme || "light", false);
  $$("[data-theme-toggle]").forEach((b) => b.addEventListener("click", () =>
    setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark", true)));
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", (e) => {
    if (!localStorage.getItem("theme")) setTheme(e.matches ? "dark" : "light", false);
  });

  // ---------------------------------------------------------------- toasts
  const toasts = $("[data-toasts]");
  function armToast(t) {
    let timer = setTimeout(() => t.remove(), 5000);
    t.addEventListener("focusin", () => clearTimeout(timer));
    t.addEventListener("mouseenter", () => clearTimeout(timer));
    t.addEventListener("mouseleave", () => (timer = setTimeout(() => t.remove(), 2500)));
    $("[data-toast-close]", t).addEventListener("click", () => t.remove());
  }
  window.toast = function (text, kind) {
    const t = $("#toast-tpl").content.firstElementChild.cloneNode(true);
    $(".grow", t).textContent = text;
    if (kind === "bad" || kind === "warn") { t.classList.add(kind); $("use", t).setAttribute("href", "#i-alert"); }
    toasts.appendChild(t);
    armToast(t);
  };
  $$("[data-toast]").forEach(armToast);
  // Drop ?msg= from the address bar so a reload doesn't repeat the toast.
  if (location.search.includes("msg=")) {
    const u = new URL(location.href); u.searchParams.delete("msg"); u.searchParams.delete("kind");
    history.replaceState(null, "", u.pathname + (u.search || "") + u.hash);
  }

  // ---------------------------------------------------------------- dismissible banners
  $$("[data-dismiss-key]").forEach((b) => {
    const key = "hide:" + b.dataset.dismissKey;
    if (sessionStorage.getItem(key)) b.remove();
    $("[data-dismiss]", b)?.addEventListener("click", () => { sessionStorage.setItem(key, "1"); b.remove(); });
  });

  // ---------------------------------------------------------------- dialogs
  $$("[data-open]").forEach((b) => b.addEventListener("click", () => {
    const d = document.getElementById(b.dataset.open);
    if (d && d.showModal) d.showModal();
  }));
  $$("dialog").forEach((d) => {
    $$("[data-close]", d).forEach((b) => b.addEventListener("click", () => d.close()));
    d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
  });

  // Confirm before destructive or bulk actions, with an in-page dialog.
  const confirmDlg = document.createElement("dialog");
  confirmDlg.className = "sheet";
  confirmDlg.setAttribute("aria-labelledby", "confirm-text");
  confirmDlg.innerHTML = '<div class="sheet-body stack" style="padding-top:var(--s5)"><p id="confirm-text" style="font-weight:700"></p>' +
    '<div class="form-actions" style="justify-content:flex-end"><button class="btn" type="button" value="no">Cancel</button>' +
    '<button class="btn primary" type="button" value="yes">Yes, go ahead</button></div></div>';
  document.body.appendChild(confirmDlg);
  $$("form[data-confirm]").forEach((f) => f.addEventListener("submit", (e) => {
    if (f.dataset.confirmed) return;
    e.preventDefault();
    $("#confirm-text", confirmDlg).textContent = f.dataset.confirm;
    confirmDlg.showModal();
    $$("button", confirmDlg).forEach((b) => (b.onclick = () => {
      confirmDlg.close();
      if (b.value === "yes") { f.dataset.confirmed = "1"; f.requestSubmit ? f.requestSubmit() : f.submit(); }
    }));
  }));

  // ---------------------------------------------------------------- navigation selects
  $$("[data-nav-select]").forEach((s) => s.addEventListener("change", () => (location.href = s.value)));

  // ---------------------------------------------------------------- loading states on submit
  const overlay = $("[data-overlay-el]");
  document.addEventListener("submit", (e) => {
    const f = e.target;
    if (e.defaultPrevented) return;
    if (!navigator.onLine) {
      e.preventDefault();
      toast("You're offline. Try again when you're back online.", "bad");
      return;
    }
    const b = e.submitter || $("button:not([type=button])", f);
    if (b) { b.classList.add("is-loading"); b.setAttribute("aria-busy", "true"); }
    if (f.dataset.overlay && overlay) {
      $("[data-overlay-text]", overlay).textContent = f.dataset.overlay;
      overlay.hidden = false;
    }
  });
  window.addEventListener("pageshow", () => {  // back/forward cache
    $$(".is-loading").forEach((b) => { b.classList.remove("is-loading"); b.removeAttribute("aria-busy"); });
    if (overlay) overlay.hidden = true;
  });

  // ---------------------------------------------------------------- plan stepper (live save)
  const fmt = new Intl.NumberFormat("en-IN");
  $$("[data-stepper-form]").forEach((f) => {
    const input = $("input[name=final]", f);
    const card = f.closest("[data-dish]");
    let timer = null, last = input.value;
    function save() {
      if (input.value === last) return;
      if (input.value === "" || Number(input.value) < 0) { input.value = last; return; }
      if (!navigator.onLine) { toast("You're offline. This change wasn't saved.", "bad"); input.value = last; return; }
      const body = new FormData(f);
      card.setAttribute("aria-busy", "true");
      fetch(f.action, { method: "POST", body, headers: { Accept: "application/json" } })
        .then((r) => (r.ok ? r.json() : Promise.reject(r)))
        .then((j) => {
          last = String(j.final);
          input.value = j.final;
          card.classList.toggle("edited", j.edited);
          const kg = $("[data-kg]", card); if (kg) kg.textContent = j.cooked_kg + " kg";
          const bt = $("[data-batches]", card); if (bt) bt.textContent = j.batches ?? "–";
          const ec = $("[data-econ]", card); if (ec && j.econ_fmt) ec.textContent = j.econ_fmt;
          const cv = $("[data-cover]", card); if (cv && j.cover_fmt) cv.textContent = j.cover_fmt;
          $$("[data-total-portions]").forEach((el) => (el.textContent = j.portions_fmt));
          $$("[data-total-buy]").forEach((el) => (el.textContent = j.buy_total_fmt));
          $$("[data-total-items]").forEach((el) => (el.textContent = j.buy_items));
          const note = $("[data-edited-note]"); if (note) note.textContent = j.edited_count ? j.edited_count + " changed by you" : "Suggested by AnnaLedger";
          if (j.status !== "approved" && $("[data-approve-bar].approved")) location.reload();
          const live = $("#live"); if (live) live.textContent = `${$(".name", card).textContent}: ${j.final} portions. Buy list now ${j.buy_total_fmt}.`;
        })
        .catch(() => { input.value = last; toast("Couldn't save that change. Please try again.", "bad"); })
        .finally(() => card.removeAttribute("aria-busy"));
    }
    $$("[data-step]", f).forEach((b) => b.addEventListener("click", () => {
      const v = Math.max(0, (parseInt(input.value, 10) || 0) + Number(b.dataset.step));
      input.value = v;
      clearTimeout(timer); timer = setTimeout(save, 650);
    }));
    input.addEventListener("change", () => { clearTimeout(timer); save(); });
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); input.blur(); clearTimeout(timer); save(); } });
    f.addEventListener("submit", (e) => { e.preventDefault(); save(); });
  });
  if ($("[data-stepper-form]")) {
    const live = document.createElement("div");
    live.id = "live"; live.className = "sr-only"; live.setAttribute("aria-live", "polite");
    document.body.appendChild(live);
  }
  $("[data-autofocus]")?.focus();

  // ---------------------------------------------------------------- share / copy / print
  $$("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
    const text = document.getElementById(b.dataset.copy).textContent;
    try { await navigator.clipboard.writeText(text); toast("Copied. Paste it into WhatsApp or SMS."); }
    catch { toast("Couldn't copy. Select the text and copy it by hand.", "bad"); }
  }));
  $$("[data-share]").forEach((b) => b.addEventListener("click", async (e) => {
    const text = document.getElementById(b.dataset.share).textContent;
    if (navigator.share && matchMedia("(pointer: coarse)").matches) {
      e.preventDefault();
      try { await navigator.share({ text }); } catch { /* cancelled */ }
    }
  }));
  $$("[data-print]").forEach((b) => b.addEventListener("click", () => window.print()));

  // ---------------------------------------------------------------- search filter (stock count)
  $$("[data-filter]").forEach((input) => {
    const scope = document.getElementById(input.dataset.filter);
    const empty = $("[data-filter-empty]", scope);
    input.addEventListener("input", () => {
      const q = input.value.trim().toLowerCase();
      let shown = 0;
      $$("[data-filter-item]", scope).forEach((el) => {
        const hit = !q || el.dataset.filterItem.includes(q);
        el.hidden = !hit; if (hit) shown++;
      });
      $$("[data-filter-group]", scope).forEach((g) => (g.hidden = !$$("[data-filter-item]:not([hidden])", g).length));
      if (empty) empty.hidden = shown > 0;
    });
  });
  // Count how many stock fields are filled in
  $$("[data-count-form]").forEach((f) => {
    const out = $("[data-count-out]", f);
    const upd = () => { const n = $$("input[name^=qty_]", f).filter((i) => i.value !== "").length; if (out) out.textContent = n; };
    f.addEventListener("input", upd); upd();
  });

  // ---------------------------------------------------------------- tabs (client-side, links still work)
  $$("[role=tablist]").forEach((list) => {
    const tabs = $$("[role=tab]", list);
    list.addEventListener("keydown", (e) => {
      const i = tabs.indexOf(document.activeElement);
      if (i < 0) return;
      let j = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 : -1;
      if (j < 0 && e.key !== "ArrowLeft") return;
      e.preventDefault();
      j = (j + tabs.length) % tabs.length;
      tabs[j].focus();
    });
  });

  // ---------------------------------------------------------------- dropzone
  $$("[data-dropzone]").forEach((z) => {
    const input = $("input[type=file]", z);
    const name = $("[data-file-name]", z);
    const form = z.closest("form");
    ["dragenter", "dragover"].forEach((t) => z.addEventListener(t, (e) => { e.preventDefault(); z.classList.add("over"); }));
    ["dragleave", "drop"].forEach((t) => z.addEventListener(t, () => z.classList.remove("over")));
    z.addEventListener("drop", (e) => {
      e.preventDefault();
      if (e.dataTransfer.files.length) { input.files = e.dataTransfer.files; input.dispatchEvent(new Event("change")); }
    });
    input.addEventListener("change", () => {
      const f = input.files[0];
      if (!f) return;
      if (name) name.textContent = `${f.name} · ${(f.size / 1024).toFixed(0)} KB`;
      if (z.dataset.autosubmit !== undefined && form.checkValidity()) form.requestSubmit();
    });
  });

  // ---------------------------------------------------------------- offline
  const ob = $("[data-offline-banner]");
  function net() { if (ob) ob.hidden = navigator.onLine; }
  window.addEventListener("online", () => { net(); toast("You're back online."); });
  window.addEventListener("offline", net);
  net();
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
})();

// "Tell AnnaLedger" note box: dictate with the browser's speech recognition (Hindi or English), or pick a recorded voice note.
(function () {
  const form = document.querySelector("[data-note-form]");
  if (!form) return;
  const box = form.querySelector("[data-note-text]");
  const mic = form.querySelector("[data-note-mic]");
  const label = form.querySelector("[data-mic-label]");
  const audio = form.querySelector("[data-note-audio]");
  if (audio) audio.addEventListener("change", () => { if (audio.files.length) form.requestSubmit(); });
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR || !mic) return;
  mic.hidden = false;
  let rec = null;
  mic.addEventListener("click", () => {
    if (rec) { rec.stop(); return; }
    rec = new SR();
    rec.lang = navigator.language && navigator.language.startsWith("hi") ? "hi-IN" : "en-IN";
    rec.interimResults = true;
    rec.continuous = true;
    const before = box.value ? box.value.trim() + ", " : "";
    mic.setAttribute("aria-pressed", "true");
    label.textContent = "Listening… tap to stop";
    rec.onresult = (e) => {
      let said = "";
      for (let i = 0; i < e.results.length; i++) said += e.results[i][0].transcript;
      box.value = before + said;
    };
    rec.onend = () => { mic.setAttribute("aria-pressed", "false"); label.textContent = "Say it"; rec = null; box.focus(); };
    rec.onerror = () => { label.textContent = "Mic not available"; };
    rec.start();
  });
})();
