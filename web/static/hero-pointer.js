/* Decorative cursor wake. No persistent frame loop while the hero is idle. */
(() => {
  const hero = document.getElementById('terminal');
  const layer = hero?.querySelector('.hero-pointer');
  if (!layer || !window.matchMedia || !window.requestAnimationFrame) return;
  const motion = matchMedia('(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)');
  const controls = 'a, button, input, select, textarea, summary, label, [role="button"], [role="tab"], [contenteditable]';
  const canvas = document.createElement('canvas');
  const context = canvas.getContext('2d');
  if (!context) return;
  layer.append(canvas);
  let frame = 0;
  let width = 0;
  let height = 0;
  let point = null;
  let glow = null;
  let seed = null;
  let last = 0;
  let particles = [];
  const life = 720;

  function clear() {
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    point = glow = seed = null;
    particles = [];
    context.clearRect(0, 0, width, height);
    layer.removeAttribute('data-active');
  }

  function size(box) {
    if (width === box.width && height === box.height) return;
    const ratio = Math.min(devicePixelRatio || 1, 1.5);
    width = box.width;
    height = box.height;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    particles = [];
    seed = glow = null;
  }

  function paint(now) {
    frame = 0;
    if (!point || !motion.matches || document.hidden) return clear();
    const age = now - last;
    if (age >= life) return clear();
    const strength = Math.max(0, 1 - age / life);
    glow = glow || { ...point };
    glow.x += (point.x - glow.x) * 0.24;
    glow.y += (point.y - glow.y) * 0.24;
    context.clearRect(0, 0, width, height);
    const dark = document.documentElement.getAttribute('data-theme') === 'dark';
    const rgb = dark ? '79, 137, 255' : '23, 80, 239';
    const radius = 158;
    const field = context.createRadialGradient(glow.x, glow.y, 0, glow.x, glow.y, radius);
    field.addColorStop(0, `rgba(${rgb}, ${strength * (dark ? 0.22 : 0.14)})`);
    field.addColorStop(0.45, `rgba(${rgb}, ${strength * 0.07})`);
    field.addColorStop(1, `rgba(${rgb}, 0)`);
    context.fillStyle = field;
    context.fillRect(glow.x - radius, glow.y - radius, radius * 2, radius * 2);
    const step = 24;
    for (let x = Math.ceil((glow.x - radius) / step) * step; x < glow.x + radius; x += step) {
      for (let y = Math.ceil((glow.y - radius) / step) * step; y < glow.y + radius; y += step) {
        const alpha = (1 - Math.hypot(x - glow.x, y - glow.y) / radius) * strength;
        if (alpha <= 0) continue;
        context.fillStyle = `rgba(${rgb}, ${alpha * 0.35})`;
        context.fillRect(x, y, 2, 2);
      }
    }
    particles = particles.filter(bit => now - bit.at < life);
    for (const bit of particles) {
      const t = (now - bit.at) / life;
      const opacity = (1 - t) ** 2 * bit.opacity;
      context.fillStyle = `rgba(${bit.pale ? (dark ? '154, 213, 255' : '102, 156, 255') : rgb}, ${opacity})`;
      context.fillRect(bit.x, bit.y + t * 17, bit.w, bit.h * (1 - t * 0.4));
    }
    layer.setAttribute('data-active', '');
    frame = requestAnimationFrame(paint);
  }

  function move(event) {
    if (!motion.matches || event.pointerType !== 'mouse' || event.buttons ||
        event.target.closest(controls) || document.querySelector('dialog[open]')) return clear();
    const box = layer.getBoundingClientRect();
    if (!box.width || !box.height) return clear();
    size(box);
    point = { x: event.clientX - box.left, y: event.clientY - box.top };
    last = performance.now();
    if (!seed || Math.hypot(point.x - seed.x, point.y - seed.y) >= 12) {
      const from = seed || { x: point.x - 10, y: point.y - 13 };
      const count = Math.min(4, Math.max(1, Math.round(Math.hypot(point.x - from.x, point.y - from.y) / 16)));
      for (let i = 1; i <= count; i++) {
        const f = i / count;
        const x = Math.round((from.x + (point.x - from.x) * f) / 8) * 8;
        const y = Math.round((from.y + (point.y - from.y) * f) / 8) * 8;
        const lane = (Math.round(x / 8 + y / 8) % 5 + 5) % 5;
        particles.push({ x: x + (lane - 2) * 13, y: y - 18 + lane * 7,
          w: 4 + lane, h: 8 + lane * 3, opacity: 0.30 + lane * 0.06,
          at: last, pale: lane % 2 === 0 });
      }
      particles = particles.slice(-34);
      seed = { ...point };
    }
    if (!frame) frame = requestAnimationFrame(paint);
  }

  for (const event of ['pointerenter', 'pointermove']) hero.addEventListener(event, move, { passive: true });
  for (const event of ['pointerleave', 'pointerdown', 'pointercancel']) {
    hero.addEventListener(event, clear, { passive: true });
  }
  window.addEventListener('blur', clear);
  window.addEventListener('resize', clear);
  document.addEventListener('visibilitychange', clear);
  motion.addEventListener('change', clear);
  const dialogs = new MutationObserver(() => {
    if (document.querySelector('dialog[open]')) clear();
  });
  for (const dialog of document.querySelectorAll('dialog')) {
    dialogs.observe(dialog, { attributes: true, attributeFilter: ['open'] });
  }
})();
