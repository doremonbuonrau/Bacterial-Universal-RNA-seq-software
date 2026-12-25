/* Narrow offline file adapter. Archify still owns focus, reach, camera and export. */
(() => {
  'use strict';
  const manifest = JSON.parse(document.getElementById('bra-file-manifest').textContent);
  const nodes = new Map(manifest.nodes.map(node => [node.id, node]));
  const svg = document.querySelector('.diagram-container > svg');
  const passport = document.getElementById('focus-chip');
  if (!svg || !passport) throw new Error('Map viewer is missing its node/details seam');
  const style = document.createElement('style');
  style.textContent = `#bra-files{max-height:280px;overflow:auto;border-top:1px solid #749d82;padding-top:8px;font:12px/1.5 system-ui}#bra-files a{display:block;color:inherit;overflow-wrap:anywhere}#bra-files p{margin:4px 0}.bra-map-tools{display:flex;flex-wrap:wrap;gap:8px;padding:10px;color:#214b34;background:#f2f8f3;border-radius:8px;font:13px system-ui}.bra-map-tools input{min-width:180px;max-width:100%;padding:6px}.bra-map-tools p{flex-basis:100%;margin:0}[data-run-status="not run"],[data-run-status="missing"],[data-run-inactive]{opacity:.55}`;
  document.head.append(style);
  const tools = document.createElement('section');
  tools.className = 'bra-map-tools';
  tools.setAttribute('aria-label', 'Actual file navigation');
  const note = document.createElement('p'); note.textContent = manifest.notice;
  const search = document.createElement('input');
  search.type = 'search'; search.placeholder = 'Find file, module or tool'; search.setAttribute('aria-label', search.placeholder);
  const optional = document.createElement('button'); optional.textContent = 'Hide unavailable branches'; optional.setAttribute('aria-pressed', 'false');
  const results = document.createElement('div'); results.setAttribute('aria-live', 'polite');
  tools.append(note, search, optional, results);
  document.querySelector('.diagram-container').before(tools);
  const details = document.createElement('section'); details.id = 'bra-files'; details.setAttribute('aria-label', 'Observed files');
  passport.append(details);
  const rootUrl = new URL(manifest.root_href, location.href);
  function safeUrl(record) {
    if (!record.href || /^[a-z][a-z0-9+.-]*:|^[/\\]/i.test(record.href)) return null;
    const target = new URL(record.href, location.href);
    return target.protocol === rootUrl.protocol && target.host === rootUrl.host && target.pathname.startsWith(rootUrl.pathname) ? target : null;
  }
  function paragraph(text) { const p = document.createElement('p'); p.textContent = text; return p; }
  function addLink(record) {
    const target = safeUrl(record);
    if (!target) { details.append(paragraph(record.path + ' · not bundled / inaccessible')); return; }
    const link = document.createElement('a'); link.href = target.href; link.target = '_blank'; link.rel = 'noopener';
    link.textContent = (record.kind === 'folder' ? 'Open folder · ' : 'Open file · ') + record.path;
    link.addEventListener('click', async event => {
      if (!['http:', 'https:'].includes(location.protocol)) return;
      event.preventDefault();
      try {
        const response = await fetch(target.href, {method: 'HEAD'});
        if (!response.ok) throw new Error('missing');
        window.open(target.href, '_blank', 'noopener');
      } catch (_) { link.removeAttribute('href'); link.textContent = record.path + ' · missing or inaccessible; regenerate the map'; }
    });
    details.append(link);
    const copy = document.createElement('button'); copy.textContent = 'Copy path';
    copy.setAttribute('aria-label', 'Copy path · ' + record.path);
    copy.addEventListener('click', async () => {
      const path = target.protocol === 'file:' ? decodeURIComponent(target.pathname).replace(/^\/(\w:)/, '$1').replaceAll('/', '\\') : record.path;
      try { await navigator.clipboard.writeText(path); copy.textContent = 'Copied'; }
      catch (_) {
        const field = document.createElement('input'); field.readOnly = true; field.value = path;
        field.setAttribute('aria-label', 'Select and copy path manually'); details.append(field); field.focus(); field.select();
        copy.textContent = 'Select path to copy';
      }
    });
    details.append(copy);
  }
  function show() {
    const id = document.getElementById('focus-id').textContent.trim(), node = nodes.get(id);
    details.replaceChildren();
    if (!node) return;
    details.append(paragraph(node.title + ' · ' + node.status), paragraph(node.calculation), paragraph(node.note));
    if (node.method) details.append(paragraph('Selected method: ' + node.method));
    if (node.input_types) details.append(paragraph('Inputs: ' + node.input_types), paragraph('Outputs: ' + node.output_types), paragraph('Next stages: ' + node.next_stages.map(id => nodes.get(id)?.title || id).join(' → ')));
    if (node.packages?.length) {
      details.append(paragraph('Packages / tools · declarations, not installation claims'));
      for (const item of node.packages) {
        const group = document.createElement('details'), heading = document.createElement('summary');
        heading.textContent = item.name + ' · ' + item.declared_constraint + ' · ' + item.runtime;
        group.append(heading, paragraph(item.purpose), paragraph(item.category + ' · ' + (item.optional ? 'optional' : 'required in this environment')),
          paragraph(item.status), paragraph('Installed version: ' + (item.installed_version || 'not verified')),
          paragraph(item.connectivity), paragraph('Evidence: ' + item.evidence.path + (item.evidence.line ? ':' + item.evidence.line : '')));
        details.append(group);
      }
    }
    if (['de', 'functional', 'network'].includes(node.id) && manifest.parameters) {
      for (const [key, value] of Object.entries(manifest.parameters)) details.append(paragraph(key.replaceAll('_', ' ') + ': ' + value));
    }
    if (node.inputs.length) { details.append(paragraph('Configured inputs')); node.inputs.forEach(addLink); }
    details.append(paragraph('Retained files / local documentation (' + node.files.length + ')'));
    node.files.forEach(addLink);
    if (node.folders?.length) { details.append(paragraph('Containing folders (browser support varies)')); node.folders.forEach(addLink); }
    if (!node.files.length) details.append(paragraph('No corresponding file retained.'));
    if (node.id === 'exports' && manifest.measured_stages?.length) {
      details.append(paragraph('Measured stages (retained log)'));
      for (const stage of manifest.measured_stages) details.append(paragraph(stage.label + ': ' + stage.status + ', ' + stage.duration_seconds + ' s, exit ' + stage.exit));
    }
  }
  new MutationObserver(show).observe(document.getElementById('focus-id'), {childList: true, characterData: true, subtree: true});
  for (const element of svg.querySelectorAll('[data-node-id]')) {
    const node = nodes.get(element.dataset.nodeId);
    if (node) { element.dataset.runStatus = node.status; element.setAttribute('aria-label', node.title + ' · ' + node.status + '. Show details and retained files.'); }
  }
  if (manifest.mode !== 'software') {
    for (const element of svg.querySelectorAll('[data-edge-from]')) {
      if (nodes.get(element.dataset.edgeFrom)?.status !== 'produced' || nodes.get(element.dataset.edgeTo)?.status !== 'produced') element.setAttribute('data-run-inactive', '');
    }
  }
  optional.addEventListener('click', () => {
    const hide = optional.getAttribute('aria-pressed') !== 'true'; optional.setAttribute('aria-pressed', String(hide));
    optional.textContent = hide ? 'Show all branches' : 'Hide unavailable branches';
    const hidden = new Set([...nodes.values()].filter(node => ['not run', 'missing', 'optional'].includes(node.status)).map(node => node.id));
    for (const element of svg.querySelectorAll('[data-node-id], [data-edge-from]')) {
      const belongs = hidden.has(element.dataset.nodeId) || hidden.has(element.dataset.edgeFrom) || hidden.has(element.dataset.edgeTo);
      element.style.display = hide && belongs ? 'none' : '';
    }
  });
  // Canonical exports must contain the full diagram, not temporary collapsed branches.
  document.querySelector('[aria-label="Export diagram"]')?.addEventListener('click', () => {
    if (optional.getAttribute('aria-pressed') === 'true') optional.click();
  }, {capture: true});
  search.addEventListener('input', () => {
    results.replaceChildren(); const query = search.value.trim().toLowerCase(); if (!query) return;
    for (const node of nodes.values()) {
      if (![node.title, node.method, ...node.files.map(file => file.path), ...(node.folders || []).map(file => file.path), ...(node.packages || []).flatMap(item => [item.name, item.package || '', item.runtime])].some(value => value.toLowerCase().includes(query))) continue;
      const button = document.createElement('button'); button.textContent = node.title + ' · ' + node.status;
      button.addEventListener('click', () => { if (optional.getAttribute('aria-pressed') === 'true') optional.click(); svg.querySelector('[data-node-id="' + node.id + '"]').dispatchEvent(new MouseEvent('click', {bubbles: true})); });
      results.append(button);
    }
  });
  show();
})();
