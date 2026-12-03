(() => {
  const panel = document.querySelector('[data-builder-state="waiting"]');
  if (!panel) return;
  let attempts = 0;
  const check = async () => {
    try {
      const response = await fetch(panel.dataset.statusUrl, {cache: 'no-store', credentials: 'same-origin'});
      if (response.ok) {
        const status = await response.json();
        if (status.state === 'connected') {
          window.location.assign(panel.dataset.returnUrl);
          return;
        }
        if (['error', 'expired', 'disconnected'].includes(status.state)) {
          window.location.reload();
          return;
        }
      }
    } catch (_) { /* Keep the current assessment visible during a temporary network interruption. */ }
    if (++attempts < 450) window.setTimeout(check, 2000);
  };
  window.setTimeout(check, 2000);
})();
