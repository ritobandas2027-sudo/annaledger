// Ask AnnaLedger: the question screen, the recent questions in the sidebar, and the "/" shortcut.
// Answers come from POST /api/ask as structured blocks (see app/engine/ask.py) and are drawn here:
// the steps it checked, a "read" with confidence and sources, SVG charts, number tiles, lists,
// a choice with numbered options, and editable drafts that open in WhatsApp.
(function () {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const RECENT = "ask:recent";
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const md = (s) => esc(s).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
  const icon = (n, cls = "") => `<svg class="icon ${cls}" aria-hidden="true"><use href="#i-${n}"></use></svg>`;
  const wait = (ms) => new Promise((r) => setTimeout(r, reduce ? 0 : ms));
  const fmt = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 1 });

  // ------------------------------------------------------------ recent questions (every page)
  const recent = () => { try { return JSON.parse(localStorage.getItem(RECENT) || "[]"); } catch (e) { return []; } };
  function remember(q) {
    const list = [q, ...recent().filter((x) => x.toLowerCase() !== q.toLowerCase())].slice(0, 6);
    localStorage.setItem(RECENT, JSON.stringify(list));
    drawRecent();
  }
  function drawRecent() {
    const ul = $("[data-recent]");
    if (!ul) return;
    const list = recent();
    if (!list.length) return;
    ul.innerHTML = list.slice(0, 4).map((q) => `<li><a href="/ask?q=${encodeURIComponent(q)}" title="${esc(q)}">${esc(q)}</a></li>`).join("");
  }
  drawRecent();

  // "/" opens Ask from anywhere, unless you're typing
  document.addEventListener("keydown", (e) => {
    if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey) return;
    const t = e.target;
    if (t.closest && t.closest("input, textarea, select, [contenteditable]")) return;
    e.preventDefault();
    const input = $("[data-ask-input]");
    if (input) input.focus(); else location.href = "/ask";
  });

  const root = $("[data-ask]");
  if (!root) return;

  // ------------------------------------------------------------ the composer
  const form = $("[data-ask-form]", root);
  const input = $("[data-ask-input]", root);
  const send = $("[data-send]", root);
  const thread = $("[data-thread]", root);
  const hello = $("[data-hello]", root);
  const title = $("[data-ask-title]", root);
  let busy = false;
  let first = true;

  function grow() { input.style.height = "auto"; input.style.height = Math.min(160, input.scrollHeight) + "px"; send.disabled = !input.value.trim() || busy; }
  input.addEventListener("input", grow);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); } });
  form.addEventListener("submit", (e) => { e.preventDefault(); ask(input.value); });
  $$("[data-ask-q]", root).forEach((b) => b.addEventListener("click", () => ask(b.dataset.askQ)));
  $("[data-ask-new]", root).addEventListener("click", () => {
    $$(".msg-user, .msg-ai", thread).forEach((n) => n.remove());
    hello.hidden = false; first = true; title.textContent = "Ask AnnaLedger";
    history.replaceState(null, "", "/ask"); input.value = ""; grow(); input.focus();
  });

  async function ask(q) {
    q = (q || "").trim();
    if (!q || busy) return;
    busy = true; input.value = ""; grow();
    hello.hidden = true;
    remember(q);
    history.replaceState(null, "", "/ask?q=" + encodeURIComponent(q));
    $$(".choice:not(.done)", thread).forEach((c) => c.classList.add("done"));
    const u = document.createElement("div");
    u.className = "msg-user"; u.textContent = q;
    thread.appendChild(u);
    const ai = document.createElement("div");
    ai.className = "msg-ai";
    ai.innerHTML = `<div class="typing" aria-label="Working"><i></i><i></i><i></i></div>`;
    thread.appendChild(ai);
    u.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" });
    let res;
    try {
      const r = await fetch("/api/ask", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ q }) });
      if (!r.ok) throw new Error(r.status);
      res = await r.json();
    } catch (err) {
      ai.innerHTML = `<p class="say">${navigator.onLine ? "Something went wrong working that out. Try again in a moment." : "You're offline. Ask again when you're back online."}</p>`;
      busy = false; grow(); return;
    }
    title.textContent = res.title;
    await render(ai, res);
    busy = false; grow();
  }

  // ------------------------------------------------------------ drawing an answer
  async function render(ai, res) {
    ai.innerHTML = "";
    if (first && res.greeting && res.steps.length) { add(ai, `<p class="say">${esc(res.greeting)}</p>`); first = false; }
    if (res.steps.length) {
      const det = add(ai, `<details class="checked" open><summary>${icon("chevron-right")}<span data-lbl>Checking your data…</span></summary><ol>${
        res.steps.map((s) => `<li class="pending"><span class="st wait" aria-hidden="true"></span>${esc(s)}</li>`).join("")}</ol></details>`);
      const lis = $$("li", det);
      for (const li of lis) {
        li.classList.remove("pending");
        await wait(380);
        $(".st", li).className = "st done"; $(".st", li).innerHTML = icon("check");
      }
      $("[data-lbl]", det).textContent = `Checked your data · ${res.steps.length} steps`;
      await wait(250);
      det.open = false;
    }
    if (res.read) {
      const r = res.read;
      const el = add(ai, `<div class="read"><div class="top"><span class="who"><i></i>AnnaLedger's read</span>
        <span class="conf"><b>${Math.round(r.confidence * 100)}%</b> confident <span class="bar"><span></span></span></span></div>
        <p>${md(r.text)}</p>
        <div class="src">${r.sources.map((s) => `<span>${esc(s)}</span>`).join("")}</div>
        <div class="finds">${r.findings.map((f) => `<span class="find ${f.tone}">${f.tone === "ok" ? icon("check") : ""}${esc(f.label)}</span>`).join("")}</div></div>`);
      requestAnimationFrame(() => requestAnimationFrame(() => ($(".bar > span", el).style.width = Math.round(r.confidence * 100) + "%")));
      await wait(200);
    }
    for (const b of res.blocks) {
      const el = block(b);
      if (!el) continue;
      ai.appendChild(el);
      if (b.type === "chart") animateChart(el);
      await wait(160);
    }
    const tools = add(ai, `<div class="msg-tools"><button type="button" aria-label="Copy answer" data-copy>${icon("copy")}</button>
      <button type="button" aria-label="Helpful" aria-pressed="false" data-vote>${icon("thumb-up")}</button>
      <button type="button" aria-label="Not helpful" aria-pressed="false" data-vote>${icon("thumb-down")}</button></div>`);
    $("[data-copy]", tools).addEventListener("click", () => {
      const text = [res.title, ...$$(".say, .read p", ai).map((n) => n.textContent)].join("\n\n");
      navigator.clipboard?.writeText(text).then(() => window.toast && window.toast("Answer copied"));
    });
    $$("[data-vote]", tools).forEach((b) => b.addEventListener("click", () => {
      $$("[data-vote]", tools).forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
      window.toast && window.toast("Thanks. That helps tune the answers.");
    }));
    if (res.followups?.length) {
      const f = add(ai, `<div class="followups">${res.followups.map((q) => `<button type="button">${esc(q)}</button>`).join("")}</div>`);
      $$("button", f).forEach((b) => b.addEventListener("click", () => ask(b.textContent)));
    }
  }

  function add(parent, html) {
    const t = document.createElement("template");
    t.innerHTML = html.trim();
    const el = t.content.firstElementChild;
    parent.appendChild(el);
    return el;
  }
  function make(html) { const t = document.createElement("template"); t.innerHTML = html.trim(); return t.content.firstElementChild; }

  function block(b) {
    if (b.type === "text") return make(`<p class="say">${md(b.text)}</p>`);
    if (b.type === "kpis") return make(`<div class="kpis">${b.items.map((k) => `<div class="kpi ${k.tone || ""}"><span class="l">${esc(k.label)}</span>
      <span class="v">${esc(k.value)}</span><span class="n">${esc(k.note || "")}</span></div>`).join("")}</div>`);
    if (b.type === "list") return make(`<div class="alist">${b.title ? `<h4>${esc(b.title)}</h4>` : ""}<ul>${b.items.map((i) => `<li><span class="t">
      ${i.tag ? `<span class="chip label neutral">${esc(i.tag)}</span><br>` : ""}${esc(i.title)}${i.sub ? `<small>${esc(i.sub)}</small>` : ""}</span>
      ${i.value ? `<span class="v ${i.tone || ""}">${esc(i.value)}</span>` : ""}</li>`).join("")}</ul></div>`);
    if (b.type === "chart") return chart(b);
    if (b.type === "choice") return choice(b);
    if (b.type === "draft") return draft(b);
    return null;
  }

  // ------------------------------------------------------------ choices and drafts
  function choice(b) {
    const el = make(`<div class="choice"><div class="q"><i></i>${esc(b.question)}</div>${b.sub ? `<p class="sub">${esc(b.sub)}</p>` : ""}
      <div class="opts">${b.options.map((o, i) => `<button class="btn" type="button" data-i="${i}"><kbd>${i + 1}</kbd>${esc(o.label)}</button>`).join("")}</div></div>`);
    const run = (i) => {
      const o = b.options[i];
      if (!o || el.classList.contains("done")) return;
      el.classList.add("done");
      if (o.href) location.href = o.href;
      else if (o.ask) ask(o.ask);
      else if (o.reveal) {
        const d = $(`[data-draft="${o.reveal}"]`, el.parentElement);
        if (d) { d.hidden = false; d.classList.add("pop"); $("textarea", d).focus(); }
      } else if (o.post) {
        const f = document.createElement("form");
        f.method = "post"; f.action = o.post; f.hidden = true;
        Object.entries(o.fields || {}).forEach(([k, v]) => { const x = document.createElement("input"); x.name = k; x.value = v; f.appendChild(x); });
        document.body.appendChild(f); f.submit();
      } else if (o.dismiss) {
        el.parentElement.appendChild(make(`<p class="say pop">Okay, I'll leave it. I'll mention it again if it gets worse.</p>`));
      }
    };
    $$("[data-i]", el).forEach((btn) => btn.addEventListener("click", () => run(+btn.dataset.i)));
    el._run = run;
    return el;
  }
  document.addEventListener("keydown", (e) => {
    if (!/^[1-4]$/.test(e.key) || (e.target.closest && e.target.closest("input, textarea, select"))) return;
    const open = $$(".choice:not(.done)", thread).pop();
    if (open && open._run) { e.preventDefault(); open._run(+e.key - 1); }
  });

  function draft(b) {
    const el = make(`<div class="draft" data-draft="${esc(b.id)}" ${b.hidden ? "hidden" : ""}>
      <div class="h">${icon("whatsapp", "sm")}${esc(b.title)}${b.tag ? `<span class="chip ok">${esc(b.tag)}</span>` : ""}</div>
      <label class="sr-only" for="d-${esc(b.id)}">Message</label><textarea id="d-${esc(b.id)}">${esc(b.body)}</textarea>
      <div class="f"><button class="btn ghost" type="button" data-reject>Reject</button><button class="btn" type="button" data-copy>${icon("copy", "sm")}Copy</button>
      <button class="btn primary" type="button" data-accept>Open in WhatsApp${icon("arrow-right", "sm")}</button></div></div>`);
    const ta = $("textarea", el);
    $("[data-reject]", el).addEventListener("click", () => { el.remove(); });
    $("[data-copy]", el).addEventListener("click", () => navigator.clipboard?.writeText(ta.value).then(() => window.toast && window.toast("Message copied")));
    $("[data-accept]", el).addEventListener("click", () => window.open("https://wa.me/?text=" + encodeURIComponent(ta.value), "_blank", "noopener"));
    return el;
  }

  // ------------------------------------------------------------ charts (SVG, drawn from tokens via CSS)
  const TONE = { main: "var(--chart-1)", muted: "var(--chart-2)", bad: "var(--chart-3)", good: "var(--good)" };
  function unitFmt(v, unit) {
    if (v == null) return "–";
    if (unit === "₹") return "₹" + fmt.format(Math.round(v));
    if (unit === "%") return fmt.format(v) + "%";
    return fmt.format(v);
  }
  function chart(b) {
    const W = 640, H = 230, L = 44, R = b.target || b.end_labels ? 92 : 20, T = 22, B = 30;
    const n = b.labels.length;
    const all = b.series.flatMap((s) => s.data).filter((v) => v != null);
    if (b.target) all.push(b.target.value);
    const signed = b.series.some((s) => s.tone === "signed");
    let lo = Math.min(...all), hi = Math.max(...all);
    if (b.kind === "bar" || signed) { lo = Math.min(0, lo); hi = Math.max(0, hi); }
    else { const pad = (hi - lo) * 0.25 || Math.abs(hi) * 0.1 || 1; lo = Math.max(0, lo - pad); hi = hi + pad * 0.6; }
    if (hi === lo) hi = lo + 1;
    const x = (i) => L + (n === 1 ? (W - L - R) / 2 : (i * (W - L - R)) / (n - 1));
    const bw = Math.min(46, ((W - L - R) / n) * 0.55);
    const xb = (i) => L + ((i + 0.5) * (W - L - R)) / n;
    const y = (v) => T + (1 - (v - lo) / (hi - lo)) * (H - T - B);
    let s = "";
    for (let k = 0; k <= 3; k++) {
      const v = lo + ((hi - lo) * k) / 3;
      s += `<line class="grid" x1="${L}" x2="${W - R + 8}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end">${unitFmt(v, b.unit === "₹" ? "₹" : "")}</text>`;
    }
    const xs = b.kind === "bar" ? xb : x;
    const every = Math.ceil(n / 8);
    b.labels.forEach((l, i) => { if (i % every === 0 || i === n - 1) s += `<text x="${xs(i)}" y="${H - 8}" text-anchor="middle">${esc(l.length > 14 ? l.slice(0, 13) + "…" : l)}</text>`; });
    if (b.highlight && b.kind !== "bar") {
      const [a, c] = b.highlight; const x0 = x(a) - (W - L - R) / (2 * Math.max(1, n - 1)), x1 = x(c) + (W - L - R) / (2 * Math.max(1, n - 1));
      s = `<rect class="band" x="${Math.max(L, x0)}" y="${T - 6}" width="${Math.min(W - R, x1) - Math.max(L, x0)}" height="${H - T - B + 6}" rx="4"/>` + s;
    }
    if (b.target) {
      const ty = y(b.target.value);
      s += `<line class="tgt" x1="${L}" x2="${W - R + 4}" y1="${ty}" y2="${ty}"/>
        <g class="tgt-l"><rect x="${W - R + 8}" y="${ty - 10}" width="${R - 12}" height="20" rx="4"/><text x="${W - R + 8 + (R - 12) / 2}" y="${ty + 4}" text-anchor="middle">${esc(b.target.label.slice(0, 14))}</text></g>`;
    }
    if (b.kind === "bar") {
      b.series.forEach((se) => se.data.forEach((v, i) => {
        if (v == null) return;
        const tone = se.tone === "signed" ? (v >= 0 ? "var(--ai)" : "var(--chart-3)") : TONE[se.tone] || TONE.main;
        const y0 = y(0), y1 = y(v);
        s += `<rect class="bar" x="${xb(i) - bw / 2}" y="${Math.min(y0, y1)}" width="${bw}" height="${Math.max(1, Math.abs(y1 - y0))}" rx="3" fill="${tone}" style="transform-origin:${xb(i)}px ${y0}px"/>
          <text class="v" x="${xb(i)}" y="${v >= 0 ? y1 - 6 : y1 + 14}" text-anchor="middle">${(se.tone === "signed" && v > 0 ? "+" : "") + unitFmt(v, b.unit)}</text>`;
      }));
    } else {
      b.series.forEach((se, si) => {
        const pts = se.data.map((v, i) => (v == null ? null : [x(i), y(v)]));
        let d = "", on = false;
        pts.forEach((p) => { if (!p) { on = false; return; } d += (on ? "L" : "M") + p[0].toFixed(1) + " " + p[1].toFixed(1); on = true; });
        const col = TONE[se.tone] || TONE.main;
        s += `<path class="draw" d="${d}" fill="none" stroke="${col}" stroke-width="${si === 0 ? 2.25 : 1.75}" stroke-linejoin="round" stroke-linecap="round" ${se.tone === "muted" ? 'stroke-dasharray="5 4"' : ""}/>`;
        const showVals = n <= 10 && si === 0;
        pts.forEach((p, i) => {
          if (!p) return;
          if (n <= 14) s += `<circle class="dot" cx="${p[0]}" cy="${p[1]}" r="3" fill="var(--surface)" stroke="${col}" stroke-width="2" style="animation-delay:${0.3 + i * 0.07}s"/>`;
          if (showVals) s += `<text class="v dot" x="${p[0]}" y="${p[1] - 9}" text-anchor="middle" style="animation-delay:${0.3 + i * 0.07}s">${unitFmt(se.data[i], b.unit)}</text>`;
        });
        if (b.end_labels) {
          const li = se.data.map((v, i) => (v == null ? -1 : i)).filter((i) => i >= 0).pop();
          if (li != null) s += `<text class="v" x="${x(li) + 8}" y="${y(se.data[li]) + 4 + (si ? 12 : 0)}">${unitFmt(se.data[li], b.unit)}</text>`;
        }
      });
    }
    const legend = b.series.length > 1 ? `<div class="lg">${b.series.map((se) => `<span><i style="background:${TONE[se.tone] || TONE.main}"></i>${esc(se.label)}</span>`).join("")}</div>` : "";
    const sr = `<table class="sr-only"><caption>${esc(b.title)}</caption><tr><th>Label</th>${b.series.map((se) => `<th>${esc(se.label)}</th>`).join("")}</tr>${
      b.labels.map((l, i) => `<tr><td>${esc(l)}</td>${b.series.map((se) => `<td>${unitFmt(se.data[i], b.unit)}</td>`).join("")}</tr>`).join("")}</table>`;
    return make(`<figure class="viz" style="margin:0"><h4>${esc(b.title)}</h4>${legend}
      <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(b.title)}">${s}</svg>${sr}
      ${b.note ? `<p class="note ${b.note.tone}">${esc(b.note.text)}</p>` : ""}</figure>`);
  }
  function animateChart(el) {
    if (reduce) return;
    $$("path.draw", el).forEach((p) => { const len = Math.ceil(p.getTotalLength()); p.style.setProperty("--len", len); });
    $$("rect.bar", el).forEach((r, i) => r.animate([{ transform: "scaleY(0)" }, { transform: "scaleY(1)" }],
      { duration: 700, delay: 120 + i * 60, easing: "cubic-bezier(.22,1,.36,1)", fill: "backwards" }));
  }

  // ------------------------------------------------------------ voice (Web Speech API, where the browser has it)
  const mic = $("[data-mic]", root);
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) mic.hidden = true;
  else {
    const pill = $("[data-listening]", root), said = $("[data-said]", root);
    let rec = null, text = "";
    mic.addEventListener("click", () => {
      if (rec) { rec.stop(); return; }
      rec = new SR();
      rec.lang = document.documentElement.lang === "hi" ? "hi-IN" : "en-IN";
      rec.interimResults = true; rec.continuous = false;
      text = ""; said.textContent = "Say your question"; pill.hidden = false; mic.setAttribute("aria-pressed", "true");
      rec.onresult = (e) => {
        text = Array.from(e.results).map((r) => r[0].transcript).join(" ");
        const w = text.split(" "); const last = w.pop();
        said.innerHTML = esc(w.join(" ")) + " <em>" + esc(last) + "</em>";
      };
      rec.onend = () => {
        pill.hidden = true; mic.setAttribute("aria-pressed", "false"); rec = null;
        if (text.trim()) ask(text);
      };
      rec.onerror = () => { said.textContent = "Couldn't hear that. Try again, or type."; };
      rec.start();
    });
  }

  // ------------------------------------------------------------ start
  grow();
  if (root.dataset.initialQ) ask(root.dataset.initialQ);
  else if (matchMedia("(min-width: 960px)").matches) input.focus();
})();
