'use strict';

const $ = (s) => document.querySelector(s);
const el = (t, c, txt) => { const e = document.createElement(t); if (c) e.className = c; if (txt != null) e.textContent = txt; return e; };

let POLL = null;

async function api(path, opts) {
  const r = await fetch(path, Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts));
  let body = null;
  try { body = await r.json(); } catch (_) { /* empty body is fine */ }
  if (!r.ok) throw new Error((body && body.error) || `Request failed (${r.status})`);
  return body;
}

function humanDuration(sec) {
  if (!isFinite(sec) || sec < 0) return '';
  if (sec < 60) return `${Math.round(sec)}s`;
  if (sec < 3600) return `${Math.round(sec / 60)}m`;
  const h = Math.floor(sec / 3600);
  const m = Math.round((sec % 3600) / 60);
  return m ? `${h}h ${m}m` : `${h}h`;
}

async function loadEstimate(scope) {
  const box = document.querySelector('#settings-lib .estimate');
  if (!box) return;
  try {
    const e = await api(`/api/estimate?scope=${encodeURIComponent(scope || '')}`);
    const per = e.seconds_per_file
      ? `${humanDuration(e.seconds_per_file)} per file`
      : 'no measured pace yet';
    const basis = e.pace_is_measured
      ? 'measured on this machine'
      : 'a rough guess until it has run once';
    if (!e.remaining) {
      box.textContent = `All ${e.total} files in this scope have been checked.`;
      return;
    }
    const passes = Math.ceil(e.remaining / Math.max(1, e.batch));
    box.textContent =
      `${e.remaining} of ${e.total} still to check — about `
      + `${humanDuration(e.estimate_seconds)} of work at ${per} (${basis}). `
      + `At ${e.batch} per ${e.interval} sweep that is ${passes} sweep`
      + `${passes === 1 ? '' : 's'}.`;
  } catch (err) {
    box.textContent = `Could not estimate: ${err.message}`;
  }
}

async function loadLogs() {
  const out = $('#log-out');
  const level = $('#log-filter').value;
  out.textContent = 'Loading...';
  try {
    const r = await api(`/api/logs?level=${encodeURIComponent(level)}&limit=400`);
    out.textContent = r.lines.length
      ? r.lines.join('\n')
      : (level === 'WARNING' ? 'No problems recorded.' : 'Nothing recorded yet.');
    $('#log-note').textContent =
      `Recording at "${r.level}". Written to ${r.path} and kept across restarts.`;
    out.scrollTop = out.scrollHeight;
  } catch (e) {
    out.textContent = e.message;
  }
}

function toast(msg) {
  const t = $('#toast');
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { t.hidden = true; }, 4000);
}

/* ---------- gate ---------- */

async function boot() {
  const g = await api('/api/gate');
  if (g.gate && !g.authed) {
    // Toggle BOTH explicitly. Leaving the gate in the layout when the app is
    // shown leaves a login card sitting above the whole page.
    $('#app').hidden = true;
    $('#gate').hidden = false;
    $('#gate-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      $('#gate-err').hidden = true;
      try {
        await api('/api/login', { method: 'POST', body: JSON.stringify({ pin: $('#pin').value }) });
        location.reload();
      } catch (err) {
        $('#gate-err').textContent = err.message;
        $('#gate-err').hidden = false;
      }
    });
    return;
  }
  $('#gate').hidden = true;
  $('#app').hidden = false;
  wire();
  refresh();
  POLL = setInterval(refreshLight, 3000);
}

/* ---------- tabs ---------- */

