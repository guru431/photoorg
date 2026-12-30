document.querySelectorAll("details[data-geo-picker]").forEach((details) => {
  if (!window.L) return;
  const form = details.closest("form");
  const canvas = details.querySelector("[data-picker-map]");
  const field = (name) => form.elements.namedItem(name);
  const radius = field("radius");
  const coords = field("coords");
  const lat = field("lat");
  const lon = field("lon");
  const tools = details.querySelector("[data-picker-tools]");
  const fixed = details.hasAttribute("data-fixed");
  let map;
  let circle;
  const number = (raw) => raw?.trim() ? Number(raw.trim().replace(",", ".")) : NaN;
  const valid = (a, b) => Number.isFinite(a) && Math.abs(a) <= 90 &&
                           Number.isFinite(b) && Math.abs(b) <= 180;

  function draw(point, center) {
    const [a, b] = point;
    if (!valid(a, b)) return;
    if (circle) circle.remove();
    const meters = number(radius.value);
    circle = L.circle(point, {radius: meters > 0 ? meters : 1}).addTo(map);
    if (center) map.setView(point, Math.max(map.getZoom(), 12));
  }

  function select(point, center = false) {
    if (fixed) return;
    const [a, b] = point;
    lat.value = a.toFixed(7);
    lon.value = b.toFixed(7);
    coords.value = "";
    draw(point, center);
  }

  function current() {
    const a = number(lat?.value || details.dataset.lat);
    const b = number(lon?.value || details.dataset.lon);
    return valid(a, b) ? [a, b] : null;
  }

  details.addEventListener("toggle", () => {
    if (!details.open) return;
    if (!map) {
      canvas.hidden = false;
      if (tools) tools.hidden = false;
      const location = current();
      map = L.map(canvas).setView(location || [55.75, 37.61], location ? 12 : 4);
      if (details.dataset.tiles) L.tileLayer(details.dataset.tiles).addTo(map);
      if (location) draw(location, false);
      if (!fixed) map.on("click", (event) => {
        const point = event.latlng.wrap();
        select([point.lat, point.lng]);
      });
    }
    map.invalidateSize();
  });

  [radius, lat, lon].filter(Boolean).forEach((input) => {
    input.addEventListener("input", () => {
      const point = current();
      if (map && point) draw(point, input !== radius);
    });
  });
  if (fixed) return;

  const query = details.querySelector("[data-picker-query]");
  const output = details.querySelector("[data-picker-results]");
  let pending;
  async function search(q, onlyPoint = false) {
    pending?.abort();
    pending = new AbortController();
    if (!q.trim()) return;
    output.textContent = "Поиск…";
    try {
      const response = await fetch(details.dataset.search, {
        method: "POST",
        body: new URLSearchParams({q, csrf: details.dataset.csrf}),
        signal: pending.signal,
      });
      if (!response.ok) throw new Error("Поиск недоступен");
      const {results, problem} = await response.json();
      output.replaceChildren();
      if (onlyPoint && results[0]?.kind === "point") {
        select([results[0].lat, results[0].lon], true);
        return;
      }
      if (!results.length) output.textContent = problem || "Совпадений нет";
      for (const result of results) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = result.subtitle ? result.title + " · " + result.subtitle : result.title;
        button.addEventListener("click", () => select([result.lat, result.lon], true));
        output.append(button);
      }
    } catch (error) {
      if (error.name !== "AbortError") output.textContent = "Офлайн-поиск недоступен.";
    }
  }
  details.querySelector("[data-picker-search]").addEventListener("click", () => search(query.value));
  query.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    search(query.value);
  });
  coords.addEventListener("change", () => { if (map) search(coords.value, true); });
});
