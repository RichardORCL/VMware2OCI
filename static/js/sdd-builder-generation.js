(() => {
  const panel = document.querySelector('[data-generation-state]');
  if (!panel) return;
  const active = ['queued', 'starting', 'checking', 'processing', 'download_pending'];
  const initialState = panel.dataset.generationState;
  const element = (tag, className, text) => {
    const node = document.createElement(tag);
    node.className = className;
    if (text) node.textContent = text;
    return node;
  };
  // Enhance the page without restarting a running generation worker.
  const progress = element('div', 'builder-progress');
  progress.setAttribute('aria-label', 'Document generation progress');
  const heading = element('div', 'builder-progress__heading');
  const title = element('strong', '', 'Preparing request');
  const elapsed = element('span', 'builder-progress__elapsed');
  heading.append(title, elapsed);
  const bar = element('div', 'builder-progress__bar');
  bar.setAttribute('role', 'progressbar');
  bar.setAttribute('aria-label', 'Generation in progress');
  // The service reports states, not a percentage: keep this indeterminate.
  bar.append(element('span', ''));
  const steps = element('ol', 'builder-progress__steps');
  const items = ['Prepare request', 'Generate document', 'Save Word locally', 'Ready'].map((label) => {
    const item = element('li', '', label);
    steps.append(item);
    return item;
  });
  const note = element('p', 'builder-progress__note');
  const connection = element('p', 'builder-progress__connection');
  connection.setAttribute('role', 'status');
  progress.append(heading, bar, steps, note, connection);
  const template = panel.querySelector('.builder__template');
  if (!template) return;
  template.before(progress);
  let job = {state: initialState};
  const updateElapsed = () => {
    const started = Date.parse(job.created_at);
    const end = active.includes(job.state) ? Date.now() : Date.parse(job.updated_at);
    if (!Number.isFinite(started) || !Number.isFinite(end)) { elapsed.textContent = ''; return; }
    const seconds = Math.max(0, Math.floor((end - started) / 1000));
    elapsed.textContent = `${active.includes(job.state) ? 'Elapsed' : 'Duration'}: ${Math.floor(seconds / 60)} min ${String(seconds % 60).padStart(2, '0')} s`;
  };
  const render = () => {
    const current = job.state === 'queued' ? 0 : job.state === 'completed' ? 3 : job.state === 'download_pending' ? 2 : 1;
    const running = active.includes(job.state);
    progress.dataset.state = job.state;
    title.textContent = ({queued: 'Preparing your request', starting: 'Generating your document', processing: 'Generating your document', checking: 'Checking with SDD Builder TE', download_pending: 'Word download needs attention', completed: 'Your Word document is ready', failed: 'Generation stopped', uncertain: 'Generation needs confirmation', needs_attention: 'More information required'})[job.state] || 'Generation status';
    items.forEach((item, index) => {
      item.className = index < current || job.state === 'completed' ? 'is-done' : index === current ? 'is-current' : '';
      if (index === current) item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
    });
    bar.hidden = !running || job.state === 'download_pending';
    note.textContent = job.state === 'processing'
      ? 'SDD Builder TE is working. Use “Check progress” below to retrieve its latest status. The service does not provide a percentage.'
      : job.state === 'completed' ? 'Generation complete. Your Word document has been saved locally.'
      : job.state === 'download_pending' ? 'Use “Retry download” below to save the existing document.'
      : running ? 'This page follows the local request automatically. You can keep using VMware2OCI.'
      : 'See the status message above for the next action.';
    updateElapsed();
  };
  render();
  let attempts = 0;
  let timer;
  const checkLocalStatus = async () => {
    try {
      // This endpoint reads local metadata only; it never submits a generation.
      const response = await fetch(panel.dataset.statusUrl, {cache: 'no-store', credentials: 'same-origin'});
      if (!response.ok) throw new Error('Local status unavailable');
      const latest = await response.json();
      if (latest.state !== initialState) {
        window.location.reload();
        return;
      }
      job = latest;
      connection.textContent = '';
      render();
    } catch (_) {
      connection.textContent = 'Unable to refresh the status. Your request has not been resubmitted.';
    }
    if (active.includes(initialState) && ++attempts < 450) window.setTimeout(checkLocalStatus, 2000);
    else {
      window.clearInterval(timer);
      if (active.includes(initialState)) connection.textContent = 'Live updates paused. Refresh this page to continue following the request.';
    }
  };
  timer = window.setInterval(updateElapsed, 1000);
  checkLocalStatus();
})();
