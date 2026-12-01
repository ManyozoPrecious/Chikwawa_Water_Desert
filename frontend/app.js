/* Chikwawa water deserts - front end
 *
 * Expected API (FastAPI/Flask), all GET, all return JSON:
 *   /api/tas                                 -> ["TA Ngabu", ...]
 *   /api/boundaries?ta=                      -> GeoJSON TA outlines
 *   /api/water-points?ta=&status=all         -> GeoJSON FeatureCollection (Points)
 *   /api/coverage?radius=500&ta=             -> GeoJSON geometry or Feature (served area)
 *   /api/deserts?radius=500&ta=              -> GeoJSON geometry or Feature (unserved area)
 *   /api/priority?radius=500&ta=&limit=10&sort=buildings|distance
 *                                            -> [{name, ta, building_count, dist_m, lat, lon}, ...]
 *   /api/stats?radius=500&ta=                -> {served_pct, villages_unserved, buildings_unserved,
 *                                                boreholes_functional}
 *   /api/nearest?lat=&lon=                   -> {name, dist_m, lat, lon}
 */

const API_BASE = "http://localhost:8000/api";
const CHIKWAWA_CENTER = [-16.22, 34.68];
const CHIKWAWA_ZOOM = 10;

/* ---------- Map setup ---------- */

const map = L.map("map").setView(CHIKWAWA_CENTER, CHIKWAWA_ZOOM);

L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  attribution: "&copy; OpenStreetMap contributors"
}).addTo(map);

const layers = {
  boundaries: L.geoJSON(null, {
    style: { color: "#14303a", weight: 1.5, fill: false, opacity: 0.8 },
    onEachFeature: (f, layer) => layer.bindTooltip(esc((f.properties || {}).name || ""), { sticky: true })
  }),
  coverage: L.geoJSON(null, {
    style: { color: "#3a9d8f", weight: 1, fillColor: "#3a9d8f", fillOpacity: 0.35 }
  }),
  deserts: L.geoJSON(null, {
    style: { color: "#c2410c", weight: 1, fillColor: "#c2410c", fillOpacity: 0.5 }
  }),
  points: L.geoJSON(null, {
    pointToLayer: (feature, latlng) =>
      feature.properties && feature.properties.status === "functional"
        ? L.circleMarker(latlng, { radius: 6, color: "#fff", weight: 1.5, fillColor: "#1b5e8c", fillOpacity: 1 })
        : L.circleMarker(latlng, { radius: 6, color: "#c2410c", weight: 2, fillColor: "#fff", fillOpacity: 1 }),
    onEachFeature: (feature, layer) => {
      const p = feature.properties || {};
      layer.bindPopup(
        `<strong>${esc(p.name || "Unnamed water point")}</strong><br>` +
        `Status: ${esc(p.status_detail || p.status || "unknown")}<br>` +
        `TA: ${esc(p.ta || "unknown")}<br>` +
        `Source: ${esc(p.source || "unknown")}`
      );
    }
  }),
  query: L.layerGroup()   // click-to-query line and marker
};

// Draw order: coverage under deserts under points, TA outlines on top of the fills
layers.coverage.addTo(map);
layers.deserts.addTo(map);
layers.boundaries.addTo(map);
layers.points.addTo(map);
layers.query.addTo(map);

/* ---------- DOM references ---------- */

const el = {
  ta: document.getElementById("ta"),
  radius: document.getElementById("radius"),
  radiusOut: document.getElementById("radiusOut"),
  run: document.getElementById("run"),
  status: document.getElementById("status"),
  stats: document.getElementById("stats"),
  stServed: document.getElementById("stServed"),
  stVillages: document.getElementById("stVillages"),
  stPeople: document.getElementById("stPeople"),
  priorityHead: document.getElementById("priorityHead"),
  rank: document.getElementById("rank"),
  rankLabel: document.getElementById("rankLabel"),
  priority: document.getElementById("priority"),
  toggles: {
    points: document.getElementById("lyrPoints"),
    coverage: document.getElementById("lyrCoverage"),
    deserts: document.getElementById("lyrDeserts")
  }
};

/* ---------- Helpers ---------- */

function esc(value) {
  const d = document.createElement("div");
  d.textContent = String(value);
  return d.innerHTML;
}

async function getJSON(path, params = {}) {
  const qs = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => {
    if (v !== "" && v !== null && v !== undefined) qs.set(k, v);
  });
  const res = await fetch(`${API_BASE}${path}?${qs}`);
  if (!res.ok) throw new Error(`${path} returned ${res.status}`);
  return res.json();
}

function setStatus(message, isError = false) {
  el.status.textContent = message;
  el.status.classList.toggle("error", isError);
}

function formatDistance(m) {
  return m >= 1000 ? `${(m / 1000).toFixed(2)} km` : `${Math.round(m)} m`;
}

function replaceLayer(layer, geojson) {
  layer.clearLayers();
  if (geojson) layer.addData(geojson);
}

/* ---------- Analysis ---------- */

