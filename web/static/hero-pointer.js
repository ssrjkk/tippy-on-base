/* Tippy design kit: only the cursor trail. The resting canvas is transparent. */
(() => {
  const canvas = document.querySelector('canvas.hero-pointer');
  const ctx = canvas?.getContext('2d');
  if (!ctx) return;

  const host = canvas.parentElement;
  // The landing already has a canvas. Hide the wallet overlay between
  // gestures so the browser renders the balance text exactly as before.
  const wallet = host.classList.contains('balance');
  const motion = matchMedia('(prefers-reduced-motion: reduce)');
  const cell = 36;
  let sparks = [];
  let frame = 0;

  function clear() {
    cancelAnimationFrame(frame);
    frame = 0;
    sparks = [];
    canvas.hidden = wallet;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
  }

  function show() {
    canvas.hidden = false;
    const dpr = Math.max(1, Math.min(window.devicePixelRatio || 1, 2));
    canvas.width = Math.round(canvas.clientWidth * dpr);
    canvas.height = Math.round(canvas.clientHeight * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function draw() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = getComputedStyle(canvas).getPropertyValue('--accent').trim();
    for (const spark of sparks) {
      spark.alpha *= 0.94;
      ctx.globalAlpha = spark.alpha;
      ctx.fillRect(spark.x + 1, spark.y + 1, cell - 1, cell - 1);
    }
    ctx.globalAlpha = 1;
    sparks = sparks.filter(spark => spark.alpha > 0.012);
    // Clear the final faint cell, then stop scheduling frames until the next move.
    if (sparks.length) frame = requestAnimationFrame(draw);
    else clear();
  }

  host.addEventListener('pointermove', event => {
    if (event.pointerType !== 'mouse' || event.buttons || motion.matches) return;
    if (!frame) show();
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const x = Math.floor((event.clientX - rect.left) / cell) * cell;
    const y = Math.floor((event.clientY - rect.top) / cell) * cell;
    if (x < 0 || y < 0 || x >= rect.width || y >= rect.height) return;
    // Repeated passes over the same cell build up the highlight as in Gemini's kit.
    sparks.push({ x, y, alpha: 0.22 });
    if (sparks.length > 16) sparks.shift();
    if (!frame) frame = requestAnimationFrame(draw);
  }, { passive: true });

  window.addEventListener('blur', clear);
  document.addEventListener('visibilitychange', clear);
  motion.addEventListener('change', clear);
  window.addEventListener('resize', clear, { passive: true });
  if ('ResizeObserver' in window) new ResizeObserver(clear).observe(host);
  clear();
})();
