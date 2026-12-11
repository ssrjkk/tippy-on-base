/* Quiet field, local cursor light, and a short signal after a deliberate hover. */
(() => {
  const hero = document.getElementById('terminal');
  const canvas = hero?.querySelector('.hero-pointer');
  if (!canvas || !window.matchMedia || !window.requestAnimationFrame) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  const media = matchMedia('(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)');
  const controls = 'a, button, input, select, textarea, summary, label, [role="button"], [role="tab"], [contenteditable]';
  const palette = ['#282bff', '#ab8be9', '#b9d797', '#d9c772'];
  let box, scale = 1, inkDark = false, frame = 0, pointer, particles = [];
  let anchor, stillSince = 0, lastMove = 0, nextAmbient = 0, pastPulse = false;

  function clear() {
    cancelAnimationFrame(frame);
    frame = 0;
    pointer = anchor = null;
    particles = [];
    pastPulse = false;
    if (box) ctx.clearRect(0, 0, box.width, box.height);
  }

  function resize() {
    clear();
    box = canvas.getBoundingClientRect();
    if (!box.width || !box.height) return;
    scale = Math.min(window.devicePixelRatio || 1, 1.5);
    canvas.width = Math.round(box.width * scale);
    canvas.height = Math.round(box.height * scale);
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
  }

  function bars(x, y, now, power) {
    for (let n = 0, j = 3 + Math.floor(Math.random() * 4); n < j; n++) {
      particles.push({
        x: Math.round((x + n * 14) / 14) * 14, y: y + n * (Math.random() * 8 - 3),
        width: n % 3 === 0 ? 1 : 4 + (n % 3) * 2,
        height: 9 + Math.random() * 19, color: palette[(n + Math.floor(Math.random() * 4)) % 4],
        time: now + n * 27, ttl: 850 + Math.random() * 420, power,
      });
    }
    if (particles.length > 44) particles = particles.slice(-44);
  }

  function rect(x, y, w, h, color, alpha) {
    ctx.globalAlpha = Math.max(0, alpha);
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.roundRect(x, y, w, h, Math.min(1.7, w / 2));
    ctx.fill();
    ctx.globalAlpha = 1;
  }

  function draw(now) {
    frame = 0;
    if (!box || !media.matches || document.hidden || document.querySelector('dialog[open]')) return clear();
    ctx.clearRect(0, 0, box.width, box.height);
    if (pointer && now > nextAmbient && now - lastMove < 1600) {
      const right = Math.random() > 0.5;
      const x = box.width * (right ? 0.72 + Math.random() * 0.19 : 0.02 + Math.random() * 0.20);
      bars(x, 28 + Math.random() * (box.height - 65), now, 0.46);
      nextAmbient = now + 230 + Math.random() * 270;
    }
    particles = particles.filter(b => now - b.time < b.ttl);
    for (const b of particles) {
      const t = (now - b.time) / b.ttl;
      if (t < 0) continue;
      const envelope = Math.sin(Math.PI * t) ** 1.3;
      rect(b.x, b.y + t * 37, b.width, b.height * (0.7 + envelope * 0.3), b.color, b.power * envelope);
    }
    if (pointer) {
      const { x, y } = pointer;
      const age = now - lastMove;
      if (age < 1600) {
        const alpha = Math.min(1, (1600 - age) / 300);
        const rgb = inkDark ? '80,162,255' : '39,110,248';
        const halo = ctx.createRadialGradient(x, y, 1, x, y, 22);
        halo.addColorStop(0, `rgba(${rgb},${0.40 * alpha})`);
        halo.addColorStop(0.37, `rgba(${rgb},${0.21 * alpha})`);
        halo.addColorStop(1, `rgba(${rgb},0)`);
        ctx.fillStyle = halo;
        ctx.fillRect(x - 22, y - 22, 44, 44);
      }
      // In the reference the little waveform opens under a resting pointer;
      // it is not a solid ribbon that draws the path of the mouse.
      const dwell = now - stillSince - 190;
      if (!pastPulse && dwell >= 0) {
        const t = dwell / 820;
        if (t >= 1) pastPulse = true;
        else for (let i = -4; i <= 4; i++) {
          const envelope = Math.sin(Math.PI * t) ** 1.1;
          const height = (22 + 60 * Math.cos(i * Math.PI / 11)) * (0.25 + 0.75 * envelope);
          const px = x + i * 13 - 4;
          rect(px, y - height / 2, Math.abs(i) > 3 ? 3 : 8, height, palette[0], envelope * 0.73);
          rect(px + 1, y - height / 2 - 7, 5, 8, palette[(i + 8) % 3 + 1], envelope * 0.48);
          rect(px + 1, y + height / 2 + 2, 5, 8, palette[(i + 9) % 3 + 1], envelope * 0.4);
        }
      }
      if (age >= 1600) pointer = null;
    }
    if (pointer || particles.length) frame = requestAnimationFrame(draw);
  }

  function move(e) {
    if (!media.matches || e.pointerType !== 'mouse' || e.buttons) return;
    if (!box || box.width === 0) resize();
    const bounds = canvas.getBoundingClientRect();
    if (bounds.width !== box.width || bounds.height !== box.height) resize();
    const x = e.clientX - bounds.left, y = e.clientY - bounds.top;
    if (!box.width || x < 0 || y < 0 || x > box.width || y > box.height ||
        e.target.closest(controls) || document.querySelector('dialog[open]')) {
      pointer = anchor = null;
      return;
    }
    const now = performance.now();
    inkDark = document.documentElement.dataset.theme === 'dark';
    if (!anchor || Math.hypot(x - anchor.x, y - anchor.y) > 8) {
      if (pointer && now - lastMove > 70 && pastPulse) bars(pointer.x - 34, pointer.y - 35, now, 0.28);
      anchor = { x, y };
      stillSince = now;
      pastPulse = false;
    }
    pointer = { x, y };
    lastMove = now;
    if (!frame) frame = requestAnimationFrame(draw);
  }

  window.addEventListener('pointermove', move, { passive: true });
  window.addEventListener('pointerdown', clear, { passive: true });
  window.addEventListener('blur', clear);
  window.addEventListener('resize', resize, { passive: true });
  window.addEventListener('scroll', clear, { passive: true });
  document.addEventListener('visibilitychange', clear);
  media.addEventListener('change', resize);
  if ('ResizeObserver' in window) new ResizeObserver(resize).observe(hero);
  resize();
})();