async function runAnalysis() {
  const radius = el.radius.value;
  const ta = el.ta.value;

  el.run.disabled = true;
  setStatus("Running analysis...");
  layers.query.clearLayers();

  try {
    const [points, boundaries, coverage, deserts, stats, priority] = await Promise.all([
      getJSON("/water-points", { ta, status: "all" }),
      getJSON("/boundaries", { ta }),
      getJSON("/coverage", { radius, ta }),
      getJSON("/deserts", { radius, ta }),
      getJSON("/stats", { radius, ta }),
      getJSON("/priority", { radius, ta, limit: 10, sort: el.rank.value })
    ]);

    replaceLayer(layers.boundaries, boundaries);
    replaceLayer(layers.points, points);
    replaceLayer(layers.coverage, coverage);
    replaceLayer(layers.deserts, deserts);

    renderStats(stats);
    renderPriority(priority);

    const bounds = layers.boundaries.getBounds();
    if (bounds.isValid()) map.fitBounds(bounds, { padding: [20, 20] });

    const working = points.features.filter((f) => f.properties.status === "functional").length;
    const broken = points.features.length - working;
    setStatus(
      `${radius} m walking distance. ${working} working and ${broken} broken boreholes ` +
      `in or near this area (${stats.boreholes_functional} working ones in range).`
    );
  } catch (err) {
    console.error(err);
    setStatus("Could not reach the analysis server. Check that the back end is running.", true);
  } finally {
    el.run.disabled = false;
  }
}

function renderStats(s) {
  el.stats.hidden = false;
  el.stServed.textContent = `${Number(s.served_pct).toFixed(0)}%`;
  el.stVillages.textContent = s.villages_unserved;
  el.stPeople.textContent = Number(s.buildings_unserved).toLocaleString();
}

function renderPriority(rows) {
  const tbody = el.priority.querySelector("tbody");
  tbody.innerHTML = "";

  rows.forEach((r) => {
    const tr = document.createElement("tr");

    const nameCell = document.createElement("td");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = r.name || "Unnamed village";
    btn.addEventListener("click", () => {
      map.flyTo([r.lat, r.lon], 14);
      L.popup()
        .setLatLng([r.lat, r.lon])
        .setContent(
          `<strong>${esc(r.name || "Unnamed village")}</strong><br>` +
          `${esc(formatDistance(r.dist_m))} to the nearest working borehole` +
          (r.building_count ? `<br>${Number(r.building_count).toLocaleString()} buildings` : "")
        )
        .openOn(map);
    });
    nameCell.appendChild(btn);

    const taCell = document.createElement("td");
    taCell.textContent = (r.ta || "").replace(/^S?TA /, "");

    const bldCell = document.createElement("td");
    bldCell.className = "num";
    bldCell.textContent = Number(r.building_count || 0).toLocaleString();

    const distCell = document.createElement("td");
    distCell.className = "num";
    distCell.textContent = formatDistance(r.dist_m);

    tr.append(nameCell, taCell, bldCell, distCell);
    tbody.appendChild(tr);
  });

  el.priorityHead.hidden = rows.length === 0;
  el.rank.hidden = rows.length === 0;
  el.rankLabel.hidden = rows.length === 0;
  el.priority.hidden = rows.length === 0;
}

/* ---------- Click-to-query: nearest working borehole ---------- */

map.on("click", async (e) => {
  const { lat, lng } = e.latlng;
  try {
    const n = await getJSON("/nearest", { lat, lon: lng });
    layers.query.clearLayers();

    L.polyline([[lat, lng], [n.lat, n.lon]], {
      color: "#14303a", weight: 2, dashArray: "6 6"
    }).addTo(layers.query);

    L.marker([lat, lng])
      .addTo(layers.query)
      .bindPopup(
        `Nearest working borehole:<br><strong>${esc(n.name || "Unnamed")}</strong><br>` +
        `${esc(formatDistance(n.dist_m))} away`
      )
      .openPopup();
  } catch (err) {
    console.error(err);
    setStatus("Could not look up the nearest borehole.", true);
  }
});

/* ---------- Controls ---------- */

el.radius.addEventListener("input", () => {
  el.radiusOut.textContent = `${el.radius.value} m`;
});
// The analysis only runs when "Run analysis" is pressed. Changing a setting just
// tells the user the results on screen are out of date.
function markStale() {
  if (el.stats.hidden && el.priority.hidden) return;   // nothing on screen yet
  setStatus("Settings changed. Press \"Run analysis\" to update the map and results.");
}
el.radius.addEventListener("change", markStale);
el.ta.addEventListener("change", markStale);
el.rank.addEventListener("change", markStale);
el.run.addEventListener("click", runAnalysis);

Object.entries(el.toggles).forEach(([name, box]) => {
  box.addEventListener("change", () => {
    if (box.checked) layers[name].addTo(map);
    else map.removeLayer(layers[name]);
  });
});

async function init() {
  try {
    const tas = await getJSON("/tas");
    tas.forEach((name) => {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      el.ta.appendChild(opt);
    });
    // Show the TA outlines so the map is not blank, but do not run the analysis.
    replaceLayer(layers.boundaries, await getJSON("/boundaries", {}));
    const b = layers.boundaries.getBounds();
    if (b.isValid()) map.fitBounds(b, { padding: [20, 20] });
    setStatus("Choose a TA and walking distance, then press \"Run analysis\".");
  } catch (err) {
    console.error(err);
    setStatus("Could not reach the analysis server. Check that the back end is running.", true);
  }
}

init();
