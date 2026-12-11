/* Optional hero decoration: at most one pending frame, no canvas repaint. */
(() => {
  const hero = document.getElementById('terminal');
  const signal = hero?.querySelector('.hero-pointer');
  if (!signal || !window.matchMedia || !window.requestAnimationFrame) return;

  const preference = window.matchMedia('(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)');
  const controls = 'a, button, input, select, textarea, summary, label, [role="button"], [role="tab"], [contenteditable]';
  let point;
  let frame = 0;

  function clear() {
    if (frame) window.cancelAnimationFrame(frame);
    frame = 0;
    point = null;
    signal.removeAttribute('data-active');
  }

  function draw() {
    frame = 0;
    if (!point || !preference.matches || document.querySelector('dialog[open]')) {
      clear();
      return;
    }
    const bounds = hero.getBoundingClientRect();
    const x = point.x - bounds.left;
    const y = point.y - bounds.top;
    signal.style.setProperty('--signal-x', `${x}px`);
    signal.style.setProperty('--signal-y', `${y}px`);
    signal.style.setProperty('--signal-flip', (Math.floor(x / 64) + Math.floor(y / 64)) % 2 ? '-1' : '1');
    signal.setAttribute('data-active', '');
  }

  function move(event) {
    if (!preference.matches || event.pointerType !== 'mouse' || event.buttons ||
        event.target.closest(controls)) {
      clear();
      return;
    }
    point = { x: event.clientX, y: event.clientY };
    if (!frame) frame = window.requestAnimationFrame(draw);
  }

  for (const event of ['pointerenter', 'pointermove']) hero.addEventListener(event, move, { passive: true });
  for (const event of ['pointerleave', 'pointerdown', 'pointercancel']) {
    hero.addEventListener(event, clear, { passive: true });
  }
  window.addEventListener('blur', clear);
  preference.addEventListener('change', clear);

  const dialogs = new MutationObserver(() => {
    if (document.querySelector('dialog[open]')) clear();
  });
  for (const dialog of document.querySelectorAll('dialog')) {
    dialogs.observe(dialog, { attributes: true, attributeFilter: ['open'] });
  }
})();
