/* Карта одной съёмки: предложенные координаты и опорные точки трека.
 *
 * Отдельный файл, а не ветка в map.js: там карта отвечает на вопрос «где
 * фотографии», здесь — на вопрос «насколько можно верить этому предложению».
 * Общего между ними только Leaflet, и объединение свело бы обе задачи к набору
 * условий внутри одной функции.
 *
 * Главное здесь — круг неопределённости. Координата, напечатанная с пятью
 * знаками после запятой, выглядит как измерение; круг в двести метров вокруг
 * той же цифры возвращает ей её настоящий смысл.
 */
(function () {
  "use strict";

  var node = document.getElementById("geo-map");
  if (!node || typeof L === "undefined") { return; }

  var status = document.getElementById("geo-map-status");

  var map = L.map(node, { attributionControl: true });
  map.attributionControl.setPrefix("");

  // Подложка включается только явным значением, как в map.js и trip.js:
  // отсутствующий атрибут означает «тайлов нет», а не запрос по `undefined`
  // (ревью 2026-10-26).
  if (node.dataset.tiles && node.dataset.tiles !== "none") {
    L.tileLayer(node.dataset.tileUrl, {
      maxZoom: 19,
      attribution: "Подложка © участники OpenStreetMap"
    }).addTo(map);
  }

  // Подсказка — узлом с textContent, а не строкой: строку Leaflet 1.9.4 кладёт
  // в innerHTML (Tooltip._updateContent), и имя файла становилось разметкой.
  // Скрипт оттуда не выполнится (CSP script-src 'self'), но `&lt;` в имени
  // показывалось бы как `<` — строковой сборки разметки в проекте нет и здесь.
  function label(text) {
    var span = document.createElement("span");
    span.textContent = text;
    return span;
  }

  function draw(data) {
    var shapes = [];

    data.frames.forEach(function (frame) {
      var centre = [frame.latitude, frame.longitude];
      // Круг рисуется первым: точка обязана остаться поверх него, иначе
      // предложение с большой неопределённостью просто спрячет само себя.
      shapes.push(L.circle(centre, {
        radius: frame.uncertainty_m, color: "#3a7ca5", weight: 1,
        fillOpacity: 0.06
      }).addTo(map));

      var dot = L.circleMarker(centre, {
        radius: 5, weight: 1, color: "#1f4e79", fillColor: "#3a7ca5",
        fillOpacity: 0.9
      }).addTo(map);
      dot.bindTooltip(label(frame.name + " · " + (frame.taken_at || "").slice(0, 19) +
        " · ±" + Math.round(frame.uncertainty_m) + " м"));
      dot.on("click", function () {
        window.location.href = node.dataset.media + "/" + frame.media_id;
      });
      shapes.push(dot);
    });

    // Опорные точки трека — ромбы, а не кружки: они наблюдены, а не вычислены,
    // и обязаны отличаться от предложений формой, а не только цветом.
    var anchors = data.anchors.map(function (anchor) {
      var mark = L.marker([anchor.latitude, anchor.longitude], {
        icon: L.divIcon({ className: "track-anchor", iconSize: [12, 12] })
      }).addTo(map);
      mark.bindTooltip(label("опорная точка трека, " + anchor.role));
      shapes.push(mark);
      return [anchor.latitude, anchor.longitude];
    });

    if (anchors.length > 1) {
      shapes.push(L.polyline(anchors, { color: "#d1495b", weight: 2,
        dashArray: "6 4" }).addTo(map));
    }

    if (shapes.length) {
      map.fitBounds(L.featureGroup(shapes).getBounds(),
                    { padding: [30, 30], maxZoom: 17 });
    }

    if (!status) { return; }
    if (!data.anchors.length) {
      status.textContent = "Опорных точек трека у этой съёмки нет: координата " +
        "получена одной точкой на всю съёмку.";
      return;
    }
    var worst = data.frames.reduce(function (top, frame) {
      return Math.max(top, frame.uncertainty_m);
    }, 0);
    status.textContent = "Опорных точек трека: " + data.anchors.length +
      ". Худшая неопределённость по съёмке: " + Math.round(worst) + " м.";
  }

  fetch(node.dataset.points, { credentials: "same-origin" })
    .then(function (response) {
      if (!response.ok) { throw new Error("ответ " + response.status); }
      return response.json();
    })
    .then(draw)
    .catch(function (error) {
      if (status) { status.textContent = "Карта не загрузилась: " + error.message; }
    });
})();