function wire() {
  document.querySelectorAll('.tab').forEach((b) => {
    b.addEventListener('click', () => {
      document.querySelectorAll('.tab').forEach((x) => x.classList.remove('active'));
      document.querySelectorAll('.panel').forEach((x) => x.classList.remove('active'));
      b.classList.add('active');
      $('#tab-' + b.dataset.tab).classList.add('active');
      if (b.dataset.tab === 'history') loadLogs();
    });
  });

  $('#btn-logs').addEventListener('click', loadLogs);
  $('#log-filter').addEventListener('change', loadLogs);

  $('#scan-mode').addEventListener('change', () => {
    $('#hours-wrap').style.display = $('#scan-mode').value === 'recent' ? '' : 'none';
  });

  $('#btn-scan').addEventListener('click', async () => {
    const mode = $('#scan-mode').value;
    const body = { mode };
    if (mode === 'recent') body.hours = Number($('#scan-hours').value) || 24;
    const lim = Number($('#scan-limit').value);
    if (lim > 0) body.limit = lim;
    try {
      await api('/api/scan', { method: 'POST', body: JSON.stringify(body) });
      toast('Scan started');
      refreshLight();
    } catch (e) { toast(e.message); }
  });

  $('#btn-stop').addEventListener('click', async () => {
    try { await api('/api/scan/stop', { method: 'POST' }); toast('Stopping after the current file'); }
    catch (e) { toast(e.message); }
  });

  $('#btn-probe').addEventListener('click', async () => {
    const path = $('#probe-path').value.trim();
    if (!path) { toast('Enter a file path first'); return; }
    const out = $('#probe-out');
    out.hidden = false;
    out.textContent = 'Listening. A minute or so from local disk, longer if your '
      + 'media is on a network share...';
    $('#btn-probe').disabled = true;
    try {
      const r = await api('/api/probe', { method: 'POST', body: JSON.stringify({ path }) });
      out.textContent = describeResult(r);
    } catch (e) {
      out.textContent = e.message;
    } finally {
      $('#btn-probe').disabled = false;
      refresh();
    }
  });
}

function describeResult(r) {
  if (!r.checked) return `Could not check this file: ${r.why || 'unknown reason'}`;
  const lines = [];
  lines.push(r.described ? 'NARRATION FOUND' : 'Clean, no narration detected');
  if (r.method === 'no-subtitles') {
    lines.push(`Method: no subtitle track, so the whole soundtrack was sampled (lower confidence)`);
    lines.push(`Narration rate: ${r.narr_per_min}/min (flags at ${'>='} the no-subtitle threshold)`);
  } else {
    lines.push(`Method: subtitle gaps`);
    lines.push(`Talking in the silences: ${r.wpm} words/min over ${r.gap_secs}s of gaps`);
    lines.push(`Of that, description: ${(r.narr * 100).toFixed(0)}%`);
  }
  if (r.evidence && r.evidence.length) {
    lines.push('', 'Heard:');
    r.evidence.forEach((e) => lines.push(`  "${e}"`));
  }
  return lines.join('\n');
}

/* ---------- rendering ---------- */

function findingCard(f, handled) {
  const c = el('div', 'finding');
  const head = el('div', 'head');
  const left = el('div');
  left.appendChild(el('div', 'title', f.title || f.path));
  left.appendChild(el('div', 'muted small', f.path));
  head.appendChild(left);

  const tag = el('span', 'tag ' + (f.confident ? 'conf' : 'low'),
    f.confident ? 'confident' : 'needs a human');
  head.appendChild(tag);
  c.appendChild(head);

  const m = f.method === 'no-subtitles'
    ? `no subtitle track, narration ${f.narr_per_min}/min`
    : `${f.wpm} words/min in the silences, ${(f.narr * 100).toFixed(0)}% description`;
  c.appendChild(el('div', 'metrics', m));

  (f.evidence || []).slice(0, 2).forEach((e) => c.appendChild(el('div', 'quote', `"${e}"`)));

  if (handled) {
    const a = f.action || {};
    const bits = [];
    if (a.deleted) bits.push('file deleted');
    if (a.blocklisted) bits.push('release blocklisted');
    if (a.researched) bits.push('searching for a replacement');
    if (!bits.length && a.why) bits.push(a.why);
    c.appendChild(el('div', 'muted small', bits.join(' · ') || f.status));
  } else {
    const acts = el('div', 'actions');
    const del = el('button', 'btn danger', 'Delete and blocklist');
    del.addEventListener('click', async () => {
      del.disabled = true;
      try {
        await api(`/api/findings/${f.id}/act`, { method: 'POST' });
        toast('Deleted and blocklisted');
        refresh();
      } catch (e) { toast(e.message); del.disabled = false; }
    });
    const keep = el('button', 'btn', 'Leave it alone');
    keep.addEventListener('click', async () => {
      keep.disabled = true;
      try {
        await api(`/api/findings/${f.id}/dismiss`, { method: 'POST' });
        toast('Dismissed');
        refresh();
      } catch (e) { toast(e.message); keep.disabled = false; }
    });
    acts.appendChild(del);
    acts.appendChild(keep);
    c.appendChild(acts);
  }
  return c;
}

