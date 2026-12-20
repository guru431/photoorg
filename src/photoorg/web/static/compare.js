/* Сравнение копий: общий зум-панорама на все панели и просмотр flipbook.

   Скрипт — улучшение, а не условие работы страницы. Без него панели остаются
   обычными картинками рядом, таблица различий и выбор кадра работают как
   работали: решение об удалении не имеет права зависеть от того, выполнился ли
   JavaScript. Поэтому здесь нет ни одного элемента, создаваемого скриптом, без
   которого что-то перестаёт быть доступным.

   Состояния ровно два — масштаб и смещение, общие на все панели. Отдельное
   состояние у каждой панели означало бы, что человек сравнивает разные участки
   кадров, не замечая этого; именно ради общего состояния всё и написано.

   В панелях лежат превью из кэша — 1024 px по длинной стороне. Их достаточно,
   пока масштаб равен единице, но именно здесь решают, какой кадр серии резче, и
   зумить растянутое превью значит сравнивать интерполяцию. Поэтому при первом
   увеличении панель переключается на оригинал (`data-full`). Один раз и
   навсегда: возврат к превью при отдалении означал бы новую загрузку на каждое
   движение колеса. Без скрипта остаётся превью — страница обязана работать и
   так. */
(function () {
  "use strict";

  var root = document.querySelector("[data-compare]");
  if (!root) { return; }

  var panes = Array.prototype.slice.call(root.querySelectorAll(".compare-pane"));
  var images = panes.map(function (pane) { return pane.querySelector("img"); })
                    .filter(Boolean);
  if (!images.length) { return; }

  var MIN_SCALE = 1;
  var MAX_SCALE = 8;
  var view = { scale: MIN_SCALE, x: 0, y: 0 };
  var drag = null;

  function apply() {
    images.forEach(function (image) {
      image.style.transform =
        "translate(" + view.x + "px," + view.y + "px) scale(" + view.scale + ")";
    });
    root.classList.toggle("is-zoomed", view.scale > MIN_SCALE);
    var label = root.querySelector("[data-zoom-label]");
    if (label) { label.textContent = view.scale.toFixed(1) + "×"; }
  }

  function upgrade() {
    images.forEach(function (image) {
      var full = image.getAttribute("data-full");
      if (!full) { return; }
      image.removeAttribute("data-full");
      image.src = full;
    });
  }

  function setScale(next, origin) {
    var clamped = Math.min(MAX_SCALE, Math.max(MIN_SCALE, next));
    // После нескольких шагов колесом погрешность оставляла режим увеличения включённым.
    if (clamped - MIN_SCALE < 1e-9) { clamped = MIN_SCALE; }
    if (clamped === view.scale) { return; }
    if (clamped > MIN_SCALE) { upgrade(); }
    // Точка под курсором обязана остаться на месте: иначе при увеличении кадр
    // уезжает, и сравнивать приходится не то, на что человек показал.
    var ratio = clamped / view.scale;
    if (origin) {
      view.x = origin.x - (origin.x - view.x) * ratio;
      view.y = origin.y - (origin.y - view.y) * ratio;
    }
    view.scale = clamped;
    if (view.scale === MIN_SCALE) { view.x = 0; view.y = 0; drag = null; }
    apply();
  }

  function originOf(event, pane) {
    var image = pane.querySelector("img");
    if (!image) { return null; }
    var box = image.getBoundingClientRect();
    // Прямоугольник уже смещён transform, а setScale нужен исходный центр.
    return { x: event.clientX - box.left - box.width / 2 + view.x,
             y: event.clientY - box.top - box.height / 2 + view.y };
  }

  panes.forEach(function (pane) {
    pane.addEventListener("wheel", function (event) {
      var zoomIn = event.deltaY < 0;
      // На масштабе 1 уменьшать нечего, и колесо «на себя» — это прокрутка
      // страницы к таблице различий под панелями. Безусловный preventDefault
      // глотал её, стоило курсору оказаться над любой из панелей.
      if (!zoomIn && view.scale === MIN_SCALE) { return; }
      event.preventDefault();
      setScale(view.scale * (zoomIn ? 1.15 : 1 / 1.15),
               originOf(event, pane));
    }, { passive: false });

    pane.addEventListener("pointerdown", function (event) {
      if (view.scale === MIN_SCALE) { return; }
      drag = { x: event.clientX - view.x, y: event.clientY - view.y };
      pane.setPointerCapture(event.pointerId);
    });
    pane.addEventListener("pointermove", function (event) {
      if (!drag) { return; }
      view.x = event.clientX - drag.x;
      view.y = event.clientY - drag.y;
      apply();
    });
    ["pointerup", "pointercancel"].forEach(function (name) {
      pane.addEventListener(name, function () { drag = null; });
    });
  });

  var reset = root.querySelector("[data-zoom-reset]");
  if (reset) {
    reset.hidden = false;
    reset.addEventListener("click", function () {
      setScale(MIN_SCALE);
    });
  }

  /* Flipbook: те же панели, показанные по одной в одном и том же месте. Глаз
     ловит различие между двумя почти одинаковыми кадрами по движению, а рядом
     стоящие картинки такого сравнения не дают вовсе. */
  var flip = root.querySelector("[data-flipbook]");
  var current = 0;

  function show(index) {
    current = (index + panes.length) % panes.length;
    panes.forEach(function (pane, position) {
      pane.classList.toggle("is-hidden", position !== current);
    });
    var counter = root.querySelector("[data-flip-label]");
    if (counter) { counter.textContent = (current + 1) + " из " + panes.length; }
  }

  function stopFlip() {
    root.classList.remove("is-flipbook");
    panes.forEach(function (pane) { pane.classList.remove("is-hidden"); });
  }

  if (flip) {
    flip.hidden = false;
    var controls = root.querySelector("[data-flip-controls]");
    if (controls) { controls.hidden = true; }

    flip.addEventListener("click", function () {
      var on = root.classList.toggle("is-flipbook");
      if (controls) { controls.hidden = !on; }
      if (on) { show(0); } else { stopFlip(); }
      flip.textContent = on ? "Обычный вид" : "Пролистать (flipbook)";
    });

    root.addEventListener("click", function (event) {
      var step = event.target.getAttribute
        ? event.target.getAttribute("data-flip-step") : null;
      if (step) { show(current + parseInt(step, 10)); }
    });

    // Стрелки работают только когда flipbook включён и фокус не в поле ввода:
    // страница остаётся страницей, а не приложением, перехватывающим клавиши.
    document.addEventListener("keydown", function (event) {
      if (!root.classList.contains("is-flipbook")) { return; }
      var tag = (event.target.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") { return; }
      if (event.key === "ArrowLeft") { show(current - 1); event.preventDefault(); }
      if (event.key === "ArrowRight") { show(current + 1); event.preventDefault(); }
    });
  }

  apply();
})();
