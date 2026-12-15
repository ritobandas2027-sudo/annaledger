// Chart.js styling taken from the design tokens (DESIGN.md), so charts follow light and dark mode.
// Series colours are fixed by role: 1 = AnnaLedger / main measure, 2 = the kitchen's own plan or
// context (warm grey), 3 = a third category only when unavoidable. Validated with the dataviz checker.
(function () {
  const charts = [];
  const css = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
  const fmt = new Intl.NumberFormat("en-IN");

  function palette() {
    return { series: [css("--chart-1"), css("--chart-2"), css("--chart-3")], ink: css("--ink"), muted: css("--ink-2"),
             grid: css("--chart-grid"), surface: css("--surface"), font: css("--font") };
  }

  function options(p, unit, stacked) {
    const tick = (v) => (unit === "₹" ? "₹" + fmt.format(v) : fmt.format(v) + (unit === "%" ? "%" : ""));
    return {
      responsive: true, maintainAspectRatio: false,
      animation: matchMedia("(prefers-reduced-motion: reduce)").matches ? false : { duration: 300 },
      interaction: { mode: "index", intersect: false },
      layout: { padding: { top: 4 } },
      plugins: {
        legend: { display: false },  // legends are HTML, next to the chart, so text uses text tokens
        tooltip: {
          backgroundColor: p.ink, titleColor: p.surface, bodyColor: p.surface, padding: 10, cornerRadius: 8,
          boxPadding: 4, usePointStyle: true, titleFont: { family: p.font, weight: "700" }, bodyFont: { family: p.font },
          callbacks: { label: (c) => ` ${c.dataset.label}: ${c.parsed.y == null ? "–" : tick(c.parsed.y)}` },
        },
      },
      scales: {
        x: { stacked: !!stacked, grid: { display: false }, border: { color: p.grid },
             ticks: { color: p.muted, maxRotation: 0, autoSkip: true, maxTicksLimit: 6, font: { family: p.font, size: 11 } } },
        y: { stacked: !!stacked, beginAtZero: true, grid: { color: p.grid }, border: { display: false },
             ticks: { color: p.muted, maxTicksLimit: 5, font: { family: p.font, size: 11 }, callback: tick } },
      },
    };
  }

  function build(el, kind, labels, series, unit, stacked) {
    const p = palette();
    const datasets = series.map((s) => {
      const c = p.series[s.color ?? 0];
      return kind === "line"
        ? { label: s.label, data: s.data, borderColor: c, backgroundColor: c, borderWidth: s.color === 1 ? 2 : 2.5,
            borderDash: s.color === 1 ? [5, 4] : [], pointRadius: 0, pointHoverRadius: 5, pointHoverBorderWidth: 2,
            pointHoverBorderColor: p.surface, tension: 0.25, cubicInterpolationMode: "monotone", spanGaps: true }
        : { label: s.label, data: s.data, backgroundColor: c, borderColor: p.surface, borderWidth: stacked ? { top: 2 } : 0,
            borderRadius: 4, borderSkipped: "bottom", maxBarThickness: 18, categoryPercentage: 0.8, barPercentage: 0.9 };
    });
    return new Chart(el, { type: kind, data: { labels, datasets }, options: options(p, unit, stacked) });
  }

  window.drawChart = function (el, kind, labels, series, unit, stacked) {
    if (!el || typeof Chart === "undefined") return;
    const spec = { el, kind, labels, series, unit, stacked };
    spec.chart = build(el, kind, labels, series, unit, stacked);
    charts.push(spec);
  };
  document.addEventListener("themechange", () => charts.forEach((s) => {
    s.chart.destroy(); s.chart = build(s.el, s.kind, s.labels, s.series, s.unit, s.stacked);
  }));
})();