function settingRow(key, name, hint, value, type, choices) {
  const row = el('div', 'setting');
  const info = el('div', 'info');
  info.appendChild(el('div', 'name', name));
  info.appendChild(el('div', 'hint', hint));
  row.appendChild(info);

  let input;
  if (type === 'choice') {
    input = el('select');
    choices.forEach(([v, t]) => {
      const o = el('option', null, t); o.value = v; input.appendChild(o);
    });
    input.value = value;
  } else if (type === 'bool') {
    input = el('select');
    [['1', 'On'], ['0', 'Off']].forEach(([v, t]) => {
      const o = el('option', null, t); o.value = v; input.appendChild(o);
    });
    input.value = value ? '1' : '0';
  } else {
    input = el('input');
    input.type = 'number';
    input.step = type === 'float' ? '0.01' : '1';
    input.value = value;
  }
  input.addEventListener('change', async () => {
    const value = type === 'choice' ? input.value
      : type === 'bool' ? input.value === '1'
      : Number(input.value);
    try {
      await api('/api/settings', { method: 'PUT', body: JSON.stringify({ key, value }) });
      toast(`${name} saved`);
      if (key === 'ACTION_MODE') refresh();   // the header pill must follow it
    } catch (e) { toast(e.message); refresh(); }
  });
  row.appendChild(input);
  return row;
}

async function refreshLight() {
  try {
    const s = await api('/api/status');
    paintScan(s);
  } catch (_) { /* transient */ }
}

function paintScan(s) {
  const pill = $('#scan-pill');
  const sc = s.scan;
  if (sc.running) {
    pill.textContent = `scanning ${sc.done}/${sc.total || '?'}`;
    pill.classList.add('busy');
    $('#progress').hidden = false;
    $('#bar-fill').style.width = sc.total ? `${(sc.done / sc.total) * 100}%` : '5%';
    const bits = [];
    if (sc.current) bits.push(`Listening to: ${sc.current}`);
    if (sc.eta_seconds != null) {
      bits.push(`about ${humanDuration(sc.eta_seconds)} left`);
      bits.push(`${humanDuration(sc.seconds_per_file)} per file`);
    }
    $('#progress-text').textContent = bits.join(' · ') || 'Working...';
    $('#btn-scan').disabled = true;
    $('#btn-stop').disabled = false;
  } else {
    pill.textContent = 'idle';
    pill.classList.remove('busy');
    $('#progress').hidden = true;
    $('#btn-scan').disabled = false;
    $('#btn-stop').disabled = true;
    if (paintScan._was) { paintScan._was = false; refresh(); }
  }
  if (sc.running) paintScan._was = true;
}

