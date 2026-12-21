async function checkEntry() {
  if (!document.hidden) {
    try {
      const response = await fetch("./api/admission",{signal:AbortSignal.timeout(10000)});
      if (response.status===200 && (await response.json()).available===true) { location.reload(); return; }
    } catch { /* Keep the small waiting page visible during an outage. */ }
  }
  setTimeout(checkEntry, 30000 * (1 + Math.random()));
}
setTimeout(checkEntry, 30000 * (1 + Math.random()));
