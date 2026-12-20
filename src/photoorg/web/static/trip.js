/* Маршрут поездки: линия по подтверждённым точкам и остановки.
 *
 * Отдельный файл, а не ветка в map.js: там карта отвечает на вопрос «где
 * фотографии» и группирует точки сеткой, здесь — на вопрос «куда мы ехали», и
 * порядок точек во времени как раз и есть ответ. Группировка его уничтожила бы.
 *
 * Точки приходят в атрибуте элемента, а не отдельным запросом: их предел —
 * две тысячи, они уже отобраны на сервере (подтверждённые, вне скрытых
 * геозон), и второй круговой поход в сеть ради того же набора ничего не даёт.
 *
 * Приходят они **отрезками**, и каждый рисуется своей ломаной. Одна ломаная по
 * плоскому списку соединяла соседей прямой линией через выброшенную скрытую
 * зону: точки не было, а линия шла прямо к дому — то есть зона не скрывала
 * ничего (воспроизведение 2026-08-09).
 */
(function () {
  "use strict";

  var node = document.getElementById("map");
  if (!node || typeof L === "undefined") { return; }

  var segments;
  try {
    segments = JSON.parse(node.dataset.segments || "[]");
  } catch (error) {
    return;
  }
  var drawable = segments.filter(function (segment) {
    return segment && segment.length >= 2;
  });
  if (!drawable.length) { return; }

  var map = L.map(node, { attributionControl: true });
  map.attributionControl.setPrefix("");
  if (node.dataset.tiles && node.dataset.tiles !== "none" && node.dataset.tileUrl) {
    L.tileLayer(node.dataset.tileUrl, {
      maxZoom: 19,
      attribution: "Подложка © участники OpenStreetMap"
    }).addTo(map);
  }

  var bounds = null;
  drawable.forEach(function (segment) {
    var line = segment.map(function (point) { return [point.lat, point.lon]; });
    var route = L.polyline(line, { color: "#1f4e79", weight: 3 }).addTo(map);
    bounds = bounds ? bounds.extend(route.getBounds()) : route.getBounds();
  });

  // Начало и конец помечаются отдельно: без них линия не говорит, в какую
  // сторону ехали, а это первое, что человек спрашивает у маршрута. Берутся
  // концы всего маршрута, а не каждого отрезка: разрыв — это про зону, и
  // подписывать его «конец» значило бы сообщать, где зона.
  var first = drawable[0][0];
  var lastSegment = drawable[drawable.length - 1];
  [[first, "начало"], [lastSegment[lastSegment.length - 1], "конец"]]
    .forEach(function (pair) {
      // Подсказка — узлом с textContent: строку Leaflet кладёт в innerHTML, как
      // и в geo-map.js (ревью 2026-10-25). Дата из базы разметкой быть не
      // должна, но и полагаться на её форму здесь незачем.
      var label = document.createElement("span");
      label.textContent = pair[1] + " · " + (pair[0].taken_at || "").slice(0, 16);
      L.circleMarker([pair[0].lat, pair[0].lon], {
        radius: 6, weight: 2, color: "#1f4e79", fillColor: "#ffffff",
        fillOpacity: 1
      }).addTo(map).bindTooltip(label);
    });

  map.fitBounds(bounds, { padding: [30, 30], maxZoom: 15 });
})();
