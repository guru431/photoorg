/* Быстрая сессия разметки: горячие клавиши поверх обычных форм.

   Скрипт не хранит решений и ничего не накапливает. Каждое подтверждение — это
   отправка той же формы, что видна на экране, с тем же CSRF-токеном и той же
   записью в журнале. Скрытого autosave здесь нет намеренно: сессия, копящая
   решения в памяти вкладки, теряет их при первом же обновлении страницы, и
   человек об этом узнаёт последним.

   Без JavaScript страница остаётся списком карточек с кнопками — работает так
   же, только медленнее. Поэтому здесь нет ни одного элемента, создаваемого
   скриптом, без которого что-то становится недоступным.

   «Пропустить» тоже не состояние: пропуск лишь переводит фокус на следующую
   карточку, а карточка остаётся в очереди. Список пропущенного, живущий в
   памяти вкладки, был бы решением человека, которого никто не записал. */
(function () {
  "use strict";

  var root = document.querySelector("[data-session]");
  if (!root) { return; }

  var cards = Array.prototype.slice.call(root.querySelectorAll("[data-card]"));
  if (!cards.length) { return; }

  var current = 0;

  function place(index) {
    current = Math.min(cards.length - 1, Math.max(0, index));
    cards.forEach(function (card, position) {
      card.classList.toggle("is-current", position === current);
    });
    var card = cards[current];
    card.scrollIntoView({ block: "center", behavior: "smooth" });
    var counter = root.querySelector("[data-position]");
    if (counter) { counter.textContent = (current + 1) + " из " + cards.length; }
    return card;
  }

  function choiceOf(card) {
    // «Подтверждение только после видимого выбора»: если у карточки есть
    // список кандидатов, Enter не делает ничего, пока в нём пусто. Иначе одно
    // нажатие приписывало бы лицо первому имени справочника.
    var select = card.querySelector("select[name]");
    if (!select) { return true; }
    return Boolean(select.value);
  }

  function warn(card) {
    var note = card.querySelector("[data-needs-choice]");
    if (!note) { return; }
    note.hidden = false;
    var select = card.querySelector("select[name]");
    if (select) { select.focus(); }
  }

  /* Главный ответ помечен в разметке (`data-primary`), второй — это следующая
     кнопка той же формы. Ставить клавишу на конкретное значение `value` нельзя:
     у лица это «confirm», у съёмки «confirm», у серии «best», и один список
     соответствий пришлось бы держать в двух местах сразу. */
  function submit(card, role) {
    var primary = card.querySelector("[data-primary]");
    if (!primary) { return; }
    if (role === "primary") {
      if (!choiceOf(card)) { warn(card); return; }
      primary.click();
      return;
    }
    var buttons = Array.prototype.slice.call(
      primary.form ? primary.form.querySelectorAll("button") : []);
    var next = buttons[buttons.indexOf(primary) + 1];
    if (next) { next.click(); }
  }

  var HELP = root.querySelector("[data-help]");
  if (HELP) { HELP.hidden = false; }

  document.addEventListener("keydown", function (event) {
    var tag = (event.target.tagName || "").toLowerCase();
    // Список кандидатов — тоже ввод: в нём ищут имя буквами и листают
    // стрелками. Без него в этом перечне «n» отклоняла лицо, «u» отменяла
    // прошлое решение, а стрелки уводили на другую карточку посреди выбора.
    var typing = tag === "input" || tag === "textarea" || tag === "select";
    if (event.ctrlKey || event.altKey || event.metaKey) { return; }
    if (typing) { return; }
    // Enter на кнопке или ссылке в фокусе — это нажатие именно её. Перехват
    // отменял его и жал главный ответ: человек, дошедший Tab'ом до «чужой»,
    // приписывал лицо имени из списка (FINDINGS, 2026-10-17).
    if (event.key === "Enter" && (tag === "button" || tag === "a")) { return; }

    switch (event.key) {
      case "j": case "ArrowDown":
        place(current + 1); event.preventDefault(); break;
      case "k": case "ArrowUp":
        place(current - 1); event.preventDefault(); break;
      case "s":
        // Пропуск — это только переход к следующей карточке. Ничего не
        // отправляется и нигде не запоминается.
        place(current + 1); event.preventDefault(); break;
      case "Enter":
        submit(cards[current], "primary"); event.preventDefault(); break;
      case "n":
        submit(cards[current], "secondary"); event.preventDefault(); break;
      case "u":
        var undo = root.querySelector("[data-undo] button");
        if (undo) { undo.click(); }
        event.preventDefault(); break;
      default:
        break;
    }
  });

  root.addEventListener("focusin", function (event) {
    var card = event.target.closest ? event.target.closest("[data-card]") : null;
    if (!card) { return; }
    var index = cards.indexOf(card);
    if (index >= 0 && index !== current) { place(index); }
  });

  place(0);
})();
