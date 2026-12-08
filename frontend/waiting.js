async function checkEntry() {
  if (!document.hidden) {
    try {
      const response = await fetch("./api/admission");
      if (response.ok && (await response.json()).available) { location.reload(); return; }
    } catch { /* Keep the small waiting page visible during an outage. */ }
  }
  setTimeout(checkEntry, 30000 * (1 + Math.random()));
}
setTimeout(checkEntry, 30000 * (1 + Math.random()));
