// Pure assertions over controlled Chromium observations. No URLs, headers or
// response bodies are emitted by these helpers, including on a failed check.
const assert = require('node:assert/strict');
const path = require('node:path');

function downloadChecks(reads, remote, downloads, errors) {
  return {
    route() {
      assert.deepEqual(errors, []);
      assert(reads.length > 0 && reads.length <= 500);
      assert(remote.length > 0 && remote.length <= 500);
      assert(reads.every(row => row.method === 'HEAD' || row.method === 'GET'));
      assert.deepEqual(downloads, ['attachment', 'workspace', 'package', 'example', 'export']);
      return downloads.length;
    },
    unique() {
      assert.equal(new Set(remote.map(row => row.sequence)).size, remote.length);
      // One failed package download precedes the user's manual retry.
      assert.deepEqual(remote.filter(row => !['image', 'text'].includes(row.kind)).map(row => row.kind),
        ['attachment', 'workspace', 'package', 'package', 'example', 'export']);
      return remote.length;
    },
    identity() {
      for (const row of remote) {
        assert(Number.isSafeInteger(row.sequence) && row.sequence > 0 && row.sequence <= reads.length);
        const original = reads[row.sequence - 1];
        assert.equal(original.method, 'GET');
        assert.equal(original.redirect, row.kind);
      }
      return remote.length;
    }
  };
}

function failed(filename, error) {
  // Playwright and Node assertion errors may contain entire page bodies or
  // signed URLs. Keep the fixture source location and bounded failure class.
  const line = /\b(?:check_boss_downloads|check_cross_layer_failures|browser_fixture_checks)\.cjs:(\d{1,7}):/
    .exec(String(error?.stack || '').slice(0, 8192));
  const reason = error instanceof assert.AssertionError ? 'assertion' :
    error?.name === 'TimeoutError' ? 'deadline' : 'fixture_execution';
  console.error(JSON.stringify({case:path.basename(filename), passed:false, event:'browser.fixture.failed',
    error_code:'browser_contract_failed', error_phase:'execution', reason, source_line:Number(line?.[1] || 0)}));
  process.exitCode = 1;
}

module.exports = {downloadChecks, failed};
