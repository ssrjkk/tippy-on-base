import assert from 'node:assert/strict';
import test from 'node:test';
import { onRequest } from '../functions/[[path]].js';

const staticHtml = '<html data-signed-in="__SIGNED_IN__"><a href="https://t.me/__BOT_USERNAME__">Telegram</a></html>';

const responseFor = (pathname, { demo = '1', accept = 'text/html' } = {}) =>
  onRequest({
    request: new Request('https://tippy.example.test' + pathname, {
      headers: { accept },
    }),
    env: {
      DEMO_HTML: demo,
      ASSETS: { fetch: async () => new Response(staticHtml, {
        headers: { 'content-type': 'text/html' },
      }) },
    },
  });

test('opt-in static landing renders the real public bot and no active session', async () => {
  const response = await responseFor('/');
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('x-tippy-demo-mode'), 'true');
  const html = await response.text();
  assert.match(html, /data-signed-in="0"/);
  assert.match(html, /href="https:\/\/t.me\/tippy_on_base_bot"/);
  assert.doesNotMatch(html, /__BOT_USERNAME__|__SIGNED_IN__/);
});

for (const [pathname, options] of [
  ['/', { demo: '0' }],
  ['/', { accept: 'application/json' }],
  ['/api/health', {}],
  ['/api/info', { accept: 'application/json' }],
]) {
  test(`missing backend is visible: ${pathname} ${JSON.stringify(options)}`, async () => {
    const response = await responseFor(pathname, options);
    assert.equal(response.status, 503);
    assert.equal(response.headers.get('x-tippy-outage-reason'), 'no-backend');
    assert.equal(response.headers.get('x-tippy-demo-mode'), null);
    const html = await response.text();
    assert.match(html, /href="https:\/\/t.me\/tippy_on_base_bot"/);
    assert.doesNotMatch(html, /__BOT_USERNAME__|__SIGNED_IN__/);
  });
}