async function refresh() {
  let s;
  try { s = await api('/api/status'); } catch (e) { toast(e.message); return; }

  $('#version').textContent = 'v' + s.version;
  $('#foot-version').textContent = 'v' + s.version;
  paintScan(s);

  // Whether this thing deletes your files should be readable without hunting
  // through a settings tab.
  const mp = $('#mode-pill');
  const auto = s.action_mode === 'auto';
  mp.textContent = auto ? 'deletes automatically' : 'asks first';
  mp.classList.toggle('armed', auto);

  const cov = s.coverage;
  $('#c-total').textContent = cov.total || 0;
  $('#c-described').textContent = cov.described || 0;
  $('#c-clean').textContent = cov.clean || 0;
  $('#c-unknown').textContent = cov.unknown || 0;

  const ub = $('#unknown-box');
  if (cov.unknown_reasons && cov.unknown_reasons.length) {
    ub.hidden = false;
    const box = $('#unknown-reasons');
    box.textContent = '';
    box.appendChild(el('p', 'muted',
      'These were not judged either way. They are not counted as clean.'));
    cov.unknown_reasons.forEach((r) => {
      box.appendChild(el('div', 'metrics', `${r.count} × ${r.why}`));
    });
  } else { ub.hidden = true; }

  // findings
  const all = (await api('/api/findings?limit=200')).findings;
  const pend = all.filter((f) => f.status === 'pending');
  const done = all.filter((f) => f.status !== 'pending');

  const pw = $('#pending'); pw.textContent = '';
  if (!pend.length) pw.appendChild(el('p', 'empty', 'Nothing is waiting on you.'));
  pend.forEach((f) => pw.appendChild(findingCard(f, false)));

  const hw = $('#handled'); hw.textContent = '';
  if (!done.length) hw.appendChild(el('p', 'empty', 'Nothing has been actioned yet.'));
  done.slice(0, 25).forEach((f) => hw.appendChild(findingCard(f, true)));

  // connections
  const aw = $('#arrs'); aw.textContent = '';
  Object.entries(s.arrs).forEach(([name, v]) => {
    const line = el('div', 'metrics');
    if (!v.configured) line.textContent = `${name}: not configured`;
    else if (v.ok) line.textContent = `${name}: connected (v${v.version})`;
    else line.textContent = `${name}: cannot connect — ${v.error}`;
    aw.appendChild(line);
  });
  const pm = $('#pathmaps');
  pm.textContent = s.path_maps.length
    ? 'Path translation: ' + s.path_maps.map((m) => `${m.from} → ${m.to}`).join(', ')
    : 'No path translation configured. If files are reported as not found, set PATH_MAPS.';

  // runs
  const runs = (await api('/api/runs')).runs;
  $('#runs-empty').hidden = runs.length > 0;
  $('#runs-wrap').hidden = runs.length === 0;
  const tb = $('#runs-tbl').querySelector('tbody');
  tb.textContent = '';
  runs.forEach((r) => {
    const tr = el('tr');
    const started = r.started ? new Date(r.started) : null;
    const finished = r.finished ? new Date(r.finished) : null;
    const took = started && finished
      ? humanDuration((finished - started) / 1000)
      : (r.finished ? '' : 'running');
    const outcome = r.note
      ? r.note
      : !r.finished ? 'in progress'
      : r.flagged ? `${r.flagged} to deal with`
      : 'nothing found';

    const cells = [
      [started ? started.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '', ''],
      [r.mode === 'recent' ? 'New content' : 'Whole library', ''],
      [r.checked ?? 0, 'num'],
      [r.flagged ?? 0, 'num' + (r.flagged ? ' bad' : '')],
      [r.unknown ?? 0, 'num' + (r.unknown ? ' warn' : '')],
      [took, ''],
      [outcome, /error/i.test(outcome) ? 'bad' : ''],
    ];
    cells.forEach(([v, cls]) => tr.appendChild(el('td', cls || null, String(v))));
    tb.appendChild(tr);
  });

  // settings
  const st = s.settings;
  const d = $('#settings-detect'); d.textContent = '';
  d.appendChild(settingRow('WPM_GATE', 'Talking in the silences',
    'Words per minute in the gaps where nobody in the show is speaking. Ordinary episodes score 0 to 2; narrated ones score over 120.',
    st.WPM_GATE, 'float'));
  d.appendChild(settingRow('NARR_GATE', 'How much of it is description',
    'Share of that speech that describes the picture rather than being conversation. Real narration scores 0.29 to 0.48; everything else measured scored 0.00. This is the safety catch.',
    st.NARR_GATE, 'float'));
  d.appendChild(settingRow('NO_SUBS_RATE_GATE', 'Fallback for files with no subtitles',
    'Narration lines per minute when there is no subtitle track to work from. Weaker evidence, so these are never deleted automatically.',
    st.NO_SUBS_RATE_GATE, 'float'));
  d.appendChild(settingRow('MAX_GAP_AUDIO', 'Seconds of audio to listen to',
    'How much of each episode is transcribed. Five minutes of it is enough to be certain. The cost is dominated by reading the file, not by listening: expect roughly a minute per episode from local disk, and four to five minutes if your media is on a network share.',
    st.MAX_GAP_AUDIO, 'float'));

  const a = $('#settings-act'); a.textContent = '';
  a.appendChild(settingRow('ACTION_MODE', 'Who decides',
    'Manual means it tells you and waits. Automatic means it handles it the moment it is sure.',
    st.ACTION_MODE, 'choice',
    [['manual', 'Tell me, I will decide'], ['auto', 'Handle it automatically']]));
  a.appendChild(settingRow('DELETE_FILE', 'Delete the narrated file',
    'Off means the bad copy stays on disk and you are only told about it. Deletions go to your recycle bin if Sonarr or Radarr has one configured.',
    st.DELETE_FILE, 'bool'));
  a.appendChild(settingRow('BLOCKLIST_RELEASE', 'Blocklist that release',
    'Stops the identical copy being downloaded again an hour later. Turning this off is how you end up in a loop.',
    st.BLOCKLIST_RELEASE, 'bool'));
  a.appendChild(settingRow('SEARCH_REPLACEMENT', 'Look for a replacement',
    'Asks Sonarr or Radarr to find another copy straight away. Off leaves the episode missing until something else goes looking.',
    st.SEARCH_REPLACEMENT, 'bool'));
  a.appendChild(settingRow('MAX_ACTIONS_PER_RUN', 'Most files handled per run',
    'A limit on how much one run can do. Anything beyond it is reported instead, so you are told rather than surprised.',
    st.MAX_ACTIONS_PER_RUN, 'int'));

  const sc = $('#settings-sched'); sc.textContent = '';
  sc.appendChild(settingRow('SCHEDULE_ENABLED', 'Check new content',
    'Look at recently imported episodes and films on a schedule.', st.SCHEDULE_ENABLED, 'bool'));
  sc.appendChild(settingRow('SCAN_INTERVAL', 'How often',
    'Hourly catches a bad copy before you sit down to watch it. Daily is lighter on the machine.',
    st.SCAN_INTERVAL, 'choice',
    [['hourly', 'Every hour'], ['every6h', 'Every 6 hours'], ['daily', 'Once a day']]));
  sc.appendChild(settingRow('SCAN_CRON_HOUR', 'Hour',
    'Local hour, 0 to 23. Ignored when running hourly.', st.SCAN_CRON_HOUR, 'int'));
  sc.appendChild(settingRow('SCAN_CRON_MINUTE', 'Minute',
    'Minute past the hour.', st.SCAN_CRON_MINUTE, 'int'));
  sc.appendChild(settingRow('SCAN_WINDOW_HOURS', 'Look back',
    'How many hours of new imports each run considers. Keep this comfortably longer than the gap between runs, or an import can slip through between them.',
    st.SCAN_WINDOW_HOURS, 'int'));

  const lb = $('#settings-lib'); lb.textContent = '';
  lb.appendChild(el('div', 'estimate', 'Working out how long this would take...'));
  loadEstimate(st.LIBRARY_SCAN_SCOPE);
  lb.appendChild(settingRow('LIBRARY_SCAN_SCOPE', 'How thoroughly',
    'Audio description belongs to a release, and a season is normally one release, so checking one episode per season finds it for a fraction of the work. Be aware a season pack can be mixed: the release that prompted this tool had narration on only 3 of its 6 episodes, so a sample can clear a season that is partly affected.',
    st.LIBRARY_SCAN_SCOPE, 'choice',
    [['sample', 'One episode per season, and every film'],
     ['everything', 'Every single file']]));
  lb.appendChild(settingRow('LIBRARY_SCAN_ENABLED', 'Sweep the existing library',
    'Off by default. Turn it on for a while after installing, then off again once it has been through everything.',
    st.LIBRARY_SCAN_ENABLED, 'bool'));
  lb.appendChild(settingRow('LIBRARY_SCAN_INTERVAL', 'How often',
    'Daily gets through a big library quickly; weekly is barely noticeable.',
    st.LIBRARY_SCAN_INTERVAL, 'choice',
    [['daily', 'Every day'], ['weekly', 'Once a week'], ['monthly', 'Once a month']]));
  lb.appendChild(settingRow('LIBRARY_SCAN_DAY', 'Day of the week',
    'Only used for a weekly sweep.', st.LIBRARY_SCAN_DAY, 'choice',
    [['0', 'Monday'], ['1', 'Tuesday'], ['2', 'Wednesday'], ['3', 'Thursday'],
     ['4', 'Friday'], ['5', 'Saturday'], ['6', 'Sunday']].map(([v, t]) => [Number(v), t])));
  lb.appendChild(settingRow('LIBRARY_SCAN_HOUR', 'Hour',
    'Local hour, 0 to 23.', st.LIBRARY_SCAN_HOUR, 'int'));
  lb.appendChild(settingRow('LIBRARY_SCAN_BATCH', 'Files per sweep',
    'How many to get through each time. Budget a minute per file from local disk, or four to five over a network share, and set this to whatever you are happy for it to spend. The next sweep carries on from where this one stopped.',
    st.LIBRARY_SCAN_BATCH, 'int'));

  const lg = $('#settings-log'); lg.textContent = '';
  lg.appendChild(settingRow('LOG_LEVEL', 'How much detail to record',
    'Normal records what was checked and what was done. Detailed adds the mechanics of each file and is what to turn on if one file is being judged wrongly. Problems only records nothing but warnings and failures.',
    st.LOG_LEVEL, 'choice',
    [['ERROR', 'Failures only'], ['WARNING', 'Problems only'],
     ['INFO', 'Normal'], ['DEBUG', 'Detailed']]));
}

boot();
