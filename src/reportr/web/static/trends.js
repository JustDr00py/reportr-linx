(() => {
  const MAX = 12, colors = ["#2563eb","#dc2626","#059669","#d97706","#7c3aed","#0891b2","#db2777","#4b5563","#65a30d","#9333ea","#0d9488","#ea580c"];
  const picker = document.getElementById("picker"), chartBox = document.getElementById("chart"), info = document.getElementById("info");
  let range = "24h", plot = null;
  const selected = () => [...picker.querySelectorAll("input:checked")].map(i => i.value).slice(0, MAX);
  function query() {
    const p = new URLSearchParams({points: selected().join(",")});
    const s = document.getElementById("start").value, e = document.getElementById("end").value;
    if (s && e && range === "custom") { p.set("start", s); p.set("end", e); } else p.set("range", range);
    return p.toString();
  }
  async function draw() {
    const ids = selected();
    document.getElementById("csv").href = "/trends.csv?" + query();
    const form = document.getElementById("saveView");
    if (form) { form.points.value = ids.join(","); form.range.value = range; }
    location.hash = ids.join(",");
    if (!ids.length) { chartBox.innerHTML = '<p class="muted" style="padding:20px">Pick one or more points.</p>'; return; }
    const response = await fetch("/api/trend?" + query());
    const data = await response.json();
    if (!response.ok) { info.textContent = data.error || "Error"; return; }
    // Align all series on the union of timestamps.
    const times = [...new Set(data.series.flatMap(s => s.t))].sort((a, b) => a - b);
    const index = new Map(times.map((t, i) => [t, i]));
    const columns = [times];
    const units = [];
    const series = [{}];
    data.series.forEach((s, n) => {
      const column = new Array(times.length).fill(null);
      s.t.forEach((t, i) => column[index.get(t)] = s.v[i]);
      columns.push(column);
      const unit = ["binary", "multistate"].includes(s.kind) ? "state" : (s.unit || "");
      if (!units.includes(unit)) units.push(unit);
      series.push({label: s.label + (s.unit ? ` (${s.unit})` : ""), stroke: colors[n % colors.length], width: 1.5,
                   scale: unit, spanGaps: false, paths: unit === "state" ? uPlot.paths.stepped({align: 1}) : undefined});
    });
    const axes = [{}].concat(units.map((u, i) => ({scale: u, label: u, side: i % 2 ? 1 : 3, grid: {show: i === 0}})));
    const scales = {x: {time: true}};
    units.forEach(u => scales[u] = {auto: true});
    if (plot) plot.destroy();
    chartBox.innerHTML = "";
    plot = new uPlot({width: chartBox.clientWidth - 16, height: 420, series, axes, scales,
                      cursor: {drag: {x: true, y: false}}}, columns, chartBox);
    const points = data.series.reduce((sum, s) => sum + s.t.length, 0);
    info.textContent = `${points.toLocaleString()} values · resolution ${data.resolution} (raw ≤ 6 h, 5-minute averages ≤ 10 days, hourly beyond) · times in your browser's time zone`;
  }
  picker.addEventListener("change", e => {
    if (selected().length > MAX) { e.target.checked = false; alert(`At most ${MAX} pens`); return; }
    draw();
  });
  document.getElementById("filter").addEventListener("input", e => {
    const q = e.target.value.toLowerCase();
    picker.querySelectorAll("label").forEach(l => l.style.display = l.dataset.text.includes(q) ? "" : "none");
  });
  document.querySelectorAll("button.range").forEach(b => b.addEventListener("click", () => { range = b.dataset.range; draw(); }));
  document.getElementById("apply").addEventListener("click", () => { range = "custom"; draw(); });
  document.querySelectorAll("a[data-view]").forEach(a => a.addEventListener("click", e => {
    e.preventDefault();
    const ids = a.dataset.view.split(",");
    picker.querySelectorAll("input").forEach(i => i.checked = ids.includes(i.value));
    range = a.dataset.range; draw();
  }));
  window.addEventListener("resize", () => plot && plot.setSize({width: chartBox.clientWidth - 16, height: 420}));
  if (location.hash.length > 1) {
    const ids = location.hash.slice(1).split(",");
    picker.querySelectorAll("input").forEach(i => i.checked = ids.includes(i.value));
    draw();
  }
})();
