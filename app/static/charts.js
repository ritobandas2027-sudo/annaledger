// Shared Chart.js styling: fixed categorical order, thin marks, recessive grid, hover tooltips.
const SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600"];
const INK = "#1d2320", MUTED = "#667069", GRID = "#ecebe6";

function baseOptions(yLabel, stacked) {
  return {
    responsive: true, maintainAspectRatio: false, animation: false,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { position: "top", align: "start", labels: { color: INK, boxWidth: 12, boxHeight: 12, usePointStyle: true } },
      tooltip: { backgroundColor: "#16201b", padding: 10, titleColor: "#fff", bodyColor: "#e6ece8" },
    },
    scales: {
      x: { stacked: !!stacked, grid: { display: false }, ticks: { color: MUTED, maxRotation: 0, autoSkip: true, maxTicksLimit: 10 } },
      y: { stacked: !!stacked, beginAtZero: true, grid: { color: GRID }, border: { display: false },
           ticks: { color: MUTED }, title: { display: !!yLabel, text: yLabel, color: MUTED } },
    },
  };
}

function lineChart(el, labels, series, yLabel) {
  return new Chart(el, {
    type: "line",
    data: { labels, datasets: series.map((s, i) => ({ label: s.label, data: s.data, borderColor: SERIES[i], backgroundColor: SERIES[i],
      borderWidth: 2, pointRadius: 0, pointHoverRadius: 5, tension: 0.25, spanGaps: true })) },
    options: baseOptions(yLabel, false),
  });
}

function barChart(el, labels, series, yLabel, stacked) {
  const single = series.length === 1;
  const opts = baseOptions(yLabel, stacked);
  if (single) opts.plugins.legend.display = false;
  return new Chart(el, {
    type: "bar",
    data: { labels, datasets: series.map((s, i) => ({ label: s.label, data: s.data, backgroundColor: SERIES[i],
      borderColor: "#fff", borderWidth: stacked ? { top: 2 } : 0, borderRadius: 4, borderSkipped: "bottom",
      maxBarThickness: 22 })) },
    options: opts,
  });
}
