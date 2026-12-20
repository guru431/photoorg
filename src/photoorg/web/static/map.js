/* Карта точек съёмки. Единственный собственный скрипт интерфейса.
 *
 * Правила, которых он придерживается:
 *
 *  - никаких встроенных обработчиков в разметке: политика безопасности не
 *    содержит 'unsafe-inline', и добавлять его ради удобства нельзя — это
 *    открыло бы исполнение любой строки, попавшей на страницу из базы;
 *  - настройки приходят из data-атрибутов, а не из сгенерированного на сервере
 *    куска кода. Сгенерированный скрипт снова потребовал бы 'unsafe-inline';
 *  - точки группирует сервер. Здесь только рисование и один запрос на движение
 *    карты, ограниченный по частоте.
 */
(function () {
  "use strict";

  var node = document.getElementById("map");
  if (!node || typeof L === "undefined") { return; }

  var status = document.getElementById("map-status");
  var limit = parseInt(node.dataset.maxFeatures, 10) || 2000;

  // Ниже этого числа фигур подписи показываются постоянно. Выше — только по
  // наведению: две тысячи постоянных подписей перекрывают друг друга и
  // превращают карту в сплошной текст.
  var LABELS_UNTIL = 150;

  var map = L.map(node, { attributionControl: true });
  map.attributionControl.setPrefix("");

  // Та же проверка, что в geo-map.js и trip.js: нет атрибута — нет подложки.
  if (node.dataset.tiles && node.dataset.tiles !== "none" && node.dataset.tileUrl) {
    L.tileLayer(node.dataset.tileUrl, {
      maxZoom: 19,
      // Адрес ведёт в это же приложение: тайлы идут через свой прокси с кэшем,
      // браузер к стороннему хосту не обращается.
      attribution: "Подложка © участники OpenStreetMap"
    }).addTo(map);
  }

  map.fitBounds([
    [parseFloat(node.dataset.south), parseFloat(node.dataset.west)],
    [parseFloat(node.dataset.north), parseFloat(node.dataset.east)]
  ], { padding: [20, 20], maxZoom: 15 });

  var layer = L.layerGroup().addTo(map);
  var pending = null;
  var timer = null;

  function radiusOf(count) {
    return Math.min(22, 6 + 5 * Math.log10(count));
  }

  function draw(data) {
    layer.clearLayers();
    var labels = data.features.length <= LABELS_UNTIL;

    data.features.forEach(function (feature) {
      var lon = feature.geometry.coordinates[0];
      var lat = feature.geometry.coordinates[1];
      var count = feature.properties.n;
      var mediaId = feature.properties.media_id;

      var marker = L.circleMarker([lat, lon], {
        radius: radiusOf(count),
        weight: 1,
        color: "#1f4e79",
        fillColor: count > 1 ? "#3a7ca5" : "#d1495b",
        fillOpacity: 0.75,
        // Клик по фигуре — это переход или приближение, а не выбор точки. Без
        // этого он доходил и до карты, и «координата под курсором» молча
        // становилась центром клетки, а не местом съёмки (FINDINGS, 2026-10-17).
        bubblingMouseEvents: false
      });

      marker.bindTooltip(count > 1 ? String(count) : "1 снимок", {
        permanent: labels && count > 1,
        direction: "center",
        className: "map-count"
      });

      marker.on("click", function () {
        if (count === 1) {
          window.location.href = node.dataset.media + "/" + mediaId;
        } else {
          // Клетка — это предположение о том, что снимки рядом, а не факт об
          // одном месте. Поэтому клик приближает и даёт увидеть состав, а не
          // открывает представителя, выдавая его за всю клетку.
          map.setView([lat, lon], Math.min(19, map.getZoom() + 2));
        }
      });

      marker.addTo(layer);
    });

    if (!status) { return; }
    var text = data.photos + " снимков в этой области, фигур " +
      data.features.length;
    if (data.truncated) {
      text += ". Показаны не все: ответ ограничен " + limit +
        " фигурами — приблизьте карту, чтобы увидеть остальное";
    }
    status.textContent = text;
  }

  function selectionFilters() {
    return new URLSearchParams(node.dataset.filters);
  }

  function reload() {
    var bounds = map.getBounds();
    var query = selectionFilters();
    query.set("south", bounds.getSouth());
    query.set("west", bounds.getWest());
    query.set("north", bounds.getNorth());
    query.set("east", bounds.getEast());
    query.set("z", map.getZoom());

    if (pending) { pending.abort(); }
    pending = new AbortController();
    fetch(node.dataset.points + "?" + query.toString(), {
      credentials: "same-origin",
      signal: pending.signal
    }).then(function (response) {
      if (!response.ok) { throw new Error("ответ " + response.status); }
      return response.json();
    }).then(draw).catch(function (error) {
      if (error.name === "AbortError") { return; }
      if (status) { status.textContent = "Точки не загрузились: " + error.message; }
    });
  }

  function schedule() {
    // Движение карты порождает события пачками. Без задержки каждое движение
    // мышью стоило бы запроса к базе на двадцать тысяч строк.
    if (timer) { window.clearTimeout(timer); }
    timer = window.setTimeout(reload, 150);
  }

  map.on("moveend", schedule);
  reload();

  /* --- координата под курсором ------------------------------------------- */

  var picked = document.getElementById("map-picked");
  var pin = null;

  map.on("click", function (event) {
    if (event.originalEvent.shiftKey) { return; }
    var lat = event.latlng.lat.toFixed(6);
    var lon = event.latlng.lng.toFixed(6);
    if (pin) { map.removeLayer(pin); }
    pin = L.circleMarker(event.latlng, { radius: 6, weight: 2, color: "#8b5cf6",
      fillOpacity: 0 }).addTo(map);
    if (picked) {
      // Готовая пара чисел для формы «поставить координату»: карта показывает
      // место, а вводить его руками пришлось бы по цифрам с чужого сайта.
      picked.textContent = lat + ", " + lon;
      picked.hidden = false;
    }
  });

  /* --- прямоугольное выделение (shift+drag) ------------------------------ */

  // Своё выделение вместо Leaflet.Draw: рамка и её границы — это сорок строк,
  // а библиотека принесла бы редактор геометрии, которого здесь нет в задаче.
  // Штатный boxZoom выключается: shift+drag не может означать сразу и «приблизь»,
  // и «выдели».
  map.boxZoom.disable();

  var chosen = document.getElementById("map-chosen");
  var origin = null;
  var frame = null;

  function corners(event) {
    return L.latLngBounds(origin, map.mouseEventToLatLng(event));
  }

  map.getContainer().addEventListener("mousedown", function (event) {
    if (!event.shiftKey || event.button !== 0) { return; }
    origin = map.mouseEventToLatLng(event);
    map.dragging.disable();
    if (frame) { map.removeLayer(frame); frame = null; }
    event.preventDefault();
  });

  document.addEventListener("mousemove", function (event) {
    if (!origin) { return; }
    var bounds = corners(event);
    if (frame) { frame.setBounds(bounds); return; }
    frame = L.rectangle(bounds, { color: "#8b5cf6", weight: 1, dashArray: "4 3",
      fillOpacity: 0.05 }).addTo(map);
  });

  function cancelSelection() {
    if (!origin) { return; }
    origin = null;
    map.dragging.enable();
    if (frame) { map.removeLayer(frame); frame = null; }
  }

  window.addEventListener("blur", cancelSelection);
  document.addEventListener("mouseleave", cancelSelection);

  document.addEventListener("mouseup", function (event) {
    if (!origin) { return; }
    var bounds = corners(event);
    origin = null;
    map.dragging.enable();
    if (!chosen) { return; }

    var west = bounds.getWest(), east = bounds.getEast();
    var south = bounds.getSouth(), north = bounds.getNorth();
    if (Math.abs(east - west) < 1e-9 || Math.abs(north - south) < 1e-9) {
      chosen.hidden = true;
      return;
    }
    var box = [west, south, east, north].map(function (value) {
      return value.toFixed(6);
    }).join(",");
    chosen.textContent = "";
    var link = document.createElement("a");
    var query = selectionFilters();
    query.set("bbox", box);
    link.href = node.dataset.gallery + "?" + query.toString();
    link.textContent = "Показать кадры этой области в галерее";
    chosen.appendChild(link);
    chosen.hidden = false;
  });

  /* --- поиск места ------------------------------------------------------- */

  var form = document.getElementById("map-search");
  var list = document.getElementById("map-results");
  var found = null;

  function show(result) {
    if (found) { map.removeLayer(found); found = null; }
    // Свои места показываются со своим радиусом: у места есть размер, и круг
    // говорит о нём честнее, чем булавка в середине.
    if (result.radius_m) {
      found = L.circle([result.lat, result.lon], { radius: result.radius_m,
        color: "#d1495b", weight: 2, fillOpacity: 0.08 }).addTo(map);
      map.fitBounds(found.getBounds(), { padding: [40, 40], maxZoom: 17 });
    } else {
      found = L.circleMarker([result.lat, result.lon], { radius: 9, weight: 2,
        color: "#d1495b", fillOpacity: 0 }).addTo(map);
      map.setView([result.lat, result.lon], result.kind === "point" ? 15 : 11);
    }
    list.hidden = true;
  }

  function render(data) {
    list.textContent = "";
    if (data.problem) {
      var note = document.createElement("li");
      note.className = "muted";
      note.textContent = data.problem;
      list.appendChild(note);
    }
    if (!data.results.length && !data.problem) {
      var empty = document.createElement("li");
      empty.className = "muted";
      empty.textContent = "Ничего не найдено. Улиц и домов в справочнике нет — " +
        "он содержит населённые пункты.";
      list.appendChild(empty);
    }
    data.results.forEach(function (result) {
      var item = document.createElement("li");
      var button = document.createElement("button");
      button.type = "button";
      button.textContent = result.title;
      var hint = document.createElement("span");
      hint.className = "muted";
      hint.textContent = " " + result.subtitle;
      button.addEventListener("click", function () { show(result); });
      item.appendChild(button);
      item.appendChild(hint);
      list.appendChild(item);
    });
    list.hidden = false;
  }

  if (form && list) {
    form.addEventListener("submit", function (event) {
      // Форма отправляется своим запросом, а не перезагрузкой страницы: иначе
      // поиск места сбрасывал бы текущий вид карты, то есть ровно то, ради чего
      // человек и искал.
      event.preventDefault();
      var value = form.elements.q.value.trim();
      if (!value) { list.hidden = true; return; }
      fetch(node.dataset.search, {
        method: "POST", credentials: "same-origin",
        body: new URLSearchParams({ q: value, csrf: form.elements.csrf.value })
      })
        .then(function (response) {
          if (!response.ok) { throw new Error("HTTP " + response.status); }
          return response.json();
        })
        .then(render)
        .catch(function (error) {
          list.textContent = "";
          var problem = document.createElement("li");
          problem.textContent = "Поиск не ответил: " + error.message;
          list.appendChild(problem);
          list.hidden = false;
        });
    });
  }
})();
