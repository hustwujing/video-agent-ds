/* Observe the native download and its HTTP redirect without recording signed URLs. */
const assert=require('node:assert/strict');

async function redirectedDownload(page, link, entry) {
  // The frontend opens a new window. Its 307 belongs to the browser context,
  // while Chromium reports the download on the page that opened the window.
  const [response, download]=await Promise.all([
    page.context().waitForEvent('response',{
      predicate:r=>r.url()===entry&&r.request().method()==='GET',
      timeout:30000
    }),
    page.waitForEvent('download',{timeout:120000}),
    link.click()
  ]);
  assert(response.status()===307,'expected a temporary redirect from the export API');
  const location=await response.headerValue('location');
  assert(location&&location.length<=8192&&download.url()===location,'download does not match the export redirect');
  assert((await download.failure())===null,'browser download failed');
  return download;
}

module.exports={redirectedDownload};
