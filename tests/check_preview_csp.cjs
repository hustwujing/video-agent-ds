const assert = require('node:assert/strict');
const {chromium} = require('playwright');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH, args: ['--no-sandbox']});
  try {
    const page = await browser.newPage();
    const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aV1sAAAAASUVORK5CYII=', 'base64');
    const requested = [];
    await page.route('**/api/**', route => route.fulfill({status: 503, json: {detail: 'Fixture: API unavailable'}}));
    await page.route('**/__preview_csp__/**', route => {
      requested.push(route.request().url());
      return route.fulfill({contentType: 'image/png', body: png});
    });
    await page.goto(process.env.TEST_BASE, {waitUntil: 'domcontentloaded', timeout: 10000});
    const result = await page.evaluate(async ({base, boss, encoded}) => {
      const violations = [];
      document.addEventListener('securitypolicyviolation', event => {
        violations.push({directive: event.effectiveDirective, uri: event.blockedURI});
      });
      const image = async url => {
        const img = document.createElement('img');
        img.referrerPolicy = 'no-referrer';
        document.body.append(img);
        let timer;
        const outcome = await new Promise(resolve => {
          timer = setTimeout(() => resolve('timeout'), 2000);
          img.onload = () => resolve('loaded');
          img.onerror = () => resolve('blocked');
          img.src = url;
        });
        clearTimeout(timer);
        const row = {url, outcome, width: img.naturalWidth, height: img.naturalHeight};
        img.remove();
        return row;
      };
      const data = 'data:image/png;base64,' + encoded;
      const blob = URL.createObjectURL(new Blob([Uint8Array.from(atob(encoded), c => c.charCodeAt(0))], {type: 'image/png'}));
      const allow = [new URL('__preview_csp__/self.png', base).href,
        boss + '/__preview_csp__/boss.png', data, blob,
        ...['i0', 'i1', 'i2', 'new-shard'].map(host => `https://${host}.hdslb.com/__preview_csp__/image.png`)];
      const deny = ['https://unrelated.example.test', 'https://i0.hdslb.com.evil.test',
        'https://evilhdslb.com', 'http://i0.hdslb.com'].map(host => host + '/__preview_csp__/blocked.png');
      const allowed = [], blocked = [];
      for (const url of allow) allowed.push(await image(url));
      for (const url of deny) blocked.push(await image(url));
      URL.revokeObjectURL(blob);
      const fetchURL = 'https://i0.hdslb.com/__preview_csp__/fetch';
      let fetchBlocked = false;
      try {await fetch(fetchURL, {signal: AbortSignal.timeout(2000)});} catch {fetchBlocked = true;}
      const scriptURL = 'https://i0.hdslb.com/__preview_csp__/script.js';
      const script = document.createElement('script');
      let timer;
      const scriptOutcome = await new Promise(resolve => {
        timer = setTimeout(() => resolve('timeout'), 2000);
        script.onload = () => resolve('loaded');
        script.onerror = () => resolve('blocked');
        script.src = scriptURL;
        document.body.append(script);
      });
      clearTimeout(timer);
      script.remove();
      await new Promise(resolve => setTimeout(resolve, 50));
      return {allowed, blocked, violations, fetchBlocked, scriptOutcome, fetchURL, scriptURL};
    }, {base: process.env.TEST_BASE, boss: process.env.TEST_BOSS, encoded: png.toString('base64')});
    for (const row of result.allowed) {
      assert.equal(row.outcome, 'loaded', row.url);
      assert.equal(row.width, 1, row.url);
      assert.equal(row.height, 1, row.url);
    }
    for (const row of result.blocked) {
      assert.equal(row.outcome, 'blocked', row.url);
      assert(!requested.includes(row.url), row.url);
      assert(result.violations.some(v => v.directive === 'img-src' && v.uri === row.url), row.url);
    }
    assert(result.fetchBlocked);
    assert.equal(result.scriptOutcome, 'blocked');
    for (const [url, directive] of [[result.fetchURL, 'connect-src'], [result.scriptURL, 'script-src-elem']]) {
      assert(!requested.includes(url), url);
      assert(result.violations.some(v => v.directive === directive && v.uri === url), directive);
    }
    console.log('PASS: actual Chromium enforces CDN image policy; unrelated images, CDN fetch and scripts remain blocked');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
