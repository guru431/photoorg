(() => {
  const nav = document.querySelector("[data-photo-navigation]");
  if (!nav) return;

  const previous = nav.querySelector("a[rel=prev]");
  const next = nav.querySelector("a[rel=next]");
  const viewer = document.querySelector("[data-photo-viewer] img");
  function navigate(link, event) {
    if (!link) return;
    event.preventDefault();
    window.location.assign(link.href);
  }

  document.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.target.closest("input,textarea,select,button,[contenteditable=true]")) {
      return;
    }
    if (event.key === "ArrowLeft") navigate(previous, event);
    if (event.key === "ArrowRight") navigate(next, event);
  });

  let start;
  viewer?.addEventListener("touchstart", (event) => {
    start = event.touches.length === 1 ? event.touches[0] : null;
  }, {passive: true});
  viewer?.addEventListener("touchcancel", () => { start = null; });
  viewer?.addEventListener("touchend", (event) => {
    if (!start || event.touches.length || event.changedTouches.length !== 1) return;
    const end = event.changedTouches[0];
    const dx = end.clientX - start.clientX;
    const dy = end.clientY - start.clientY;
    start = null;
    if (Math.abs(dx) >= 70 && Math.abs(dx) > 2 * Math.abs(dy)) {
      navigate(dx < 0 ? next : previous, event);
    }
  });

  if (next?.dataset.preview && !navigator.connection?.saveData) {
    const preload = new Image();
    preload.src = next.dataset.preview;
  }
})();
