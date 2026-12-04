/* =============================================================================
   app.js — the lifeos overlay PWA. No framework, no build step, no CDN.

   Read docs/16-api-contract.md first; this file is a literal reading of it.

   The one design rule, repeated because it is the point:
     A screen must never render silence as if it were emptiness.
   "Nothing happened", "we are not collecting", and "we collected it lossily"
   are three different facts, and each route tells us which one applies via
   `data_notes` (§2), `visibility`/`window_start` (§3 /infra) and `match_basis`
   (§3 /crossref). If any of that is missing, the UI says so loudly instead of
   rendering a calm empty panel.
   ========================================================================== */

(() => {
  'use strict';

  /* ---------------------------------------------------------------------------
     0. Where the API is
     ------------------------------------------------------------------------ */

  // Same-origin by default (the real deployment is `dsh`-independent: nginx/tailscale
  // serve web/ at / and proxy /api/). Override for local dev with
  //   ?api=http://127.0.0.1:8411        (fixture_server.py)
  //   #api=http://127.0.0.1:8410        (the real API, once it exists)
  const API_BASE = (() => {
    const q = new URLSearchParams(location.search).get('api');
    const h = new URLSearchParams(location.hash.replace(/^#/, '')).get('api');
    const raw = q || h;
    if (raw) return String(raw).replace(/\/+$/, '');
    return '';                        // same origin
  })();

  const TAB_ICONS = {
    // inline SVG so there is no sprite sheet, no font, no network
    today: '<path d="M4 10.5 12 4l8 6.5V20H4z" /><path d="M9.5 20v-5h5v5" />',
    watch: '<rect x="3" y="5" width="18" height="14" rx="2.5" /><polygon points="10,9 16,12 10,15" />',
    records: '<path d="M4 5h16M4 12h16M4 19h10" />',
    queue: '<path d="M3 5h18M3 12h12M3 19h7" />',
    timeline: '<path d="M12 3v18M12 7h7M12 13h-7M12 18h5" />',
    infra: '<path d="M4 6h16M4 12h16M4 18h16" /><circle cx="8" cy="6" r="1.6" /><circle cx="14" cy="12" r="1.6" /><circle cx="9" cy="18" r="1.6" />',
  };

  const POLL_MS = 60_000;             // the queue is polled; nothing is cached
  const UNDO_MS = 7_000;              // how long the undo stays offered

  /* ---------------------------------------------------------------------------
     1. State
     ------------------------------------------------------------------------ */

  const state = {
    tab: 'today',
    recordsTab: 'queue',   // which surface Records is showing
    settingsOpen: false,
    health: null,             // /health envelope-ish
    healthError: null,
    views: {},                // route key -> { data, error, loading, ts }
    dismissed: new Map(),     // "conflict:412" -> { row, server }  (optimistic, local)
    lastDismissed: null,      // key of the most recent dismissal, for undoLast()
    foldOpen: false,          // W-8: the labelled fold under the short list
    debriefOpen: new Map(),   // W-46/W-49: debrief id -> open sections in the READING view; absent = all open
    debriefRead: 'debrief',   // W-46: which payload the reading view shows: 'debrief' | 'debrief_earlier'
    debriefEarlier: null,     // W-46: {date, kind, slot} of the "earlier today" debrief being read
    debriefMode: 'read',      // W-70: 'read' | 'listen' (lyrics-style focus mode)
    eventJump: {},            // event_id -> { open, loading, row, error }  (GET /event/<id>)
    toastTimer: null,
    crossref: { open: null, data: null, error: null, loading: false },
    history: { open: false, data: null, error: null, loading: false },
    join: {
      open: false, item: null, ask: null, sectionIndex: null, wasPlaying: false,
      turns: [], busy: false, recording: false, recSec: 0, error: null,
      speak: true, draft: '',
      quickWrongOpen: false, quickWrongDraft: '', quickWrongBusy: false, quickWrongError: null,
    },
    feedback: {
      open: false, category: 'auto', text: '', busy: false, submitting: false,
      recording: false, recSec: 0, error: null, draft: null, followUps: [],
      answers: {}, piiRedacted: false, context: null, clientKey: null,
      submitted: null, recent: [], recentLoading: false,
    },
    prep: {
      open: false, query: '', pendingLabel: '', eventId: null, eventTitle: null,
      depth: 'auto', speak: true, busy: false, activeJobId: null, phase: 'gathering',
      startedAt: 0, elapsedSec: 0, jobs: [], unreadJob: null,
      unread: false, showForm: true, recording: false, recSec: 0,
      error: null, result: null, playing: false, currentTime: 0, duration: 0,
    },
    mailDetail: null,
    mealsSheetOpen: false,
    media: {
      playerItem: null,
      playerMode: 'auto',      // 'auto' | 'inline' | 'video' | 'audio'
      inlineMounted: false,
      takeawayDraft: '',
      busy: false,
      error: null,
      saveOpen: false,
      saveUrl: '',
      savePillar: '',
      saveAutoDl: true,
      channelsOpen: false,
      channels: [],
      channelsLoading: false,
      chanInput: '',
      chanPillar: 'creative_learning',
      sleepMinutes: 0,
      sleepEndsAt: 0,
      sleepTimeout: null,
    },
    watchMode: 'all',           // 'all' | 'bedtime' | 'podcast' | 'youtube'
    watchDuration: null,       // null | 'quick' | 'standard' | 'deep'
    watchRecentOpen: false,
    search: { active: false, query: '', source: 'all', loading: false, error: null, data: null },
    proposals: { local: new Map(), ui: new Map() },
    ledgerKind: 'open',
    timelineRange: '3d',
    // W-94 (PRJ-16): session-only life-goal pillar focus (never persisted across launches)
    pillar: null,                 // null (All) | faith_people | health | career | creative_learning | life_ops | unclassified
    queueGroupMode: 'priority',   // 'priority' | 'pillar'
    pillarSheetOpen: false,
    pillarCollapsed: new Set(),
  };

  const PILLARS = [
    { slug: 'faith_people', label: 'Faith & People', short: 'Faith & People', desc: 'Family, kids, church, relationships' },
    { slug: 'health', label: 'Health', short: 'Health', desc: 'Workouts, sleep, medical, energy' },
    { slug: 'career', label: 'Career', short: 'Career', desc: 'Work comms, projects, growth' },
    { slug: 'creative_learning', label: 'Creative & Learning', short: 'Creative', desc: 'Creative projects, music, French' },
    { slug: 'life_ops', label: 'Life Ops', short: 'Life Ops', desc: 'Bills, errands, logistics, homelab' },
  ];
  const PILLAR_BY_SLUG = Object.fromEntries(PILLARS.map(p => [p.slug, p]));
  const PILLAR_ORDER = PILLARS.map(p => p.slug);

  function pillarInfo(slug) {
    if (slug && PILLAR_BY_SLUG[slug]) return PILLAR_BY_SLUG[slug];
    return { slug: 'unclassified', label: 'Unclassified', short: 'Unclassified', desc: 'Not yet matched to a pillar' };
  }

  function pillarKeyOf(obj) {
    const p = obj && typeof obj.pillar === 'string' ? obj.pillar : null;
    return p && PILLAR_BY_SLUG[p] ? p : 'unclassified';
  }

  function pillarMatches(obj, filterSlug) {
    if (!filterSlug) return true;
    return pillarKeyOf(obj) === filterSlug;
  }

  function pillarDot(slug) {
    const key = slug && PILLAR_BY_SLUG[slug] ? slug : 'unclassified';
    return el('span', { class: `pillar-dot pillar-dot--${key}`, 'aria-hidden': 'true' });
  }

  function pillarTag(slug) {
    if (!slug || !PILLAR_BY_SLUG[slug]) return null;
    const info = PILLAR_BY_SLUG[slug];
    return el('span', {
      class: 'pillar-tag',
      dataset: { pillarTag: info.slug },
    }, [pillarDot(info.slug), el('span', { text: info.short })]);
  }

  function pillarCountsSum(counts, excludeSlug = null) {
    if (!counts || typeof counts !== 'object') return 0;
    let total = 0;
    for (const k of [...PILLAR_ORDER, 'unclassified']) {
      if (excludeSlug && k === excludeSlug) continue;
      total += Number(counts[k]) || 0;
    }
    return total;
  }

  function setPillar(next) {
    const normalized = next && (PILLAR_BY_SLUG[next] || next === 'unclassified') ? next : null;
    if (state.pillar === normalized) return;
    state.pillar = normalized;
    telemetryAction('pillar_filter', normalized ? `pillar:${normalized}` : 'pillar:all');
    paint();
    load('queue', { quiet: true });
    if (state.foldOpen || (state.tab === 'records' && state.recordsTab === 'queue')) {
      load('fold', { quiet: true });
    }
    if (state.tab === 'records' && state.recordsTab === 'ledger') {
      load('ledger', { quiet: true });
    }
  }

  function setQueueGroupMode(mode) {
    const next = mode === 'pillar' ? 'pillar' : 'priority';
    if (state.queueGroupMode === next) return;
    state.queueGroupMode = next;
    telemetryAction('pillar_group_mode', `mode:${next}`);
    paint();
  }

  function openPillarSheet() {
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    state.join = { ...state.join, open: false };
    state.prep.open = false;
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    resetMediaSheets();
    state.pillarSheetOpen = true;
    openSheet();
  }

  function clearMediaSleepTimer() {
    if (state.media.sleepTimeout) {
      clearTimeout(state.media.sleepTimeout);
      state.media.sleepTimeout = null;
    }
    state.media.sleepMinutes = 0;
    state.media.sleepEndsAt = 0;
  }

  function resetMediaSheets() {
    clearMediaSleepTimer();
    state.media.playerItem = null;
    state.media.inlineMounted = false;
    state.media.error = null;
    state.media.saveOpen = false;
    state.media.channelsOpen = false;
  }

  function pillarBar(counts, { label = 'Filter by pillar', active = state.pillar, onPick = setPillar, showZero = true, scroll = false } = {}) {
    const map = counts && typeof counts === 'object' ? counts : {};
    const total = pillarCountsSum(map);
    const pills = [
      el('button', {
        class: `pillar-pill ${!active ? 'is-on' : ''}`,
        type: 'button',
        'aria-pressed': String(!active),
        dataset: { pillarFilter: 'all' },
        on: { click: () => onPick(null) },
      }, [
        el('span', { text: 'All' }),
        total > 0 ? el('span', { class: 'pillar-pill__n', text: String(total) }) : null,
      ]),
    ];
    for (const p of PILLARS) {
      const n = Number(map[p.slug]) || 0;
      if (!showZero && n === 0 && active !== p.slug) continue;
      pills.push(el('button', {
        class: `pillar-pill ${active === p.slug ? 'is-on' : ''} ${n === 0 ? 'is-empty' : ''}`,
        type: 'button',
        'aria-pressed': String(active === p.slug),
        dataset: { pillarFilter: p.slug },
        on: { click: () => onPick(active === p.slug ? null : p.slug) },
      }, [
        pillarDot(p.slug),
        el('span', { text: p.short }),
        el('span', { class: 'pillar-pill__n', text: String(n) }),
      ]));
    }
    const unc = Number(map.unclassified) || 0;
    if (unc > 0 || active === 'unclassified') {
      pills.push(el('button', {
        class: `pillar-pill ${active === 'unclassified' ? 'is-on' : ''} ${unc === 0 ? 'is-empty' : ''}`,
        type: 'button',
        'aria-pressed': String(active === 'unclassified'),
        dataset: { pillarFilter: 'unclassified' },
        on: { click: () => onPick(active === 'unclassified' ? null : 'unclassified') },
      }, [
        pillarDot('unclassified'),
        el('span', { text: 'Unclassified' }),
        el('span', { class: 'pillar-pill__n', text: String(unc) }),
      ]));
    }
    return el('div', {
      class: scroll ? 'pillar-bar pillar-bar--scroll' : 'pillar-bar',
      role: 'group',
      'aria-label': label,
      dataset: { pillarBar: '' },
    }, pills);
  }

  function todayPillarSummary() {
    const debItem = state.views['debrief']?.data?.results?.[0] || null;
    const debSec = debItem?.pillar_counts?.sections || {};
    const debAsk = debItem?.pillar_counts?.asks || {};
    const qCounts = state.views['queue']?.data?.counts?.by_pillar || {};
    const mCounts = state.views['media']?.data?.counts?.by_pillar || {};
    const out = {};
    for (const slug of [...PILLAR_ORDER, 'unclassified']) {
      out[slug] = {
        sections: Number(debSec[slug]) || 0,
        asks: Number(debAsk[slug]) || 0,
        queue: Number(qCounts[slug]) || 0,
        watch: Number(mCounts[slug]) || 0,
      };
    }
    return out;
  }

  function pillarLensControl() {
    const active = state.pillar;
    const info = active ? pillarInfo(active) : null;
    const btn = el('button', {
      class: `pillar-lens-btn ${active ? 'is-active' : ''}`,
      type: 'button',
      'aria-haspopup': 'dialog',
      'aria-pressed': String(!!active),
      'aria-label': active ? `Focused on ${info.label}. Change pillar focus.` : 'All pillars. Focus on a life-goal pillar.',
      dataset: { pillarLens: active || 'all' },
      on: { click: () => openPillarSheet() },
    }, [
      active ? pillarDot(active) : null,
      el('span', { text: active ? info.short : 'All pillars' }),
      el('span', { 'aria-hidden': 'true', text: '▾' }),
    ]);
    if (!active) return el('div', { class: 'pillar-lens-wrap' }, [btn]);
    const clr = el('button', {
      class: 'pillar-lens-clear',
      type: 'button',
      'aria-label': 'Clear pillar focus and show all pillars',
      dataset: { pillarClear: '' },
      text: '×',
      on: { click: () => setPillar(null) },
    });
    return el('div', { class: 'pillar-lens-wrap' }, [btn, clr]);
  }

  function renderPillarSheet(frag) {
    const summary = todayPillarSummary();
    const totalQueue = PILLAR_ORDER.reduce((s, k) => s + summary[k].queue, summary.unclassified.queue);
    const totalSec = PILLAR_ORDER.reduce((s, k) => s + summary[k].sections, summary.unclassified.sections);
    const totalWatch = PILLAR_ORDER.reduce((s, k) => s + summary[k].watch, summary.unclassified.watch);
    frag.append(el('p', {
      class: 'pillar-sheet__intro sub',
      text: 'Filter Today, Watch, Debrief, Queue, and Ledger to one area. Resets when you reopen lifeos.',
    }));
    const list = el('div', { class: 'pillar-sheet__list', dataset: { pillarSheetList: '' } });
    const countText = (secN, askN, qN, wN = 0) => {
      const parts = [];
      if (secN > 0) parts.push(`${secN} ${secN === 1 ? 'section' : 'sections'}`);
      if (askN > 0) parts.push(`${askN} ${askN === 1 ? 'ask' : 'asks'}`);
      if (qN > 0) parts.push(`${qN} waiting`);
      if (wN > 0) parts.push(`${wN} watch`);
      return parts.length ? parts.join(' · ') : 'Quiet right now';
    };
    list.append(el('button', {
      class: `pillar-sheet__row ${!state.pillar ? 'is-on' : ''}`,
      type: 'button',
      dataset: { pillarPick: 'all' },
      'aria-pressed': String(!state.pillar),
      on: { click: () => { closeSheet(); setPillar(null); } },
    }, [
      el('span', { class: 'pillar-sheet__main' }, [
        el('span', { class: 'pillar-sheet__title', text: 'All pillars' }),
        el('span', { class: 'pillar-sheet__desc', text: 'Everything across your day' }),
      ]),
      el('span', { class: 'pillar-sheet__meta', text: `${totalSec} sec · ${totalQueue} waiting${totalWatch ? ` · ${totalWatch} watch` : ''}` }),
    ]));
    for (const p of PILLARS) {
      const c = summary[p.slug];
      list.append(el('button', {
        class: `pillar-sheet__row ${state.pillar === p.slug ? 'is-on' : ''}`,
        type: 'button',
        dataset: { pillarPick: p.slug },
        'aria-pressed': String(state.pillar === p.slug),
        on: { click: () => { closeSheet(); setPillar(p.slug); } },
      }, [
        el('span', { class: 'pillar-sheet__main' }, [
          el('span', { class: 'pillar-sheet__title' }, [pillarDot(p.slug), el('span', { text: p.label })]),
          el('span', { class: 'pillar-sheet__desc', text: p.desc }),
        ]),
        el('span', { class: 'pillar-sheet__meta', text: countText(c.sections, c.asks, c.queue, c.watch) }),
      ]));
    }
    const u = summary.unclassified;
    if (u.sections + u.asks + u.queue + u.watch > 0 || state.pillar === 'unclassified') {
      list.append(el('button', {
        class: `pillar-sheet__row ${state.pillar === 'unclassified' ? 'is-on' : ''}`,
        type: 'button',
        dataset: { pillarPick: 'unclassified' },
        'aria-pressed': String(state.pillar === 'unclassified'),
        on: { click: () => { closeSheet(); setPillar('unclassified'); } },
      }, [
        el('span', { class: 'pillar-sheet__main' }, [
          el('span', { class: 'pillar-sheet__title' }, [pillarDot('unclassified'), el('span', { text: 'Unclassified' })]),
          el('span', { class: 'pillar-sheet__desc', text: 'Items not yet matched to a pillar' }),
        ]),
        el('span', { class: 'pillar-sheet__meta', text: countText(u.sections, u.asks, u.queue, u.watch) }),
      ]));
    }
    frag.append(list);
  }

  const $ = (sel, root = document) => root.querySelector(sel);

  /* ---------------------------------------------------------------------------
     2. Transport
     ------------------------------------------------------------------------ */

  async function apiGet(path) {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), 12_000);
    try {
      const res = await fetch(API_BASE + path, {
        headers: { Accept: 'application/json' },
        cache: 'no-store',            // contract §1: no stale queue survives a re-import
        signal: ctl.signal,
      });
      const text = await res.text();
      let json = null;
      try { json = text ? JSON.parse(text) : null; } catch { /* handled below */ }
      if (!res.ok) throw new HttpError(res.status, json?.error?.detail || json?.detail || res.statusText, json);
      if (json === null) throw new HttpError(res.status, 'response was not JSON', null);
      return json;
    } finally {
      clearTimeout(t);
    }
  }

  class HttpError extends Error {
    constructor(status, detail, body) {
      super(detail || `HTTP ${status}`);
      this.status = status;
      this.body = body;
    }
  }

  /* ---------------------------------------------------------------------------
     2b. First-party PWA usage telemetry (W-87, collect-only, zero PII)
     ------------------------------------------------------------------------ */

  const TELEMETRY_PAUSE_KEY = 'lifeos.telemetry.paused';
  const TELEMETRY_QUEUE_KEY = 'lifeos.telemetry.queue';
  const TELEMETRY_FLUSH_MS = 25_000;
  const TELEMETRY_MIN_DWELL_MS = 250;
  const TELEMETRY_BATCH_TRIGGER = 20;
  const TELEMETRY_MAX_BATCH = 50;
  const TELEMETRY_MAX_QUEUE = 120;
  const TELEMETRY_SCREENS = new Set([
    'today', 'watch', 'debrief', 'proposals', 'records', 'queue', 'timeline', 'ledger', 'prep', 'infra', 'brief', 'ask',
  ]);
  const TELEMETRY_TARGET_RE = /^[a-z0-9:_./-]{1,96}$/;
  const TELEMETRY_CONTROL_RE = /^[a-z0-9_.-]{1,64}$/;

  const telemetry = {
    started: false,
    sessionId: (() => {
      try {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
          return window.crypto.randomUUID();
        }
      } catch { /* fallback below */ }
      return `s_${Math.floor(Math.random() * 1e12).toString(36)}_${Math.floor(Math.random() * 1e12).toString(36)}`;
    })(),
    queue: [],
    flushing: false,
    timer: null,
    dwell: {
      screen: 'today',
      sheet: null,
      targetRef: null,
      activeSinceMs: null,
      accumulatedMs: 0,
    },
    audio: {
      source: null,     // 'debrief' | 'prep'
      targetRef: null,
      playingSinceMs: null,
      el: null,
    },
  };

  function telemetryNowMs() {
    try {
      if (window.performance && typeof window.performance.now === 'function') {
        return window.performance.now();
      }
    } catch { /* fallback */ }
    return Date.now();
  }

  function telemetryUtcNow() {
    return new Date().toISOString().replace(/\.\d+Z$/, 'Z');
  }

  function telemetryIsPaused() {
    try { return window.localStorage.getItem(TELEMETRY_PAUSE_KEY) === '1'; } catch { return false; }
  }

  function telemetrySetPaused(paused) {
    const next = Boolean(paused);
    try { window.localStorage.setItem(TELEMETRY_PAUSE_KEY, next ? '1' : '0'); } catch { /* private mode */ }
    if (next) {
      if (telemetry.timer) { clearTimeout(telemetry.timer); telemetry.timer = null; }
      telemetry.queue = [];
      telemetry.dwell.activeSinceMs = null;
      telemetry.dwell.accumulatedMs = 0;
      telemetry.audio.playingSinceMs = null;
      try { window.localStorage.removeItem(TELEMETRY_QUEUE_KEY); } catch { /* ignore */ }
    } else if (telemetry.started) {
      const cur = telemetryCurrentSurface();
      telemetry.dwell.screen = cur.screen;
      telemetry.dwell.sheet = cur.sheet;
      telemetry.dwell.targetRef = cur.targetRef;
      telemetry.dwell.accumulatedMs = 0;
      telemetry.dwell.activeSinceMs = document.hidden ? null : telemetryNowMs();
    }
  }

  function telemetryDisplayMode() {
    try {
      if (window.navigator && window.navigator.standalone === true) return 'standalone';
      if (window.matchMedia && (
        window.matchMedia('(display-mode: standalone)').matches
        || window.matchMedia('(display-mode: fullscreen)').matches
      )) return 'standalone';
    } catch { /* ignore */ }
    return 'browser';
  }

  function telemetryFormFactor() {
    try {
      if (window.innerWidth <= 768) return 'mobile';
      if (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) return 'mobile';
    } catch { /* ignore */ }
    return 'desktop';
  }

  function telemetryCleanRef(ref) {
    if (typeof ref !== 'string') return null;
    const s = ref.toLowerCase();
    return TELEMETRY_TARGET_RE.test(s) ? s : null;
  }

  function telemetryCleanControl(ctrl) {
    if (typeof ctrl !== 'string') return null;
    const s = ctrl.toLowerCase();
    return TELEMETRY_CONTROL_RE.test(s) ? s : null;
  }

  function telemetryDebriefRef(item) {
    if (!item || !item.debrief_date || !item.kind || !item.slot) return null;
    return telemetryCleanRef(`debrief:${item.debrief_date}/${item.kind}/${item.slot}`);
  }

  function telemetryCurrentSurface() {
    let screen = state.tab === 'records' ? (state.recordsTab || 'queue') : state.tab;
    if (!TELEMETRY_SCREENS.has(screen)) screen = 'today';
    let sheet = null;
    let targetRef = null;
    if (state.settingsOpen) {
      if (state.crossref.open) {
        sheet = 'crossref';
        targetRef = telemetryCleanRef(`event:${state.crossref.open}`);
      } else if (state.history.open) {
        sheet = 'debrief_history';
      } else if (state.join.open) {
        sheet = 'join';
        targetRef = telemetryDebriefRef(state.join.item);
      } else if (state.prep.open) {
        sheet = 'prep';
        if (state.prep.result?.job_id) targetRef = telemetryCleanRef(`prep:${state.prep.result.job_id}`);
        else if (state.prep.activeJobId) targetRef = telemetryCleanRef(`prep:${state.prep.activeJobId}`);
      } else if (state.mailDetail) {
        sheet = 'mail_detail';
        if (state.mailDetail.id != null) targetRef = telemetryCleanRef(`event:${state.mailDetail.id}`);
      } else if (state.media.playerItem) {
        sheet = 'media_player';
        targetRef = telemetryCleanRef(`video:${state.media.playerItem.video_id}`);
      } else if (state.media.saveOpen) {
        sheet = 'media_save';
      } else if (state.media.channelsOpen) {
        sheet = 'media_channels';
      } else if (state.pillarSheetOpen) {
        sheet = null;
      } else {
        sheet = 'settings';
      }
    } else if (screen === 'debrief') {
      const payload = state.views[state.debriefRead]?.data;
      const item = Array.isArray(payload?.results) ? payload.results[0] : null;
      targetRef = telemetryDebriefRef(item);
    }
    return { screen, sheet, targetRef };
  }

  function telemetryLoadStoredQueue() {
    try {
      const raw = window.localStorage.getItem(TELEMETRY_QUEUE_KEY);
      if (!raw) return [];
      const arr = JSON.parse(raw);
      return Array.isArray(arr) ? arr.slice(-TELEMETRY_MAX_QUEUE) : [];
    } catch { return []; }
  }

  function telemetrySaveStoredQueue(items) {
    try {
      if (!items.length) {
        window.localStorage.removeItem(TELEMETRY_QUEUE_KEY);
      } else {
        window.localStorage.setItem(TELEMETRY_QUEUE_KEY, JSON.stringify(items.slice(-TELEMETRY_MAX_QUEUE)));
      }
    } catch { /* quota/private mode */ }
  }

  function telemetryScheduleFlush() {
    if (telemetry.timer || telemetryIsPaused() || !telemetry.queue.length) return;
    telemetry.timer = setTimeout(() => {
      telemetry.timer = null;
      if (!telemetryIsPaused() && !document.hidden && telemetry.queue.length) {
        telemetryFlush({ beacon: false });
      }
    }, TELEMETRY_FLUSH_MS);
  }

  function telemetryPush(ev) {
    if (telemetryIsPaused()) return;
    if (!ev || typeof ev !== 'object') return;
    telemetry.queue.push(ev);
    if (telemetry.queue.length > TELEMETRY_MAX_QUEUE) {
      telemetry.queue = telemetry.queue.slice(-TELEMETRY_MAX_QUEUE);
    }
    if (telemetry.queue.length >= TELEMETRY_BATCH_TRIGGER) {
      telemetryFlush({ beacon: false });
    } else {
      telemetryScheduleFlush();
    }
  }

  function telemetryMakeEvent(eventType, overrides = {}) {
    const cur = telemetryCurrentSurface();
    return {
      session_id: telemetry.sessionId,
      event_type: eventType,
      occurred_at_utc: telemetryUtcNow(),
      display_mode: telemetryDisplayMode(),
      form_factor: telemetryFormFactor(),
      screen: TELEMETRY_SCREENS.has(overrides.screen) ? overrides.screen : cur.screen,
      sheet: overrides.sheet !== undefined ? overrides.sheet : cur.sheet,
      control_id: overrides.control_id !== undefined ? telemetryCleanControl(overrides.control_id) : null,
      target_ref: overrides.target_ref !== undefined ? telemetryCleanRef(overrides.target_ref) : cur.targetRef,
      dwell_ms: overrides.dwell_ms !== undefined ? overrides.dwell_ms : null,
      audio_ms: overrides.audio_ms !== undefined ? overrides.audio_ms : null,
      meta: overrides.meta !== undefined ? overrides.meta : null,
    };
  }

  function telemetryAction(controlId, targetRef = null, meta = null) {
    if (!telemetry.started || telemetryIsPaused()) return;
    const ctrl = telemetryCleanControl(controlId);
    if (!ctrl) return;
    telemetryPush(telemetryMakeEvent('action', {
      control_id: ctrl,
      target_ref: targetRef !== null ? telemetryCleanRef(targetRef) : null,
      meta: meta && typeof meta === 'object' ? meta : null,
    }));
  }

  function telemetryFlushDwell({ resetTimer = true } = {}) {
    if (!telemetry.started || telemetryIsPaused()) return;
    const d = telemetry.dwell;
    if (d.activeSinceMs !== null) {
      d.accumulatedMs += Math.max(0, telemetryNowMs() - d.activeSinceMs);
      d.activeSinceMs = (resetTimer && !document.hidden) ? telemetryNowMs() : null;
    }
    const ms = Math.round(d.accumulatedMs);
    d.accumulatedMs = 0;
    if (ms >= TELEMETRY_MIN_DWELL_MS) {
      telemetryPush(telemetryMakeEvent('screen_dwell', {
        screen: d.screen,
        sheet: d.sheet,
        target_ref: d.targetRef,
        dwell_ms: Math.min(ms, 86_400_000),
        audio_ms: null,
      }));
    }
  }

  function telemetrySyncSurface() {
    if (!telemetry.started || telemetryIsPaused()) return;
    const next = telemetryCurrentSurface();
    const d = telemetry.dwell;
    if (next.screen === d.screen && next.sheet === d.sheet) {
      if (!d.targetRef && next.targetRef) d.targetRef = next.targetRef;
      return;
    }
    telemetryFlushDwell({ resetTimer: false });
    d.screen = next.screen;
    d.sheet = next.sheet;
    d.targetRef = next.targetRef;
    d.accumulatedMs = 0;
    d.activeSinceMs = document.hidden ? null : telemetryNowMs();
  }

  function telemetryAudioStart(source, targetRef, audioEl) {
    if (!telemetry.started || telemetryIsPaused()) return;
    if (telemetry.audio.playingSinceMs !== null) {
      telemetryAudioFlush({ keepPlaying: false });
    }
    telemetry.audio.source = source;
    telemetry.audio.targetRef = telemetryCleanRef(targetRef);
    telemetry.audio.el = audioEl || null;
    telemetry.audio.playingSinceMs = telemetryNowMs();
  }

  function telemetryAudioFlush({ keepPlaying = false } = {}) {
    if (!telemetry.started || telemetryIsPaused()) return;
    const au = telemetry.audio;
    if (au.playingSinceMs === null) return;
    const nowMs = telemetryNowMs();
    const ms = Math.round(Math.max(0, nowMs - au.playingSinceMs));
    au.playingSinceMs = keepPlaying ? nowMs : null;
    if (ms < TELEMETRY_MIN_DWELL_MS) return;
    const meta = { screen_hidden: Boolean(document.hidden) };
    const a = au.el;
    if (a) {
      if (Number.isFinite(a.duration) && a.duration > 0 && Number.isFinite(a.currentTime)) {
        const comp = Math.max(0, Math.min(1, a.currentTime / a.duration));
        meta.completion = Math.round(comp * 10000) / 10000;
      }
      if (Number.isFinite(a.playbackRate) && a.playbackRate >= 0.5 && a.playbackRate <= 3.0) {
        meta.playback_rate = Math.round(a.playbackRate * 1000) / 1000;
      }
    }
    telemetryPush(telemetryMakeEvent('audio_segment', {
      screen: au.source === 'prep' ? 'prep' : 'debrief',
      sheet: au.source === 'prep' && state.prep.open ? 'prep' : null,
      target_ref: au.targetRef,
      dwell_ms: null,
      audio_ms: Math.min(ms, 86_400_000),
      meta,
    }));
  }

  async function telemetryFlush({ beacon = false } = {}) {
    if (telemetry.timer) { clearTimeout(telemetry.timer); telemetry.timer = null; }
    if (telemetryIsPaused()) return;
    if (!telemetry.queue.length) return;
    if (telemetry.flushing && !beacon) return;

    const batch = telemetry.queue.splice(0, TELEMETRY_MAX_BATCH);
    const body = JSON.stringify({ events: batch });
    const endpoint = API_BASE + '/telemetry';

    if (beacon && !API_BASE && window.navigator && typeof window.navigator.sendBeacon === 'function') {
      try {
        const ok = window.navigator.sendBeacon(endpoint, new Blob([body], { type: 'application/json' }));
        if (ok) {
          telemetrySaveStoredQueue(telemetry.queue);
          return;
        }
      } catch { /* fall through to keepalive fetch */ }
    }

    telemetry.flushing = true;
    try {
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body,
        keepalive: true,
        cache: 'no-store',
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      telemetrySaveStoredQueue(telemetry.queue);
    } catch {
      // Offline or transient API error: put batch back into bounded retry buffer, never disturb UI.
      const requeued = batch.map(ev => ({
        ...ev,
        meta: { ...(ev.meta || {}), queued_offline: true },
      }));
      telemetry.queue = [...requeued, ...telemetry.queue].slice(-TELEMETRY_MAX_QUEUE);
      telemetrySaveStoredQueue(telemetry.queue);
    } finally {
      telemetry.flushing = false;
    }
  }

  function telemetryOnVisibilityChange() {
    if (!telemetry.started || telemetryIsPaused()) return;
    if (document.hidden) {
      // Pause dwell immediately so time while phone is locked / app backgrounded never counts.
      telemetryFlushDwell({ resetTimer: false });
      telemetryAudioFlush({ keepPlaying: telemetry.audio.playingSinceMs !== null });
      telemetryFlush({ beacon: true });
    } else {
      const cur = telemetryCurrentSurface();
      telemetry.dwell.screen = cur.screen;
      telemetry.dwell.sheet = cur.sheet;
      telemetry.dwell.targetRef = cur.targetRef;
      telemetry.dwell.accumulatedMs = 0;
      telemetry.dwell.activeSinceMs = telemetryNowMs();
      if (telemetry.queue.length) telemetryFlush({ beacon: false });
    }
  }

  function telemetryOnPageHide() {
    if (!telemetry.started || telemetryIsPaused()) return;
    telemetryFlushDwell({ resetTimer: false });
    telemetryAudioFlush({ keepPlaying: false });
    telemetryPush(telemetryMakeEvent('session_end'));
    telemetryFlush({ beacon: true });
  }

  function telemetryStart() {
    if (telemetry.started) return;
    telemetry.started = true;
    document.addEventListener('visibilitychange', telemetryOnVisibilityChange);
    window.addEventListener('pagehide', telemetryOnPageHide);

    if (!telemetryIsPaused()) {
      const stored = telemetryLoadStoredQueue();
      if (stored.length) {
        telemetry.queue = [...stored, ...telemetry.queue].slice(-TELEMETRY_MAX_QUEUE);
        telemetrySaveStoredQueue([]);
      }
      const cur = telemetryCurrentSurface();
      telemetry.dwell.screen = cur.screen;
      telemetry.dwell.sheet = cur.sheet;
      telemetry.dwell.targetRef = cur.targetRef;
      telemetry.dwell.accumulatedMs = 0;
      telemetry.dwell.activeSinceMs = document.hidden ? null : telemetryNowMs();
      telemetryPush(telemetryMakeEvent('session_start'));
    }

    window.__lifeos_telemetry = {
      flush: (opts) => telemetryFlush(opts),
      flushDwell: () => telemetryFlushDwell({ resetTimer: true }),
      flushAudio: () => telemetryAudioFlush({ keepPlaying: telemetry.audio.playingSinceMs !== null }),
      queueLen: () => telemetry.queue.length,
      isPaused: () => telemetryIsPaused(),
      sessionId: () => telemetry.sessionId,
    };
  }

  /* ---------------------------------------------------------------------------
     3. Honest time  (contract §4.1 and §5)
     ------------------------------------------------------------------------ */

  // Fields that must never be rendered. `occurred_at` is naive local wall clock
  // carrying a literal 'Z'; showing it is the bug the whole read model exists to avoid
  // (contract §4.1). `utcInstant()` below only ever reads from an allow-list, and dev
  // builds assert the inverse so a future edit cannot quietly add a naive field.
  const FORBIDDEN_TIME_FIELDS = ['occurred_at', 'meeting_at', 'related_at'];

  const TIME_FIELDS = [
    'occurred_at_utc', 'last_seen', 'thread_last', 'generated_at', 'at',
    // §3 naming rule (2026-11-04): every timestamp on the wire ends in `_utc`. The
    // suffixless `meeting_start_at`/`meeting_end_at`/`meeting_at` names are gone —
    // they meant "corrected UTC" in the view, which no consumer could have guessed.
    'meeting_start_at_utc', 'meeting_end_at_utc', 'related_at_utc',
  ];

  // Dev-build guard: `?strict` fails loudly if a naive field ever reaches the
  // allow-list above. Declared after TIME_FIELDS on purpose (const is not hoisted).
  if (new URLSearchParams(location.search).has('strict')) {
    for (const f of FORBIDDEN_TIME_FIELDS) {
      if (TIME_FIELDS.includes(f)) {
        throw new Error(`naive time field "${f}" reached the renderer allow-list`);
      }
    }
  }

  /** Pick the UTC-derived instant off a row, or null. Never reads `occurred_at`. */
  function utcInstant(row) {
    if (!row || typeof row !== 'object') return null;
    for (const f of TIME_FIELDS) {
      if (typeof row[f] === 'string' && row[f]) return { value: row[f], basis: row.time_basis || null };
    }
    return null;
  }

  function parseUtc(s) {
    if (!s) return null;
    // Contract timestamps are fixed-width 'YYYY-MM-DDTHH:MM:SSZ'. Browsers parse
    // that fine, but be explicit rather than trusting Date's leniency.
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z$/.exec(s);
    if (m) return new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]));
    const d = new Date(s);
    return Number.isNaN(d.getTime()) ? null : d;
  }

  const MIN = 60_000, HOUR = 3_600_000, DAY = 86_400_000;

  /** "14:02" in the viewer's zone, from a UTC instant. */
  function clockOf(s) {
    const d = parseUtc(s);
    if (!d) return null;
    return new Intl.DateTimeFormat(undefined, {
      hour: '2-digit', minute: '2-digit', hour12: false,
    }).format(d);
  }

  /** "Tue 14:02" — for anything not from today. */
  function dayClockOf(s) {
    const d = parseUtc(s);
    if (!d) return null;
    return new Intl.DateTimeFormat(undefined, {
      weekday: 'short', hour: '2-digit', minute: '2-digit', hour12: false,
    }).format(d);
  }

  /** "3d ago" / "in 2h" — relative, coarse, and never a bare timestamp. */
  /**
   * "3d ago" / "in 22h" / "1.3w ago".
   *
   * One formatter, used by every relative time in the app. There used to be two (this
   * one and `humanMinutes`), with different breakpoints — so a 210 h detector gap read
   * "9d ago" on a card and "1.3w" in a crossref, and neither was wrong on its own. The
   * measured conflict gap distribution is median 77 h / max 210 h, i.e. days and weeks
   * are the COMMON case, so the week band matters and the unit has to be shared.
   */
  function relOf(s, now = Date.now()) {
    const d = parseUtc(s);
    if (!d) return null;
    const delta = d.getTime() - now;
    const abs = Math.abs(delta);
    const fut = delta > 0;
    let n;
    if (abs < MIN) return 'just now';
    if (abs < HOUR) {
      n = Math.round(abs / MIN);
      return fut ? `in ${n}m` : `${n}m ago`;
    }
    if (abs < DAY) {
      n = Math.round(abs / HOUR);
      return fut ? `in ${n}h` : `${n}h ago`;
    }
    if (abs < 7 * DAY) {
      const days = Math.round((abs / DAY) * 10) / 10;
      const shown = Number.isInteger(days) ? String(days) : days.toFixed(1);
      return fut ? `in ${shown}d` : `${shown}d ago`;
    }
    if (abs < 365 * DAY) {
      const w = Math.round((abs / (7 * DAY)) * 10) / 10;
      const shown = Number.isInteger(w) ? String(w) : w.toFixed(1);
      return fut ? `in ${shown}w` : `${shown}w ago`;
    }
    n = Math.round(abs / (365 * DAY));
    return fut ? `in ${n}y` : `${n}y ago`;
  }

  /**
   * The single time-rendering primitive for a row.
   *
   * contract §5: render the UTC-corrected wall time in the viewer's zone, never
   * `occurred_at`. A `local_naive` basis needs NO badge — the correction is
   * per-row and already applied; a badge would imply the value on screen is
   * suspect, which is exactly backwards. The basis is exposed as a `title` and
   * in the Infra screen, where it explains a window that looks shifted.
   */
  function timeNode(row, opts = {}) {
    const inst = utcInstant(row);
    if (!inst) {
      return el('span', {
        class: 'meta meta--unknown',
        text: 'time not recorded',
        title: 'This row carries no occurred_at_utc. It is not "now" and it is not midnight.',
      });
    }
    const d = parseUtc(inst.value);
    const now = new Date();
    const sameDay = d && d.toDateString() === now.toDateString();
    const shown = sameDay ? clockOf(inst.value) : dayClockOf(inst.value);
    const rel = relOf(inst.value);

    // verb: how to read this instant. Default is a neutral "at", because a bare clock
    // next to a row asserts nothing about what happened.
    const verb = opts.verb || '';
    const tail = opts.relativeOnly ? rel : `${shown}${opts.noRel ? '' : ` · ${rel}`}`;
    const label = verb ? `${verb} ${tail}` : tail;

    return el('time', {
      class: `meta time ${opts.verb ? 'time--verb' : ''}`,
      text: label,
      datetime: inst.value,          // the machine value is always the UTC one
      title: [basisTitle(inst.basis, inst.value), opts.basisNote].filter(Boolean).join(' — '),
    });
  }

  /**
   * What a conflict row offers about time, besides its age (W-40). The detector's clock is the
   * only timestamp `occurred_at_utc` holds for a conflict (contract §3, §4 rule 5); it is never
   * captioned "happened" and, since W-40, not shown at all.
   */
  function rowTimeNode(item) {
    // W-40: the detector's clock is not shown on a row at all ("flagged 6m ago" was always minutes,
    // since a conflict carries its latest re-raise). What waits is dated by `waiting_since_utc`
    // on the row's face. What remains here is the jump to the linked event's own instant.
    if (!item || item.kind !== 'conflict') return timeNode(item);
    const eventId = item.addressable_by?.event_id;
    if (!eventId) return null;
    // A conflict's detector clock and its event's instant are the same column name but
    // not the same quantity (median gap 77 h), so the event's own instant has to be fetched:
    // GET /event/<id>, added to the contract for this.
    const state_ = state.eventJump[eventId];
    return el('div', { class: 'time-wrap' }, [
      el('button', {
        class: 'jump',
        type: 'button',
        'aria-expanded': String(!!state_?.open),
        dataset: { eventId: String(eventId) },
        on: { click: () => toggleEventJump(eventId) },
      }, [
        el('span', { class: 'jump__label', text: 'Event time' }),
        el('span', { class: 'jump__chev', 'aria-hidden': 'true', text: state_?.open ? '▾' : '▸' }),
      ]),
      state_?.open ? eventJumpBody(eventId) : null,
    ]);
  }

  /**
   * The event behind a conflict. Fetched on demand — never denormalised onto the
   * conflict item, because then two copies of one instant could disagree (§3).
   *
   * A 404 means the linked row no longer resolves: the conflict simply renders without
   * a jump. That is a normal state, not an error, so it must not look like one.
   */
  function eventJumpBody(eventId) {
    const st = state.eventJump[eventId] || {};
    if (st.loading) return el('p', { class: 'jump__body meta', text: 'reading…' });
    if (st.error) {
      return el('p', {
        class: 'jump__body meta',
        text: st.error instanceof HttpError && st.error.status === 404
          ? 'That event no longer exists, so only the detection time is known.'
          : `Could not read that event (${st.error.message}).`,
      });
    }
    const row = st.row;
    if (!row) return el('p', { class: 'jump__body meta', text: 'No event returned.' });
    return el('div', { class: 'jump__body' }, [
      // the event's own clock: bare, no verb. "flagged" belongs to the conflict, above.
      el('div', { class: 'jump__row' }, [
        el('span', { class: 'meta', text: 'the event' }),
        timeNode(row, { basisNote: "The event's corrected instant." }),
      ]),
      row.title ? el('p', { class: 'jump__title', text: row.title }) : null,
      row.source ? el('span', { class: 'meta', text: `${row.source} · ${row.channel || '—'}` }) : null,
      // §3: /event returns dismissed rows too, so a conflict can still explain itself.
      // Dismissed is not resolved — say exactly that and nothing stronger.
      row.ignored_at
        ? el('span', { class: 'chip chip--dismissed', text: 'DISMISSED', title: 'This row was dismissed from the queue. It is not resolved.' })
        : null,
    ]);
  }

  function toggleEventJump(eventId) {
    const cur = state.eventJump[eventId];
    if (cur?.open) { state.eventJump[eventId] = { ...cur, open: false }; paint(); return; }
    state.eventJump[eventId] = { open: true, loading: true, row: cur?.row || null, error: null };
    paint();
    apiGet(`/event/${encodeURIComponent(eventId)}`)
      .then((d) => {
        const row = Array.isArray(d?.results) ? d.results[0] || null : null;
        state.eventJump[eventId] = { open: true, loading: false, row, error: row ? null : new Error('empty') };
        exposeForTests(`event:${eventId}`, d);
      })
      .catch((e) => {
        state.eventJump[eventId] = { open: true, loading: false, row: null, error: e };
      })
      .finally(() => paint());
  }

  function basisTitle(basis, utc) {
    if (basis === 'local_naive') {
      return `${utc} — corrected from naive local wall clock, per row. Shown time is the correction.`;
    }
    if (basis === 'unknown') return `${utc} — time basis was unknown at import; unverified.`;
    if (basis === 'utc') return `${utc} (UTC at source)`;
    return utc || '';
  }

  /* ---------------------------------------------------------------------------
     4. Tiny DOM helpers  (no innerHTML with data — everything goes through text)
     ------------------------------------------------------------------------ */

  function el(tag, props = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = String(v);
      else if (k === 'html') node.innerHTML = v;      // literal, never data
      else if (k === 'dataset') Object.assign(node.dataset, v);
      else if (k === 'on') for (const [ev, fn] of Object.entries(v)) node.addEventListener(ev, fn);
      else if (k in node && k !== 'list' && typeof v !== 'object') node[k] = v;
      else node.setAttribute(k, v);
    }
    const kids = Array.isArray(children) ? children : [children];
    for (const c of kids.flat(9)) {
      if (c === null || c === undefined || c === false) continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  function icon(paths, size = 18) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', size);
    svg.setAttribute('height', size);
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.9');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    svg.innerHTML = paths;            // literal markup from TAB_ICONS, never data
    return svg;
  }

  // Returns '' rather than an em dash for a missing value: a placeholder glyph that
  // travels into a sentence is findable in prose but meaningless there (fix #3).
  const stamp = (iso) => {
    const d = parseUtc(iso);
    return d ? `${clockOf(iso)}` : '';
  };

  /**
   * A clock for an instant from today, `otherDay(iso)` for anything else, '' for nothing.
   *
   * A bare clock on a non-today instant is a plausible value that is simply wrong (AGENTS
   * rule 3): the live Infra window read "Oct 25, 2026 → 18:30" for an end date six days in
   * the future, and the heartbeat read "newest at 18:30" for a calendar row dated Nov 18.
   * Every caller passes a formatter that names the bigger unit — `dayClockOf` for an event,
   * `shortDate` for a window bound.
   */
  function clockOr(iso, otherDay) {
    const d = parseUtc(iso);
    if (!d) return '';
    return d.toDateString() === new Date().toDateString() ? clockOf(iso) : otherDay(iso);
  }

  /**
   * Is this value an age at all?
   *
   * `staleness_seconds` is `now - newest_event_utc`, so it goes NEGATIVE whenever the newest
   * stored event is in the future — which is the normal case for calendar rows, whose window
   * runs ~14 days ahead (measured live 2026-11-12: /health -494443 s, /infra -1192115 s).
   * A negative age has no English rendering, and `humanDuration` rightly answers null for
   * it. Interpolating that null is what printed "newest event null old" on the deployed
   * page, so every caller asks this first and states an unknown when it answers false.
   */
  function isAge(s) {
    return typeof s === 'number' && Number.isFinite(s) && s >= 0;
  }

  /* ---------------------------------------------------------------------------
     5. THE HONESTY LAYER
     ------------------------------------------------------------------------ */

  /**
   * Read `data_notes` and decide whether silence on this screen is trustworthy.
   *
   * Returns a summary the renderer can act on:
   *   { notes, missing, worst, canBeQuiet }
   *
   * `missing` is the defect case: the API answered 200 with no `data_notes` at
   * all. Contract §2 says that key is always present. Its absence is not an
   * empty screen, it is a broken one, and rendering it as "all clear" would be
   * the exact lie this product exists to prevent.
   */
  function readNotes(payload) {
    const raw = payload?.data_notes;
    const missing = !Array.isArray(raw);
    const notes = Array.isArray(raw) ? raw.filter(n => n && typeof n === 'object') : [];
    const rank = { ok: 0, partial: 1, none: 2, dead: 2, unknown: 2 };
    let worst = 'ok';
    for (const n of notes) {
      const s = String(n.status || 'unknown').toLowerCase();
      if ((rank[s] ?? 1) > (rank[worst] ?? 0)) worst = s;
    }
    return {
      notes, missing, worst,
      // An empty result may only be styled as "quiet" when we actually know the
      // collectors were up. `ok`/`partial` are both "we were looking".
      canBeQuiet: !missing && notes.length > 0 && worst !== 'dead' && worst !== 'none' && worst !== 'unknown',
    };
  }

  /**
   * The notes strip. Renders on EVERY screen (requirement 1), because every
   * route reports the feeds that feed it — three feeds means three notes (§2).
   *
   * Shape carries the status, not just colour:
   *   ok      solid hairline, no chip
   *   partial dashed left edge + "PARTIAL"
   *   dead    dotted left edge + "DEAD" + the word UNKNOWN
   */
  function notesStrip(payload, { compact = false } = {}) {
    const info = readNotes(payload);
    const wrap = el('section', {
      class: `notes ${compact ? 'notes--compact' : ''}`,
      'aria-label': 'Data coverage',
      dataset: { worst: info.worst, missing: String(info.missing) },
    });

    if (info.missing) {
      wrap.classList.add('notes--broken');
      wrap.append(
        el('div', { class: 'notes__head' }, [
          el('span', { class: 'chip chip--broke', text: 'COVERAGE UNKNOWN' }),
          el('span', {
            class: 'notes__broken-text t4',
            text: 'This response said nothing about its feeds, so we cannot tell a quiet screen from an '
                + 'uncollected one.',
          }),
        ]),
        el('p', {
          class: 'meta',
          text: 'Every response is supposed to say which feeds it covers. Its absence is a fault in the '
              + 'service, not an all-clear. Treat everything below as unverified.',
        }),
      );
      return wrap;
    }

    if (info.notes.length === 0) {
      wrap.classList.add('notes--none');
      wrap.append(el('p', { class: 'meta', text: 'No feeds report into this view.' }));
      return wrap;
    }

    const dead = info.notes.filter(n => String(n.status).toLowerCase() === 'dead').length;
    const partial = info.notes.filter(n => String(n.status).toLowerCase() === 'partial').length;
    const summary = [
      dead ? `${dead} not collecting` : null,
      partial ? `${partial} partial` : null,
      (!dead && !partial) ? 'all reporting' : null,
    ].filter(Boolean).join(' · ');

    // Collapsed by default. Five verbose notes put the queue 611px below the header on
    // a 320px-wide phone, which is the whole screen — the honesty layer would have
    // been technically present and practically invisible. The summary line keeps the
    // worst status and the counts on screen; the detail is one tap away and still
    // rendered per note, unchanged.
    const details = el('details', { class: 'notes__details', open: compact }); 
    const head = el('summary', { class: 'notes__head' }, [
      el('h2', { class: 't4', text: 'Coverage' }),
      el('span', { class: `meta notes__summary ${dead ? 'notes__summary--dead' : ''}`, text: summary }),
    ]);
    details.append(head);

    // Fix #2 — one loud pill per screen, not per note. Measured: five equal-weight
    // PARTIAL pills on one screen collapsed the hierarchy and made the queue feel
    // secondary to the coverage panel. The first PARTIAL keeps the pill; every repeat
    // is carried by the dashed edge alone, which is the shape the pill was standing
    // in for anyway. `dead` always keeps its pill: it is never "just another repeat".
    const list = el('ul', { class: 'notes__list' });
    let partialPilled = false;
    for (const n of info.notes) {
      const status = String(n.status || 'unknown').toLowerCase();
      const showPill = status !== 'partial' || !partialPilled;
      if (status === 'partial') partialPilled = true;
      const li = el('li', { class: `note note--${status}`, dataset: { status } }, [
        el('div', { class: 'note__row' }, [
          el('span', { class: 'note__conn t4', text: n.connection || 'unknown feed' }),
          showPill
            ? el('span', {
                class: `chip chip--${status}`,
                text: status === 'partial' ? 'PARTIAL'
                    : status === 'dead' ? 'DEAD'
                    : status === 'ok' ? 'OK' : 'UNKNOWN',
              })
            : el('span', {
                class: 'note__edge', text: 'partial',
                title: 'Partial — the declared holes are listed in this row.',
              }),
        ]),
        n.note ? el('p', { class: 'note__text sub', text: n.note }) : null,
        status === 'dead'
          ? el('p', { class: 'note__unknown' }, [
              el('span', { class: 'unknown-mark', text: 'WINDOW' }),
              el('span', { class: 'unknown-word', text: 'UNKNOWN' }),
              el('span', { class: 'meta', text: '— not "nothing happened".' }),
            ])
          : null,
      ]);
      list.append(li);
    }
    details.append(list);
    wrap.append(details);

    // The single worst fact, always visible even when collapsed. A dead collector is
    // not an expandable detail, it is the headline.
    const worstDead = info.notes.find(n => String(n.status).toLowerCase() === 'dead');
    if (worstDead) {
      wrap.append(el('p', { class: 'notes__flag' }, [
        el('span', { class: 'unknown-word', text: 'UNKNOWN' }),
        el('span', { class: 'meta', text: `${worstDead.connection}: no known window. Empty here is not evidence of quiet.` }),
      ]));
    }
    return wrap;
  }

  /**
   * An empty result set, rendered *conditionally on what we know*.
   *
   * This is the defect the contract's §0 forbids: a blank panel. The four
   * distinct treatments below are the point of the whole screen.
   */
  function emptyPanel(kind, payload, opts = {}) {
    const info = readNotes(payload);
    const dead = info.notes.filter(n => String(n.status).toLowerCase() === 'dead');
    const partial = info.notes.filter(n => String(n.status).toLowerCase() === 'partial');

    // (a) nothing collected at all — the most dangerous case
    if (info.missing) {
      return el('div', { class: 'empty empty--broken', role: 'status' }, [
        el('span', { class: 'chip chip--broke', text: 'COVERAGE UNKNOWN' }),
        el('p', { class: 't3', text: opts.brokenTitle || 'No data, and no statement about the data.' }),
        el('p', { class: 'meta', text: 'The response said nothing about which feeds it covers. This is '
            + 'not an empty result — it is an unexplained one.' }),
      ]);
    }

    // (b) a dead feed feeds this view — its window is UNKNOWN, not empty
    if (dead.length) {
      return el('div', { class: 'empty empty--unknown', role: 'status' }, [
        el('div', { class: 'empty__mark' }, [
          el('span', { class: 'unknown-mark', text: 'WINDOW' }),
          el('span', { class: 'unknown-word', text: 'UNKNOWN' }),
        ]),
        el('p', { class: 't2', text: opts.unknownTitle || 'Nothing here — and we may not have been looking.' }),
        el('p', { class: 'sub', text: `${dead.map(d => d.connection).join(', ')} ${dead.length === 1 ? 'is' : 'are'} not collecting. `
            + 'An empty list from a dead collector is a statement about us, not about the day.' }),
        dead.some(d => /unknown/i.test(d.note || ''))
          ? null
          : el('p', { class: 'meta', text: 'No known window covers this period. Do not read this as quiet.' }),
      ]);
    }

    // (c) lossy but live — say what the hole is
    if (partial.length) {
      return el('div', { class: 'empty empty--partial', role: 'status' }, [
        el('span', { class: 'chip chip--partial', text: 'PARTIAL' }),
        el('p', { class: 't3', text: opts.partialTitle || 'Nothing matching — but this view has a declared hole.' }),
        el('ul', { class: 'empty__holes' }, partial.map(p =>
          el('li', { class: 'sub' }, [el('strong', { text: `${p.connection}: ` }), p.note || '']),
        ).filter(Boolean)),
      ]);
    }

    // (d) genuinely quiet: we were looking, we can say nothing happened
    return el('div', { class: 'empty empty--quiet', role: 'status' }, [
      el('p', { class: 't3', text: opts.quietTitle || 'Nothing here.' }),
      el('p', { class: 'meta', text: opts.quietNote || 'Every feed for this view reports it was collecting, so this is an observation, not a gap.' }),
    ]);
  }

  /* ---------------------------------------------------------------------------
     6. Screen: Queue  (/inbox)  — the app's opening move.
     ------------------------------------------------------------------------ */

  function queueItemKey(item) { return `${item.kind}:${item.id}`; }

  /**
   * `addressable_by` may carry any one of four shapes (contract §3): event_id,
   * channel, source, or connection_id. Clients must handle all four, so this
   * renders whatever we were actually given rather than assuming `event_id`.
   */
  function addressableChip(ab) {
    if (!ab || typeof ab !== 'object') return null;
    if (ab.event_id) return chip(`event ${ab.event_id}`, 'addr');
    if (ab.channel) return chip(`channel · ${ab.channel}`, 'addr');
    if (ab.source) return chip(`source · ${ab.source}`, 'addr');
    if (ab.connection_id) {
      return chip(`collector ${ab.connection_id}`, 'addr',
        'A conflict about a collector, not one message. There is no single row to open.');
    }
    return null;
  }

  function chip(text, kind = '', title = null) {
    return el('span', { class: `chip chip--${kind}`, text, title });
  }

  function bandChip(band) {
    if (!band) return null;
    return el('span', { class: `band band--${band}`, text: band.toUpperCase() });
  }

  // Upstream `summary` is sometimes the raw payload — `alarm_call: com.google.android
  // .deskclock` — and printing that to a human is what made the old queue read like a
  // database dump. The text is still shown, one level down, labelled as raw.
  const RAW_DUMP = /^[a-z][a-z0-9_]*\s*:|\bcom\.[a-z0-9_]+\.[a-z0-9_]+/;

  function faceSummary(item) {
    const s = (item.summary || '').trim();
    return RAW_DUMP.test(s) ? null : s;
  }

  /**
   * One compact queue row (W-8): title and one meta line on the face, a 44 px dismiss icon
   * on the right. Everything else — the upstream description, the clocks, "why this row",
   * the cross-reference — is behind the row's own disclosure, labelled, never deleted.
   *
   * The NOW chip is only for something under a day old. The band is the stored bucket and
   * decays slowly, so a five-day-old notification used to carry "NOW" (measured 2026-11-13:
   * the whole first page was "now", 48 of 106 rows from the last day). Age comes from the
   * row's own `occurred_at_utc` (rule 9).
   */
  function isFreshNow(item) {
    if (item.band !== 'now') return false;
    const d = parseUtc(utcInstant(item)?.value);
    return !!d && (Date.now() - d.getTime()) < DAY;
  }

  /**
   * How long something has been waiting, in words: "5 minutes", "3 hours", "16 days", "3 months".
   * Always counted from the row's own `waiting_since_utc` (W-40), never from the detector's
   * clock: a conflict is re-raised every few minutes, so "flagged 6m ago" said nothing. Returns
   * null for a missing or future instant (nothing is waiting from a future time).
   */
  function waitingAge(iso, now = Date.now()) {
    const d = parseUtc(iso);
    if (!d) return null;
    const ms = now - d.getTime();
    if (ms < 0) return null;
    const plural = (n, unit) => `${n} ${unit}${n === 1 ? '' : 's'}`;
    if (ms < MIN) return 'just now';
    if (ms < HOUR) return plural(Math.round(ms / MIN), 'minute');
    if (ms < 2 * DAY) return plural(Math.round(ms / HOUR), 'hour');
    if (ms < 60 * DAY) return plural(Math.floor(ms / DAY), 'day');
    return plural(Math.floor(ms / (30 * DAY)), 'month');
  }

  /** "Wed Oct 28, 2:30 pm" in America/Chicago (contract §5): the spoken form of an instant. */
  function spokenLocal(iso) {
    const d = parseUtc(iso);
    if (!d) return null;
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
      timeZone: 'America/Chicago', weekday: 'short', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit', hour12: true,
    }).formatToParts(d).map(p => [p.type, p.value]));
    return `${parts.weekday} ${parts.month} ${parts.day}, ${parts.hour}:${parts.minute} ${String(parts.dayPeriod || '').toLowerCase()}`;
  }

  /**
   * The words on a queue row. The read model chooses them (W-40: `display_title`,
   * `display_line`, `label`, `display_why`, `waiting_since_utc`); this only picks them up. Against
   * a read model older than W-40 every one of them is null, and the row falls back to what it
   * showed before: the stored title, and the kind as its label.
   */
  function rowWords(item) {
    const isConflict = item.kind === 'conflict';
    if (item.display_title != null) {
      return {
        title: item.display_title,
        line: item.display_line || null,
        label: item.label || null,
        why: item.display_why || null,
        since: item.waiting_since_utc || null,
        modern: true,
      };
    }
    const norm = (t) => String(t || '').toLowerCase().replace(/[^a-z0-9]/g, '');
    const titleIsKind = isConflict && norm(item.title) === norm(item.conflict_kind);
    return {
      title: item.title || '(untitled row)',
      line: titleIsKind ? faceSummary(item) : null,
      label: isConflict ? (item.conflict_kind || 'conflict').replace(/_/g, ' ')
                        : (item.source || item.source_store || 'event'),
      why: null, since: null, modern: false,
    };
  }

  function queueCard(item, payload, group) {
    const key = queueItemKey(item);
    const isConflict = item.kind === 'conflict';
    const pending = state.dismissed.get(key);
    const words = rowWords(item);
    const age = words.since ? waitingAge(words.since) : null;
    // The original note — the detector's own text, a notification's summary — is kept verbatim
    // but one tap down, behind its own disclosure. It is not repeated when the face already
    // carries exactly that text.
    const original = (item.summary || '').trim();
    const showOriginal = words.modern && original && original !== (words.line || '').trim();

    const face = el('summary', { class: 'card__face' }, [
      el('h3', {
        id: `q-${item.kind}-${item.id}-title`,
        class: 'card__title t3',
        text: words.title,
      }),
      words.line ? el('span', { class: 'card__lede', text: words.line }) : null,
      el('span', { class: 'card__sub' }, [
        words.label
          ? el('span', { class: `meta card__kindlabel ${isConflict ? 'card__kindlabel--conflict' : ''}`,
                         text: words.label })
          : null,
        pillarTag(item.pillar),
        // NOW is the stored band and only means something for an event's own, recent time; a
        // conflict's band comes off the detector's clock, which says nothing about urgency.
        !isConflict && isFreshNow(item) ? bandChip('now') : null,
        age
          ? el('time', {
              class: 'meta time card__age', text: age, datetime: words.since,
              title: `Waiting since ${spokenLocal(words.since)}`
                + (!isConflict ? ` — ${basisTitle(item.time_basis, words.since)}` : ''),
            })
          : null,
        group && group.grouped ? el('span', { class: 'meta', text: `${group.count} times` }) : null,
      ]),
    ]);

    const more = el('div', { class: 'card__more' }, [
      // One plain sentence of why the row is here comes first (W-40); the rest is detail.
      words.why ? el('p', { class: 'card__lead', text: words.why }) : null,
      // Legacy read model: the description the row used to open with.
      !words.modern && faceSummary(item) ? el('p', { class: 'card__body sub', text: faceSummary(item) }) : null,
      el('div', { class: 'card__meta' }, [
        // `system` is the detector's own channel name: a word with no meaning to the reader (W-44),
        // so it is not shown. The channels a person recognises (email, calendar, 1:1) still are.
        item.channel && item.channel !== 'system' ? chip(item.channel, 'ghost') : null,
        // "about unknown" is not information; a role nobody resolved says nothing.
        (item.about || []).some(a => a.role && a.role !== 'unknown')
          ? el('span', { class: 'meta',
              text: `about ${item.about.filter(a => a.role && a.role !== 'unknown').map(a => a.role).join(', ')}` })
          : null,
        isConflict ? rowTimeNode(item) : null,
      ]),
      showOriginal
        ? el('details', { class: 'card__orig' }, [
            el('summary', { text: 'Show the original note' }),
            el('p', { class: 'card__orig-text mono', text: original }),
          ])
        : null,
      // Internals belong one level down, not on the face. Nothing is hidden — it is all
      // here, labelled, behind one disclosure.
      el('details', { class: 'card__why' }, [
        el('summary', { text: group && group.grouped ? 'why this row · 3+ instances' : 'why this row' }),
        el('ul', { class: 'card__why-list' }, [
          !words.modern && RAW_DUMP.test((item.summary || '').trim())
            ? el('li', { class: 'mono', text: `raw upstream text: ${item.summary}` })
            : null,
          item.attention_score != null
            ? el('li', { text: `attention ${Number(item.attention_score).toFixed(2)} of 1.00 (rubric, stored at import)` })
            : null,
          el('li', { text: `row: ${item.kind} ${item.id} from ${item.source_store || item.source || 'unknown'}` }),
          // The field names ARE the explanation here: the clock contract is why this row
          // can be trusted or not (docs/16 §4), so show the pair, not prose about it.
          el('li', { class: 'mono',
            text: `occurred_at_utc ${item.occurred_at_utc || 'unset'} · time_basis ${item.time_basis || 'unset'}` }),
          ...(group && group.grouped
            ? group.members.slice(0, 8).map(m => el('li', { class: 'mono',
                text: `${fmtClock(m.occurred_at_utc)} · ${m.kind} ${m.id}` }))
            : []),
        ]),
      ]),
      // /crossref is keyed on a CALENDAR event id (the left side of the join), so
      // it is only offered where the underlying row is known to be one.
      isConflict && item.addressable_by?.event_id && item.source === 'calendar'
        ? el('button', {
            class: 'btn btn--ghost',
            type: 'button',
            on: { click: () => openCrossref(item.addressable_by.event_id) },
            text: 'Possibly related',
          })
        : null,
    ]);

    return el('article', {
      class: `card card--queue card--compact ${isConflict ? 'card--conflict' : 'card--event'} ${pending ? 'is-dismissed' : ''}`,
      dataset: { key, kind: item.kind, id: String(item.id), band: String(item.band || ''), pillar: pillarKeyOf(item) },
      'aria-labelledby': `q-${item.kind}-${item.id}-title`,
    }, [
      el('details', { class: 'card__row' }, [face, more]),
      pending
        ? el('span', { class: 'meta card__pending', text: 'dismissed' })
        : el('button', {
            class: 'btn btn--dismiss btn--icon',
            type: 'button',
            title: 'Dismiss',
            'aria-label': `Dismiss: ${words.title}`,
            on: {
              click: () => {
                // A collapsed row must not dismiss only the row shown on screen while
                // its instances stay in the queue — that would be a control whose
                // effect does not match its label.
                const members = group?.grouped ? group.members : [item];
                for (const m of members) dismiss(m);
              },
            },
          }, [icon('<path d="M6 6l12 12M18 6L6 18" />', 20)]),
    ]);
  }

  function scoreText(score) {
    if (typeof score !== 'number') return '';
    return `rank ${score.toFixed(2)}`;
  }

  /** Rows of one section, minus local dismissals and repeats, as compact cards. */
  function queueList(rows, payload, { groupByPillar = false, groupPrefix = 'q' } = {}) {
    const seen = new Set();
    const visible = rows.filter(r => {
      if (!r) return false;
      const k = queueItemKey(r);
      if (seen.has(k)) return false;      // never render the same key twice
      seen.add(k);
      return !state.dismissed.has(k);
    });
    const grouped = groupQueueRows(visible);
    if (!groupByPillar) {
      const list = el('div', { class: 'queue' });
      for (const item of grouped) list.append(queueCard(item, payload, item.grouped ? item : null));
      return { list, visible };
    }
    const buckets = new Map();
    for (const slug of [...PILLAR_ORDER, 'unclassified']) buckets.set(slug, []);
    for (const item of grouped) {
      const slug = pillarKeyOf(item);
      buckets.get(slug).push(item);
    }
    const list = el('div', { class: 'pillar-groups', dataset: { pillarGroups: groupPrefix } });
    for (const [slug, items] of buckets.entries()) {
      if (!items.length) continue;
      const info = pillarInfo(slug);
      const colKey = `${groupPrefix}:${slug}`;
      const collapsed = state.pillarCollapsed.has(colKey);
      const inner = el('div', { class: 'queue' });
      if (!collapsed) {
        for (const item of items) inner.append(queueCard(item, payload, item.grouped ? item : null));
      }
      const head = el('button', {
        class: 'pillar-group__head',
        type: 'button',
        'aria-expanded': String(!collapsed),
        dataset: { pillarGroupHead: slug },
        on: {
          click: () => {
            if (state.pillarCollapsed.has(colKey)) state.pillarCollapsed.delete(colKey);
            else state.pillarCollapsed.add(colKey);
            paint();
          },
        },
      }, [
        el('span', { class: 'pillar-group__left' }, [pillarDot(slug), el('span', { text: info.label })]),
        el('span', { class: 'pillar-group__right' }, [
          el('span', { text: String(items.length) }),
          el('span', { 'aria-hidden': 'true', text: collapsed ? '▸' : '▾' }),
        ]),
      ]);
      list.append(el('section', { class: 'pillar-group', dataset: { pillarGroup: slug } }, [
        head,
        collapsed ? null : inner,
      ]));
    }
    return { list, visible };
  }

  /**
   * The fold: everything the read model did NOT put in today's short list, one tap away and
   * labelled with its own count (W-8). The count is the server's exact total, not the length
   * of whatever page happens to be loaded.
   */
  function foldBlock(topPayload) {
    const total = topPayload?.counts?.fold_total;
    if (typeof total !== 'number') return null;       // an older API: say nothing rather than guess
    const view = state.views.fold || {};
    const frag = el('div', { class: 'fold', dataset: { fold: state.foldOpen ? 'open' : 'closed' } });
    const foldPillarN = state.pillar && view.data?.counts?.by_pillar
      ? (Number(view.data.counts.by_pillar[state.pillar]) || 0)
      : null;
    const foldLabel = total === 0
      ? 'Nothing under the fold'
      : state.pillar && foldPillarN !== null
        ? `${foldPillarN} more in ${pillarInfo(state.pillar).short} · ${total} total under fold`
        : `${total} more · older or lower priority`;
    frag.append(el('button', {
      class: 'fold__toggle', type: 'button',
      'aria-expanded': String(state.foldOpen),
      dataset: { foldCount: String(total) },
      on: { click: () => {
        state.foldOpen = !state.foldOpen;
        if (state.foldOpen && !state.views.fold?.data) load('fold');
        paint();
      } },
    }, [
      el('span', { class: 'fold__label', text: foldLabel }),
      el('span', { class: 'fold__chev', 'aria-hidden': 'true', text: state.foldOpen ? '▾' : '▸' }),
    ]));
    if (!state.foldOpen || total === 0) return frag;
    if (view.loading && !view.data) { frag.append(skeletons(2)); return frag; }
    if (view.error) { frag.append(errorPanel(view.error, () => load('fold'))); return frag; }
    const rows = Array.isArray(view.data?.results) ? view.data.results : [];
    const filteredRows = state.pillar ? rows.filter(r => pillarMatches(r, state.pillar)) : rows;
    const { list, visible } = queueList(filteredRows, view.data, {
      groupByPillar: state.queueGroupMode === 'pillar' && !state.pillar,
      groupPrefix: 'fold',
    });
    if (visible.length) {
      frag.append(list);
    } else if (state.pillar) {
      frag.append(el('p', {
        class: 'meta',
        text: `Nothing under the fold in ${pillarInfo(state.pillar).label}.`,
      }));
    }
    // `cursor` + `has_more` as the deployed API emits them (docs/16 §3); the next page is
    // asked for as `?before=<cursor>`. A fixture that invents a field teaches the client a lie.
    if (view.data?.has_more && view.data.cursor) {
      frag.append(el('button', {
        class: 'btn btn--load', type: 'button', text: 'Load older',
        dataset: { loadOlder: String(view.data.cursor) },
        on: { click: () => load('fold', { before: view.data.cursor }) },
      }));
    }
    return frag;
  }

  function renderQueue(view) {
    const frag = document.createDocumentFragment();
    const payload = view.data;
    frag.append(notesStrip(payload));

    if (view.loading && !payload) {
      frag.append(skeletons(3));
      return frag;
    }
    if (view.error) {
      frag.append(errorPanel(view.error, () => load('queue')));
      return frag;
    }

    const rows = Array.isArray(payload?.results) ? payload.results : null;
    if (rows === null) {
      // results is not an array: the envelope broke, treat as a defect, not an empty list
      frag.append(emptyPanel('queue', { data_notes: undefined }));
      return frag;
    }

    const byPillar = payload?.counts?.by_pillar || null;

    // Optimistic dismissals and active pillar focus filter locally before server refresh lands.
    const scopedRows = state.pillar ? rows.filter(r => pillarMatches(r, state.pillar)) : rows;
    const { list, visible } = queueList(scopedRows, payload, {
      groupByPillar: state.queueGroupMode === 'pillar' && !state.pillar,
      groupPrefix: 'top',
    });

    const modeSwitch = el('div', {
      class: 'segmented segmented--compact',
      role: 'tablist',
      'aria-label': 'Queue grouping mode',
      dataset: { queueGroupBar: '' },
    }, [
      el('button', {
        class: `seg ${state.queueGroupMode !== 'pillar' ? 'is-on' : ''}`,
        type: 'button', role: 'tab',
        'aria-selected': String(state.queueGroupMode !== 'pillar'),
        dataset: { queueMode: 'priority' },
        text: 'Priority',
        on: { click: () => setQueueGroupMode('priority') },
      }),
      el('button', {
        class: `seg ${state.queueGroupMode === 'pillar' ? 'is-on' : ''}`,
        type: 'button', role: 'tab',
        'aria-selected': String(state.queueGroupMode === 'pillar'),
        dataset: { queueMode: 'pillar' },
        text: 'By pillar',
        on: { click: () => setQueueGroupMode('pillar') },
      }),
    ]);

    const otherOpen = state.pillar && byPillar ? pillarCountsSum(byPillar, state.pillar) : 0;
    const headMeta = state.pillar
      ? `${visible.length} in ${pillarInfo(state.pillar).short}${otherOpen > 0 ? ` · ${otherOpen} in other pillars` : ''}`
      : (visible.length ? `${visible.length} open` : 'none open');

    frag.append(el('div', { class: 'queue__toolbar' }, [
      byPillar ? pillarBar(byPillar, { label: 'Filter queue by pillar', showZero: true, scroll: true }) : null,
      el('div', { class: 'section-head queue__controls' }, [
        el('div', { class: 'queue__controls-title' }, [
          el('h2', { class: 't4', text: 'Needs you today' }),
          el('span', { class: 'meta', text: headMeta }),
        ]),
        modeSwitch,
      ]),
    ]));

    if (!visible.length) {
      if (state.pillar && otherOpen > 0) {
        frag.append(el('div', { class: 'empty empty--quiet', dataset: { pillarEmpty: state.pillar } }, [
          el('p', { class: 't3', text: `Nothing urgent in ${pillarInfo(state.pillar).label} right now.` }),
          el('p', { class: 'sub', text: `${otherOpen} open ${otherOpen === 1 ? 'item is' : 'items are'} waiting in other pillars.` }),
          el('div', { class: 'pillar-empty-actions' }, [
            el('button', {
              class: 'btn btn--ghost', type: 'button', dataset: { pillarShowAll: '' },
              text: 'Show all pillars',
              on: { click: () => setPillar(null) },
            }),
          ]),
        ]));
      } else {
        frag.append(emptyPanel('queue', payload, {
          quietTitle: 'Nothing needs you today.',
          unknownTitle: 'Nothing waiting — and a collector is down.',
          partialTitle: 'Nothing waiting — but this queue has a declared hole.',
          brokenTitle: 'No queue, and no statement about the queue.',
        }));
      }
    } else {
      frag.append(list);
    }

    const fold = foldBlock(payload);
    if (fold) frag.append(fold);

    // The undo affordance lives here too: if a card was dismissed locally it is
    // out of `visible`, so the only way back is this row.
    frag.append(undoRow());
    return frag;
  }

  function undoRow() {
    if (!state.dismissed.size) return el('div');
    const items = [...state.dismissed.values()];
    const last = items[items.length - 1];
    return el('div', { class: 'undo' }, [
      el('span', { class: 'meta', text: `${state.dismissed.size} dismissed` }),
      el('button', {
        class: 'btn btn--undo', type: 'button',
        text: `Undo ${last.label}`,
        on: { click: () => undoLast() },
      }),
    ]);
  }

  /* ---------------------------------------------------------------------------
     7. The app's only write: POST /dismiss, optimistic, with a visible undo.
     ------------------------------------------------------------------------ */

  async function dismiss(item) {
    const key = queueItemKey(item);
    if (state.dismissed.has(key)) return;

    // 1. optimistic: remove immediately
    state.dismissed.set(key, { row: item });
    state.lastDismissed = key;
    telemetryAction('dismiss_item', key);
    paint();
    announce(`Dismissed: ${item.title || 'item'}.`);
    showToast(`${dismissVerb(item)} · ${shortTitle(item.title)}`, { undo: () => undo(key) });

    // 2. the write. `restore: false` is explicit rather than implied (contract §3).
    try {
      const res = await apiPost('/dismiss', { kind: item.kind, id: item.id, restore: false });
      const entry = state.dismissed.get(key);
      if (entry) entry.server = res;
      // The short list refills from the read model's own ranking (and its fold count
      // moves); the client never promotes a row itself.
      load('queue', { quiet: true });
      // `already_ignored` means the row was dismissed before and the server kept the
      // ORIGINAL timestamp — the first dismissal is the signal, a retry must not
      // overwrite it. Nothing to do, but it is why the card does not flicker back.
    } catch (err) {
      // 3. rollback: the card comes back with a reason, not silently
      state.dismissed.delete(key);
      paint();
      showToast(
        err instanceof HttpError && err.status === 404
          ? 'That row no longer exists — kept it in the queue.'
          : err instanceof HttpError && err.status === 501
            ? 'This item cannot be dismissed yet — kept it in the queue.'
            : `Could not dismiss (${err.message}). Put back.`,
        { tone: 'danger', ms: 6000 },
      );
      load('queue', { quiet: true });
    }
  }

  /**
   * Undo is a re-POST with `restore: true` (contract §3). It is a real write, so it can
   * fail, and it is idempotent in both directions.
   *
   * Version note: before the contract settled `restore`, this was a client-side
   * restoration with a session-long pin, because there was no inverse to call and a
   * re-fetch would otherwise take the row back. That whole approximation is gone —
   * including the "Restored on this screen, the server still records the dismissal"
   * caveat, which was true then and would be a lie now.
   */
  async function undo(key) {
    const entry = state.dismissed.get(key);
    if (!entry) return;
    const row = entry.row;

    // optimistic: put it back where it came from
    state.dismissed.delete(key);
    telemetryAction('dismiss_undo', key);
    paint();
    hideToast();
    announce(`Restored: ${row.title || 'item'}.`);

    try {
      const res = await apiPost('/dismiss', { kind: row.kind, id: row.id, restore: true });
      if (res && res.restored === false) {
        // The server says this was not a restore. Do not silently disagree with it.
        showToast('The server did not confirm the restore — reloading.', { tone: 'warn', ms: 5000 });
      }
    } catch (err) {
      // The row is back on screen and the server still has it dismissed. Say so plainly
      // rather than leaving the two silently disagreeing.
      showToast(`Could not undo (${err.message}). The item is hidden on the server.`,
                { tone: 'danger', ms: 6500 });
    }
    load('queue', { quiet: true });
  }

  function undoLast() {
    const key = state.lastDismissed;
    if (key && state.dismissed.has(key)) undo(key);
  }

  /** Never "resolved", "done" or "handled": dismissal is not resolution (§3). */
  function dismissVerb(item) {
    return item && item.kind === 'conflict' ? 'Dismissed from the queue' : 'Dismissed';
  }

  async function apiPost(path, body) {
    const res = await fetch(API_BASE + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      cache: 'no-store',
      body: JSON.stringify(body),
    });
    const text = await res.text();
    let json = null;
    try { json = text ? JSON.parse(text) : null; } catch { /* below */ }
    if (!res.ok) throw new HttpError(res.status, json?.error?.detail || json?.detail || res.statusText, json);
    return json;
  }

  /* ---------------------------------------------------------------------------
     8. Screen: Timeline  (/timeline)
     ------------------------------------------------------------------------ */

  const RANGES = { '1d': 1, '3d': 3, '7d': 7 };

  function timelineWindow() {
    const days = RANGES[state.timelineRange] || 3;
    const to = new Date();
    const from = new Date(to.getTime() - days * DAY);
    const f = (d) => d.toISOString().replace(/\.\d{3}Z$/, 'Z');
    return { from: f(from), to: f(to), days };
  }

  function renderTimeline(view) {
    const frag = document.createDocumentFragment();
    const payload = view.data;
    frag.append(notesStrip(payload));

    frag.append(el('div', { class: 'segmented', role: 'tablist', 'aria-label': 'Window' },
      Object.entries(RANGES).map(([k, days]) =>
        el('button', {
          class: `seg ${state.timelineRange === k ? 'is-on' : ''}`,
          type: 'button', role: 'tab',
          'aria-selected': String(state.timelineRange === k),
          text: `Last ${days === 1 ? '24h' : `${days} days`}`,
          on: { click: () => { state.timelineRange = k; load('timeline'); } },
        }))));

    if (view.loading && !payload) { frag.append(skeletons(2)); return frag; }
    if (view.error) { frag.append(errorPanel(view.error, () => load('timeline'))); return frag; }

    const groups = Array.isArray(payload?.results) ? payload.results : null;
    if (groups === null) { frag.append(emptyPanel('timeline', { data_notes: undefined })); return frag; }

    if (!groups.length) {
      frag.append(emptyPanel('timeline', payload, {
        quietTitle: 'Nothing in this window.',
        unknownTitle: 'No events — and we cannot see the whole window.',
        partialTitle: 'Nothing in this window — with a declared hole.',
        brokenTitle: 'No timeline, and no statement about it.',
      }));
      return frag;
    }

    const { days } = timelineWindow();
    frag.append(el('p', {
      class: 'meta window-note',
      // "rows", not "messages": this window mixes calendar, ledger and notification rows
      // whose thread keys are synthesised (see `threadUnit`), and 2022 is the depth of the
      // SMS feed only. Naming the whole window "messages" overstates what goes back that far.
      text: `Grouped by the hour. Window: last ${days === 1 ? '24 hours' : `${days} days`}`
          + ' — rows go back to 2022, so "everything" is not offered.',
    }));

    for (const group of groups) {
      const hour = group.hour_bucket;
      const head = hourLabel(hour);
      const section = el('section', { class: 'hour' }, [
        el('header', { class: 'hour__head' }, [
          el('h2', { class: 'hour__label t4', text: head.label }),
          el('span', { class: 'meta', text: head.sub }),
        ]),
      ]);
      const threads = Array.isArray(group.threads) ? group.threads : [];
      if (!threads.length) {
        // An hour bucket with no threads is a shape the API should not send, but if
        // it does, we say so rather than drawing an empty hour.
        section.append(el('p', { class: 'meta meta--unknown', text: 'this hour returned no threads' }));
      }
      for (const t of threads) section.append(threadRow(t));
      frag.append(section);
    }

    frag.append(el('p', {
      class: 'meta window-note',
      text: 'Times are shown on the corrected clock. Older messages were recorded in local '
          + 'wall-clock time and have been adjusted, so they can differ from how the phone '
          + 'displayed them at the time.',
    }));
    return frag;
  }

  function hourLabel(bucket) {
    if (!bucket || typeof bucket !== 'string') {
      return { label: 'Hour unknown', sub: 'the row carried no hour_bucket' };
    }
    // 'YYYY-MM-DDTHH' — a UTC hour. Render it in the viewer's zone.
    const d = parseUtc(bucket.length === 13 ? `${bucket}:00:00Z` : bucket);
    if (!d) return { label: 'Hour unknown', sub: bucket };
    const now = new Date();
    const sameDay = d.toDateString() === now.toDateString();
    const day = new Intl.DateTimeFormat(undefined, { weekday: 'short', day: 'numeric', month: 'short' }).format(d);
    const hh = new Intl.DateTimeFormat(undefined, { hour: '2-digit', hour12: false }).format(d);
    return { label: `${hh}:00`, sub: sameDay ? `today · ${day}` : day };
  }

  /**
   * What a `thread_len` count counts, chosen from the row's own `source`.
   *
   * `event.thread_key` is a real conversation key for exactly two sources: sms keeps the
   * upstream thread id, email is `gmail:<thread_id>` (readmodel/import_email.py:704). For
   * every other source the importer **synthesises** it — `cal:<label hash>`, `ledger`,
   * `notif:<package>` (readmodel/import_events.py:896-911) — and readmodel/schema.sql says of
   * that column: "A grouping convenience, NOT a conversation object." So "29 messages in this
   * thread" under a calendar row was not a wording nit but a claim about a conversation that
   * does not exist (measured on the deployed API 2026-11-12: 41 calendar rows share 2
   * synthesised keys). The noun comes from the payload's `source`, never from the shape of
   * the key — the contract exposes no provenance for it.
   */
  function threadUnit(source) {
    const s = String(source || '').toLowerCase();
    return (s === 'sms' || s === 'email') ? 'message' : 'event';
  }

  function threadRow(t) {
    // contract §3: thread_len == 1 means "no group affordance", not "a thread of one".
    const grouped = typeof t.thread_len === 'number' && t.thread_len > 1;
    const unit = threadUnit(t.source);
    const groupCopy = unit === 'message'
      ? `${t.thread_len} messages in this thread`
      : `${t.thread_len} events in this group`;
    return el('div', { class: `thread ${grouped ? 'thread--group' : ''}` }, [
      el('div', { class: 'thread__bar', dataset: { source: t.source || '' } }),
      el('div', { class: 'thread__main' }, [
        el('div', { class: 'thread__top' }, [
          chip(t.source || 'source', 'source'),
          grouped ? el('span', { class: 'meta', text: groupCopy }) : null,
          t.band ? bandChip(t.band) : null,
          el('span', { class: 'thread__time' }, [timeNode({ last_seen: t.last_seen }, { noRel: true })]),
        ]),
        el('p', { class: 'thread__preview sub', text: t.preview || '(no preview)' }),
        grouped && t.n
          ? el('p', {
              class: 'meta',
              text: clockOr(t.last_seen, dayClockOf)
                ? `${t.n} in this hour · last ${clockOr(t.last_seen, dayClockOf)}`
                : `${t.n} in this hour`,
            })
          : null,
      ]),
    ]);
  }

  /* ---------------------------------------------------------------------------
     9. Screen: Infra  (/infra)  — this is where UNKNOWN is explained.
     ------------------------------------------------------------------------ */

  function visibilityBadge(health) {
    const vis = String(health?.visibility || 'unknown').toLowerCase();
    if (vis === 'none') {
      return el('span', { class: 'chip chip--none', text: 'NOT VISIBLE' });
    }
    if (vis === 'partial') return el('span', { class: 'chip chip--partial', text: 'PARTIAL' });
    if (vis === 'full') return el('span', { class: 'chip chip--ok', text: 'FULL' });
    return el('span', { class: 'chip chip--unknown', text: 'UNKNOWN' });
  }

  /**
   * The window block. `window_start/window_end` are NULL when the window is
   * UNKNOWN (contract §3) — and UNKNOWN must not look like empty. So:
   *   known   → "window 2022-03-01 → 22:26" — a clock when the bound is today, the date
   *             when it is not: a bare clock for a non-today bound reads as this evening
   *             (the live page said "Oct 25, 2026 → 18:30" for a bound six days ahead)
   *   UNKNOWN → a deliberately different object: a struck-through span with the
   *             word UNKNOWN, a hatched band, and no numbers at all.
   * We never print "0 rows in window" for the dead case; we print "0 rows visible
   * to us" because that is a statement about us.
   */
  function windowBlock(health) {
    const hasStart = typeof health?.window_start === 'string' && health.window_start;
    const hasEnd = typeof health?.window_end === 'string' && health.window_end;
    const vis = String(health?.visibility || 'unknown').toLowerCase();
    const unknown = !hasStart || !hasEnd || vis === 'none';

    if (unknown) {
      return el('div', { class: 'window window--unknown' }, [
        el('span', { class: 'window__k meta', text: 'window' }),
        el('span', { class: 'unknown-word window__unknown', text: 'UNKNOWN' }),
        el('span', {
          class: 'meta',
          text: vis === 'none'
            ? '— not collecting, so no period is covered'
            : '— bounds were never reported',
        }),
      ]);
    }
    // No age, no clause. `staleness_seconds` is negative whenever the newest row is in the
    // future — normal for calendar, whose window runs ~14 days forward — and `humanDuration`
    // answers null for it. Interpolating that null printed "· stale null" on every collector
    // tile on the deployed page (2026-11-12). The window pair above already shows the bound.
    const age = isAge(health?.staleness_seconds)
      ? humanDuration(health.staleness_seconds)
      : null;
    return el('div', { class: 'window' }, [
      el('span', { class: 'window__k meta', text: 'window' }),
      el('span', { class: 'window__v', text: `${shortDate(hasStart)} → ${clockOr(hasEnd, shortDate)}` }),
      age ? el('span', { class: 'meta', text: `· stale ${age}` }) : null,
    ]);
  }

  function sameStatusAsChip(status, health) {
    const vis = String(health?.visibility || 'unknown').toLowerCase();
    return (status === 'partial' && vis === 'partial')
        || (status === 'ok' && vis === 'full')
        || (status === 'dead' && vis === 'none');
  }

  function shortDate(iso) {
    const d = parseUtc(iso);
    // An unparseable stamp is echoed verbatim (it is evidence), but a MISSING one returns
    // '' — returning `iso` for null put the word "null" into a date range.
    if (!d) return typeof iso === 'string' ? iso : '';
    return new Intl.DateTimeFormat(undefined, { year: 'numeric', month: 'short', day: 'numeric' }).format(d);
  }

  function humanDuration(s) {
    // Finite, not merely "a number": `typeof NaN === 'number'` and `NaN < 0` is false, so a
    // typeof check let NaN fall through and this returned "NaNs" — found by the independent
    // read of W-22 (2026-11-12), latent only because every caller guards with `isAge()` today.
    // Refusing here is the point: the age clause is then omitted wherever it is added next.
    if (!Number.isFinite(s) || s < 0) return null;
    if (s < 90) return `${Math.round(s)}s`;
    if (s < 5400) return `${Math.round(s / 60)}m`;
    if (s < 172800) return `${Math.round(s / 3600)}h`;
    if (s < 5_184_000) return `${Math.round(s / 86400)}d`;
    return `${Math.round(s / 2_592_000)}mo`;
  }

  function infraTile(conn) {
    const status = String(conn.status || 'unknown').toLowerCase();
    const health = conn.health || {};
    const rows = health.rows_visible;
    const kids = Array.isArray(conn.children) ? conn.children : [];

    return el('article', { class: `tile tile--${status}`, dataset: { status } }, [
      el('header', { class: 'tile__head' }, [
        el('div', { class: 'tile__id' }, [
          el('h3', { class: 'tile__name t4', text: conn.display_name || conn.name || 'collector' }),
          el('span', { class: 'meta', text: conn.name || '' }),
        ]),
        el('span', { class: `chip chip--${status}`, text: status === 'ok' ? 'OK' : status.toUpperCase() }),
      ]),

      el('div', { class: 'tile__stats' }, [
        el('div', { class: 'stat' }, [
          el('span', { class: 'stat__k meta', text: 'rows visible to us' }),
          // For a dead collector rows_visible is 0 as a statement about US, so the
          // number is styled as unavailable rather than as a measurement.
          el('span', {
            class: `stat__v ${status === 'dead' ? 'stat__v--unknown' : ''}`,
            text: status === 'dead' ? 'UNKNOWN' : fmtInt(rows),
            title: status === 'dead' ? 'source_health reports rows_visible: 0 with visibility none — that is about our collector, not about the day.' : null,
          }),
        ]),
        el('div', { class: 'stat' }, [
          el('span', { class: 'stat__k meta', text: 'last run' }),
          el('span', { class: 'stat__v', text: conn.last_successful_run ? relOf(conn.last_successful_run) : 'never observed' }),
        ]),
        el('div', { class: 'stat' }, [
          el('span', { class: 'stat__k meta', text: 'cadence' }),
          el('span', { class: 'stat__v', text: conn.cadence || 'irregular' }),
        ]),
      ]),

      windowBlock(health),
      // Fix #2 — one marker per card. The header pill already says PARTIAL; the
      // visibility chip only earns its place when it says something the pill does not
      // (a `dead` feed whose health row still claims visibility, or `full` on a
      // partial status). Otherwise it was literally the same word twice on one card.
      sameStatusAsChip(status, health) ? null : el('div', { class: 'tile__vis' }, [visibilityBadge(health)]),

      conn.note ? el('p', { class: 'tile__note sub', text: conn.note }) : null,

      kids.length
        ? el('details', { class: 'kids' }, [
            el('summary', { class: 'kids__sum t4', text: `Collectors under this feed (${kids.length})` }),
            el('ul', { class: 'kids__list' }, kids.map(k => el('li', { class: `kid kid--${String(k.status).toLowerCase()}` }, [
              el('div', { class: 'kid__top' }, [
                el('span', { class: 'kid__name', text: k.name || 'collector' }),
                el('span', { class: `chip chip--${String(k.status).toLowerCase()}`, text: String(k.status).toUpperCase() }),
              ]),
              k.note ? el('p', { class: 'meta', text: k.note }) : null,
              k.health ? windowBlock(k.health) : null,
            ]))),
          ])
        : null,
    ]);
  }

  function fmtInt(n) {
    if (typeof n !== 'number') return '—';
    return new Intl.NumberFormat().format(n);
  }

  /**
   * This layer's own scheduled work on the Infra tab (docs/16 §`GET /infra`).
   *
   * The contract has three states — `ok`, `failed`, `not_reported` — and they have to look
   * like three states. They did not: measured 2026-11-13 (W-3, pixels in `web/shots/`), all
   * three rendered the same sentence under the same label, and the only variable text came
   * from `own.note` — a field the contract does not define, that `api/main.py` stopped
   * sending on purpose and `api/tests/test_api.py` pins absent. A broken generator therefore
   * read as a quiet day, which is the exact failure this object exists to prevent.
   *
   * So: the sentence comes from `status` alone, the reason from `error` (category-level by
   * contract — never model prose, never a name), and the date from `last_run.started_at`.
   * Nothing else in the object is read, and `check_web.py` compares the served key set to the
   * contract's so a field that is not in docs/16 cannot quietly become copy again.
   *
   * `not_reported` gets the dotted UNKNOWN chip and **no date at all**: there is no run to
   * date, and docs/16 says outright that absence must not render as health.
   */
  function ownWorkBlock(own) {
    const status = typeof own.status === 'string' ? own.status : '';
    const run = own.last_run && typeof own.last_run === 'object' ? own.last_run : null;
    const started = run ? run.started_at : null;
    const stamp = started && parseUtc(started) ? fmtClock(started) : null;
    const age = started ? relOf(started) : null;
    const whenClause = [stamp, age].filter(Boolean).length
      ? ` · ${[stamp, age].filter(Boolean).join(' · ')}`
      : '';

    let variant, chipClass, chipText, stateLine, category = null;
    if (status === 'failed') {
      // The category string IS the report — what the generator wrote about itself before it
      // stopped. Paraphrasing it here is how a real failure gets a friendly face.
      category = (typeof own.error === 'string' && own.error.trim())
        ? own.error.trim()
        : 'the run recorded no error category, so only the failure itself is known';
      variant = 'ownwork--failed';
      chipClass = 'chip--broke';
      chipText = 'OUR RUN FAILED';
      stateLine = `the last brief generation failed${whenClause
        || ' — and the run recorded no time to date it by'}`;
    } else if (status === 'ok') {
      variant = 'ownwork--ok';
      chipClass = 'chip--ok';
      chipText = 'OUR LAST RUN';
      stateLine = `the last run of this layer succeeded${whenClause
        || ' — but the run recorded no time to date it by'}`;
    } else if (status === 'not_reported') {
      variant = 'ownwork--none';
      chipClass = 'chip--unknown';
      chipText = 'NOT REPORTED';
      // No date, no age, no count: the row does not exist, and a plausible time for a run
      // that never happened is the same class of lie as a chip that reads as health.
      stateLine = 'no run of this layer has been recorded, so we cannot say whether the '
        + 'brief generator ran, broke, or was never scheduled';
    } else {
      // A status outside the contract's three is not a state this client is allowed to name.
      variant = 'ownwork--none';
      chipClass = 'chip--unknown';
      chipText = 'OUR RUN — UNSTATED';
      stateLine = 'the API reported a run status this client has no wording for, so it '
        + 'claims nothing about it rather than guessing which of the three was meant';
    }

    return el('div', { class: `ownwork ${variant}` }, [
      el('span', { class: `chip ${chipClass}`, text: chipText }),
      el('span', { class: 'ownwork__state sub', text: stateLine }),
      category === null ? null : el('span', { class: 'ownwork__error', text: category }),
      el('span', {
        class: 'meta',
        text: `${own.source || 'lifeos'} is not a collector of yours — it writes this read `
            + 'model. Listed so a run of its own is not mistaken for a feed going quiet.',
      }),
    ]);
  }

  function renderInfra(view) {
    const frag = document.createDocumentFragment();
    const payload = view.data;
    frag.append(notesStrip(payload));

    // The server's own heartbeat, which is the honest top line for this screen.
    if (state.health) {
      const h = state.health;
      // Fix #3 — build the sentence from the parts we actually have.
      // Before: every clause was appended with a leading "·", so a null answer time
      // produced the literal string "Read model answered — · newest event 12m old".
      // A separator that outlives its clause is a rendering bug, not a fallback.
      const clauses = [];
      const answered = stamp(h.generated_at || h.checked_at);
      if (answered) clauses.push(`answered ${answered}`);
      else clauses.push('answered, but without a timestamp');

      // Age first, then the absolute clock — and never a formatter's null inside a
      // sentence. `staleness_seconds` is `now − newest_event_utc`, so it goes NEGATIVE when
      // the newest stored event is dated ahead of now. That is normal here: calendar rows
      // cover ~14 days forward, and the live read model's newest event was dated 2026-11-18
      // while the build ran 2026-11-04 (staleness −494,443 s). `humanDuration` rightly
      // answers null for a negative age; interpolating it put the words "newest event null
      // old" on the deployed page. A reported-but-unformattable age is a different case from
      // an unreported one, so the two get different sentences.
      const newest = clockOr(h.newest_event_utc, dayClockOf);
      const reportedAge = typeof h.staleness_seconds === 'number' && Number.isFinite(h.staleness_seconds);
      if (isAge(h.staleness_seconds)) {
        clauses.push(`newest event ${humanDuration(h.staleness_seconds)} old`);
      } else if (reportedAge) {
        clauses.push(`newest event is dated ${newest || 'at an unreadable time'}, ahead of now — no age to state`);
      } else if (newest) {
        clauses.push(`newest event at ${newest}, no age reported`);
      } else if (h.newest_event_utc) {
        clauses.push('a newest-event time was reported but cannot be read, so no age is stated');
      } else {
        clauses.push('no newest-event time reported');
      }
      // The absolute clock adds nothing to a sentence that has already named it.
      if (newest && isAge(h.staleness_seconds) && newest !== answered) clauses.push(`newest at ${newest}`);

      // W-39 — the age of the BUILD, which is a different clock from the newest event's: a
      // refresh that has stopped leaves the last good file serving, and that looked like a
      // quiet afternoon. `read_model.built_age_seconds` is the API's own `now − built_at`
      // (contract §3 /health), so nothing here subtracts anything; `build` is the API's
      // verdict, so the 30-minute threshold lives in one place (api/main.py).
      const rm = h.read_model && typeof h.read_model === 'object' ? h.read_model : null;
      if (rm && isAge(rm.built_age_seconds)) {
        clauses.push(`build ${humanDuration(rm.built_age_seconds)} old${rm.build === 'stale' ? ' — stale' : ''}`);
      } else if (rm && typeof rm.built_age_seconds === 'number') {
        clauses.push('build time is ahead of now — no age to state');
      } else {
        clauses.push('build age unknown');
      }

      frag.append(el('div', { class: 'heartbeat' }, [
        el('span', { class: 'heartbeat__dot', 'aria-hidden': 'true' }),
        el('span', { class: 'sub', text: `Read model ${clauses.join(' · ')}` }),
      ]));
    } else if (state.healthError) {
      frag.append(el('div', { class: 'heartbeat heartbeat--bad' }, [
        el('span', { class: 'chip chip--broke', text: 'NO HEARTBEAT' }),
        el('span', { class: 'sub', text: `/health did not answer — the numbers below may be stale or absent.` }),
      ]));
    }

    if (view.loading && !payload) { frag.append(skeletons(3)); return frag; }
    if (view.error) { frag.append(errorPanel(view.error, () => load('infra'))); return frag; }

    const rows = Array.isArray(payload?.results) ? payload.results : null;
    if (rows === null) { frag.append(emptyPanel('infra', { data_notes: undefined })); return frag; }

    if (!rows.length) {
      frag.append(emptyPanel('infra', payload, {
        quietTitle: 'No collectors reported.',
        unknownTitle: 'No collector health at all.',
        partialTitle: 'No collector health — with a declared hole.',
        brokenTitle: 'No infra rows, and no statement about them.',
      }));
      return frag;
    }

    // scope='source' rows at the top, collectors nested (contract §3). Never flat.
    const sources = rows.filter(r => r && (r.scope ? r.scope === 'source' : true));
    const orphanCollectors = rows.filter(r => r && r.scope === 'collector');

    // A run recorded by THIS system (source 'lifeos') is not an upstream collector and must
    // never be presented as one — the collectors below read other people's stores; this one
    // reads ours. The API marks it `own_work.is_upstream_collector: false`; when that block
    // is absent we say nothing rather than inventing a tile for it. The three contract states
    // render as three different blocks — see `ownWorkBlock`.
    const own = payload.own_work && typeof payload.own_work === 'object' ? payload.own_work : null;
    if (own && own.is_upstream_collector !== true) frag.append(ownWorkBlock(own));

    frag.append(el('div', { class: 'section-head' }, [
      el('h2', { class: 't4', text: 'Collectors' }),
      el('span', { class: 'meta', text: `${sources.length} feeds` }),
    ]));
    for (const conn of sources) frag.append(infraTile(conn));

    if (orphanCollectors.length) {
      frag.append(el('p', {
        class: 'meta window-note',
        text: 'Some collectors arrived without a parent feed. Listed here rather than dropped, '
            + 'because a collector you cannot see is worse than a flat list.',
      }));
      for (const conn of orphanCollectors) frag.append(infraTile(conn));
    }

    frag.append(el('details', { class: 'why' }, [
      el('summary', { class: 't4', text: 'Why UNKNOWN is not empty' }),
      el('div', { class: 'why__body sub' }, [
        el('p', { text: 'A collector that is not running reports zero rows. That zero describes us, not the day. '
            + 'So this screen never prints "0 rows in window" for a dead feed — it prints UNKNOWN, and says '
            + 'what we actually know.' }),
        el('p', { text: 'A feed with no visible window is "not visible": we hold no period for it at all. '
            + '"Partial" means a period exists and has a declared hole. "Full" means bounded and complete. '
            + 'Only the last one lets a quiet morning be called quiet.' }),
        el('p', { text: 'Older messages were recorded in local wall-clock time and are adjusted to a single '
            + 'clock when they arrive here. That is why one feed\'s period can look shifted next to '
            + 'another\'s; the correction is already applied, and it is not a reason to distrust a time '
            + 'on the Queue.' }),
      ]),
    ]));
    return frag;
  }

  /* ---------------------------------------------------------------------------
     10. Screen: Brief  (/brief/latest)  — honest placeholder, not a dead link.
     ------------------------------------------------------------------------ */

  /**
   * The window a brief covered, in words.
   *
   * `window_start_utc: null` is a real answer — "first run, we looked back 24 hours" —
   * not a missing value. It must never render as '', 'null', 'NaN' or 'undefined', and it
   * must not be confused with the open backlog: a brief is over a WINDOW, and 890 queue
   * rows would read as a guilt counter.
   */
  function briefWindowLine(b) {
    const end = b.window_end_utc || null;
    const start = b.window_start_utc || null;
    if (!start && !end) {
      return el('p', {
        class: 'meta brief__window',
        text: 'This brief did not record the window it covered, so there is no way to say '
            + 'what period it speaks for.',
      });
    }
    if (!start) {
      return el('p', { class: 'meta brief__window' }, [
        el('span', { text: 'First brief \u2014 it looks back 24 hours; cut-off ' }),
        el('time', { datetime: end, text: end ? shortUtc(end) : 'time not recorded' }),
        el('span', { text: '.' }),
      ]);
    }
    return el('p', { class: 'meta brief__window' }, [
      el('span', { text: 'Covers ' }),
      el('time', { datetime: start, text: shortUtc(start) }),
      el('span', { text: ' \u2192 ' }),
      el('time', { datetime: end, text: shortUtc(end) }),
      el('span', { text: ' \u2014 since the previous brief, not the whole backlog.' }),
    ]);
  }

  /** "2026-11-04 03:28 UTC" — an instant, so it is shown in UTC. */
  function shortUtc(iso) {
    const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/.exec(iso || '');
    return m ? `${m[1]} ${m[2]} UTC` : String(iso || '');
  }

  /**
   * Provenance: the rows that produced this brief. Read from the TOP-LEVEL arrays the wire
   * actually carries. The old code read `b.provenance?.event_ids`, a path that exists in no
   * payload, so a brief citing one event and three conflicts printed "0 events, 0
   * conflicts" — a fabricated count, the one thing this UI must never print.
   */
  function briefProvenance(b) {
    const ev = Array.isArray(b.event_ids) ? b.event_ids : null;
    const cf = Array.isArray(b.conflict_ids) ? b.conflict_ids : null;
    if (ev === null && cf === null) {
      return el('span', { class: 'meta', text: 'provenance not recorded' });
    }
    const parts = [];
    if (ev) parts.push(`${ev.length} event${ev.length === 1 ? '' : 's'}`);
    if (cf) parts.push(`${cf.length} conflict${cf.length === 1 ? '' : 's'}`);
    return el('span', { class: 'meta', text: `provenance: ${parts.join(', ')}` });
  }

  /**
   * The brief body. `brief.body` is **markdown long form** (schema comment), so a single
   * textContent blob shows raw `##` headings and loses the section structure \u2014 observed
   * on the real 340-word brief, which opens `## Waiting on me`.
   *
   * Line-oriented because the real body puts a heading and its prose on ADJACENT lines with
   * no blank line between them; a blank-line block splitter swallows the headings into a
   * paragraph. Every string still goes through textContent: this turns markdown into
   * ELEMENTS, never into HTML, so the injection invariant is untouched.
   *
   * Not a markdown engine: headings, list items and paragraphs are what the generator emits.
   * A `*` stays visible rather than being silently half-applied.
   */
  // The generator's fixed sentinel for a topic that produced no candidates
  // (readmodel/brief.py EMPTY_SECTION_SENTINEL): a MACHINE token, deliberately not prose, so
  // that "empty is a real answer" is checkable rather than a matter of tone.
  //
  // DEFENCE IN DEPTH, and that role is deliberate. The generator is fixing the *definition*
  // on its own side, but the stored brief body is the artifact of record and currently
  // contains this token literally (verified in the published row). So this translation is a
  // property of the CLIENT: whatever the generator later stores, a reader must never be shown
  // our plumbing as if it were prose — the same class of defect as a bare "3 item(s)" counter.
  // It is asserted as a client property, so it must keep working after the generator stops
  // emitting the token, and must not be quietly deleted then.
  const BRIEF_EMPTY_SENTINEL = 'NOTHING_NEEDS_YOU_TODAY';
  const BRIEF_SENTINEL_PROSE = 'Nothing in this section needs you today.';

  /** True for the sentinel in any of the shapes a body might carry it. */
  function isBriefEmptySentinel(text) {
    const t = String(text || '').trim();
    // exact token, the token wrapped in markdown emphasis, or the token with trailing
    // punctuation — a generator change of wrapping must not resurrect the raw token.
    return new RegExp(`^[*_\\s]*${BRIEF_EMPTY_SENTINEL}[*_\\s.!]*$`).test(t);
  }

  /**
   * The empty-section answer, in EITHER of the two forms the generator has produced:
   * the machine token (older stored rows) and the prose sentence (docs/17 decision 9).
   *
   * Both must be recognised, not just translated. The generator fixed the definition, but
   * a stored row from an older build is a realistic state — and the prose form, rendered as
   * ordinary body copy, reads like a brief's own claim ("nothing needs you") rather than
   * like the answer to an empty section. Same words, different standing.
   */
  function isBriefEmptySection(text) {
    if (isBriefEmptySentinel(text)) return true;
    const t = String(text || '').trim();
    return /^[*_\s]*nothing in this section needs you today[*_\s.!]*$/i.test(t);
  }

  function briefBody(src) {
    const wrap = el('div', { class: 'brief__body' });
    const lines = String(src).split(/\r?\n/);
    let para = [];
    const flush = () => {
      if (!para.length) return;
      wrap.append(el('p', { class: 'sub', text: para.join(' ') }));
      para = [];
    };
    // `[event:N]` / `[conflict:N]` are the model's traceability tags, stripped from stored
    // bodies by the generator (docs/17 decision 9) because ids already travel in
    // event_ids/conflict_ids. A body from an older build still contains them, and machine
    // vocabulary printed inside a sentence is the same defect as the emptiness token — so the
    // strip happens before any line classification, and a line that is only a tag becomes
    // blank rather than an empty paragraph.
    const TRACE_TAG = /\[(?:event|conflict):\d+\]/g;
    for (const raw of lines) {
      const t = raw.replace(TRACE_TAG, '').replace(/\s{2,}/g, ' ').trim();
      if (!t) { flush(); continue; }
      const h = /^(#{1,6})\s+(.*)$/.exec(t);
      if (h) {
        flush();
        wrap.append(el('h3', { class: 'brief__section t4', text: h[2].trim() }));
        continue;
      }
      if (/^[-*]\s+/.test(t)) {
        flush();
        const item = el('li', { class: 'sub', text: t.replace(/^[-*]\s+/, '').trim() });
        const last = wrap.lastElementChild;
        if (last && last.tagName === 'UL') last.append(item);
        else wrap.append(el('ul', { class: 'brief__list' }, [item]));
        continue;
      }
      // `CAVEAT:` lines are coverage admissions (readmodel/brief.py CAVEAT_SENTINEL_PREFIX).
      // They are OUR prose about what we could not see, not part of the sentence before
      // them, so each gets its own element — otherwise four admissions disappear into the
      // middle of a paragraph and lose their standing as admissions. Observed on the live
      // 366-word brief: all four were present but buried in two merged paragraphs.
      if (/^CAVEAT:/i.test(t)) {
        flush();
        wrap.append(el('p', { class: 'brief__caveat', text: t.replace(/^CAVEAT:\s*/i, '') }));
        continue;
      }
      if (isBriefEmptySection(t)) {
        // Its own element class so a test can assert the SENTENCE, not merely the absence
        // of the token.
        flush();
        wrap.append(el('p', { class: 'brief__empty-section', text: BRIEF_SENTINEL_PROSE }));
        continue;
      }
      para.push(t);
    }
    flush();
    return wrap;
  }

  /**
   * Contract §3: `brief` and `brief_topic` are empty BY DESIGN — upstream designed
   * the brief and never built it. The route returns
   * {"status": "not_generated", "results": []} with HTTP 200, and "returning an
   * empty 200 without a status is the failure mode to avoid".
   *
   * So there are three states, and only the third is a card:
   *   status missing        → defect panel (we cannot tell what this is)
   *   status not_generated  → a real first-run state, with what WILL appear
   *   status published      → the brief
   */
  function renderBrief(view) {
    const frag = document.createDocumentFragment();
    const payload = view.data;
    frag.append(notesStrip(payload));

    if (view.loading && !payload) { frag.append(skeletons(2)); return frag; }
    if (view.error) { frag.append(errorPanel(view.error, () => load('brief'))); return frag; }

    const status = payload?.status;

    if (!status) {
      frag.append(el('div', { class: 'empty empty--broken', role: 'alert' }, [
        el('span', { class: 'chip chip--broke', text: 'NO STATUS' }),
        el('p', { class: 't2', text: 'The brief endpoint answered without a status.' }),
        el('p', { class: 'sub', text: 'Contract §3: an empty 200 with no status is explicitly the failure '
            + 'mode to avoid. We will not guess that "no brief" means "no brief today" — the two are different.' }),
      ]));
      return frag;
    }

    if (status === 'not_generated') {
      frag.append(firstRunBrief(payload));
      return frag;
    }

    if (status === 'failed') {
      frag.append(el('div', { class: 'empty empty--broken', role: 'alert' }, [
        el('span', { class: 'chip chip--broke', text: 'FAILED' }),
        el('p', { class: 't2', text: 'The last brief attempt failed.' }),
        el('p', { class: 'sub', text: payload.reason || 'No reason was recorded. Until one is, this is not a quiet day — it is an unfinished job.' }),
      ]));
      return frag;
    }

    // published
    const rows = Array.isArray(payload.results) ? payload.results : [];
    // The ROW decides, not the envelope (§3: a `failed` or `draft` row "is never rendered,
    // because `failed` means the generator's own verification rejected it"). A client that
    // trusts `status: "published"` alone will happily paint a rejected brief — which this
    // one did until the planted `leakbrief` fixture proved it.
    const published = rows.filter(r => r && (r.status === undefined || r.status === 'published'));
    const b = published[0] || null;
    if (!b) {
      // Every row served was rejected/draft: that is a defect, and the safe rendering is
      // to show the rejection, not the body.
      const rejected = rows.find(r => r && r.status);
      frag.append(el('div', { class: 'empty empty--broken', role: 'alert' }, [
        el('span', { class: 'chip chip--broke', text: 'NOT PUBLISHED' }),
        el('p', { class: 't2', text: 'The newest brief was not published, so it is not shown.' }),
        el('p', { class: 'sub', text: rejected
          ? `Its status is "${rejected.status}". A rejected brief fails the generator's own `
            + 'verification; showing its text would present unverified writing as a summary.'
          : 'No brief row was returned.' }),
      ]));
      return frag;
    }
    frag.append(el('article', { class: 'brief' }, [
      el('header', { class: 'brief__head' }, [
        el('span', { class: 'chip chip--ok', text: 'PUBLISHED' }),
        b.brief_date ? el('span', { class: 'meta', text: b.brief_date }) : null,
        b.generated_at ? el('span', { class: 'meta', text: `written ${relOf(b.generated_at)}` }) : null,
      ]),
      staleBriefNote(b) ? el('p', { class: 'state state--note brief__stale', text: staleBriefNote(b) }) : null,
      el('h2', { class: 't2 brief__headline', text: b.headline || '(no headline)' }),
      briefWindowLine(b),
      b.body ? briefBody(b.body) : null,
      el('div', { class: 'brief__foot' }, [
        b.model ? chip(`model · ${b.model}`, 'ghost') : null,
        typeof b.word_count === 'number' ? chip(`${b.word_count} words`, 'ghost') : null,
        briefProvenance(b),
      ]),
    ]));
    return frag;
  }

  function firstRunBrief(payload) {
    const topics = Array.isArray(payload.topics) ? payload.topics : [];
    return el('div', { class: 'firstrun', role: 'status' }, [
      el('div', { class: 'firstrun__mark' }, [
        el('span', { class: 'chip chip--unknown', text: 'NOT GENERATED' }),
      ]),
      el('h2', { class: 't2', text: 'There is no brief yet.' }),
      el('p', { class: 'sub', text: payload.reason
        || 'The brief tables are app-written and nothing has written them yet. '
         + 'This is the designed state, not an error and not a quiet day.' }),
      el('p', { class: 'meta', text: 'Nothing here is being loaded. There is nothing to load.' }),

      topics.length
        ? el('div', { class: 'firstrun__topics' }, [
            el('h3', { class: 't4', text: 'What it will be made of' }),
            el('ul', { class: 'topiclist' }, topics.map(t => el('li', { class: 'topic' }, [
              el('span', { class: 'topic__label', text: t.label || t.slug || 'topic' }),
              el('span', { class: 'meta', text: (t.sources || []).join(' · ') || 'no sources' }),
            ]))),
          ])
        : el('p', { class: 'meta', text: 'No brief topics are configured either.' }),

      el('p', { class: 'meta firstrun__foot', text: 'The queue above is what the brief would summarise. '
          + 'It exists now; the brief does not.' }),

      // Experimental views have to be reachable to be judged. They are NOT tabs,
      // because neither is a place you go 20 times a day.
      el('div', { class: 'firstrun__actions' }, [
        el('button', {
          class: 'btn btn--ghost', type: 'button', text: 'Cross-references',
          on: { click: () => demoCrossref() },
        }),
        el('button', {
          class: 'btn btn--ghost', type: 'button', text: 'Ask (not built)',
          on: { click: () => setTab('ask') },
        }),
      ]),
      el('p', { class: 'meta', text: 'Cross-references are experimental: a typical day yields 0–1 real '
          + 'matches, so expect it to be nearly empty.' }),
    ]);
  }

  /**
   * Open the crossref sheet from the Brief screen. It needs a calendar event id, and
   * the only listing route is the fixture's `GET /crossref` (no id). If that is
   * unavailable the button says so instead of opening a panel that pretends to load.
   */
  async function demoCrossref() {
    state.crossref = { open: -1, data: null, error: null, loading: true };
    renderSheet(); openSheet();
    try {
      const list = await apiGet('/crossref');
      const rows = Array.isArray(list?.results) ? list.results : [];
      if (!rows.length) {
        state.crossref = { open: null, data: list, error: null, loading: false };
        renderSheet();
        return;
      }
      openCrossref(rows[0].calendar_event_id);
    } catch (err) {
      state.crossref = { open: null, data: null, error: err, loading: false };
      renderSheet();
    }
  }

  /* ---------------------------------------------------------------------------
     11. Screen: Ask  (/ask)  — deliberately not built (contract §3 "Not in v1").
     ------------------------------------------------------------------------ */

  function renderAsk() {
    return el('div', { class: 'firstrun firstrun--ask', role: 'status' }, [
      el('span', { class: 'chip chip--unknown', text: 'NOT IN V1' }),
      el('h2', { class: 't2', text: 'Ask is not built.' }),
      el('p', { class: 'sub', text: 'FTS5 over titles and bodies is deliberately deferred. There is no '
          + 'endpoint to ask, so there is no box to type in — a disabled input would suggest the '
          + 'feature is broken rather than absent.' }),
      el('p', { class: 'meta', text: 'Grounding for it is the read model itself, and the read model is what the '
          + 'Queue tab already shows you. When the index lands, this tab stops being a placeholder.' }),
      el('div', { class: 'firstrun__actions' }, [
        el('button', { class: 'btn btn--ghost', type: 'button', text: 'Go to the queue',
          on: { click: () => setTab('queue') } }),
      ]),
    ]);
  }

  /* ---------------------------------------------------------------------------
     12. Screen: /crossref  — EXPERIMENTAL, and it says so.
     ------------------------------------------------------------------------ */

  // Test hook: lets `check_web.py` open the sheet on a specific calendar event without
  // inventing a UI affordance that only a test would ever use.
  window.__lifeos_openXref = (id) => openCrossref(id);

  function openCrossref(eventId) {
    state.history = { open: false, data: state.history.data, error: null, loading: false };
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    resetMediaSheets();
    state.crossref = { open: eventId, data: null, error: null, loading: true };
    renderSheet();
    openSheet();
    apiGet(`/crossref?event_id=${encodeURIComponent(eventId)}`)
      .then(d => {
        state.crossref = { open: eventId, data: d, error: null, loading: false };
        exposeForTests(`crossref:${eventId}`, d);
      })
      .catch(e => { state.crossref = { open: eventId, data: null, error: e, loading: false }; })
      .finally(renderSheet);
  }

  /** W-71: open the 30-day Debrief Archive bottom sheet. */
  function openDebriefHistory() {
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    resetMediaSheets();
    state.history = { open: true, data: state.history.data, error: null, loading: true };
    openSheet();
    apiGet('/debrief/list?limit=30')
      .then(d => {
        state.history = { open: true, data: d, error: null, loading: false };
        exposeForTests('debrief_list', d);
      })
      .catch(e => { state.history = { open: true, data: state.history.data, error: e, loading: false }; })
      .finally(renderSheet);
  }

  /** W-73: open an email detail sheet from Today's Mail module, with one-tap handoff to Join. */
  function openMailDetail(msg) {
    if (!msg) return;
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mealsSheetOpen = false;
    resetMediaSheets();
    state.mailDetail = msg;
    openSheet();
  }

  function openMealsSheet() {
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();
    state.mealsSheetOpen = true;
    openSheet();
  }

  function renderMealsSheet(frag) {
    const mealsWrap = state.views['meals'] || {};
    const mealsData = mealsWrap.data || null;
    const rows = Array.isArray(mealsData?.results) ? mealsData.results : [];
    const appUrl = mealsData?.app_url || 'https://meals.example.com';
    const week = mealsData?.week || null;
    const parts = [];
    if (week?.title) {
      parts.push(el('p', {
        class: 'meta',
        text: `${week.title} · ${week.planned ?? 0} of ${week.total_days ?? rows.length} dinners planned`,
      }));
    }
    if (!rows.length) {
      parts.push(el('p', {
        class: 'state state--note',
        text: mealsData?.reason || 'Meal plan could not be loaded from meals.example.com.',
      }));
    } else {
      parts.push(el('ul', { class: 'meal-sheet__list', dataset: { mealsSheetList: '' } }, rows.map(d => {
        const dayLabel = d.is_today ? 'Tonight' : (d.weekday || d.date || '');
        const dinnerName = d.picked ? (d.name || d.dinner || 'Planned') : 'Not picked';
        const metaBits = [
          d.evening_load ? `${d.evening_load} evening` : '',
          d.minutes ? `${d.minutes} min` : '',
          d.note || '',
          d.warn || '',
        ].filter(Boolean);
        return el('li', { class: `meal-sheet__row${d.is_today ? ' meal-sheet__row--today' : ''}` }, [
          el('span', { class: 'meal-sheet__day', text: dayLabel }),
          el('div', { class: 'meal-sheet__main' }, [
            el('div', { class: 'meal-sheet__dinner', text: dinnerName }),
            d.sides ? el('div', { class: 'meal-sheet__sides', text: `with ${d.sides}` }) : null,
            metaBits.length ? el('div', { class: 'meal-sheet__meta', text: metaBits.join(' · ') }) : null,
          ]),
        ]);
      })));
    }
    parts.push(el('div', { class: 'join-foot' }, [
      el('a', {
        class: 'btn btn--ghost join-resume',
        href: appUrl,
        target: '_blank',
        rel: 'noopener noreferrer',
        dataset: { mealsOpenApp: '' },
        text: 'Open meals.example.com ↗',
      }),
    ]));
    frag.append(el('div', { class: 'meal-sheet', dataset: { mealsSheet: '' } }, parts));
  }

  function renderMailDetail(frag) {
    const m = state.mailDetail;
    if (!m) return;
    frag.append(el('div', { class: 'mail-sheet', dataset: { mailDetail: String(m.id) } }, [
      el('div', { class: 'mail-sheet__head' }, [
        m.sender ? el('span', { class: 'mail-sheet__sender', text: m.sender }) : null,
        m.occurred_at_utc ? timeNode({ occurred_at_utc: m.occurred_at_utc, time_basis: m.time_basis }) : null,
      ]),
      el('h3', { class: 't3 mail-sheet__subject', text: m.subject || '(no subject)' }),
      el('p', { class: 'mail-sheet__body', text: m.body || m.preview || 'No message text stored.' }),
      el('div', { class: 'join-foot' }, [
        el('button', {
          class: 'btn btn--ghost join-resume', type: 'button', dataset: { mailAskJoin: '' },
          text: 'Ask Join about this',
          on: {
            click: () => {
              const latest = state.views.debrief?.data?.results?.[0] || { id: null, kind: 'catchup', slot: 'afternoon', sections: [] };
              const prompt = `What should I know about the email "${m.subject || ''}"${m.sender ? ` from ${m.sender}` : ''}?`;
              state.mailDetail = null;
    state.mealsSheetOpen = false;
              openJoinSheet(latest);
              state.join.draft = prompt;
              renderSheet();
            },
          },
        }),
        el('button', { class: 'btn btn--close join-done', type: 'button', text: 'Close', on: { click: closeSheet } }),
      ]),
    ]));
  }

  /** W-73: run local read-only search across debriefs & canonical events in Records. */
  async function runRecordsSearch(query, source = state.search.source || 'all') {
    const q = String(query || '').trim();
    state.search.query = q;
    state.search.source = source;
    if (q.length < 2) {
      state.search.active = false;
      state.search.loading = false;
      state.search.error = null;
      state.search.data = null;
      paint('records');
      return;
    }
    state.search.active = true;
    state.search.loading = true;
    state.search.error = null;
    paint('records');
    try {
      const qs = new URLSearchParams({ q, source, limit: '25' });
      const data = await apiGet(`/search?${qs.toString()}`);
      if (state.search.query !== q || state.search.source !== source) return;
      state.search.data = data;
      state.search.loading = false;
      exposeForTests('search', data);
      const hitCount = Array.isArray(data?.results) ? data.results.length : 0;
      telemetryAction('records_search', `search:${source}`, { result_count: hitCount });
    } catch (err) {
      if (state.search.query !== q) return;
      state.search.error = err;
      state.search.loading = false;
    }
    paint('records');
  }

  const SEARCH_SOURCES = [
    { id: 'all', label: 'All' },
    { id: 'debrief', label: 'Debriefs' },
    { id: 'email', label: 'Mail' },
    { id: 'calendar', label: 'Calendar' },
    { id: 'ledger', label: 'Ledger' },
    { id: 'sms', label: 'SMS' },
  ];

  function renderSearchPanel() {
    const s = state.search;
    const box = el('section', { class: 'search-results', dataset: { searchResults: '' }, 'aria-label': 'Search results' });
    box.append(el('div', { class: 'search-filters', role: 'tablist', 'aria-label': 'Filter search by source' },
      SEARCH_SOURCES.map(f => el('button', {
        class: `search-filter ${s.source === f.id ? 'is-on' : ''}`, type: 'button', role: 'tab',
        'aria-selected': String(s.source === f.id), dataset: { searchSource: f.id },
        text: f.label,
        on: { click: () => runRecordsSearch(s.query, f.id) },
      }))));
    if (s.loading && !s.data) { box.append(skeletons(3)); return box; }
    if (s.error && !s.data) { box.append(errorPanel(s.error, () => runRecordsSearch(s.query, s.source))); return box; }
    const payload = s.data || {};
    box.append(notesStrip(payload));
    const rows = Array.isArray(payload.results) ? payload.results : [];
    if (!rows.length) {
      box.append(el('div', { class: 'empty', role: 'status' }, [
        el('p', { class: 't3', text: `No matches for “${s.query}”` }),
        el('p', { class: 'sub', text: 'Coverage notes above show which feeds are partial or missing.' }),
      ]));
      return box;
    }
    box.append(el('p', { class: 'meta search-count', text: `${rows.length} ${rows.length === 1 ? 'result' : 'results'} · newest first` }));
    const list = el('div', { class: 'search-list' }, rows.map(hit => {
      const inner = [
        el('div', { class: 'search-hit__top' }, [
          chip(hit.source || 'item', 'source'),
          hit.occurred_at_utc ? timeNode({ occurred_at_utc: hit.occurred_at_utc, time_basis: hit.time_basis }) : null,
        ]),
        el('h3', { class: 't4 search-hit__title', text: hit.title || '(untitled)' }),
        hit.snippet ? el('p', { class: 'sub search-hit__snippet', text: hit.snippet }) : null,
      ];
      if (hit.kind === 'debrief' && hit.debrief_date && hit.debrief_kind) {
        return el('button', {
          class: 'card search-hit search-hit--link', type: 'button',
          dataset: { searchHit: String(hit.id), searchKind: 'debrief' },
          on: { click: () => openDebrief('earlier', { date: hit.debrief_date, kind: hit.debrief_kind, slot: hit.debrief_slot }) },
        }, inner);
      }
      return el('article', { class: 'card search-hit', dataset: { searchHit: String(hit.id), searchKind: 'event' } }, inner);
    }));
    box.append(list);
    return box;
  }

  /* ---------------------------------------------------------------------------
     12b. W-72: Conversational "Join" — push-to-talk & typed follow-up
     ------------------------------------------------------------------------ */
  const MIC_GLYPH = '<path d="M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3z" /><path d="M19 11a7 7 0 0 1-14 0" /><path d="M12 18v3M8 21h8" />';
  const joinRec = { recorder: null, stream: null, chunks: [], timer: null, mime: 'audio/webm' };
  const joinVoice = { el: null, url: null };

  function joinStopVoice() {
    if (joinVoice.el) {
      try { joinVoice.el.pause(); joinVoice.el.removeAttribute('src'); joinVoice.el.load(); } catch { /* ignore */ }
      joinVoice.el = null;
    }
    if (joinVoice.url) {
      try { URL.revokeObjectURL(joinVoice.url); } catch { /* ignore */ }
      joinVoice.url = null;
    }
  }

  function joinPlayAudio(b64, mime) {
    if (!b64) return;
    joinStopVoice();
    try {
      const bin = window.atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      const blob = new Blob([bytes], { type: mime || 'audio/wav' });
      const url = URL.createObjectURL(blob);
      const a = new Audio(url);
      joinVoice.el = a;
      joinVoice.url = url;
      window.__lifeos_join_audio = a;
      a.addEventListener('ended', () => { if (joinVoice.el === a) joinStopVoice(); });
      a.play().catch(() => { /* user can tap Replay */ });
    } catch { /* ignore malformed audio */ }
  }

  function joinStopRec(sendAfter) {
    clearTimeout(joinRec.timer);
    joinRec.timer = null;
    const rec = joinRec.recorder;
    const stream = joinRec.stream;
    joinRec.recorder = null;
    joinRec.stream = null;
    state.join.recording = false;
    state.join.recSec = 0;
    if (rec && rec.state !== 'inactive') {
      if (!sendAfter) rec.onstop = null;
      try { rec.stop(); } catch { /* ignore */ }
    }
    if (stream) {
      for (const t of stream.getTracks()) { try { t.stop(); } catch { /* ignore */ } }
    }
  }

  const JOIN_VOICES = ['Abigail', 'Ryan', 'Serena', 'Vivian', 'onyx', 'nova'];
  const JOIN_VOICE_KEY = 'lifeos.join.voice';

  function joinVoiceRead() {
    try {
      const v = localStorage.getItem(JOIN_VOICE_KEY);
      if (v && JOIN_VOICES.includes(v)) return v;
    } catch { /* private mode */ }
    return 'Abigail';
  }

  function joinVoiceSet(v) {
    if (!JOIN_VOICES.includes(v)) return;
    try { localStorage.setItem(JOIN_VOICE_KEY, v); } catch { /* ignore */ }
  }

  async function confirmJoinAction(turn) {
    const act = turn?.proposedAction;
    if (!act || turn.actionState === 'busy' || turn.actionState === 'done') return;
    turn.actionState = 'busy';
    turn.actionError = null;
    renderSheet();
    try {
      if (act.type === 'ask_answer') {
        const res = await apiPost('/debrief/ask', {
          ask_id: act.ask_id,
          state: act.state,
          note: act.note || null,
        });
        const saved = Array.isArray(res?.results) && res.results[0] ? res.results[0].answer : null;
        askLocal.set(act.ask_id, saved || null);
        turn.actionState = 'done';
        paint();
        renderSheet();
        showToast('Ask updated');
      } else if (act.type === 'dismiss') {
        await apiPost('/dismiss', { kind: act.kind, id: act.id, restore: false });
        const key = `${act.kind}:${act.id}`;
        state.dismissed.set(key, { row: { kind: act.kind, id: act.id }, server: true });
        state.lastDismissed = key;
        turn.actionState = 'done';
        paint();
        renderSheet();
        showToast('Item dismissed');
      } else {
        turn.actionState = 'idle';
        renderSheet();
      }
    } catch (err) {
      turn.actionState = 'idle';
      turn.actionError = err?.message || 'Could not apply that action just now.';
      renderSheet();
    }
  }

  function openJoinSheet(item, opts = {}) {
    if (!item) return;
    const ask = opts && opts.ask ? opts.ask : null;
    const a = audioPlayer.key === audioKey(item) ? audioPlayer.el : null;
    const playing = !!(a && !a.paused && !a.ended);
    if (playing) a.pause();
    const curSec = audioCurrentSection(item);
    const prevAskId = state.join.ask ? state.join.ask.id : null;
    const nextAskId = ask ? ask.id : null;
    const sameContext = state.join.item && state.join.item.id === item.id && prevAskId === nextAskId;
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    state.feedback = { ...state.feedback, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();
    state.join = {
      ...state.join,
      open: true,
      item,
      ask,
      sectionIndex: ask && typeof ask.section_index === 'number'
        ? ask.section_index
        : (curSec >= 0 ? curSec : null),
      wasPlaying: playing,
      turns: sameContext ? state.join.turns : [],
      busy: false,
      recording: false,
      recSec: 0,
      error: null,
      draft: sameContext ? state.join.draft : '',
      quickWrongOpen: false,
      quickWrongDraft: sameContext ? (state.join.quickWrongDraft || '') : '',
      quickWrongBusy: false,
      quickWrongError: null,
    };
    openSheet();
  }

  async function joinFetchVoice(turn, voice) {
    try {
      const res = await apiPost('/debrief/join/speak', { text: turn.answer, voice });
      exposeForTests('debrief_join_speak', res);
      const out = Array.isArray(res?.results) ? res.results[0] : null;
      if (out && out.audio_b64) {
        turn.audioB64 = out.audio_b64;
        turn.audioMime = out.audio_mime || 'audio/wav';
        turn.ttsStatus = 'ok';
        const j = state.join;
        const isLatest = j.turns.length && j.turns[j.turns.length - 1] === turn;
        if (j.open && j.speak !== false && isLatest && !j.recording && !j.busy) {
          joinPlayAudio(turn.audioB64, turn.audioMime);
        }
      } else {
        turn.ttsStatus = (out && out.tts_status) || 'unavailable';
      }
    } catch {
      turn.ttsStatus = 'unavailable';
    }
    if (state.join.open) renderSheet();
  }

  async function joinSubmit({ question = null, audioB64 = null, audioMime = null } = {}) {
    const j = state.join;
    if (j.busy) return;
    const trimmed = question ? String(question).trim() : '';
    if (!trimmed && !audioB64) return;
    joinStopVoice();
    j.busy = true;
    j.error = null;
    if (trimmed) j.draft = '';
    renderSheet();
    let voiceTurn = null;
    const wantSpeak = j.speak !== false;
    const voice = joinVoiceRead();
    try {
      const history = [];
      for (const t of j.turns.slice(-4)) {
        history.push({ role: 'user', content: t.question });
        history.push({ role: 'assistant', content: t.answer });
      }
      const reqBody = {
        debrief_id: j.item ? j.item.id : null,
        section_index: j.sectionIndex,
        ask_id: j.ask ? j.ask.id : null,
        question: trimmed || null,
        audio_b64: audioB64 || null,
        audio_mime: audioMime || null,
        speak: false,
        spoken_style: wantSpeak,
        voice,
        history,
      };
      const res = await apiPost('/debrief/join', reqBody);
      telemetryAction(audioB64 ? 'join_voice' : 'join_typed', telemetryDebriefRef(j.item));
      exposeForTests('debrief_join', res);
      const out = Array.isArray(res?.results) ? res.results[0] : null;
      if (!out || !out.answer) throw new HttpError(0, 'no answer came back', null);
      const turn = {
        question: out.transcript || trimmed || 'Voice question',
        answer: out.answer,
        audioB64: out.audio_b64 || null,
        audioMime: out.audio_mime || 'audio/wav',
        ttsStatus: out.audio_b64 ? 'ok' : (wantSpeak ? 'loading' : 'disabled'),
        proposedAction: out.proposed_action || null,
        actionState: 'idle',
        actionError: null,
      };
      j.turns.push(turn);
      if (turn.audioB64 && wantSpeak) {
        joinPlayAudio(turn.audioB64, turn.audioMime);
      } else if (wantSpeak) {
        voiceTurn = turn;
      }
    } catch (err) {
      j.error = err?.message || 'Could not reach the local voice assistant just now.';
    } finally {
      j.busy = false;
      renderSheet();
      const thread = document.querySelector('.join-thread');
      if (thread) thread.scrollTop = thread.scrollHeight;
    }
    if (voiceTurn) joinFetchVoice(voiceTurn, voice);
  }

  async function joinToggleMic() {
    const j = state.join;
    if (j.busy) return;
    if (j.recording) {
      joinStopRec(true);
      renderSheet();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === 'undefined') {
      j.error = 'Microphone recording is not available in this browser — type your question below.';
      renderSheet();
      return;
    }
    joinStopVoice();
    j.error = null;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
      const chosen = candidates.find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) || '';
      const rec = chosen ? new MediaRecorder(stream, { mimeType: chosen }) : new MediaRecorder(stream);
      joinRec.stream = stream;
      joinRec.recorder = rec;
      joinRec.chunks = [];
      joinRec.mime = chosen || rec.mimeType || 'audio/webm';
      rec.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) joinRec.chunks.push(ev.data); };
      rec.onstop = () => {
        const chunks = joinRec.chunks.slice();
        joinRec.chunks = [];
        if (!chunks.length) return;
        const blob = new Blob(chunks, { type: joinRec.mime });
        const reader = new FileReader();
        reader.onloadend = () => {
          const raw = String(reader.result || '');
          const idx = raw.indexOf(',');
          const b64 = idx >= 0 ? raw.slice(idx + 1) : '';
          if (b64) joinSubmit({ audioB64: b64, audioMime: joinRec.mime.split(';')[0] });
        };
        reader.readAsDataURL(blob);
      };
      rec.start();
      j.recording = true;
      j.recSec = 0;
      const recTick = () => {
        if (!state.join.recording) return;
        state.join.recSec += 1;
        const lbl = document.querySelector('[data-join-mic-label]');
        if (lbl) lbl.textContent = `Listening (${state.join.recSec}s) · Tap to send`;
        if (state.join.recSec >= 60) { joinStopRec(true); return; }
        joinRec.timer = setTimeout(recTick, 1000);
      };
      joinRec.timer = setTimeout(recTick, 1000);
      renderSheet();
    } catch {
      j.error = 'Microphone access was denied or unavailable — type your question below.';
      renderSheet();
    }
  }

  async function saveJoinQuickWrong(ask, noteText) {
    const j = state.join;
    if (!ask || j.quickWrongBusy) return;
    j.quickWrongBusy = true;
    j.quickWrongError = null;
    renderSheet();
    const cleaned = String(noteText || '').trim().slice(0, ASK_NOTE_MAX) || null;
    try {
      const res = await apiPost('/debrief/ask', cleaned === null
        ? { ask_id: ask.id, state: 'wrong' }
        : { ask_id: ask.id, state: 'wrong', note: cleaned });
      const saved = Array.isArray(res?.results) && res.results[0] ? res.results[0].answer : null;
      askLocal.set(ask.id, saved || null);
      j.quickWrongOpen = false;
      j.quickWrongDraft = '';
      j.quickWrongBusy = false;
      redrawAsk(ask.id);
      syncAskViews();
      paint();
      closeSheet();
      showToast('Marked wrong');
    } catch (err) {
      j.quickWrongBusy = false;
      j.quickWrongError = err?.message
        ? `Your note could not be saved (${err.message}). Nothing changed.`
        : 'Your note could not be saved. Nothing changed.';
      renderSheet();
    }
  }

  function renderJoinSheet(frag) {
    const j = state.join;
    const item = j.item;
    const ask = j.ask || null;
    const sec = item && j.sectionIndex !== null && item.sections?.[j.sectionIndex]
      ? audioHeadingText(item.sections[j.sectionIndex])
      : null;
    const ctxText = ask
      ? (sec ? `From · ${sec}` : 'From this debrief')
      : (sec ? `Paused at · ${sec}` : (item ? debriefTitle(item, state.views.debrief?.data?.today) : 'Current briefing'));

    frag.append(el('div', { class: 'join-meta' }, [
      el('span', { class: 'meta join-meta__ctx', dataset: { joinContext: '' }, text: ctxText }),
      el('button', {
        class: `join-speak ${j.speak ? 'is-on' : ''}`, type: 'button',
        'aria-pressed': String(!!j.speak), dataset: { joinSpeak: String(!!j.speak) },
        text: j.speak ? `Voice: ${joinVoiceRead()}` : 'Voice: Off',
        on: { click: () => { j.speak = !j.speak; if (!j.speak) joinStopVoice(); renderSheet(); } },
      }),
    ]));

    if (ask) {
      const settled = askAnswer(ask);
      const cardKids = [
        el('p', { class: 'join-ask-card__prompt', text: ask.prompt }),
        ask.quote && !askSameText(ask.prompt, ask.quote)
          ? el('p', { class: 'join-ask-card__quote', text: `“${ask.quote}”` })
          : null,
      ];
      if (settled) {
        cardKids.push(el('span', { class: 'meta join-ask-card__status', text: `${ASK_STATE_WORDS[settled.state]}${settled.note ? ` · ${settled.note}` : ''}` }));
      } else if (j.quickWrongOpen) {
        const area = el('textarea', {
          class: 'debrief-ask__field join-wrong-box__field', rows: 3, maxlength: String(ASK_NOTE_MAX),
          placeholder: 'What was wrong or needs nuance? (optional)',
          'aria-label': `What was wrong about: ${ask.prompt}`,
          dataset: { askNote: ask.id },
          disabled: j.quickWrongBusy,
          on: { input: () => { j.quickWrongDraft = area.value; countEl.textContent = `${area.value.length} / ${ASK_NOTE_MAX}`; } },
        });
        area.value = j.quickWrongDraft || '';
        const countEl = el('span', { class: 'meta debrief-ask__count', text: `${area.value.length} / ${ASK_NOTE_MAX}` });
        cardKids.push(el('div', { class: 'join-wrong-box', dataset: { joinWrongBox: ask.id } }, [
          area,
          el('div', { class: 'debrief-ask__noterow' }, [
            countEl,
            el('button', {
              class: 'btn btn--ghost', type: 'button', text: 'Cancel',
              dataset: { askNoteCancel: ask.id }, disabled: j.quickWrongBusy,
              on: { click: () => { j.quickWrongOpen = false; j.quickWrongDraft = ''; j.quickWrongError = null; renderSheet(); } },
            }),
            el('button', {
              class: 'btn debrief-ask__save', type: 'button', text: j.quickWrongBusy ? 'Saving…' : 'Mark wrong',
              dataset: { askNoteSave: ask.id }, disabled: j.quickWrongBusy,
              on: { click: () => saveJoinQuickWrong(ask, area.value) },
            }),
          ]),
          j.quickWrongError
            ? el('p', { class: 'state state--note', role: 'alert', text: j.quickWrongError })
            : null,
        ]));
      } else {
        const starterRow = [];
        if (!j.turns.length) {
          starterRow.push(
            el('button', {
              class: 'join-starter', type: 'button', disabled: j.busy,
              dataset: { joinStarter: 'provenance' },
              text: 'Where did this come from?',
              on: { click: () => joinSubmit({ question: 'Where did this come from? Check my mail, messages, calendar, and ledger.' }) },
            }),
            el('button', {
              class: 'join-starter', type: 'button', disabled: j.busy,
              dataset: { joinStarter: 'explain' },
              text: 'Explain more',
              on: { click: () => joinSubmit({ question: 'Give me more context on this item and why it came up.' }) },
            }),
          );
        }
        starterRow.push(el('button', {
          class: 'join-starter join-starter--subtle', type: 'button', disabled: j.busy,
          dataset: { joinWrongOpen: ask.id },
          text: 'Mark wrong / clarify…',
          on: { click: () => { j.quickWrongOpen = true; j.quickWrongError = null; renderSheet(); document.querySelector(`[data-ask-note="${ask.id}"]`)?.focus(); } },
        }));
        cardKids.push(el('div', { class: 'join-starters', role: 'group', 'aria-label': 'Quick options' }, starterRow));
      }
      frag.append(el('div', { class: 'join-ask-card', dataset: { joinAskCard: ask.id } }, cardKids));
    }

    const thread = el('div', { class: 'join-thread', dataset: { joinThread: '' }, 'aria-live': 'polite' });
    if (!j.turns.length) {
      thread.append(el('p', {
        class: 'sub join-empty',
        text: ask
          ? 'Ask where this came from, share nuance, or tell Join how to mark it. Everything stays local.'
          : 'Tap the mic to speak, or ask below. Answers stay local and grounded in this debrief, your calendar, and open items.',
      }));
    } else {
      for (const turn of j.turns) {
        thread.append(el('div', { class: 'join-msg join-msg--user', dataset: { joinTurn: 'user' } }, [
          el('p', { class: 'join-msg__text', text: turn.question }),
        ]));
        thread.append(el('div', { class: 'join-msg join-msg--assistant', dataset: { joinTurn: 'assistant' } }, [
          el('p', { class: 'join-msg__text', text: turn.answer }),
          turn.proposedAction
            ? el('button', {
                class: 'join-msg__action', type: 'button',
                disabled: turn.actionState === 'busy' || turn.actionState === 'done',
                dataset: {
                  joinAction: turn.proposedAction.type,
                  joinActionDone: String(turn.actionState === 'done'),
                },
                text: turn.actionState === 'done'
                  ? `✓ Confirmed · ${turn.proposedAction.label}`
                  : (turn.actionState === 'busy' ? 'Saving…' : turn.proposedAction.label),
                on: { click: () => confirmJoinAction(turn) },
              })
            : null,
          turn.actionError
            ? el('span', { class: 'state state--note join-msg__note', role: 'alert', text: turn.actionError })
            : null,
          turn.audioB64
            ? el('button', {
                class: 'btn btn--ghost join-msg__replay', type: 'button', dataset: { joinReplay: '' },
                text: 'Replay reply',
                on: { click: () => joinPlayAudio(turn.audioB64, turn.audioMime) },
              })
            : null,
          turn.ttsStatus === 'loading'
            ? el('span', { class: 'meta join-msg__note', role: 'status', dataset: { joinTtsLoading: '' }, text: 'Generating voice…' })
            : null,
          turn.ttsStatus === 'unavailable'
            ? el('span', { class: 'meta join-msg__note', text: 'Voice synthesis unavailable — text reply shown.' })
            : null,
        ]));
      }
    }
    if (j.busy) {
      thread.append(el('p', { class: 'meta join-busy', role: 'status', text: 'Thinking locally…' }));
    }
    if (j.error) {
      thread.append(el('p', { class: 'state state--note join-error', role: 'alert', dataset: { joinError: '' }, text: j.error }));
    }
    frag.append(thread);

    frag.append(el('button', {
      class: `join-mic ${j.recording ? 'is-rec' : ''}`, type: 'button',
      disabled: j.busy, dataset: { joinMic: '' },
      'aria-pressed': String(!!j.recording),
      on: { click: () => joinToggleMic() },
    }, [
      icon(MIC_GLYPH, 20),
      el('span', {
        dataset: { joinMicLabel: '' },
        text: j.recording ? `Listening (${j.recSec}s) · Tap to send` : 'Tap to speak',
      }),
    ]));

    const input = el('input', {
      class: 'join-input', type: 'text', placeholder: 'Or ask about this debrief…',
      maxlength: '1000', disabled: j.busy || j.recording, dataset: { joinInput: '' },
      'aria-label': 'Ask a follow-up question about this debrief',
      on: {
        input: () => { j.draft = input.value; },
        keydown: (ev) => {
          if (ev.key === 'Enter' && !ev.shiftKey) {
            ev.preventDefault();
            joinSubmit({ question: input.value });
          }
        },
      },
    });
    input.value = j.draft || '';
    frag.append(el('div', { class: 'join-composer' }, [
      input,
      el('button', {
        class: 'btn join-send', type: 'button', text: 'Ask',
        disabled: j.busy || j.recording, dataset: { joinSend: '' },
        on: { click: () => joinSubmit({ question: input.value }) },
      }),
    ]));

    frag.append(el('div', { class: 'join-foot' }, [
      j.wasPlaying && item
        ? el('button', {
            class: 'btn btn--ghost join-resume', type: 'button', dataset: { joinResume: '' },
            text: 'Resume debrief',
            on: { click: () => { closeSheet(); audioToggle(item); } },
          })
        : el('button', {
            class: 'btn btn--ghost join-resume', type: 'button', dataset: { joinPrep: '' },
            text: 'Prep someone',
            on: { click: () => openPrepSheet() },
          }),
      el('button', {
        class: 'btn btn--close join-done', type: 'button', text: 'Done',
        on: { click: closeSheet },
      }),
    ]));
  }

  /* ---------------------------------------------------------------------------
     5c. In-app Feedback -> Local Zero-PII Kaneo Backlog (W-99)
     ------------------------------------------------------------------------ */
  const fbRec = { recorder: null, stream: null, chunks: [], timer: null, mime: 'audio/webm' };

  function feedbackStopRec(sendAfter) {
    clearTimeout(fbRec.timer);
    fbRec.timer = null;
    const rec = fbRec.recorder;
    const stream = fbRec.stream;
    fbRec.recorder = null;
    fbRec.stream = null;
    state.feedback.recording = false;
    state.feedback.recSec = 0;
    if (rec && rec.state !== 'inactive') {
      if (!sendAfter) rec.onstop = null;
      try { rec.stop(); } catch { /* ignore */ }
    }
    if (stream) {
      for (const t of stream.getTracks()) { try { t.stop(); } catch { /* ignore */ } }
    }
  }

  async function feedbackLoadRecent() {
    const f = state.feedback;
    f.recentLoading = true;
    try {
      const res = await apiGet('/feedback/list?limit=10');
      f.recent = Array.isArray(res?.results) ? res.results : [];
    } catch {
      /* non-fatal */
    } finally {
      f.recentLoading = false;
      if (state.feedback.open) renderSheet();
    }
  }

  function openFeedbackSheet() {
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();
    const ctx = {
      screen: telemetryCurrentSurface().screen,
      sheet: null,
      pillar: state.pillar || null,
      display_mode: telemetryDisplayMode(),
      form_factor: telemetryFormFactor(),
    };
    state.feedback = {
      ...state.feedback,
      open: true,
      context: ctx,
      error: null,
      submitted: null,
    };
    openSheet();
    feedbackLoadRecent();
  }

  async function feedbackDraft({ audioB64 = null, audioMime = null, refine = false } = {}) {
    const f = state.feedback;
    if (f.busy || f.submitting) return;
    const trimmed = String(f.text || '').trim();
    if (!trimmed && !audioB64) {
      f.error = 'Type or speak a quick note first.';
      renderSheet();
      return;
    }
    f.busy = true;
    f.error = null;
    f.submitted = null;
    renderSheet();
    try {
      const clarifications = [];
      if (refine && Array.isArray(f.followUps)) {
        for (const q of f.followUps) {
          const ans = String(f.answers[q] || '').trim();
          if (ans) clarifications.push({ question: q, answer: ans });
        }
      }
      const res = await apiPost('/feedback/draft', {
        text: trimmed || null,
        audio_b64: audioB64 || null,
        audio_mime: audioMime || null,
        category: f.category || 'auto',
        context: f.context || null,
        clarifications,
      });
      exposeForTests('feedback_draft', res);
      const out = Array.isArray(res?.results) ? res.results[0] : null;
      if (!out || !out.draft) throw new HttpError(0, 'no draft returned', null);
      if (!trimmed && out.transcript) f.text = out.transcript;
      f.draft = { ...out.draft };
      f.followUps = Array.isArray(out.follow_up_questions) ? out.follow_up_questions : [];
      f.answers = {};
      f.piiRedacted = !!out.pii_redacted;
      f.clientKey = `fb_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
      telemetryAction('feedback_draft', null);
    } catch (err) {
      f.error = err?.message || 'Could not draft feedback right now.';
    } finally {
      f.busy = false;
      if (state.feedback.open) {
        renderSheet();
        const sb = document.querySelector('#sheet-body');
        if (sb) sb.scrollTop = 0;
      }
    }
  }

  async function feedbackSubmit() {
    const f = state.feedback;
    if (!f.draft || f.submitting || f.busy) return;
    f.submitting = true;
    f.error = null;
    renderSheet();
    try {
      const d = f.draft;
      const res = await apiPost('/feedback/submit', {
        title: String(d.title || '').trim(),
        category: d.category || 'idea',
        priority: d.priority || 'medium',
        for_you: String(d.for_you || '').trim(),
        why: String(d.why || '').trim(),
        next_step: String(d.next_step || '').trim(),
        labels: Array.isArray(d.labels) ? d.labels : [],
        context: f.context || null,
        client_key: f.clientKey || null,
      });
      exposeForTests('feedback_submit', res);
      const out = Array.isArray(res?.results) ? res.results[0] : null;
      if (!out) throw new HttpError(0, 'no confirmation returned', null);
      f.submitted = out;
      f.draft = null;
      f.followUps = [];
      f.answers = {};
      f.text = '';
      f.clientKey = null;
      f.recent = [out, ...f.recent.filter(r => r.feedback_id !== out.feedback_id)].slice(0, 10);
      telemetryAction('feedback_submit', null);
      showToast(out.kaneo_ticket ? `Queued · ${out.kaneo_ticket}` : 'Feedback saved locally');
    } catch (err) {
      f.error = err?.message || 'Could not queue feedback right now.';
    } finally {
      f.submitting = false;
      if (state.feedback.open) {
        renderSheet();
        const sb = document.querySelector('#sheet-body');
        if (sb) sb.scrollTop = 0;
      }
    }
  }

  async function feedbackToggleMic() {
    const f = state.feedback;
    if (f.busy || f.submitting) return;
    if (f.recording) {
      feedbackStopRec(true);
      renderSheet();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === 'undefined') {
      f.error = 'Microphone recording is not available in this browser — type your note below.';
      renderSheet();
      return;
    }
    f.error = null;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
      const chosen = candidates.find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) || '';
      const rec = chosen ? new MediaRecorder(stream, { mimeType: chosen }) : new MediaRecorder(stream);
      fbRec.stream = stream;
      fbRec.recorder = rec;
      fbRec.chunks = [];
      fbRec.mime = chosen || rec.mimeType || 'audio/webm';
      rec.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) fbRec.chunks.push(ev.data); };
      rec.onstop = () => {
        const chunks = fbRec.chunks.slice();
        fbRec.chunks = [];
        if (!chunks.length) return;
        const blob = new Blob(chunks, { type: fbRec.mime });
        const reader = new FileReader();
        reader.onloadend = () => {
          const raw = String(reader.result || '');
          const idx = raw.indexOf(',');
          const b64 = idx >= 0 ? raw.slice(idx + 1) : '';
          if (b64) feedbackDraft({ audioB64: b64, audioMime: fbRec.mime.split(';')[0] });
        };
        reader.readAsDataURL(blob);
      };
      rec.start();
      f.recording = true;
      f.recSec = 0;
      const tick = () => {
        if (!state.feedback.recording) return;
        state.feedback.recSec += 1;
        const lbl = document.querySelector('[data-fb-mic-label]');
        if (lbl) lbl.textContent = `Listening (${state.feedback.recSec}s) · Tap to draft`;
        if (state.feedback.recSec >= 60) { feedbackStopRec(true); return; }
        fbRec.timer = setTimeout(tick, 1000);
      };
      fbRec.timer = setTimeout(tick, 1000);
      renderSheet();
    } catch {
      f.error = 'Microphone access was denied — type your note below.';
      renderSheet();
    }
  }

  function renderFeedbackSheet(frag) {
    const f = state.feedback;
    const ctxBits = [f.context?.screen, f.context?.pillar ? pillarInfo(f.context.pillar).short : null].filter(Boolean);
    frag.append(el('p', {
      class: 'fb-ctx',
      dataset: { fbContext: '' },
      text: `Stays local until you approve · personal details stripped automatically${ctxBits.length ? ` · from ${ctxBits.join(' · ')}` : ''}`,
    }));

    if (f.submitted) {
      const s = f.submitted;
      frag.append(el('div', { class: 'fb-draft', dataset: { fbSubmitted: s.feedback_id } }, [
        el('div', { class: 'fb-draft__labels' }, [
          el('span', {
            class: `fb-chip ${s.kaneo_ticket ? 'fb-chip--queued' : ''}`,
            text: s.kaneo_ticket ? `Queued · ${s.kaneo_ticket}` : 'Saved locally',
          }),
        ]),
        el('p', { class: 'fb-recent__title', text: s.title }),
        s.error ? el('p', { class: 'state state--note', text: s.error }) : null,
      ]));
    }

    if (!f.draft) {
      frag.append(el('div', { class: 'fb-cats segmented segmented--compact', role: 'group', 'aria-label': 'Feedback type' },
        [
          { id: 'auto', label: 'Auto' },
          { id: 'bug', label: 'Bug' },
          { id: 'idea', label: 'Idea' },
          { id: 'ux', label: 'UX' },
        ].map(c => el('button', {
          class: `seg ${f.category === c.id ? 'is-on' : ''}`, type: 'button',
          'aria-pressed': String(f.category === c.id),
          dataset: { fbCat: c.id },
          text: c.label,
          on: { click: () => { f.category = c.id; renderSheet(); } },
        }))));

      frag.append(el('button', {
        class: `join-mic ${f.recording ? 'is-rec' : ''}`, type: 'button',
        disabled: f.busy || f.submitting, dataset: { fbMic: '' },
        'aria-pressed': String(!!f.recording),
        on: { click: () => feedbackToggleMic() },
      }, [
        icon(MIC_GLYPH, 20),
        el('span', {
          dataset: { fbMicLabel: '' },
          text: f.recording ? `Listening (${f.recSec}s) · Tap to draft` : 'Tap to speak feedback',
        }),
      ]));

      const area = el('textarea', {
        class: 'fb-textarea', rows: 3, maxlength: '1500',
        placeholder: 'Describe a bug, rough edge, or idea for LifeOS…',
        'aria-label': 'Feedback for the LifeOS backlog',
        dataset: { fbInput: '' },
        disabled: f.busy || f.recording,
        on: { input: () => { f.text = area.value; } },
      });
      area.value = f.text || '';
      frag.append(area);

      frag.append(el('div', { class: 'fb-actions' }, [
        el('button', {
          class: 'btn join-send', type: 'button',
          disabled: f.busy || f.recording, dataset: { fbDraftBtn: '' },
          text: f.busy ? 'Drafting locally…' : 'Draft backlog card',
          on: { click: () => feedbackDraft() },
        }),
      ]));
    } else {
      const d = f.draft;
      const titleInput = el('input', {
        class: 'fb-draft__input', type: 'text', maxlength: '120',
        'aria-label': 'Backlog card title', dataset: { fbDraftTitle: '' },
        disabled: f.submitting || f.busy,
        on: { input: () => { d.title = titleInput.value; } },
      });
      titleInput.value = d.title || '';

      const forYouInput = el('input', {
        class: 'fb-draft__input', type: 'text', maxlength: '400',
        'aria-label': 'For you summary', dataset: { fbDraftForYou: '' },
        disabled: f.submitting || f.busy,
        on: { input: () => { d.for_you = forYouInput.value; } },
      });
      forYouInput.value = d.for_you || '';

      const draftKids = [
        el('div', { class: 'fb-draft__labels' }, [
          ...(d.labels || []).map(lb => el('span', { class: 'fb-chip', text: lb })),
          el('span', { class: 'meta', text: `priority: ${d.priority}` }),
        ]),
        f.piiRedacted ? el('p', { class: 'meta', dataset: { fbPiiNote: '' }, text: 'Personal details were stripped automatically before preview.' }) : null,
        el('label', { class: 'fb-draft__field' }, [el('span', { class: 'fb-draft__label', text: 'Title' }), titleInput]),
        el('label', { class: 'fb-draft__field' }, [el('span', { class: 'fb-draft__label', text: 'For you' }), forYouInput]),
        el('p', { class: 'meta', text: `Next step: ${d.next_step || ''}` }),
      ];

      if (f.followUps.length) {
        const fuKids = [
          el('span', { class: 'fb-draft__label', text: 'Optional quick detail (or queue as-is below)' }),
          ...f.followUps.map((q, idx) => {
            const inp = el('input', {
              class: 'fb-draft__input', type: 'text', maxlength: '600',
              placeholder: 'Optional answer…', dataset: { fbFollowupInput: String(idx) },
              disabled: f.busy || f.submitting,
              on: { input: () => { f.answers[q] = inp.value; } },
            });
            inp.value = f.answers[q] || '';
            return el('label', { class: 'fb-draft__field' }, [
              el('span', { class: 'meta', text: q }),
              inp,
            ]);
          }),
          el('button', {
            class: 'btn btn--ghost', type: 'button',
            disabled: f.busy || f.submitting, dataset: { fbRefineBtn: '' },
            text: f.busy ? 'Updating draft…' : 'Update draft with answers',
            on: { click: () => feedbackDraft({ refine: true }) },
          }),
        ];
        draftKids.push(el('div', { class: 'fb-followups', dataset: { fbFollowups: '' } }, fuKids));
      }

      frag.append(el('div', { class: 'fb-draft', dataset: { fbDraftCard: '' } }, draftKids));

      frag.append(el('div', { class: 'fb-actions' }, [
        el('button', {
          class: 'btn btn--ghost', type: 'button',
          disabled: f.busy || f.submitting, dataset: { fbStartOver: '' },
          text: 'Edit note',
          on: { click: () => { f.draft = null; f.followUps = []; f.error = null; renderSheet(); } },
        }),
        el('button', {
          class: 'btn join-send', type: 'button',
          disabled: f.busy || f.submitting, dataset: { fbSubmitBtn: '' },
          text: f.submitting ? 'Queuing…' : (f.followUps.length ? 'Queue anyway' : 'Add to backlog'),
          on: { click: () => feedbackSubmit() },
        }),
      ]));
    }

    if (f.error) {
      frag.append(el('p', { class: 'state state--note', role: 'alert', dataset: { fbError: '' }, text: f.error }));
    }

    if (f.recent.length) {
      frag.append(el('div', { class: 'fb-recent', dataset: { fbRecent: '' } }, [
        el('h3', { class: 'sheet__h t4', text: 'Recent backlog feedback' }),
        ...f.recent.slice(0, 5).map(r => el('div', { class: 'fb-recent__item', dataset: { fbRecentItem: r.feedback_id } }, [
          el('p', { class: 'fb-recent__title', text: r.title }),
          el('div', { class: 'fb-draft__labels' }, [
            el('span', {
              class: `fb-chip ${r.kaneo_ticket ? 'fb-chip--queued' : ''}`,
              text: r.kaneo_ticket ? `Queued · ${r.kaneo_ticket}` : 'Saved locally',
            }),
            ...(r.labels || []).slice(0, 2).map(lb => el('span', { class: 'meta', text: lb })),
          ]),
        ])),
      ]));
    }

    frag.append(el('div', { class: 'join-foot' }, [
      el('button', { class: 'btn btn--close join-done', type: 'button', text: 'Close', on: { click: closeSheet } }),
    ]));
  }

  /* --- W-84 / W-86: Server-backed Relationship & Event Prep (text + audio) --- */
  const PREP_RECENT_KEY = 'lifeos.prep.recent';
  const PREP_SEEN_KEY = 'lifeos.prep.seen';
  const prepVoice = { el: null, url: null, revoke: false };
  const prepRec = { stream: null, recorder: null, chunks: [], mime: 'audio/webm', timer: null };
  let prepTickTimer = null;
  let prepPollTimer = null;

  function prepSeenRead() {
    try {
      const raw = window.localStorage.getItem(PREP_SEEN_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return new Set(Array.isArray(arr) ? arr.map(String) : []);
    } catch { return new Set(); }
  }

  function prepSeenMark(jobId) {
    if (!jobId) return;
    try {
      const s = prepSeenRead();
      s.add(String(jobId));
      const trimmed = [...s].slice(-40);
      window.localStorage.setItem(PREP_SEEN_KEY, JSON.stringify(trimmed));
    } catch { /* ignore */ }
  }

  function prepRecentRead() {
    try {
      const raw = window.localStorage.getItem(PREP_RECENT_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter(x => x && typeof x === 'object' && Array.isArray(x.sections)) : [];
    } catch { return []; }
  }

  function prepRecentSave(item) {
    if (!item || !Array.isArray(item.sections)) return;
    try {
      const copy = { ...item, audio_b64: null, audio_mime: null, saved_at_utc: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z') };
      const prev = prepRecentRead().filter(x => (x.job_id ? x.job_id !== copy.job_id : (x.target || '').toLowerCase() !== (copy.target || '').toLowerCase()));
      const next = [copy, ...prev].slice(0, 5);
      window.localStorage.setItem(PREP_RECENT_KEY, JSON.stringify(next));
    } catch { /* ignore storage quota/privacy mode */ }
  }

  function prepPhaseText(sec, depth, serverPhase = null) {
    if (serverPhase === 'gathering') return 'Gathering texts, email, calendar & memories…';
    if (serverPhase === 'writing') return 'Writing your relationship brief locally…';
    if (serverPhase === 'voicing') {
      return depth === 'deep'
        ? 'Voicing your deep-dive brief locally (~30–60s)…'
        : 'Synthesizing local audio…';
    }
    if (sec < 3) return 'Gathering texts, email, calendar & memories…';
    if (sec < 10) return 'Writing your relationship brief locally…';
    return depth === 'deep'
      ? 'Voicing your deep-dive brief locally (can take ~30–60s)…'
      : 'Synthesizing local audio…';
  }

  function prepStartTicker() {
    if (prepTickTimer) { clearTimeout(prepTickTimer); prepTickTimer = null; }
    const step = () => {
      const p = state.prep;
      if (!p.busy) {
        prepTickTimer = null;
        return;
      }
      p.elapsedSec = Math.max(0, Math.floor((Date.now() - p.startedAt) / 1000));
      const elTime = document.querySelector('[data-prep-elapsed]');
      const elPhase = document.querySelector('[data-prep-phase]');
      if (elTime) elTime.textContent = `${p.elapsedSec}s`;
      if (elPhase) elPhase.textContent = prepPhaseText(p.elapsedSec, p.depth, p.phase);
      syncPrepDock();
      prepTickTimer = setTimeout(step, 1000);
    };
    prepTickTimer = setTimeout(step, 1000);
  }

  function prepStopTicker() {
    if (prepTickTimer) {
      clearTimeout(prepTickTimer);
      prepTickTimer = null;
    }
  }

  function prepSchedulePoll(ms = 1800) {
    if (prepPollTimer) { clearTimeout(prepPollTimer); prepPollTimer = null; }
    prepPollTimer = setTimeout(() => {
      prepPollTimer = null;
      prepSyncList({ quiet: true });
    }, ms);
  }

  async function prepOpenJob(jobId, { autoPlay = false } = {}) {
    if (!jobId) return;
    prepSeenMark(jobId);
    if (state.prep.unreadJob && state.prep.unreadJob.job_id === jobId) {
      state.prep.unreadJob = null;
      state.prep.unread = false;
    }
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.prep.open = true;
    state.prep.error = null;
    syncPrepDock();
    openSheet();
    try {
      const res = await apiGet(`/prep/${encodeURIComponent(jobId)}`);
      const item = Array.isArray(res?.results) ? res.results[0] : null;
      if (!item) throw new HttpError(404, 'prep brief not found', null);
      if (item.status === 'running') {
        state.prep.busy = true;
        state.prep.activeJobId = item.job_id;
        state.prep.pendingLabel = item.target || 'your brief';
        state.prep.phase = item.phase || 'gathering';
        const stMs = Date.parse(item.started_at_utc || '');
        state.prep.startedAt = Number.isFinite(stMs) ? stMs : Date.now();
        state.prep.elapsedSec = Math.max(0, Math.floor((Date.now() - state.prep.startedAt) / 1000));
        prepStartTicker();
        prepSchedulePoll(1500);
      } else if (item.status === 'failed') {
        state.prep.busy = false;
        state.prep.error = item.error || 'That prep brief failed — try running it again.';
        state.prep.showForm = true;
      } else {
        state.prep.busy = false;
        state.prep.result = item;
        state.prep.query = item.target || '';
        state.prep.showForm = false;
        prepRecentSave(item);
        if (autoPlay && (item.audio_url || item.audio_b64) && state.prep.speak !== false) {
          prepLoadAudio(item, true);
        }
      }
    } catch (err) {
      state.prep.error = err?.message || 'Could not load that prep brief.';
    }
    syncPrepDock();
    if (state.settingsOpen) {
      renderSheet();
      const sb = $('#sheet-body');
      if (sb) sb.scrollTop = 0;
    }
  }

  async function prepSyncList({ quiet = true } = {}) {
    try {
      const data = await apiGet('/prep/list?limit=20');
      const jobs = Array.isArray(data?.results) ? data.results : [];
      state.prep.jobs = jobs;
      state.views['prep'] = { data, error: null, loading: false, ts: Date.now() };

      const running = jobs.find(j => j && j.status === 'running') || null;
      const seen = prepSeenRead();
      const activeId = state.prep.activeJobId;

      if (running) {
        state.prep.busy = true;
        state.prep.activeJobId = running.job_id;
        state.prep.pendingLabel = running.target || state.prep.pendingLabel || 'your brief';
        state.prep.phase = running.phase || 'gathering';
        const stMs = Date.parse(running.started_at_utc || '');
        if (Number.isFinite(stMs)) {
          state.prep.startedAt = stMs;
          state.prep.elapsedSec = Math.max(0, Math.floor((Date.now() - stMs) / 1000));
        }
        prepStartTicker();
        prepSchedulePoll(1500);
      } else {
        // If we were watching a specific job (or any fresh unseen ready job completed while we were away)
        const tracked = activeId ? jobs.find(j => j && j.job_id === activeId) : null;
        if (tracked && tracked.status === 'ready') {
          state.prep.busy = false;
          state.prep.activeJobId = null;
          prepStopTicker();
          if (state.prep.open) {
            await prepOpenJob(tracked.job_id, { autoPlay: true });
          } else {
            state.prep.unreadJob = tracked;
            state.prep.unread = true;
          }
        } else if (tracked && tracked.status === 'failed') {
          state.prep.busy = false;
          state.prep.activeJobId = null;
          state.prep.error = tracked.error || 'Prep failed on the server.';
          state.prep.showForm = true;
          prepStopTicker();
          if (!state.prep.open) showToast(`Prep failed: ${state.prep.error}`);
        } else {
          // Survives phone calls / reloads: surface the newest unseen 'ready' brief from the server!
          const unseenReady = jobs.find(j => j && j.status === 'ready' && !seen.has(j.job_id));
          if (unseenReady && !state.prep.open) {
            state.prep.unreadJob = unseenReady;
            state.prep.unread = true;
          }
          if (state.prep.busy && !activeId) {
            state.prep.busy = false;
            prepStopTicker();
          }
        }
      }

      syncPrepDock();
      if (state.tab === 'records' && state.recordsTab === 'prep') paint('records');
      if (state.settingsOpen && state.prep.open) renderSheet();
    } catch {
      if (!quiet && state.tab === 'records' && state.recordsTab === 'prep') paint('records');
    }
  }

  function syncPrepDock() {
    const bar = $('#prep-dock');
    if (!bar) return;
    const p = state.prep;
    const readyJob = p.unreadJob || (p.unread && p.result ? p.result : null);
    const showBusy = p.busy && !p.open;
    const showReady = !p.busy && !!readyJob && !p.open;
    if (!showBusy && !showReady) {
      bar.hidden = true;
      bar.replaceChildren();
      return;
    }
    const target = showBusy
      ? (p.pendingLabel || p.query || p.eventTitle || 'your brief')
      : (readyJob?.target || 'Prep brief');
    bar.hidden = false;
    if (showBusy) {
      bar.replaceChildren(
        el('button', {
          class: 'mini-player__go', type: 'button', dataset: { prepDockOpen: '' },
          on: { click: () => openPrepSheet() },
        }, [
          el('span', { class: 'prep-pulse', 'aria-hidden': 'true' }),
          el('span', { class: 'mini-player__meta' }, [
            el('span', { class: 'mini-player__title', text: `Prepping ${target}…` }),
            el('span', { class: 'mini-player__sub', text: `${prepPhaseText(p.elapsedSec, p.depth, p.phase)} · ${p.elapsedSec}s` }),
          ]),
        ]),
        el('button', {
          class: 'mini-player__btn mini-player__join', type: 'button', dataset: { prepDockView: '' },
          text: 'View',
          on: { click: () => openPrepSheet() },
        }),
      );
    } else {
      const openReady = () => {
        if (readyJob && readyJob.job_id && !Array.isArray(readyJob.sections)) {
          prepOpenJob(readyJob.job_id, { autoPlay: false });
        } else {
          if (readyJob?.job_id) prepSeenMark(readyJob.job_id);
          p.unreadJob = null;
          p.unread = false;
          openPrepSheet();
        }
      };
      bar.replaceChildren(
        el('button', {
          class: 'mini-player__go', type: 'button', dataset: { prepDockOpen: '' },
          on: { click: openReady },
        }, [
          el('span', { class: 'mini-player__meta' }, [
            el('span', { class: 'mini-player__title', text: `Prep ready · ${target}` }),
            el('span', { class: 'mini-player__sub', text: 'Tap to read & listen' }),
          ]),
        ]),
        el('button', {
          class: 'mini-player__btn mini-player__join', type: 'button', dataset: { prepDockReadyOpen: '' },
          text: 'Open',
          on: { click: openReady },
        }),
        el('button', {
          class: 'mini-player__close', type: 'button', dataset: { prepDockDismiss: '' },
          'aria-label': 'Dismiss prep banner', text: '×',
          on: {
            click: () => {
              if (readyJob?.job_id) prepSeenMark(readyJob.job_id);
              p.unreadJob = null;
              p.unread = false;
              syncPrepDock();
            },
          },
        }),
      );
    }
  }

  function prepStopVoice() {
    if (telemetry.audio.source === 'prep') telemetryAudioFlush({ keepPlaying: false });
    if (prepVoice.el) {
      try { prepVoice.el.pause(); prepVoice.el.removeAttribute('src'); prepVoice.el.load(); } catch { /* ignore */ }
      prepVoice.el = null;
    }
    if (prepVoice.url && prepVoice.revoke) {
      try { URL.revokeObjectURL(prepVoice.url); } catch { /* ignore */ }
    }
    prepVoice.url = null;
    prepVoice.revoke = false;
    state.prep.playing = false;
    state.prep.currentTime = 0;
    state.prep.duration = 0;
  }

  function prepStopRec(send = false) {
    if (prepRec.timer) { clearTimeout(prepRec.timer); prepRec.timer = null; }
    state.prep.recording = false;
    const rec = prepRec.recorder;
    const stream = prepRec.stream;
    prepRec.recorder = null;
    prepRec.stream = null;
    if (rec && rec.state !== 'inactive') {
      if (!send) rec.onstop = null;
      try { rec.stop(); } catch { /* ignore */ }
    }
    if (stream) {
      for (const tr of stream.getTracks()) { try { tr.stop(); } catch { /* ignore */ } }
    }
  }

  function prepStopAll() {
    prepStopRec(false);
    prepStopVoice();
  }

  function prepLoadAudio(item, autoPlay = true) {
    prepStopVoice();
    if (!item) return;
    try {
      let srcUrl = null;
      let shouldRevoke = false;
      if (item.audio_b64) {
        const bin = window.atob(item.audio_b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        const blob = new Blob([bytes], { type: item.audio_mime || 'audio/wav' });
        srcUrl = URL.createObjectURL(blob);
        shouldRevoke = true;
      } else if (item.audio_url) {
        srcUrl = API_BASE + item.audio_url;
      }
      if (!srcUrl) return;
      const a = new Audio(srcUrl);
      a.playbackRate = audioPlayer.rate || audioRateRead();
      prepVoice.el = a;
      prepVoice.url = srcUrl;
      prepVoice.revoke = shouldRevoke;
      const syncUi = () => {
        state.prep.currentTime = Number.isFinite(a.currentTime) ? a.currentTime : 0;
        state.prep.duration = Number.isFinite(a.duration) ? a.duration : 0;
        state.prep.playing = !a.paused && !a.ended;
        const bar = document.querySelector('[data-prep-seek]');
        const tEl = document.querySelector('[data-prep-time]');
        const btn = document.querySelector('[data-prep-play]');
        if (bar && state.prep.duration > 0) {
          bar.max = String(state.prep.duration);
          bar.value = String(state.prep.currentTime);
        }
        if (tEl) tEl.textContent = `${audioClock(state.prep.currentTime)} / ${audioClock(state.prep.duration)}`;
        if (btn) btn.textContent = state.prep.playing ? 'Pause' : 'Play brief';
      };
      a.addEventListener('loadedmetadata', syncUi);
      a.addEventListener('timeupdate', syncUi);
      a.addEventListener('play', syncUi);
      a.addEventListener('playing', () => {
        const ref = item.job_id ? `prep:${item.job_id}` : 'prep:inline';
        telemetryAudioStart('prep', ref, a);
      });
      a.addEventListener('pause', () => {
        if (telemetry.audio.source === 'prep') telemetryAudioFlush({ keepPlaying: false });
        syncUi();
      });
      a.addEventListener('ended', () => {
        if (telemetry.audio.source === 'prep') telemetryAudioFlush({ keepPlaying: false });
        state.prep.playing = false;
        syncUi();
      });
      if (autoPlay) {
        const p = a.play();
        if (p && typeof p.catch === 'function') p.catch(() => { state.prep.playing = false; syncUi(); });
      }
    } catch { /* ignore */ }
  }

  function prepTogglePlay() {
    const res = state.prep.result;
    if (!res || (!res.audio_b64 && !res.audio_url)) return;
    if (!prepVoice.el) {
      prepLoadAudio(res, true);
      return;
    }
    if (prepVoice.el.paused || prepVoice.el.ended) {
      if (prepVoice.el.ended) prepVoice.el.currentTime = 0;
      const p = prepVoice.el.play();
      if (p && typeof p.catch === 'function') p.catch(() => {});
    } else {
      prepVoice.el.pause();
    }
  }

  function prepSkip(deltaSec) {
    const a = prepVoice.el;
    if (!a || !Number.isFinite(a.duration) || a.duration <= 0) return;
    a.currentTime = Math.max(0, Math.min(a.duration, a.currentTime + deltaSec));
  }

  function openPrepSheet({ query = '', eventId = null, eventTitle = null, autoRun = false } = {}) {
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();

    const isReopeningInFlight = state.prep.busy && !autoRun && !query && eventId === null;
    if (isReopeningInFlight) {
      state.prep.open = true;
      state.prep.unread = false;
      syncPrepDock();
      openSheet();
      return;
    }

    const keepResult = !query && eventId === null && !autoRun && !!state.prep.result;
    if (!keepResult) prepStopVoice();
    prepStopRec(false);
    Object.assign(state.prep, {
      open: true,
      unread: false,
      unreadJob: null,
      query: query || (keepResult ? state.prep.query : ''),
      eventId: eventId ?? null,
      eventTitle: eventTitle || null,
      showForm: !keepResult,
      recording: false,
      recSec: 0,
      error: null,
      result: keepResult ? state.prep.result : null,
    });
    syncPrepDock();
    openSheet();
    prepSyncList({ quiet: true });
    if (autoRun && (query || eventId !== null)) {
      prepSubmit({ query: query || null, eventId });
    }
  }

  async function prepSubmit({ query = null, eventId = null, audioB64 = null, audioMime = null } = {}) {
    if (state.prep.busy) return;
    const trimmed = query !== null ? String(query || '').trim() : String(state.prep.query || '').trim();
    const evId = eventId !== null ? eventId : state.prep.eventId;
    if (!trimmed && evId === null && !audioB64) {
      state.prep.error = 'Type a name or event (e.g. "ALICE"), or tap the mic button first.';
      renderSheet();
      return;
    }
    if (document.activeElement && typeof document.activeElement.blur === 'function') {
      document.activeElement.blur();
    }
    prepStopVoice();
    state.prep.busy = true;
    state.prep.unread = false;
    state.prep.unreadJob = null;
    state.prep.error = null;
    state.prep.phase = 'gathering';
    state.prep.startedAt = Date.now();
    state.prep.elapsedSec = 0;
    const cleanTarget = trimmed
      ? (trimmed.replace(/^\s*(?:prep\s+me\s+for|prep\s+for|brief\s+me\s+on|deep\s+dive\s+prep\s+(?:on|for)|deep\s+dive\s+(?:on|for))\s+/i, '').trim() || trimmed)
      : '';
    state.prep.pendingLabel = cleanTarget || state.prep.eventTitle || (audioB64 ? 'your voice request' : 'this event');
    if (trimmed) state.prep.query = trimmed;
    prepStartTicker();
    syncPrepDock();
    if (state.prep.open) {
      renderSheet();
      const sb = $('#sheet-body');
      if (sb) sb.scrollTop = 0;
    }
    try {
      telemetryAction(audioB64 ? 'prep_voice' : 'prep_typed', evId !== null ? `event:${evId}` : null);
      const reqBody = {
        query: trimmed || null,
        event_id: evId,
        audio_b64: audioB64 || null,
        audio_mime: audioMime || null,
        depth: state.prep.depth || 'auto',
        speak: state.prep.speak !== false,
        voice: joinVoiceRead(),
        async_job: true,
      };
      const res = await apiPost('/prep', reqBody);
      exposeForTests('prep', res);
      const out = Array.isArray(res?.results) ? res.results[0] : null;
      if (!out) throw new HttpError(0, 'no prep response came back', null);

      // Server-side background job: survives phone sleep, calls, and reloads!
      if (out.status === 'running' && out.job_id) {
        state.prep.activeJobId = out.job_id;
        state.prep.phase = out.phase || 'gathering';
        state.prep.pendingLabel = out.target || state.prep.pendingLabel;
        prepSchedulePoll(1200);
        syncPrepDock();
        if (state.settingsOpen && state.prep.open) renderSheet();
        return;
      }

      // Immediate ready response (fixture or fast inline completion)
      if (out.job_id && !Array.isArray(out.sections)) {
        state.prep.activeJobId = out.job_id;
        state.prep.busy = false;
        prepStopTicker();
        if (state.prep.open) {
          await prepOpenJob(out.job_id, { autoPlay: true });
        } else {
          state.prep.unreadJob = out;
          state.prep.unread = true;
          syncPrepDock();
        }
        prepSyncList({ quiet: true });
        return;
      }

      if (!Array.isArray(out.sections)) throw new HttpError(0, 'no prep brief came back', null);
      state.prep.busy = false;
      state.prep.activeJobId = null;
      state.prep.result = out;
      state.prep.showForm = false;
      prepStopTicker();
      if (out.job_id) prepSeenMark(out.job_id);
      prepRecentSave(out);
      if (state.prep.open) {
        state.prep.unread = false;
        if ((out.audio_url || out.audio_b64) && state.prep.speak !== false) {
          prepLoadAudio(out, true);
        }
      } else {
        state.prep.unreadJob = out;
        state.prep.unread = true;
      }
      prepSyncList({ quiet: true });
    } catch (err) {
      state.prep.busy = false;
      state.prep.activeJobId = null;
      prepStopTicker();
      state.prep.error = err?.message || 'Could not build the prep brief just now.';
      state.prep.showForm = true;
      if (!state.prep.open) showToast(`Prep failed: ${state.prep.error}`);
    } finally {
      syncPrepDock();
      if (state.settingsOpen) {
        renderSheet();
        if (state.prep.open && state.prep.result && !state.prep.busy) {
          const sb = $('#sheet-body');
          if (sb) sb.scrollTop = 0;
        }
      }
    }
  }

  async function prepToggleMic() {
    const p = state.prep;
    if (p.busy) return;
    if (p.recording) {
      prepStopRec(true);
      renderSheet();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === 'undefined') {
      p.error = 'Microphone recording is not available in this browser — type a name or event below.';
      renderSheet();
      return;
    }
    prepStopVoice();
    p.error = null;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus'];
      const chosen = candidates.find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) || '';
      const rec = chosen ? new MediaRecorder(stream, { mimeType: chosen }) : new MediaRecorder(stream);
      prepRec.stream = stream;
      prepRec.recorder = rec;
      prepRec.chunks = [];
      prepRec.mime = chosen || rec.mimeType || 'audio/webm';
      rec.ondataavailable = (ev) => { if (ev.data && ev.data.size > 0) prepRec.chunks.push(ev.data); };
      rec.onstop = () => {
        const chunks = prepRec.chunks.slice();
        prepRec.chunks = [];
        if (!chunks.length) return;
        const blob = new Blob(chunks, { type: prepRec.mime });
        const reader = new FileReader();
        reader.onloadend = () => {
          const raw = String(reader.result || '');
          const idx = raw.indexOf(',');
          const b64 = idx >= 0 ? raw.slice(idx + 1) : '';
          if (b64) prepSubmit({ query: '', eventId: null, audioB64: b64, audioMime: prepRec.mime.split(';')[0] });
        };
        reader.readAsDataURL(blob);
      };
      rec.start();
      p.recording = true;
      p.recSec = 0;
      const tick = () => {
        if (!state.prep.recording) return;
        state.prep.recSec += 1;
        const lbl = document.querySelector('[data-prep-mic-label]');
        if (lbl) lbl.textContent = `Listening (${state.prep.recSec}s) · Tap to prep`;
        if (state.prep.recSec >= 30) { prepStopRec(true); return; }
        prepRec.timer = setTimeout(tick, 1000);
      };
      prepRec.timer = setTimeout(tick, 1000);
      renderSheet();
    } catch {
      p.error = 'Microphone access was denied or unavailable — type a name or event below.';
      renderSheet();
    }
  }

  function renderPrepSheet(frag) {
    const p = state.prep;
    const r = p.result;

    // 1. LIVE PROGRESS CARD AT THE VERY TOP (impossible to miss, safe-to-close reassurance)
    if (p.busy) {
      frag.append(el('div', { class: 'prep-progress', role: 'status', 'aria-live': 'polite', dataset: { prepProgress: '' } }, [
        el('div', { class: 'prep-progress__top' }, [
          el('span', { class: 'prep-pulse', 'aria-hidden': 'true' }),
          el('strong', { class: 'prep-progress__title', text: `Prepping ${p.pendingLabel || 'your brief'}…` }),
          el('span', { class: 'meta prep-progress__elapsed', dataset: { prepElapsed: '' }, text: `${p.elapsedSec}s` }),
        ]),
        el('p', { class: 'sub prep-progress__phase', dataset: { prepPhase: '' }, text: prepPhaseText(p.elapsedSec, p.depth, p.phase) }),
        el('p', {
          class: 'meta prep-progress__note',
          text: 'Running on your server — safe to close, lock your phone, or take a call. Find it anytime in Records → Prep or the bottom banner.',
        }),
        el('button', {
          class: 'btn btn--ghost prep-progress__hide', type: 'button', dataset: { prepHideBg: '' },
          text: 'Hide & keep prepping',
          on: { click: closeSheet },
        }),
      ]));
    }

    if (p.error) {
      frag.append(el('p', { class: 'state state--note join-error', role: 'alert', dataset: { prepError: '' }, text: p.error }));
    }

    // 2. FINISHED BRIEF AT THE TOP (immediately visible with Play brief + compact "New prep" toggle)
    if (r && !p.busy) {
      const metaBits = [
        r.depth_used === 'deep' ? 'Deep dive' : 'Quick prep',
        r.last_touchpoint_at_utc ? `Last text ${relOf(r.last_touchpoint_at_utc) || dayClockOf(r.last_touchpoint_at_utc)}` : null,
        r.awaiting_reply ? 'Awaiting your reply' : null,
        r.tts_lane && r.tts_lane !== 'none' ? `Audio: ${r.tts_lane === 'longform' ? 'long-form' : r.voice}` : null,
      ].filter(Boolean);

      const outBox = el('div', { class: 'prep-result', dataset: { prepResult: r.target || '' } }, [
        el('div', { class: 'prep-result-bar' }, [
          el('h3', { class: 't3 prep-head__title', dataset: { prepTarget: '' }, text: r.target || 'Prep brief' }),
          el('button', {
            class: 'btn btn--ghost prep-new-btn', type: 'button', dataset: { prepNewToggle: '' },
            text: p.showForm ? 'Hide form' : 'New prep',
            on: { click: () => { p.showForm = !p.showForm; renderSheet(); } },
          }),
        ]),
        metaBits.length ? el('p', { class: 'meta prep-head__meta', text: metaBits.join(' · ') }) : null,
        r.summary ? el('p', { class: 'sub prep-head__summary', text: r.summary }) : null,
      ]);

      if (r.audio_b64 || r.audio_url) {
        const rate = audioPlayer.rate || audioRateRead();
        outBox.append(el('div', { class: 'prep-audio', dataset: { prepAudio: '' } }, [
          el('div', { class: 'prep-audio__row' }, [
            el('button', {
              class: 'btn prep-audio__play', type: 'button', dataset: { prepPlay: '' },
              text: p.playing ? 'Pause' : 'Play brief',
              on: { click: () => prepTogglePlay() },
            }),
            el('button', {
              class: 'btn btn--ghost prep-audio__btn', type: 'button', text: '-15s',
              on: { click: () => prepSkip(-15) },
            }),
            el('button', {
              class: 'btn btn--ghost prep-audio__btn', type: 'button', text: '+15s',
              on: { click: () => prepSkip(15) },
            }),
            el('button', {
              class: 'btn btn--ghost prep-audio__btn', type: 'button',
              text: audioRateLabel(rate),
              on: {
                click: () => {
                  const rates = [1, 1.25, 1.5, 1.75, 2];
                  const next = rates[(rates.indexOf(rate) + 1) % rates.length];
                  audioRateSet(next);
                  if (prepVoice.el) prepVoice.el.playbackRate = next;
                  renderSheet();
                },
              },
            }),
          ]),
          el('div', { class: 'prep-audio__scrub' }, [
            el('input', {
              class: 'prep-audio__seek', type: 'range', min: '0',
              max: String(p.duration || 100), value: String(p.currentTime || 0), step: '0.5',
              'aria-label': 'Prep audio position', dataset: { prepSeek: '' },
              on: {
                input: (ev) => {
                  const v = Number(ev.target.value);
                  if (prepVoice.el && Number.isFinite(v)) prepVoice.el.currentTime = v;
                },
              },
            }),
            el('span', {
              class: 'meta prep-audio__time', dataset: { prepTime: '' },
              text: `${audioClock(p.currentTime)} / ${audioClock(p.duration)}`,
            }),
          ]),
        ]));
      } else if (r.saved_at_utc) {
        outBox.append(el('div', { class: 'prep-saved-audio' }, [
          el('span', { class: 'meta', text: 'Saved text brief — tap to refresh & voice audio.' }),
          el('button', {
            class: 'btn btn--ghost prep-audio__btn', type: 'button', dataset: { prepRevoice: '' },
            text: 'Refresh & voice',
            on: { click: () => prepSubmit({ query: r.transcript || r.target, eventId: r.event_id ?? null }) },
          }),
        ]));
      } else if (r.tts_status === 'unavailable') {
        outBox.append(el('p', { class: 'meta', text: 'Local voice synthesis was unavailable — text prep shown below.' }));
      }

      const secList = el('div', { class: 'prep-sections', dataset: { prepSections: '' } });
      for (const s of (r.sections || [])) {
        secList.append(el('article', { class: 'prep-card' }, [
          el('h4', { class: 't4 prep-card__h', text: s.heading || 'Notes' }),
          el('p', { class: 'prep-card__body', text: s.text || '' }),
        ]));
      }
      outBox.append(secList);

      const g = r.grounded_in || {};
      const srcBits = [
        g.sms ? `${g.sms} SMS` : null,
        g.message_notifications ? `${g.message_notifications} message previews` : null,
        g.email ? `${g.email} email` : null,
        g.calendar ? `${g.calendar} calendar` : null,
        g.ledger_open ? `${g.ledger_open} ledger` : null,
        g.hindsight_facts ? `${g.hindsight_facts} memories` : null,
      ].filter(Boolean);
      if (srcBits.length) {
        outBox.append(el('p', { class: 'meta prep-grounded', text: `Grounded in ${srcBits.join(' · ')}` }));
      }
      if (Array.isArray(r.coverage_gaps) && r.coverage_gaps.length) {
        outBox.append(el('details', { class: 'why prep-gaps' }, [
          el('summary', { class: 'meta', text: `Blind spots (${r.coverage_gaps.length})` }),
          el('ul', { class: 'prep-gaps__list' }, r.coverage_gaps.map(gap => el('li', { class: 'meta', text: gap }))),
        ]));
      }
      frag.append(outBox);
    }

    // 3. COMPOSER FORM (shown initially or when "New prep" toggled; hidden while busy so progress leads)
    if (!p.busy && (p.showForm || !r)) {
      frag.append(el('div', { class: 'join-meta' }, [
        el('span', {
          class: 'meta join-meta__ctx',
          text: p.eventTitle ? `Event · ${p.eventTitle}` : 'Relationship & event prep · LAN-only',
        }),
        el('button', {
          class: `join-speak ${p.speak ? 'is-on' : ''}`, type: 'button',
          'aria-pressed': String(!!p.speak), dataset: { prepSpeak: String(!!p.speak) },
          text: p.speak ? `Voice: ${joinVoiceRead()}` : 'Voice: Off',
          on: { click: () => { p.speak = !p.speak; if (!p.speak) prepStopVoice(); renderSheet(); } },
        }),
      ]));

      frag.append(el('div', { class: 'prep-controls' }, [
        el('div', { class: 'segmented segmented--compact', role: 'group', 'aria-label': 'Prep depth' }, [
          ['auto', 'Auto'],
          ['quick', 'Quick'],
          ['deep', 'Deep dive'],
        ].map(([val, label]) => el('button', {
          class: `seg ${p.depth === val ? 'is-on' : ''}`, type: 'button',
          'aria-pressed': String(p.depth === val), dataset: { prepDepth: val },
          text: label,
          on: { click: () => { p.depth = val; renderSheet(); } },
        }))),
      ]));

      const input = el('input', {
        class: 'join-input', type: 'text', placeholder: 'Prep me for… (person or event)',
        maxlength: '300', disabled: p.busy || p.recording, dataset: { prepInput: '' },
        'aria-label': 'Who or what should I prep you for?',
        on: {
          input: () => { p.query = input.value; p.eventId = null; p.eventTitle = null; },
          keydown: (ev) => {
            if (ev.key === 'Enter' && !ev.shiftKey) {
              ev.preventDefault();
              prepSubmit({ query: input.value, eventId: p.eventId });
            }
          },
        },
      });
      input.value = p.query || '';
      frag.append(el('div', { class: 'join-composer' }, [
        input,
        el('button', {
          class: 'btn join-send', type: 'button', text: 'Prep',
          disabled: p.busy || p.recording, dataset: { prepSubmit: '' },
          on: { click: () => prepSubmit({ query: input.value, eventId: p.eventId }) },
        }),
      ]));

      frag.append(el('button', {
        class: `join-mic ${p.recording ? 'is-rec' : ''}`, type: 'button',
        disabled: p.busy, dataset: { prepMic: '' },
        'aria-pressed': String(!!p.recording),
        on: { click: () => prepToggleMic() },
      }, [
        icon(MIC_GLYPH, 20),
        el('span', {
          dataset: { prepMicLabel: '' },
          text: p.recording ? `Listening (${p.recSec}s) · Tap to prep` : 'Say "Prep me for…"',
        }),
      ]));

      if (!r) {
        frag.append(el('p', {
          class: 'sub join-empty',
          text: 'Takes ~10–15s locally (30–60s for deep dive). You can close this sheet while it works — a banner appears at the bottom when ready.',
        }));
      }
    }

    // 4. SAVED PREPS (server-backed list from GET /prep/list, falling back to localStorage)
    const serverJobs = Array.isArray(p.jobs) ? p.jobs.filter(j => j && j.status === 'ready') : [];
    const recents = serverJobs.length ? serverJobs.slice(0, 8) : prepRecentRead();
    if (!p.busy && recents.length) {
      frag.append(el('div', { class: 'sheet__group prep-recent', dataset: { prepRecent: '' } }, [
        el('h4', { class: 'sheet__h t4', text: 'Saved preps' }),
        el('div', { class: 'prep-recent__list' }, recents.map(item => el('button', {
          class: 'row prep-recent__row', type: 'button', dataset: { prepRecentItem: item.target || '' },
          on: {
            click: () => {
              if (item.job_id && !Array.isArray(item.sections)) {
                prepOpenJob(item.job_id, { autoPlay: false });
              } else {
                prepStopVoice();
                p.result = item;
                p.query = item.target || '';
                p.showForm = false;
                renderSheet();
                const sb = $('#sheet-body');
                if (sb) sb.scrollTop = 0;
              }
            },
          },
        }, [
          el('span', { class: 'row__k', text: item.target || 'Prep brief' }),
          el('span', { class: 'row__v', text: [
            item.has_audio ? 'Audio' : null,
            (item.finished_at_utc || item.started_at_utc || item.saved_at_utc)
              ? (relOf(item.finished_at_utc || item.started_at_utc || item.saved_at_utc) || 'saved')
              : 'saved',
          ].filter(Boolean).join(' · ') }),
        ]))),
      ]));
    }

    frag.append(el('button', {
      class: 'btn btn--close btn--block', type: 'button', text: p.busy ? 'Close (keeps prepping)' : 'Close',
      on: { click: closeSheet },
    }));
  }

  function renderDebriefHistory(frag) {
    const h = state.history;
    frag.append(el('p', { class: 'sub history-sub', text: 'Last 30 days · tap any debrief to read or listen' }));
    if (h.loading && !h.data) {
      frag.append(skeletons(3));
      frag.append(el('button', { class: 'btn btn--close btn--block', type: 'button', text: 'Close', on: { click: closeSheet } }));
      return;
    }
    if (h.error && !h.data) {
      frag.append(errorPanel(h.error, () => openDebriefHistory()));
      frag.append(el('button', { class: 'btn btn--close btn--block', type: 'button', text: 'Close', on: { click: closeSheet } }));
      return;
    }
    const payload = h.data || {};
    const rows = Array.isArray(payload.results) ? payload.results : [];
    const latestId = state.views.debrief?.data?.results?.[0]?.id ?? null;
    if (payload.status === 'not_reported' || !rows.length) {
      frag.append(el('div', { class: 'empty', role: 'status' }, [
        el('p', { class: 't3', text: 'No debriefs in the archive yet' }),
        el('p', { class: 'sub', text: 'That is a missing feed, not a quiet month.' }),
      ]));
    } else {
      const byDay = new Map();
      for (const r of rows) {
        const d = String(r.debrief_date || '');
        if (!byDay.has(d)) byDay.set(d, []);
        byDay.get(d).push(r);
      }
      for (const [day, list] of byDay.entries()) {
        const isToday = day === payload.today;
        const heading = isToday
          ? `Today · ${debriefDay(day, payload.today, true) || day}`
          : (debriefDay(day, payload.today, false) || day);
        frag.append(el('div', { class: 'sheet__group history-day', dataset: { historyDay: day } }, [
          el('h3', { class: 'sheet__h t4', text: heading }),
          el('div', { class: 'history-list' }, list.map(entry => {
            const clock = debriefClock(entry.written_at_utc);
            const secs = Number(entry.section_count) || 0;
            const asks = Number(entry.ask_count) || 0;
            const answered = Number(entry.answered_count) || 0;
            const metaParts = [
              clock,
              `${secs} ${secs === 1 ? 'section' : 'sections'}`,
              asks > 0 ? `${asks} ${asks === 1 ? 'ask' : 'asks'} · ${answered} answered` : null,
            ].filter(Boolean);
            return el('button', {
              class: 'history-item', type: 'button',
              dataset: { historyItem: String(entry.id), historyDate: entry.debrief_date, historyKind: entry.kind, historySlot: entry.slot },
              on: {
                click: () => {
                  closeSheet();
                  if (latestId !== null && entry.id === latestId) {
                    openDebrief('latest');
                  } else {
                    openDebrief('earlier', { date: entry.debrief_date, kind: entry.kind, slot: entry.slot });
                  }
                },
              },
            }, [
              el('div', { class: 'history-item__top' }, [
                el('span', { class: 'history-item__title', text: debriefKindLabel(entry) }),
                entry.has_audio === true
                  ? el('span', { class: 'history-item__audio', text: 'Audio' })
                  : null,
              ]),
              el('span', { class: 'meta history-item__meta', text: metaParts.join(' · ') }),
            ]);
          })),
        ]));
      }
    }
    frag.append(el('button', {
      class: 'btn btn--close btn--block', type: 'button', text: 'Close',
      on: { click: closeSheet },
    }));
  }

  const BASIS_COPY = {
    person_time_window: {
      label: 'Cross-reference',
      title: 'Shared person, inside the meeting window.',
    },
    name_coincidence: {
      label: 'Possibly related',
      title: 'The only link is that a calendar label happens to equal a name. '
           + 'Not evidence about the meeting.',
    },
  };

  function renderCrossref(box) {
    const c = state.crossref;
    const frag = document.createDocumentFragment();

    // The experimental admission, above everything, every time.
    frag.append(el('div', { class: 'experimental' }, [
      el('span', { class: 'chip chip--experimental', text: 'EXPERIMENTAL' }),
      el('p', { class: 'sub', text: 'Calendar ↔ message cross-referencing is a join that is '
          + 'correct as SQL and weak as evidence. A typical day yields 0–1 real matches; an '
          + 'empty result here is the usual result.' }),
    ]));

    if (c.loading) { frag.append(skeletons(2)); box.replaceChildren(frag); return; }
    if (c.error) {
      frag.append(errorPanel(c.error, () => openCrossref(c.open)));
      box.replaceChildren(frag); return;
    }

    const payload = c.data;
    frag.append(notesStrip(payload, { compact: true }));

    const rows = Array.isArray(payload?.results) ? payload.results : [];
    const meeting = payload?.meeting;

    if (meeting?.title) {
      frag.append(el('div', { class: 'crossref-meeting' }, [
        el('span', { class: 'meta', text: 'calendar block' }),
        el('h3', { class: 't3', text: meeting.title }),
        meeting.start_at ? el('span', { class: 'meta', text: `${dayClockOf(meeting.start_at)} · ${relOf(meeting.start_at)}` }) : null,
      ]));
    }

    // Group by basis so the two categories are structurally separate, not just
    // differently coloured: real references first, coincidences below a divider.
    const real = rows.filter(r => matchKind(r) === 'person_time_window');
    const coin = rows.filter(r => matchKind(r) === 'name_coincidence');
    const other = rows.filter(r => matchKind(r) === 'unclassified');

    if (!rows.length) {
      frag.append(emptyPanel('crossref', payload, {
        quietTitle: 'No cross-reference for this block.',
        unknownTitle: 'No cross-reference — and calendar history is not complete.',
        partialTitle: 'No cross-reference. This is the median result, not a fault.',
        brokenTitle: 'No crossref, and no statement about it.',
      }));
    }

    if (real.length) {
      frag.append(el('h3', { class: 'basis-head t4', text: `Cross-references (${real.length})` }));
      for (const r of real) frag.append(crossrefRow(r, 'real'));
    }

    if (coin.length) {
      frag.append(el('div', { class: 'basis-split' }, [
        el('span', { class: 'meta', text: 'Below the line: not cross-references' }),
      ]));
      frag.append(el('h3', { class: 'basis-head t4 basis-head--coin', text: `Possibly related (${coin.length})` }));
      frag.append(el('p', { class: 'meta', text: 'A calendar label equal to a name is a coincidence of naming. '
          + 'These are listed so you can see them, not because they are connections.' }));
      for (const r of coin) frag.append(crossrefRow(r, 'coincidence'));
    }

    if (other.length) {
      frag.append(el('h3', { class: 'basis-head t4', text: 'Unclassified matches' }));
      frag.append(el('p', { class: 'meta', text: 'match_basis was missing or unrecognised. Rendering them '
          + 'here rather than as connections, because we cannot tell which they are.' }));
      for (const r of other) frag.append(crossrefRow(r, 'unknown'));
    }

    if (rows.length) {
      frag.append(el('p', { class: 'meta window-note', text: 'Ordered by time relative to the meeting start; '
          + 'negative means the message arrived before the block.' }));
    }

    frag.append(el('div', { class: 'join-foot' }, [
      el('button', {
        class: 'btn btn--ghost join-resume', type: 'button', dataset: { crossrefPrep: String(c.open) },
        text: 'Prep for this',
        on: { click: () => openPrepSheet({ eventId: Number(c.open) || null, query: meeting?.title || '', eventTitle: meeting?.title || null, autoRun: true }) },
      }),
      el('button', {
        class: 'btn btn--close join-done', type: 'button', text: 'Close',
        on: { click: closeSheet },
      }),
    ]));

    box.replaceChildren(frag);
  }

  /**
   * The server may already have decided how a match should read (`render_as`). Honour it
   * when it contradicts nothing, because the server knows the person row; the UI's own
   * default stays "coincidence unless proven otherwise".
   */
  function matchKind(r) {
    const basis = r?.match_basis;
    if (basis === 'person_time_window' || basis === 'name_coincidence') return basis;
    if (r?.render_as === 'connection') return 'person_time_window';
    if (r?.render_as === 'possibly_related') return 'name_coincidence';
    return 'unclassified';
  }

  /**
   * `v_crossref` carries `shared_person_id` + `shared_person_name`; api/main.py flattens
   * those into `shared_person: {person_id, name, role, resolved}` plus `render_as`. Both
   * shapes are accepted rather than only the one this was written against — a nested
   * object where a string was expected would otherwise render "[object Object]" or vanish.
   */
  function sharedPersonLabel(r) {
    if (!r) return null;
    if (typeof r.shared_person_name === 'string' && r.shared_person_name) return r.shared_person_name;
    const p = r.shared_person;
    if (p && typeof p === 'object') {
      const name = typeof p.name === 'string' ? p.name : (typeof p.alias === 'string' ? p.alias : null);
      if (name) {
        // "unresolved" means the person row is a placeholder, not that anything was
        // resolved — and the word reads as a status on a conflict, which dismissal must
        // never imply (§3). Say what it actually is.
        return p.resolved === false ? `${name} (name only, no person record)` : name;
      }
    }
    if (typeof r.shared_person === 'string' && r.shared_person) return r.shared_person;
    return null;
  }

  /**
   * `v_crossref` carries `shared_person_id` + `shared_person_name`; api/main.py flattens
   * those into `shared_person: {person_id, name, role, resolved}` plus `render_as`. Both
   * shapes are accepted rather than only the one this was written against — a nested
   * object where a string was expected would otherwise render "[object Object]" or vanish.
   */
  function sharedPersonLabel(r) {
    if (!r) return null;
    if (typeof r.shared_person_name === 'string' && r.shared_person_name) return r.shared_person_name;
    const p = r.shared_person;
    if (p && typeof p === 'object') {
      const name = typeof p.name === 'string' ? p.name : (typeof p.alias === 'string' ? p.alias : null);
      if (name) {
        // "unresolved" means the person row is a placeholder, not that anything was
        // resolved — and the word reads as a status on a conflict, which dismissal must
        // never imply (§3). Say what it actually is.
        return p.resolved === false ? `${name} (name only, no person record)` : name;
      }
    }
    if (typeof r.shared_person === 'string' && r.shared_person) return r.shared_person;
    return null;
  }


  /**
   * Does the payload's reported delta agree with its own instants? (contract §3, amended
   * 2026-11-04). A client that recomputes `meeting_start_at - related_at_utc` must get the
   * number the API reported; if it does not, one of them is wrong and the payload is
   * untrustworthy — the contract says do not render it, rather than display a number that
   * cannot be checked.
   *
   * Returns { ok, recomputed, reported } or null when the instants are absent (older API,
   * or a fixture lagging the contract): absent fields are a different problem from
   * contradictory ones, and conflating them would cry wolf.
   */
  /**
   * Does the payload's reported delta agree with its own instants? (§3, 2026-11-04.)
   *
   * Returns { ok, recomputed, reported } or null when the instants or the delta are
   * absent. Absent is a different problem from contradictory, and conflating them would
   * cry wolf.
   *
   * ±1 minute is allowed: the contract records that a first run of this check flagged
   * 4/390 rows by exactly one minute because `julianday()` carries float precision
   * (-2649.4999997 rounds the other way from a Python reconstruction). Exact agreement is
   * asserted where the arithmetic lives — in SQL — not in a foreign reconstruction.
   */
  const DELTA_TOLERANCE_MIN = 1;

  function deltaAgreement(r) {
    const msg = parseUtc(r.related_at_utc);
    const start = parseUtc(r.meeting_start_at_utc);
    const reported = typeof r.minutes_relative === 'number' ? r.minutes_relative : null;
    if (!msg || !start || reported === null) return null;
    const recomputed = Math.round((msg.getTime() - start.getTime()) / 1000 / 60);
    return {
      ok: Math.abs(recomputed - reported) <= DELTA_TOLERANCE_MIN,
      recomputed,
      reported,
    };
  }

  function crossrefRow(r, kind) {
    const copy = BASIS_COPY[matchKind(r)] || {
      label: 'Unclassified', title: 'match_basis missing or unrecognised',
    };
    // Only `*_utc` fields are read (§4 rule 6); the amended contract gives each item its
    // own `related_at_utc`, so the row can say WHEN, not just "1.1d before".
    const msgUtc = r.related_at_utc || r.occurred_at_utc || null;

    // A delta is rendered ONLY for a real cross-reference (§3). "1h before" beside a
    // name-coincidence is arithmetically true and rhetorically false: it lends an
    // accidental pairing the temporal precision the treatment exists to withhold.
    // §3: the API suppresses the delta for a name-coincidence (`minutes_relative: null`
    // + `minutes_relative_suppressed: true`) because a number that must never be shown
    // should not be on the wire. A client must NOT rebuild it from the instants it was
    // given — the instants are facts about the rows, the delta is an interpretation, and
    // the whole point is that an accidental pairing has not earned that interpretation.
    const suppressed = r.minutes_relative_suppressed === true;
    const relMinutes = typeof r.minutes_relative === 'number' ? r.minutes_relative : null;
    const agree = deltaAgreement(r);
    const trustworthy = !agree || agree.ok;
    // A coincidence never gets a delta even if a broken server sends one anyway.
    const showDelta = kind === 'real' && !suppressed && relMinutes !== null && trustworthy;
    const relLabel = !showDelta ? null
      : relMinutes === 0 ? 'at the start'
      : relMinutes < 0 ? `${humanMinutes(-relMinutes)} before`
      : `${humanMinutes(relMinutes)} after`;

    // A contradictory row is not silently fixed and not silently shown: it is labelled.
    const suspect = agree && !agree.ok ? agree : null;

    return el('article', {
      class: `xref xref--${kind} ${suspect ? 'xref--suspect' : ''}`,
      dataset: {
        basis: r.match_basis || 'none',
        trustworthy: suspect ? 'no' : 'yes',
        relatedAtUtc: msgUtc || '',
        minutesRelative: String(relMinutes),
        suppressed: String(suppressed),
      },
    }, [
      el('header', { class: 'xref__top' }, [
        el('span', {
          class: `chip ${kind === 'coincidence' ? 'chip--coin' : kind === 'real' ? 'chip--ok' : 'chip--unknown'}`,
          text: copy.label.toUpperCase(),
          title: copy.title,
        }),
        chip(r.related_source || 'source', 'source'),
        relLabel ? el('span', { class: 'meta', text: relLabel }) : null,
        suspect ? el('span', { class: 'chip chip--broke', text: 'UNVERIFIED' }) : null,
      ]),
      el('h4', { class: 't4 xref__title', text: r.related_title || '(no title)' }),
      el('div', { class: 'xref__meta' }, [
        // the message's own clock, so the row places on a timeline and not only relative
        msgUtc ? timeNode({ occurred_at_utc: msgUtc, time_basis: r.time_basis }, { noRel: true }) : null,
        sharedPersonLabel(r)
          ? el('span', { class: 'meta', text: `shared person · ${sharedPersonLabel(r)}` })
          : null,
        kind === 'coincidence'
          ? el('span', { class: 'meta meta--unknown', text: 'match by name only' })
          : null,
      ]),
      suspect
        ? el('p', { class: 'xref__caveat meta', text: `Its reported gap (${humanMinutes(Math.abs(suspect.reported))}) `
            + `disagrees with its own instants (${humanMinutes(Math.abs(suspect.recomputed))}), so it is not `
            + 'shown as a gap. One of the two is wrong.' })
        : null,
      kind === 'coincidence'
        ? el('p', { class: 'xref__caveat meta', text: 'Not shown as a connection: nothing here says this message is '
            + 'about the block.' })
        : null,
    ]);
  }

  function humanMinutes(m) {
    if (m < 1) return 'the same minute';
    const ago = new Date(Date.now() - m * MIN).toISOString().replace(/\.\d{3}Z$/, 'Z');
    // reuse relOf so a duration and an age can never disagree about units again
    return relOf(ago).replace(/ ago$/, '');
  }

  /* ---------------------------------------------------------------------------
     13. Shared panels
     ------------------------------------------------------------------------ */

  function skeletons(n) {
    const box = el('div', { class: 'skels', 'aria-hidden': 'true' });
    for (let i = 0; i < n; i++) box.append(el('div', { class: 'skel' }));
    return box;
  }

  function errorPanel(err, retry) {
    const isNet = err instanceof TypeError || err?.name === 'AbortError';
    const title = isNet
      ? 'The API did not answer.'
      : err?.status ? `The API answered ${err.status}.` : 'The API answered something unusable.';
    // A failed fetch is the strongest form of "we are not collecting". It must never
    // be styled like an empty queue.
    return el('div', { class: 'empty empty--broken', role: 'alert' }, [
      el('span', { class: 'chip chip--broke', text: 'NO ANSWER' }),
      el('p', { class: 't3', text: title }),
      el('p', { class: 'sub', text: isNet
        ? 'Nothing below is a quiet screen — it is a screen we could not fill. Check that the API is '
        + 'running and that you are on the tailnet.'
        : String(err?.message || '') }),
      el('button', { class: 'btn btn--retry', type: 'button', text: 'Try again', on: { click: retry } }),
    ]);
  }

  function announce(msg) {
    const live = $('#sr-live');
    if (live) { live.textContent = ''; setTimeout(() => { live.textContent = msg; }, 30); }
  }

  function showToast(msg, { undo: undoFn = null, tone = '', ms = 4200 } = {}) {
    const t = $('#toast');
    clearTimeout(state.toastTimer);
    t.className = `toast ${tone ? `toast--${tone}` : ''} ${undoFn ? 'toast--undo' : ''}`;
    t.replaceChildren(...[
      el('span', { class: 'toast__msg', text: msg }),
      undoFn
        ? el('button', {
            class: 'btn btn--undo toast__undo', type: 'button', text: 'Undo',
            on: { click: () => { undoFn(); } },
          })
        : null,
    ].filter(Boolean));
    t.hidden = false;
    // give the undo one full window; non-undo toasts are quicker
    state.toastTimer = setTimeout(() => hideToast(), undoFn ? UNDO_MS : ms);
  }

  function hideToast() {
    clearTimeout(state.toastTimer);
    const t = $('#toast');
    if (t) t.hidden = true;
  }

  function shortTitle(s) {
    if (!s) return 'item';
    return s.length > 42 ? `${s.slice(0, 39)}…` : s;
  }

  /* ---------------------------------------------------------------------------
  /* ---------------------------------------------------------------------------
     13b. Screen: Today — atmospheric dark-glass overlay composition

     The reference screens are: a small date-meta line, ONE huge greeting, a 2-up
     counts grid, the brief as long-form reading, and a pinned player bar. The old
     home was a bordered dashboard; same palette, wrong product. This surface is
     deliberately built from data the read model actually has:
       · greeting        — time of day, plus display_name if the API supplies one
                           (null means greet without a name; never invent one)
       · counts          — open items, and feeds reporting, both from /inbox
       · reading         — the published brief, via the same briefBody() composer
                           the Brief screen uses, so there is one renderer
       · player bar      — honest: written, not spoken. Audio is not built, and a
                           fake play button is worse than an absent one.
     ------------------------------------------------------------------------ */

  const DAYPARTS = [
    { id: 'night',   label: 'Good night',      from: 0,  to: 5 },
    { id: 'morning', label: 'Good morning',    from: 5,  to: 12 },
    { id: 'day',     label: 'Good afternoon',  from: 12, to: 17 },
    { id: 'evening', label: 'Good evening',    from: 17, to: 22 },
    { id: 'night',   label: 'Good night',      from: 22, to: 24 },
  ];

  function daypart(d = new Date()) {
    const h = d.getHours();
    return DAYPARTS.find(p => h >= p.from && h < p.to) || DAYPARTS[1];
  }

  function stampDaypart() {
    // The wash is time-of-day, never sky. `/weather` now supplies an observation, but it
    // is ONE row with a server-decided freshness; painting the whole field from it would
    // claim an ambience the collector cannot verify, and a stale snapshot would lie in
    // colour. The attribute is the claim; the CSS is the colour.
    document.documentElement.dataset.tod = daypart().id;
  }

  /**
   * How old a brief is, in the viewer's own calendar days (W-6).
   *
   * `brief_date` is a LOCAL calendar day, not an instant (docs/16 §3) — so it is split
   * into y/m/d and compared with today's local y/m/d, never `Date.parse`d. Both sides go
   * through `Date.UTC` so a DST change cannot make a day 23 or 25 hours long.
   * Returns null when the row carries no usable date: the caller then says nothing about
   * a date rather than inventing one.
   */
  function briefAge(row) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(row?.brief_date || ''));
    if (!m) return null;
    const now = new Date();
    const today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
    const then = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    const days = Math.round((today - then) / DAY);
    const shown = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
    const opts = { month: 'short', day: 'numeric' };
    if (shown.getFullYear() !== now.getFullYear()) opts.year = 'numeric';
    const when = shown.toLocaleDateString(undefined, opts);
    if (days === 0) return { kind: 'today', days, when };
    if (days < 0) return { kind: 'future', days, when };
    return { kind: 'stale', days, when, ago: days === 1 ? 'yesterday' : `${days} days ago` };
  }

  /** The brief's age as a sentence for the Brief screen; null when the brief is today's. */
  function staleBriefNote(row) {
    const age = briefAge(row);
    if (!age || age.kind === 'today') return null;
    if (age.kind === 'future') {
      return `This brief is dated ${age.when}, which is after today on this device. Check the clock before trusting its age.`;
    }
    return `This is the last brief, from ${age.when} (${age.ago}). No brief has been published for today.`;
  }

  function fmtClock(iso) {
    // A UTC instant from the wire, shown in the reader's own zone with the offset
    // named. Rendering the raw stamp — which is what the old screens did in a few
    // places — is the defect the §4 rule 6 guard exists to stop.
    if (!iso) return 'unknown time';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return 'unknown time';
    return d.toLocaleString(undefined, {
      month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
    });
  }

  /**
   * Group repeated low-value rows so the feed leads with things that need an answer.
   * This is a RENDER-time decision: the detector still reports every conflict, /inbox
   * still carries every row, and nothing here changes what the system claims to know.
   * The key is the literal title — three "Upcoming alarm" rows from the deskclock
   * package are one fact about a morning, not three facts. Measured 2026-11-04: the
   * first three rows of the live feed were exactly that, at attention 0.89.
   */
  function groupQueueRows(rows) {
    const out = [];
    const byTitle = new Map();
    for (const r of rows) {
      const key = String(r.display_title ?? r.title ?? '').trim();
      // A conflict is one row per SUBJECT (W-31) and its title is only the detector's kind
      // name, so three overdue commitments share a title and are three different things.
      if (!key || r.kind === 'conflict') { out.push(r); continue; }
      const g = byTitle.get(key);
      if (g) {
        g.count += 1;
        g.members.push(r);
        // ISO-8601 UTC stamps sort lexicographically, so max() on the string is the
        // newest instant. `occurred_at_utc` is the contract's wire name (docs/16 §4).
        if (String(r.occurred_at_utc || '') > String(g.newest || '')) g.newest = r.occurred_at_utc;
      } else {
        const entry = { ...r, count: 1, members: [r], newest: r.occurred_at_utc, grouped: false };
        byTitle.set(key, entry);
        out.push(entry);
      }
    }
    // Only a run of three or more is a group. Two identical rows used to be merged into the
    // first one with no label, silently dropping the second from the screen; below the
    // threshold every member is its own row again, in the order it arrived.
    const flat = [];
    for (const e of out) {
      if (!e.members || e.count >= 3) {
        if (e.count >= 3) e.grouped = true;
        flat.push(e);
      } else {
        flat.push(...e.members);
      }
    }
    return flat;
  }

  /**
   * Records → Queue, from Today (W-41). `fold: true` lands on the fold, open, so "+ N more"
   * goes to the things it counts. The fold's own rows are asked for here; the short list is
   * already in `state.views.queue`, so the fold toggle exists the moment Records paints.
   */
  function openQueue({ fold = false } = {}) {
    state.recordsTab = 'queue';
    if (fold) {
      state.foldOpen = true;
      if (!state.views.fold?.data) load('fold');
    }
    setTab('records');
    if (fold) {
      requestAnimationFrame(() => {
        const f = document.querySelector('.fold');
        if (f) f.scrollIntoView({ block: 'start' });
      });
    }
  }

  /**
   * What is waiting, on the first screen (W-41). The rows are the Queue's own — `queueList`
   * → `queueCard` — over the same `/inbox?section=top` payload the Queue reads
   * (`state.views.queue`), so dismiss/undo, opening a row and the 60 s poll are the Queue's
   * and not a second implementation. The only number added is the fold's `fold_total`, the
   * server's exact count (rule 9); nothing here counts or ranks.
   */
  function todayWaiting(view) {
    const payload = view.data;
    const box = el('section', { class: 'today__list', dataset: { todayList: '' },
                                'aria-label': 'Needs you today' });
    if (view.error) {
      box.append(errorPanel(view.error, () => load('queue')));
      return box;
    }
    if (view.loading && !payload) {
      box.append(skeletons(2));
      return box;
    }
    const rows = Array.isArray(payload?.results) ? payload.results : null;
    if (rows === null) {
      box.append(emptyPanel('queue', { data_notes: undefined }));
      return box;
    }
    const scopedRows = state.pillar ? rows.filter(r => pillarMatches(r, state.pillar)) : rows;
    const { list, visible } = queueList(scopedRows, payload);
    const byPillar = payload?.counts?.by_pillar || null;
    const otherOpen = state.pillar && byPillar ? pillarCountsSum(byPillar, state.pillar) : 0;
    const metaLabel = state.pillar
      ? `${visible.length} in ${pillarInfo(state.pillar).short}${otherOpen > 0 ? ` · ${otherOpen} in other pillars` : ''}`
      : (visible.length ? `${visible.length} open` : 'none open');
    box.append(el('div', { class: 'section-head' }, [
      el('h2', { class: 't4', text: 'Needs you today' }),
      el('span', { class: 'meta', text: metaLabel }),
    ]));
    const foldTotal = payload?.counts?.fold_total;
    if (visible.length) {
      box.append(list);
    } else if (state.pillar && (otherOpen > 0 || (typeof foldTotal === 'number' && foldTotal > 0))) {
      const otherMsg = otherOpen > 0
        ? `${otherOpen} open ${otherOpen === 1 ? 'item' : 'items'} in other pillars.`
        : `${foldTotal} older ${foldTotal === 1 ? 'item' : 'items'} in Queue.`;
      box.append(el('div', { class: 'empty empty--quiet', dataset: { pillarEmpty: state.pillar } }, [
        el('p', { class: 't3', text: `Quiet in ${pillarInfo(state.pillar).label} right now` }),
        el('p', { class: 'sub', text: otherMsg }),
        el('div', { class: 'pillar-empty-actions' }, [
          el('button', {
            class: 'btn btn--ghost', type: 'button', dataset: { pillarShowAll: '' },
            text: 'Show all pillars',
            on: { click: () => setPillar(null) },
          }),
          typeof foldTotal === 'number' && foldTotal > 0
            ? el('button', {
                class: 'btn btn--ghost', type: 'button',
                text: 'Check Queue →',
                on: { click: () => openQueue({ fold: true }) },
              })
            : null,
        ]),
      ]));
    } else {
      box.append(emptyPanel('queue', payload, {
        quietTitle: 'Nothing needs you right now',
        unknownTitle: 'Nothing needs you right now — and a collector is down',
        partialTitle: 'Nothing needs you right now — but this view has a declared hole',
        brokenTitle: 'No list, and no statement about the list',
      }));
    }
    if (typeof foldTotal === 'number' && foldTotal > 0) {
      box.append(el('button', {
        class: 'btn btn--ghost today__more', type: 'button',
        dataset: { moreCount: String(foldTotal), go: 'fold' },
        'aria-label': `${foldTotal} more, older or lower priority. Open them in the queue.`,
        on: { click: () => openQueue({ fold: true }) },
        text: `+ ${foldTotal} more`,
      }));
    }
    if (state.dismissed.size) box.append(undoRow());
    return box;
  }

  /* ---------------------------------------------------------------------------
     8b. The debrief (W-46) — the first thing on Today
     ------------------------------------------------------------------------ */

  /**
   * "2026-11-13" -> parts. `debrief_date` is a LOCAL calendar day, not an instant (docs/16 §3):
   * it is split, never `Date.parse`d, so no zone can move it to the day before.
   */
  function ymdParts(day) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day || ''));
    return m ? { y: Number(m[1]), mo: Number(m[2]), d: Number(m[3]) } : null;
  }

  /**
   * The day a debrief belongs to, in words, from its own `debrief_date`. Today's reads as the
   * weekday alone ("Saturday"); any other day carries its date ("Fri, Nov 13"), so an old
   * debrief can never pass for today's. `todayDay` is the payload's own `today`.
   */
  function debriefDay(day, todayDay, isToday) {
    const p = ymdParts(day);
    if (!p) return null;
    const when = new Date(Date.UTC(p.y, p.mo - 1, p.d));
    const fmt = (o) => new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', ...o }).format(when);
    if (isToday) return fmt({ weekday: 'long' });
    const t = ymdParts(todayDay);
    const o = { weekday: 'short', month: 'short', day: 'numeric' };
    if (!t || t.y !== p.y) o.year = 'numeric';
    return fmt(o);
  }

  /** "2:54 pm" — the instant it was written, in America/Chicago (contract §5). */
  function debriefClock(iso) {
    const d = parseUtc(iso);
    if (!d) return null;
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
      timeZone: 'America/Chicago', hour: 'numeric', minute: '2-digit', hour12: true,
    }).formatToParts(d).map(p => [p.type, p.value]));
    return `${parts.hour}:${parts.minute} ${String(parts.dayPeriod || '').toLowerCase()}`;
  }

  /** What to call a debrief: the morning report, or a catch-up (the evening one says so). */
  function debriefKindLabel(item) {
    if (item?.kind === 'morning') return 'Morning report';
    if (item?.slot === 'evening') return 'Evening catch-up';
    if (item?.slot === 'afternoon') return 'Catch-up';
    return 'Catch-up';
  }

  /**
   * The header, built from the payload's own fields and nothing else: "Morning report ·
   * Saturday", "Catch-up · Friday, 2:54 pm". A debrief that is not today's (`is_today` is not
   * `true`) carries its date instead of a bare weekday.
   */
  function debriefTitle(item, todayDay) {
    const day = debriefDay(item?.debrief_date, todayDay, item?.is_today === true);
    const clock = item?.kind === 'catchup' ? debriefClock(item?.written_at_utc) : null;
    const when = [day, clock].filter(Boolean).join(', ');
    return when ? `${debriefKindLabel(item)} · ${when}` : debriefKindLabel(item);
  }

  /* -------------------------------------------------------------------------------------------
     W-48: playing a debrief. ONE voice at a time: `audioPlayer` owns the single <audio> element
     (never in the DOM) and every control on screen is a view of it, so a repaint (the 60 s poll,
     opening the reading view) never restarts or stops what is playing. The element is made on the
     first press, never before: drawing a control must not fetch audio. The control exists only when
     the payload says `has_audio` (docs/16: the route `GET /debrief/audio` serves it by the item's
     own date/kind/slot) and `sw.js` never caches it.
     ---------------------------------------------------------------------------------------- */
  const audioPlayer = { key: null, el: null, item: null, failed: false, listeners: new Set(),
                        resumed: null, saved: -Infinity, section: -1, hooked: false,
                        rate: null, follow: null };
  const AUDIO_EVENTS = ['play', 'pause', 'ended', 'timeupdate', 'durationchange', 'loadedmetadata',
                        'waiting', 'playing', 'canplay', 'seeked', 'error'];

  /* -------------------------------------------------------------------------------------------
     W-52: where you were, and the sections of the audio.

     RESUME. The position of each debrief (by `audioKey`) is kept in localStorage — a per-viewer
     convenience, so every access is wrapped and the player works without it. It is written at most
     every 5 s of playback, and on pause, `pagehide` and `visibilitychange`, so a killed PWA loses
     at most the last few seconds. Pressing play on a debrief with a saved position starts 3 s BEFORE
     it ("Resumed at 3:12 · Start over"). A position within 15 s of the end, one under 5 s in, or one
     older than 7 days is ignored: it would only be in the way.

     SECTIONS. `item.audio_sections` is `[{index, start_s}]` from the API (docs/16): where each section
     starts in the audio, an estimate that the payload labels. The client draws jump controls only for
     a series it can use (one rising start per section) and treats `start_s` as where to SEEK.
     ---------------------------------------------------------------------------------------- */
  const AUDIO_POS_PREFIX = 'lifeos.audio.pos.';
  const AUDIO_RATE_KEY = 'lifeos.audio.rate';
  const AUDIO_FOLLOW_KEY = 'lifeos.audio.follow';
  const TEMP_UNIT_KEY = 'lifeos.temp.unit';
  const AUDIO_RATES = [1, 1.25, 1.5, 1.75, 2];
  const AUDIO_SKIP_S = 15;
  const AUDIO_POS_MAX_AGE_MS = 7 * 24 * 3600 * 1000;
  const AUDIO_POS_SAVE_EVERY_S = 5;
  const AUDIO_POS_MIN_S = 5;
  const AUDIO_POS_EDGE_S = 15;
  const AUDIO_RESUME_BACK_S = 3;
  const AUDIO_SECTION_SLACK_S = 0.3;       // a seek can land a hair before the start it was asked for
  const AUDIO_SEEK_STEP_S = 10;

  function audioRateRead() {
    try {
      const v = Number(localStorage.getItem(AUDIO_RATE_KEY));
      return AUDIO_RATES.includes(v) ? v : 1;
    } catch { return 1; }
  }
  function audioRateSet(rate) {
    const r = AUDIO_RATES.includes(rate) ? rate : 1;
    audioPlayer.rate = r;
    try { localStorage.setItem(AUDIO_RATE_KEY, String(r)); } catch { /* convenience only */ }
    if (audioPlayer.el) audioPlayer.el.playbackRate = r;
    audioNotify();
  }
  function audioRateCycle() {
    const cur = audioPlayer.rate || audioRateRead();
    const idx = AUDIO_RATES.indexOf(cur);
    audioRateSet(AUDIO_RATES[(idx + 1) % AUDIO_RATES.length]);
  }
  function audioRateLabel(r) {
    return `${Number(r || 1)}×`;
  }
  function audioFollowRead() {
    try {
      const v = localStorage.getItem(AUDIO_FOLLOW_KEY);
      return v === null ? true : v === '1';
    } catch { return true; }
  }
  function audioFollowSet(on) {
    audioPlayer.follow = !!on;
    try { localStorage.setItem(AUDIO_FOLLOW_KEY, on ? '1' : '0'); } catch { /* convenience only */ }
  }
  function tempUnitRead() {
    try {
      const v = localStorage.getItem(TEMP_UNIT_KEY);
      return v === 'C' ? 'C' : 'F';
    } catch { return 'F'; }
  }
  function tempUnitSet(u) {
    const unit = u === 'C' ? 'C' : 'F';
    try { localStorage.setItem(TEMP_UNIT_KEY, unit); } catch { /* convenience only */ }
    paint();
  }
  function formatTemp(tempC) {
    const n = Number(tempC);
    if (!Number.isFinite(n)) return '—';
    const unit = tempUnitRead();
    return unit === 'C' ? `${Math.round(n)}°C` : `${Math.round((n * 9) / 5 + 32)}°F`;
  }
  function audioSkip(delta) {
    const a = audioPlayer.el;
    if (!a) return;
    const dur = Number.isFinite(a.duration) && a.duration > 0 ? a.duration : Infinity;
    a.currentTime = Math.min(dur, Math.max(0, (a.currentTime || 0) + delta));
    audioPlayer.resumed = null;
    audioNotify();
  }

  function audioPosRead(key) {
    try {
      const v = JSON.parse(localStorage.getItem(AUDIO_POS_PREFIX + key) || 'null');
      return v && Number.isFinite(v.t) && Number.isFinite(v.at) ? v : null;
    } catch { return null; }
  }
  function audioPosWrite(key, t, dur) {
    try {
      localStorage.setItem(AUDIO_POS_PREFIX + key, JSON.stringify({
        t: Math.round(t * 10) / 10, at: Date.now(), dur: Number.isFinite(dur) && dur > 0 ? Math.round(dur) : null }));
    } catch { /* private mode, a full quota: resuming is a convenience */ }
  }
  function audioPosClear(key) {
    try { localStorage.removeItem(AUDIO_POS_PREFIX + key); } catch { /* nothing to clear */ }
  }
  /** The saved position worth resuming for `key`, in seconds, or null. */
  function audioResumePoint(key, now = Date.now()) {
    const v = audioPosRead(key);
    if (!v || v.t < AUDIO_POS_MIN_S || now - v.at > AUDIO_POS_MAX_AGE_MS || v.at - now > 60000) return null;
    if (Number.isFinite(v.dur) && v.dur - v.t <= AUDIO_POS_EDGE_S) return null;
    return v.t;
  }
  /** Save where `a` is, at most every 5 s of playback unless `force` (pause, leaving the page). */
  function audioSavePos(a, force = false) {
    const key = audioPlayer.key;
    if (!a || !key || audioPlayer.el !== a || a.ended || a.error) return;
    const t = a.currentTime;
    if (!Number.isFinite(t) || t <= 0) return;
    if (!force && Math.abs(t - audioPlayer.saved) < AUDIO_POS_SAVE_EVERY_S) return;
    audioPlayer.saved = t;
    audioPosWrite(key, t, a.duration);
  }

  /** The section starts of `item` when they are one rising number per section, else null (no jump controls). */
  function audioChapters(item) {
    const secs = item && Array.isArray(item.audio_sections) ? item.audio_sections : null;
    const n = item && Array.isArray(item.sections) ? item.sections.length : 0;
    if (!secs || !n || secs.length !== n) return null;
    const out = [];
    let prev = 0;
    for (const [i, s] of secs.entries()) {
      const v = s ? s.start_s : null;
      if (!s || s.index !== i || typeof v !== 'number' || !Number.isFinite(v) || v < prev || (i === 0 && v !== 0)) return null;
      out.push(v);
      prev = v;
    }
    return out;
  }
  /** The section playing at second `t`: the last whose start has been reached (ties: the later one). */
  function audioSectionAt(starts, t) {
    let at = 0;
    for (let i = 0; i < starts.length; i++) if (starts[i] <= t + AUDIO_SECTION_SLACK_S) at = i;
    return at;
  }
  const audioHeadingText = (sec) => mdInline(String(sec?.heading ?? '')).map(n => n.textContent).join('');
  /** The section the player is in for `item`, or -1 when this debrief is not the one loaded or has no sections. */
  function audioCurrentSection(item) {
    const starts = audioChapters(item);
    const a = audioPlayer.key === audioKey(item) ? audioPlayer.el : null;
    if (!starts || !a || (a.paused && !(a.currentTime > 0))) return -1;
    return audioSectionAt(starts, a.currentTime);
  }
  const PLAY_GLYPH = '<path d="M8 5.5v13l11-6.5z" fill="currentColor" stroke="none" />';
  const PAUSE_GLYPH = '<path d="M8 5.5v13M16 5.5v13" stroke-width="3.2" />';
  const RING_R = 20;
  const RING_C = 2 * Math.PI * RING_R;

  const audioKey = (item) => `${item.debrief_date}|${item.kind}|${item.slot}`;

  function audioUrl(item) {
    const q = new URLSearchParams({ date: item.debrief_date, kind: item.kind, slot: item.slot });
    return `${API_BASE}/debrief/audio?${q}`;
  }

  /** "6:05" — whole seconds, minutes unbounded. Unknown is '0:00' for an elapsed time, never a dash. */
  function audioClock(s) {
    const n = Number.isFinite(s) && s > 0 ? Math.floor(s) : 0;
    return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}`;
  }

  function audioNotify() {
    for (const fn of [...audioPlayer.listeners]) {
      if (!fn()) audioPlayer.listeners.delete(fn);      // its control left the page
    }
    syncMiniPlayer();
  }

  function audioStop() {
    if (telemetry.audio.source === 'debrief') telemetryAudioFlush({ keepPlaying: false });
    const a = audioPlayer.el;
    if (a) {
      audioSavePos(a, true);                             // leaving this debrief: remember where it was
      a.pause();
      a.removeAttribute('src');
      try { a.load(); } catch { /* nothing to release */ }
    }
    audioPlayer.key = null;
    audioPlayer.el = null;
    audioPlayer.item = null;
    audioPlayer.failed = false;
    audioPlayer.resumed = null;
    audioPlayer.saved = -Infinity;
    audioPlayer.section = -1;
    if (window.__lifeos_audio === a) window.__lifeos_audio = null;
    syncMiniPlayer();
  }

  /** Floating mini-player shown when listening away from Debrief. Hidden when idle or on Debrief. */
  function syncMiniPlayer() {
    const bar = $('#mini-player');
    const shell = $('#app-root');
    if (!bar) return;
    const a = audioPlayer.el;
    const item = audioPlayer.item;
    const active = !!a && !!item && !a.ended && (!a.paused || a.currentTime > 0);
    const show = active && state.tab !== 'debrief';
    bar.hidden = !show;
    if (shell) shell.classList.toggle('has-mini', show);
    if (!show) return;
    const playing = !a.paused && !a.ended;
    const here = audioCurrentSection(item);
    const secTitle = here >= 0 ? audioHeadingText(item.sections[here]) : audioClock(a.currentTime);
    const what = String(debriefKindLabel(item)).toLowerCase();
    bar.dataset.state = playing ? 'playing' : 'paused';
    bar.replaceChildren(
      el('button', {
        class: 'mini-player__go', type: 'button', dataset: { miniOpen: '' },
        'aria-label': 'Return to debrief player',
        on: { click: () => setTab('debrief') },
      }, [
        el('span', { class: 'mini-player__title', text: debriefTitle(item, state.views.debrief?.data?.today) }),
        el('span', { class: 'mini-player__sub', text: secTitle }),
      ]),
      el('button', {
        class: 'mini-player__btn mini-player__join', type: 'button', dataset: { miniJoin: '' },
        'aria-label': 'Join briefing with voice',
        on: { click: () => openJoinSheet(item) },
      }, [icon(MIC_GLYPH, 18)]),
      el('button', {
        class: 'mini-player__btn', type: 'button', dataset: { miniToggle: '' },
        'aria-label': playing ? `Pause the ${what}` : `Play the ${what}`,
        'aria-pressed': String(playing),
        on: { click: () => audioToggle(item) },
      }, [icon(playing ? PAUSE_GLYPH : PLAY_GLYPH, 18)]),
      el('button', {
        class: 'mini-player__close', type: 'button', dataset: { miniStop: '' },
        'aria-label': 'Stop playback',
        on: { click: () => audioStop() },
      }, [icon('<path d="M6 6l12 12M18 6L6 18" />', 18)]),
    );
  }

  /** The lock-screen / headset side of the player. Previous / next track are the previous / next SECTION. */
  function audioMediaSession(a) {
    try {
      if (!('mediaSession' in navigator)) return;
      const ms = navigator.mediaSession;
      const item = audioPlayer.item;
      const starts = audioChapters(item);
      const act = (name, fn) => { try { ms.setActionHandler(name, fn); } catch { /* an action this browser lacks */ } };
      const here = starts ? audioSectionAt(starts, a.currentTime || 0) : -1;
      ms.metadata = new MediaMetadata({
        title: here >= 0 ? audioHeadingText(item.sections[here]) : debriefTitle(item, state.views.debrief?.data?.today),
        artist: debriefTitle(item, state.views.debrief?.data?.today), album: 'lifeos' });
      act('play', () => { a.play().catch(() => {}); });
      act('pause', () => { a.pause(); });
      act('seekto', (d) => { if (d && Number.isFinite(d.seekTime)) { a.currentTime = Math.max(0, d.seekTime); audioNotify(); } });
      act('seekbackward', (d) => { a.currentTime = Math.max(0, a.currentTime - (d && d.seekOffset > 0 ? d.seekOffset : AUDIO_SEEK_STEP_S)); audioNotify(); });
      act('seekforward', (d) => { a.currentTime = a.currentTime + (d && d.seekOffset > 0 ? d.seekOffset : AUDIO_SEEK_STEP_S); audioNotify(); });
      act('previoustrack', starts ? () => audioStep(-1) : null);
      act('nexttrack', starts ? () => audioStep(1) : null);
    } catch { /* lock-screen controls are a bonus, never a requirement */ }
  }

  /** Move to the previous (-1) or next (+1) section. "Previous" restarts the current section when it is more
   *  than 3 s in, as a media player's does. Stays paused or playing as it was. */
  function audioStep(dir) {
    const a = audioPlayer.el;
    const starts = audioChapters(audioPlayer.item);
    if (!a || !starts) return;
    const here = audioSectionAt(starts, a.currentTime);
    let target = null;
    if (dir > 0) {
      const next = starts.findIndex((s, i) => i > here && s > starts[here]);
      if (next >= 0) target = starts[next];
    } else if (a.currentTime - starts[here] > AUDIO_RESUME_BACK_S || here === 0) {
      target = starts[here];
    } else {
      let j = here - 1;
      while (j > 0 && starts[j] === starts[here]) j--;
      target = starts[j];
    }
    if (target === null) return;
    audioPlayer.resumed = null;
    a.currentTime = target;
    audioNotify();
  }

  /** Keep the lock-screen title on the section being heard and auto-follow in Listen mode. */
  function audioTrackSection(a) {
    const starts = audioChapters(audioPlayer.item);
    const here = starts ? audioSectionAt(starts, a.currentTime) : -1;
    if (here === audioPlayer.section) return;
    audioPlayer.section = here;
    if (here >= 0) {
      audioMediaSession(a);
      const follow = audioPlayer.follow === null ? audioFollowRead() : audioPlayer.follow;
      if (follow && state.tab === 'debrief' && state.debriefMode === 'listen') {
        scrollDebriefTo(here);
      }
    }
  }

  /** Make the one <audio>. `opts.resume: false` starts where it is told, not where you were. */
  function audioOpen(item, opts = {}) {
    audioStop();
    const a = new Audio();
    const key = audioKey(item);
    const rate = audioPlayer.rate || audioRateRead();
    audioPlayer.rate = rate;
    a.preload = 'auto';
    a.playbackRate = rate;
    a.src = audioUrl(item);
    audioPlayer.key = key;
    audioPlayer.el = a;
    audioPlayer.item = item;
    audioHookPage();
    const back = opts.resume === false ? null : audioResumePoint(key);
    if (back !== null) {
      audioPlayer.resumed = { key, at: back };
      try { a.currentTime = Math.max(0, back - AUDIO_RESUME_BACK_S); } catch { /* set again when the length is known */ }
    }
    for (const ev of AUDIO_EVENTS) {
      a.addEventListener(ev, () => {
        if (audioPlayer.el !== a) return;
        if (ev === 'error') {
          audioPlayer.failed = true;
          showToast('That debrief could not be played just now. The text is all still here.');
        }
        if (ev === 'playing') {
          audioPlayer.failed = false;
          telemetryAudioStart('debrief', telemetryDebriefRef(audioPlayer.item), a);
        }
        if (ev === 'loadedmetadata' && audioPlayer.resumed && Number.isFinite(a.duration)
            && a.duration - audioPlayer.resumed.at <= AUDIO_POS_EDGE_S) {
          a.currentTime = 0;                              // the length says it was all but over: start again
          audioPlayer.resumed = null;
        }
        if (ev === 'timeupdate' || ev === 'seeked') { audioSavePos(a); audioTrackSection(a); }
        if (ev === 'pause') {
          audioSavePos(a, true);
          if (telemetry.audio.source === 'debrief') telemetryAudioFlush({ keepPlaying: false });
        }
        if (ev === 'ended') {
          if (telemetry.audio.source === 'debrief') telemetryAudioFlush({ keepPlaying: false });
          audioPosClear(key);
          audioPlayer.resumed = null;
        }
        audioNotify();
      });
    }
    window.__lifeos_audio = a;                           // the harness reads currentTime from it
    audioMediaSession(a);
    return a;
  }

  /** Leaving the page (a swipe-away, a lock, a reload) is when a position is most likely to be lost. */
  function audioHookPage() {
    if (audioPlayer.hooked) return;
    audioPlayer.hooked = true;
    const save = () => audioSavePos(audioPlayer.el, true);
    window.addEventListener('pagehide', save);
    document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') save(); });
  }

  function audioPlayFailed(a) {
    if (audioPlayer.el !== a) return;
    audioPlayer.failed = true;
    showToast('That debrief could not be played just now. The text is all still here.');
    audioNotify();
  }

  function audioToggle(item) {
    let a = audioPlayer.key === audioKey(item) ? audioPlayer.el : null;
    if (!a || a.error) a = audioOpen(item);              // another debrief, or a failed load: start clean
    audioPlayer.item = item;
    if (a.paused || a.ended) {
      if (a.ended) { a.currentTime = 0; audioPlayer.resumed = null; }
      audioPlayer.failed = false;
      a.play().catch(() => audioPlayFailed(a));
    } else {
      a.pause();
    }
    audioNotify();
  }

  /** "Play from here": start (or seek) the audio at section `i`. Not a resume: it goes where it is told. */
  function audioPlayFrom(item, i) {
    const starts = audioChapters(item);
    if (!starts || !(i >= 0 && i < starts.length)) return;
    let a = audioPlayer.key === audioKey(item) ? audioPlayer.el : null;
    if (!a || a.error) a = audioOpen(item, { resume: false });
    audioPlayer.item = item;
    audioPlayer.resumed = null;
    audioPlayer.failed = false;
    a.currentTime = starts[i];
    audioPlayer.section = -1;
    telemetryAction('audio_play_from', telemetryDebriefRef(item), { section_index: i });
    if (a.paused || a.ended) a.play().catch(() => audioPlayFailed(a));
    audioNotify();
  }

  /** "Start over": from the top, and forget the saved position. */
  function audioStartOver(item) {
    const a = audioPlayer.key === audioKey(item) ? audioPlayer.el : null;
    audioPosClear(audioKey(item));
    audioPlayer.resumed = null;
    audioPlayer.saved = -Infinity;
    if (a) a.currentTime = 0;
    audioNotify();
  }

  /**
   * The play control for a debrief, or null when the payload does not say it has audio. Two shapes of
   * one thing: `card` is a 44 px round button whose rim is the progress (Today has no room for a bar:
   * W-49 holds the card to 360 px), `read` is the full control for the reading view: the button, a
   * seek bar (a real <input type=range>, 44 px tall) and elapsed/total. Both are views of
   * `audioPlayer`, so they agree with each other and survive a repaint.
   */
  function debriefAudioControl(item, variant = 'read') {
    if (!item || item.has_audio !== true || !item.debrief_date || !item.kind || !item.slot) return null;
    const key = audioKey(item);
    const compact = variant === 'card';
    const what = String(debriefKindLabel(item)).toLowerCase();
    const glyph = el('span', { class: 'debrief-audio__glyph', 'aria-hidden': 'true' });
    const btn = el('button', {
      class: 'debrief-audio__btn', type: 'button', dataset: { debriefAudioToggle: '' },
      on: { click: () => audioToggle(item) },
    }, [glyph]);
    let ringBar = null;
    let ring = null;
    let seek = null;
    let time = null;
    let resumed = null;
    let resumedText = null;
    let now = null;
    let tools = null;
    let rateBtn = null;
    let dragging = false;
    if (compact) {
      const ns = 'http://www.w3.org/2000/svg';
      ring = document.createElementNS(ns, 'svg');
      ring.setAttribute('viewBox', '0 0 44 44');
      ring.setAttribute('class', 'debrief-audio__ring');
      ring.setAttribute('aria-hidden', 'true');
      const track = document.createElementNS(ns, 'circle');
      ringBar = document.createElementNS(ns, 'circle');
      for (const [c, cls] of [[track, 'debrief-audio__track'], [ringBar, 'debrief-audio__bar']]) {
        c.setAttribute('cx', '22'); c.setAttribute('cy', '22'); c.setAttribute('r', String(RING_R));
        c.setAttribute('class', cls);
        ring.append(c);
      }
      ringBar.setAttribute('stroke-dasharray', String(RING_C));
      ringBar.setAttribute('stroke-dashoffset', String(RING_C));
      btn.prepend(ring);
    } else {
      seek = el('input', {
        class: 'debrief-audio__seek', type: 'range', min: '0', max: '1000', step: '1', value: '0',
        disabled: true, 'aria-label': 'Seek within the debrief', dataset: { debriefAudioSeek: '' },
      });
      time = el('span', { class: 'meta debrief-audio__time', text: '0:00', dataset: { debriefAudioTime: '' } });
      const drop = () => { dragging = false; };
      seek.addEventListener('pointerdown', () => { dragging = true; });
      seek.addEventListener('pointerup', drop);
      seek.addEventListener('pointercancel', drop);
      seek.addEventListener('change', drop);
      seek.addEventListener('input', () => {
        const a = audioPlayer.key === key ? audioPlayer.el : null;
        if (a && Number.isFinite(a.duration) && a.duration > 0) {
          a.currentTime = (Number(seek.value) / 1000) * a.duration;
          audioPlayer.resumed = null;
          audioNotify();
        }
      });
      const rateCur = audioPlayer.rate || audioRateRead();
      rateBtn = el('button', {
        class: 'debrief-audio__tool debrief-audio__rate', type: 'button',
        text: audioRateLabel(rateCur),
        'aria-label': `Playback speed ${audioRateLabel(rateCur)}`,
        dataset: { debriefAudioRate: '' },
        on: { click: () => audioRateCycle() },
      });
      tools = el('div', { class: 'debrief-audio__tools' }, [
        el('button', {
          class: 'debrief-audio__tool', type: 'button', text: '-15s',
          'aria-label': 'Rewind 15 seconds', dataset: { debriefAudioBack: '' },
          on: { click: () => audioSkip(-AUDIO_SKIP_S) },
        }),
        el('button', {
          class: 'debrief-audio__tool', type: 'button', text: '+15s',
          'aria-label': 'Forward 15 seconds', dataset: { debriefAudioFwd: '' },
          on: { click: () => audioSkip(AUDIO_SKIP_S) },
        }),
        rateBtn,
      ]);
      // W-52: "Resumed at 3:12 · Start over" and, once there are sections, the one being heard
      resumedText = el('span', { class: 'meta', dataset: { debriefAudioResumedText: '' } });
      resumed = el('div', { class: 'debrief-audio__resumed', hidden: true, dataset: { debriefAudioResumed: '' } }, [
        resumedText,
        el('button', {
          class: 'btn btn--ghost debrief-audio__startover', type: 'button', text: 'Start over',
          dataset: { debriefAudioStartOver: '' }, on: { click: () => audioStartOver(item) },
        }),
      ]);
      now = el('p', { class: 'meta debrief-audio__now', hidden: true, dataset: { debriefAudioNow: '' } });
    }
    const root = el('div', {
      class: `debrief-audio debrief-audio--${variant}`, dataset: { debriefAudio: variant, state: 'idle' },
    }, [btn, seek, time, tools, resumed, now]);

    const paint = () => {
      const a = audioPlayer.key === key ? audioPlayer.el : null;
      const dur = a && Number.isFinite(a.duration) && a.duration > 0 ? a.duration : 0;
      const cur = a ? a.currentTime : 0;
      const frac = dur ? Math.min(1, Math.max(0, cur / dur)) : 0;
      const playing = !!a && !a.paused && !a.ended;
      const stalled = playing && a.readyState < 3;
      const failed = !!a && audioPlayer.failed;
      const st = failed ? 'error' : stalled ? 'loading' : playing ? 'playing' : (a && cur > 0 && !a.ended) ? 'paused' : 'idle';
      root.dataset.state = st;
      glyph.replaceChildren(icon(playing ? PAUSE_GLYPH : PLAY_GLYPH, compact ? 18 : 22));
      btn.setAttribute('aria-pressed', String(playing));
      btn.setAttribute('aria-label', failed ? `Play the ${what} again`
        : playing ? `Pause the ${what}` : `Play the ${what}`);
      if (ringBar) {
        ringBar.setAttribute('stroke-dashoffset', String(RING_C * (1 - frac)));
        btn.dataset.progress = String(Math.round(frac * 100));
      }
      if (seek) {
        seek.disabled = !dur;
        if (!dragging) seek.value = String(Math.round(frac * 1000));
        seek.style.setProperty('--p', `${(Number(seek.value) / 10).toFixed(1)}%`);
        seek.setAttribute('aria-valuetext', dur ? `${audioClock(cur)} of ${audioClock(dur)}` : audioClock(cur));
        time.textContent = dur ? `${audioClock(cur)} / ${audioClock(dur)}` : audioClock(cur);
        if (rateBtn) {
          const rNow = audioPlayer.rate || audioRateRead();
          rateBtn.textContent = audioRateLabel(rNow);
          rateBtn.setAttribute('aria-label', `Playback speed ${audioRateLabel(rNow)}`);
        }
        const r = a && audioPlayer.resumed && audioPlayer.resumed.key === key ? audioPlayer.resumed : null;
        resumed.hidden = !r;
        if (r) resumedText.textContent = `Resumed at ${audioClock(r.at)} · `;
        const here = audioCurrentSection(item);
        now.hidden = here < 0;
        if (here >= 0) {
          now.replaceChildren(`Section ${here + 1} of ${item.sections.length} · `,
            ...mdInline(String(item.sections[here]?.heading ?? '')));
        }
      }
    };
    paint();
    audioPlayer.listeners.add(() => (root.isConnected ? (paint(), true) : false));
    return root;
  }

  /**
   * The sentences the payload itself supplies about what is old or late: when the debrief is not
   * today's, say so with its date; then each `missing_today[].note` verbatim ("Today's catch-up
   * has not arrived — expected by 3:30 pm"). Never a number or a date the payload did not send.
   */
  function debriefNotes(payload, item) {
    const out = [];
    if (item && item.is_today !== true) {
      const when = debriefDay(item.debrief_date, payload?.today, false);
      out.push(el('p', {
        class: 'state state--note debrief__note', dataset: { debriefNote: 'old' },
        text: when ? `This is the last debrief, from ${when}.` : 'This is not today’s debrief.',
      }));
    }
    const missing = Array.isArray(payload?.missing_today) ? payload.missing_today : [];
    for (const m of missing) {
      if (m && typeof m.note === 'string' && m.note.trim()) {
        out.push(el('p', {
          class: 'state state--note debrief__note', dataset: { debriefNote: 'missing' }, text: m.note.trim(),
        }));
      }
    }
    return out;
  }

  /**
   * W-50: inline Markdown as DOM nodes, for a debrief's prose, list items and headings. The wire text
   * is DATA: every node here is `createElement` / `createTextNode`, never `innerHTML`, so
   * `<img onerror=...>` in a section is shown as the characters it is. Supported: `**bold**` /
   * `__bold__` (strong), `*italic*` / `_italic_` (em), `` `code` `` (code), `[text](url)` and
   * `![alt](url)` (the TEXT only: wire data never becomes an anchor), `\*` escapes, and a newline
   * as a line break. A marker with no partner (`**` alone, `5 * 3`, a snake_case word) stays plain
   * text; it never swallows the rest of the line.
   */
  // The backtick, spelled out so that no literal one sits in this file's code: check_web's helper scan reads a pair of them as a string.
  const MD_TICK = '\x60';
  const MD_ESCAPABLE = '\\' + MD_TICK + '*_{}[]()#+-.!~>|';
  const mdWord = (c) => c !== undefined && /[\p{L}\p{N}_]/u.test(c);
  const mdSpace = (c) => c === undefined || /\s/.test(c);

  /** Index of the run that closes an opener whose content begins at `from`; -1 when nothing does. */
  function mdClose(src, from, mark) {
    const m = mark[0];
    for (let j = from; j < src.length; j++) {
      const c = src[j];
      if (c === '\\') { j++; continue; }
      if (c === MD_TICK) {                                 // a code span hides its markers
        const k = src.indexOf(MD_TICK, j + 1);
        if (k > 0) { j = k; continue; }
      }
      if (c !== m || mdSpace(src[j - 1])) continue;        // a closer follows a non-space
      if (mark.length === 2) {
        if (src[j + 1] !== m || (m === '_' && mdWord(src[j + 2]))) continue;
        let e = j;
        while (src[e + 2] === m) e++;                      // a run of three: the LAST two close
        return e;
      }
      if (src[j + 1] === m) { j++; continue; }             // a doubled run belongs to a strong inside
      if (src[j - 1] === m) continue;
      if (m === '_' && mdWord(src[j + 1])) continue;       // snake_case is not emphasis
      return j;
    }
    return -1;
  }

  function mdInline(src, spans) {
    const out = [];
    let buf = '';
    const text = () => {
      if (!buf) return;
      buf.split('\n').forEach((line, i) => {
        if (i) out.push(document.createElement('br'));
        if (line) out.push(document.createTextNode(line));
      });
      buf = '';
    };
    const wrap = (tag, inner) => { text(); out.push(el(tag, {}, mdInline(inner))); };
    let i = 0;
    while (i < src.length) {
      const c = src[i];
      if (c === '\\' && i + 1 < src.length && MD_ESCAPABLE.includes(src[i + 1])) { buf += src[i + 1]; i += 2; continue; }
      if (c === MD_TICK) {
        const k = src.indexOf(MD_TICK, i + 1);
        if (k > i + 1) { text(); out.push(el('code', { text: src.slice(i + 1, k) })); if (spans) spans.push([i, k + 1]); i = k + 1; continue; }
      }
      if (c === '[' || (c === '!' && src[i + 1] === '[')) {
        const at = c === '!' ? i + 1 : i;
        const m = /^\[([^\]\n]*)\]\(\s*[^)\s]*(?:\s+"[^"\n]*")?\s*\)/.exec(src.slice(at));
        if (m) { text(); out.push(...mdInline(m[1])); if (spans) spans.push([i, at + m[0].length]); i = at + m[0].length; continue; }
      }
      const open = (c === '*' || (c === '_' && !mdWord(src[i - 1])));
      if (open && src[i + 1] === c && !mdSpace(src[i + 2])) {
        const j = mdClose(src, i + 3, c + c);
        if (j > 0) { wrap('strong', src.slice(i + 2, j)); if (spans) spans.push([i, j + 2]); i = j + 2; continue; }
      }
      if (open && src[i + 1] !== c && !mdSpace(src[i + 1])) {
        const j = mdClose(src, i + 2, c);
        if (j > 0) { wrap('em', src.slice(i + 1, j)); if (spans) spans.push([i, j + 1]); i = j + 1; continue; }
      }
      buf += c;
      i += 1;
    }
    text();
    return out;
  }

  /**
   * W-51: one block of prose as its sentences, for the catch-up (Hermes writes it as a script to be
   * SPOKEN, so a section is a wall of sentences; the reading view shows each as a bullet). Nothing is
   * rewritten: the pieces are slices of `src`, so their text is `src` modulo the whitespace between them.
   * A stop (`.` `!` `?` `…`, with any closing quote/bracket/marker glued to it) ends a sentence only when
   *   - what follows is not a lower-case letter (`p.m. and`, `etc. then`, `Hmm... maybe`),
   *   - the word before a single `.` is not an abbreviation (`Dr.`, `Mr.`, `Mrs.`, `Ms.`, `St.`, `vs.`,
   *     `e.g.`, `i.e.`, `a.m.`, `p.m.`), an initial (`J.`), or `No.` ahead of a number,
   *   - and the stop is not inside a span `mdInline` makes whole (`**One. Two.**`, a code span, a link's text),
   *     so a node is never cut in two. A decimal or a time (`3.5`, `7:30`) has no space after its dot, so it
   *     is never a candidate. Under-splitting is the safe error: the text still all shows.
   */
  const SENT_ABBREV = new Set(['mr', 'mrs', 'ms', 'dr', 'st', 'vs', 'e.g', 'i.e', 'a.m', 'p.m']);
  const SENT_STOP = /[.!?…]+[)\]"'”’*_\x60]*(?=\s)/gu;

  function sentences(src) {
    const spans = [];
    mdInline(src, spans);
    const cuts = [];
    SENT_STOP.lastIndex = 0;
    let m;
    while ((m = SENT_STOP.exec(src))) {
      const end = m.index + m[0].length;
      const next = /\S/u.exec(src.slice(end));
      if (!next) break;                                    // trailing space only: nothing follows
      const after = next[0];
      if (/\p{Ll}/u.test(after)) continue;                 // a sentence starts with a capital, digit or mark
      if (spans.some(([a, b]) => end > a && end < b)) continue;
      const stop = /^[.!?…]+/u.exec(m[0])[0];
      if (stop === '.') {
        const word = (/[\p{L}][\p{L}.]*$/u.exec(src.slice(0, m.index)) || [''])[0];
        if (SENT_ABBREV.has(word.toLowerCase()) || /^\p{Lu}$/u.test(word)) continue;
        if (word.toLowerCase() === 'no' && /\d/.test(after)) continue;
      }
      cuts.push(end);
    }
    const out = [];
    let from = 0;
    for (const c of [...cuts, src.length]) {
      const piece = src.slice(from, c).trim();
      if (piece) out.push(piece);
      from = c;
    }
    return out;
  }

  /**
   * A debrief's text as elements (W-50: the Markdown Hermes writes, shown as formatted text):
   * paragraphs (a single newline is a line break, so verse and "label: value" stacks keep their
   * shape), "-" / "*" / "•" bullet lists and "1." / "1)" ordered lists with ONE level of nesting (an
   * item indented two or more spaces under another), "#" sub-headings, and inline formatting in all
   * of them (`mdInline`). A blank line ends a paragraph; a list carries on across a blank line.
   * W-51: with `opts.sentences` (a catch-up), a paragraph that has NO list or heading line in it and
   * holds two or more sentences is a `<ul>`, one `<li>` per sentence; a one-sentence paragraph stays a
   * `<p>`, and a paragraph with Markdown structure is shown exactly as before.
   */
  function debriefText(src, opts = {}) {
    const wrap = el('div', { class: 'debrief__text' });
    const lines = String(src ?? '').replace(/\t/g, '    ').split(/\r?\n/);
    // a blank-line block is plain prose when none of its lines is a list item or a heading
    const prose = new Array(lines.length).fill(false);
    if (opts.sentences) {
      for (let a = 0, b = 0; a < lines.length; a = b + 1) {
        b = a;
        while (b < lines.length && lines[b].trim()) b++;
        const block = lines.slice(a, b);
        const plain = block.length > 0 && block.every(l => !/^ *([-*•]|\d{1,3}[.)])\s+\S/.test(l) && !/^ {0,3}#{1,6}\s+/.test(l));
        for (let k = a; k < b; k++) prose[k] = plain;
      }
    }
    let para = [];
    let paraProse = false;    // the paragraph being gathered is a whole prose block (W-51)
    let list = null;          // the top-level <ul>/<ol> that the next item may join
    let last = null;          // the <li> a nested item or a wrapped line belongs to
    let gap = false;          // a blank line came since the last line
    const flush = () => {
      if (para.length) {
        const joined = para.join('\n');
        const bits = paraProse ? sentences(joined) : [];
        if (bits.length >= 2) {
          wrap.append(el('ul', { class: 'debrief__list debrief__list--sentences' },
            bits.map(b => el('li', {}, mdInline(b)))));
        } else {
          wrap.append(el('p', {}, mdInline(joined)));
        }
      }
      para = [];
      paraProse = false;
    };
    for (const [n, raw] of lines.entries()) {
      const line = raw.replace(/\s+$/, '');
      if (!line.trim()) { flush(); gap = true; continue; }
      const wasGap = gap;
      gap = false;
      const indent = /^ */.exec(line)[0].length;
      const li = /^ *([-*•]|\d{1,3}[.)])\s+(\S.*)$/.exec(line);
      if (li) {
        flush();
        const tag = /\d/.test(li[1]) ? 'ol' : 'ul';
        const item = el('li', {}, mdInline(li[2]));
        if (indent >= 2 && list && last) {                  // one level: deeper still joins the same sub-list
          let sub = last.lastElementChild;
          if (!sub || sub.tagName.toLowerCase() !== tag || !sub.classList.contains('debrief__list--nested')) {
            sub = el(tag, { class: 'debrief__list debrief__list--nested' });
            last.append(sub);
          }
          sub.append(item);
          continue;
        }
        if (!list || list.tagName.toLowerCase() !== tag || wrap.lastElementChild !== list) {
          list = el(tag, { class: 'debrief__list' });
          const n = li[1].replace(/\D/g, '');
          if (tag === 'ol' && Number(n) !== 1) list.setAttribute('start', n);
          wrap.append(list);
        }
        list.append(item);
        last = item;
        continue;
      }
      const h = /^ {0,3}#{1,6}\s+(.*)$/.exec(line);
      if (h) { flush(); list = null; last = null; wrap.append(el('h4', { class: 'debrief__sub' }, mdInline(h[1].trim()))); continue; }
      if (indent >= 2 && last && !para.length && !wasGap) {  // a wrapped line of the item above
        last.append(document.createElement('br'), ...mdInline(line.trim()));
        continue;
      }
      if (!para.length) { list = null; last = null; paraProse = prose[n]; }
      para.push(line.trim());
    }
    flush();
    return wrap;
  }

  const CHEVRON = '<path d="M9 6l6 6-6 6" />';

  /**
   * The open sections of one debrief IN THE READING VIEW (W-49 moved this off Today). Absent means
   * every section is open: "Read it all" reads it all. A reader's own toggles live here, so a
   * repaint (the 60 s poll) keeps them.
   */
  function debriefOpenSet(item, count) {
    if (!state.debriefOpen.has(item.id)) {
      state.debriefOpen.set(item.id, new Set(Array.from({ length: count }, (_, i) => i)));
    }
    return state.debriefOpen.get(item.id);
  }

  /** How many section rows Today lists before it says "+ N more sections" (W-49). */
  const DEBRIEF_ROWS_ON_TODAY = 4;

  /**
   * One section on Today: a one-line row with the heading and nothing else. No body text is
   * rendered here (W-49); the row opens the reading view at this section.
   */
  function debriefRow(sec, i) {
    return el('li', { class: 'debrief__section' }, [
      el('button', {
        class: 'debrief__row', type: 'button', dataset: { debriefRow: String(i) },
        on: { click: () => openDebrief('latest', null, i) },
      }, [
        el('span', { class: 'debrief__heading' }, mdInline(String(sec?.heading ?? ''))),
        el('span', { class: 'debrief__chev', 'aria-hidden': 'true' }, icon(CHEVRON, 18)),
      ]),
    ]);
  }

  /** The "Earlier today: Morning report" link, when the payload lists an earlier one. */
  function debriefEarlierLink(payload) {
    const e = Array.isArray(payload?.earlier_today) ? payload.earlier_today[0] : null;
    if (!e || !payload?.today) return null;
    return el('button', {
      class: 'btn btn--ghost debrief__earlier', type: 'button',
      dataset: { debriefEarlier: `${e.kind}:${e.slot}` },
      text: `Earlier today: ${debriefKindLabel(e)}`,
      on: { click: () => openDebrief('earlier', { date: payload.today, kind: e.kind, slot: e.slot }) },
    });
  }

  /**
   * Open the full-height reading view: the latest debrief, or the earlier one from today.
   * `at` is a section position (W-49): the view opens scrolled to that section, expanded. No
   * `at` opens it at the top. Every section starts open either way; the reader's own toggles
   * are the reading view's state from then on.
   */
  function openDebrief(which, earlier = null, at = null) {
    const wasDebrief = state.tab === 'debrief';
    if (which === 'earlier' && earlier) {
      state.debriefRead = 'debrief_earlier';
      state.debriefEarlier = earlier;
      delete state.views['debrief_earlier'];
    } else {
      state.debriefRead = 'debrief';
    }
    state.debriefMode = 'read';
    state.debriefOpen.clear();
    telemetryAction(
      at != null ? 'debrief_section_tap' : (which === 'earlier' ? 'debrief_earlier' : 'debrief_open'),
      at != null ? `section:${at}` : null,
      at != null ? { section_index: Number(at) } : null,
    );
    setTab('debrief');
    if (wasDebrief) VIEWS.debrief.load();
    if (at != null) scrollDebriefTo(at);
  }

  /** Scroll the page's one scroller so section `i` of the reading view sits at its top edge. */
  function scrollDebriefTo(i) {
    const main = $('#app-main');
    const target = main && main.querySelector(`.debrief-read__section[data-debrief-section="${i}"]`);
    if (!target) return;
    const top = target.getBoundingClientRect().top - main.getBoundingClientRect().top + main.scrollTop;
    main.scrollTop = Math.max(0, top - 8);
  }

  /** What stands where a debrief should be when there is none to show. */
  function debriefAbsent(box, view, retry) {
    if (view.error && !view.data) {
      box.append(el('div', { class: 'debrief__state', role: 'alert', dataset: { debriefState: 'error' } }, [
        el('h3', { class: 'debrief__title', text: 'The latest debrief could not be loaded' }),
        el('p', { class: 'state state--note', text: 'That is a gap, not a quiet day. Nothing here says nothing was written.' }),
        el('button', { class: 'btn btn--retry', type: 'button', text: 'Try again', on: { click: retry } }),
      ]));
      return;
    }
    if (view.loading && !view.data) {
      box.append(skeletons(2));
      return;
    }
    box.append(el('div', { class: 'debrief__state', role: 'status', dataset: { debriefState: 'none' } }, [
      el('h3', { class: 'debrief__title', text: 'No debrief yet' }),
      el('p', { class: 'state state--note',
                text: 'Nothing has arrived to read here. That is unknown, not a quiet day.' }),
    ]));
  }

  /**
   * The debrief card, directly under the greeting (W-46). Everything on it is from the payload:
   * the header from `kind`/`slot`/`debrief_date`/`written_at_utc`, the notes from
   * `missing_today`, the link from `earlier_today`. No plumbing words, no source names.
   */
  function debriefCard(view) {
    const box = el('section', { class: 'debrief', dataset: { debrief: '' }, 'aria-label': 'Latest debrief' });
    const payload = view.data;
    const item = Array.isArray(payload?.results) ? payload.results[0] : null;
    if (!item) {
      debriefAbsent(box, view, () => load('debrief'));
      return box;
    }
    box.dataset.debriefKind = String(item.kind);
    box.dataset.isToday = String(item.is_today === true);
    const sections = Array.isArray(item.sections) ? item.sections : [];
    // W-49: the card is an index. The header, one line on when it arrived (or, when it is not
    // today's, the payload's own notes), the section titles, and the way in. No section text.
    const clock = item.is_today === true ? debriefClock(item.written_at_utc) : null;
    // W-53: when the debrief asks things of the reader, this line says how many and how many are
    // answered ("Arrived 2:54 pm · 5 asks · 1 answered") in place of the section count — one line, so the
    // card keeps its measured height; the section list and "+ N more sections" below already count them.
    askViewReset();                 // a fresh visit to the reading view re-sorts the asks
    const asked = askSummary(item);
    const arrived = clock
      ? (asked ? `Arrived ${clock} · ${asked}`
               : `Arrived ${clock} · ${sections.length} ${sections.length === 1 ? 'section' : 'sections'}`)
      : asked;
    box.append(el('header', { class: 'debrief__head' }, [
      el('h3', { class: 'debrief__title', text: debriefTitle(item, payload.today) }),
      arrived ? el('p', { class: 'meta debrief__arrived', text: arrived }) : null,
    ]));
    box.append(...debriefNotes(payload, item));
    const indexed = sections.map((s, idx) => ({ s, idx }));
    const scoped = state.pillar ? indexed.filter(x => pillarMatches(x.s, state.pillar)) : indexed;
    const listed = scoped.slice(0, DEBRIEF_ROWS_ON_TODAY);
    const more = scoped.length - listed.length;
    if (listed.length) {
      box.append(el('ul', { class: 'debrief__sections' }, listed.map(x => debriefRow(x.s, x.idx))));
    } else if (state.pillar && sections.length) {
      box.append(el('p', {
        class: 'state state--note',
        dataset: { debriefPillarEmpty: state.pillar },
        text: `No ${pillarInfo(state.pillar).label} sections in this debrief (${sections.length} in other pillars).`,
      }));
    } else {
      box.append(el('p', { class: 'state state--note', text: 'This debrief has no sections to read.' }));
    }
    box.append(el('div', { class: 'debrief__bar' }, [
      debriefAudioControl(item, 'card'),
      more > 0
        ? el('button', {
            class: 'btn btn--ghost debrief__more', type: 'button', dataset: { debriefMore: '' },
            text: `+ ${more} more ${more === 1 ? 'section' : 'sections'}`,
            on: { click: () => openDebrief('latest', null, scoped[listed.length].idx) },
          })
        : null,
      el('button', {
        class: 'btn btn--ghost debrief__readall', type: 'button', dataset: { debriefReadAll: '' },
        text: 'Read it all', 'aria-label': 'Read the whole debrief',
        on: { click: () => openDebrief('latest') },
      }),
    ]));
    const earlier = debriefEarlierLink(payload);
    if (earlier) box.append(el('div', { class: 'debrief__foot' }, [earlier]));
    return box;
  }

  /**
   * One section of the reading view: its heading is a 44 px toggle, its text is the whole payload
   * text. Open by default; a toggle changes `state.debriefOpen` and the DOM in place (no repaint, so
   * the button keeps focus and the page keeps its scroll position).
   */
  function debriefReadSection(item, sec, i, count) {
    const open = debriefOpenSet(item, count);
    const bodyId = `debrief-${item.id}-${i}`;
    const isOpen = open.has(i);
    const body = debriefText(sec?.text, { sentences: item?.kind === 'catchup' });   // W-51
    debriefAsksMark(body, item, i);          // W-53: the sentences the debrief asks of the reader
    body.id = bodyId;
    body.hidden = !isOpen;
    const pTag = pillarTag(sec?.pillar);
    const btn = el('button', {
      class: 'debrief-read__toggle', type: 'button',
      'aria-expanded': String(isOpen), 'aria-controls': bodyId,
    }, [
      el('span', { class: 'debrief-read__heading' }, mdInline(String(sec?.heading ?? ''))),
      el('span', { class: 'debrief__chev', 'aria-hidden': 'true' }, icon(CHEVRON, 18)),
    ]);
    // W-52: with audio and one start per section, each heading carries a 44 px "Play from here"
    const jump = item?.has_audio === true && audioChapters(item)
      ? el('button', {
          class: 'debrief-read__jump', type: 'button', dataset: { debriefJump: String(i) },
          'aria-label': `Play from here: ${audioHeadingText(sec)}`, title: 'Play from here',
          on: { click: () => audioPlayFrom(item, i) },
        }, [icon(PLAY_GLYPH, 18)])
      : null;
    const box = el('section', {
      class: 'debrief-read__section',
      dataset: { debriefSection: String(i), open: String(isOpen), pillar: pillarKeyOf(sec) },
      'aria-current': audioCurrentSection(item) === i ? 'true' : null,
      on: {
        click: (ev) => {
          if (state.debriefMode !== 'listen') return;
          if (ev.target.closest('button, a')) return;
          if (item?.has_audio === true && audioChapters(item)) audioPlayFrom(item, i);
        },
      },
    }, [
      el('h3', { class: 'reading__section' }, [btn, jump]),
      pTag ? el('div', { class: 'debrief-read__pillar' }, [pTag]) : null,
      body,
    ]);
    btn.addEventListener('click', () => {
      const set = debriefOpenSet(item, count);
      const now = !set.has(i);
      if (now) set.add(i); else set.delete(i);
      btn.setAttribute('aria-expanded', String(now));
      body.hidden = !now;
      box.dataset.open = String(now);
    });
    return box;
  }

  /* -------------------------------------------------------------------------
     8c. Asked of you (W-53) — what a debrief asks of the reader, checked off or corrected
     -------------------------------------------------------------------------
     `item.asks` is `[{id, section_index, quote, kind, prompt, answer}]` from the payload (docs/16): the
     things the debrief asks the reader to do, decide, confirm or answer, found by a local model and
     checked by the importer (`quote` is a verbatim substring of its section). The reader answers each
     with Done / Not yet / That's wrong (+ a note), `POST /debrief/ask`, and can undo it. An ask that REPEATS
     an earlier one (W-56, `item.asks[].repeats`: `{ask_id, debrief, answer}`, the earlier ask's own latest answer)
     arrives already answered when that answer is Done or Wrong ("You said done on Mon 2 Nov"), and says "asked
     before" when it was Not yet; "Not the same thing" (`POST /debrief/ask/break`) removes the link. A carried
     answer is NEVER written as this ask's own: it is read from `repeats` on every draw. Everything
     here is DATA rendered as text: `createElement` / `createTextNode` / `textContent` only, so a prompt,
     a quote or a note that looks like markup is shown as the characters it is. */
  const ASK_KINDS = new Set(['do', 'reply', 'confirm', 'answer']);
  const ASK_ACTIONS = [
    { state: 'done', label: 'Done' },
    { state: 'not_yet', label: 'Not yet' },
    { state: 'discuss', label: 'Discuss' },
  ];
  const ASK_STATE_WORDS = { done: 'Done', not_yet: 'Not yet', wrong: 'Marked wrong' };
  const ASK_NOTE_MAX = 500;
  /** ask id -> its answer as this device last saw it from the server (an answer object, or null = cleared).
   *  The server's own `answer` on the payload is the start; this is what a POST has said since. */
  const askLocal = new Map();
  /** ask ids whose repeat link this device has broken ("Not the same thing") and the server has confirmed. */
  const askBroken = new Set();
  /** ask id -> { busy, error, noteOpen, draft }: the interaction state of one ask, kept across repaints. */
  const askUi = new Map();
  /** ask id -> { item, ask }: so one ask can be redrawn in place after its POST. */
  const askIndex = new Map();
  /** How many asks the list shows before "Show all n": real debriefs carry ~10 and each is ~190 px, so the
   *  full list would push the debrief's own text ~2,000 px down. */
  const ASK_SHOWN_FIRST = 3;
  /** debrief id -> { key, order, shown, expanded }. `order` is the unanswered asks first, then the answered,
   *  each in the debrief's own order, FROZEN when the list is first drawn: answering an ask changes its
   *  state in place and never re-sorts, so nothing jumps under a thumb. It is dropped when Today is drawn
   *  again (`askViewReset`) and whenever the debrief's asks change. */
  const askView = new Map();
  const askViewReset = () => askView.clear();

  function askViewOf(item, asks) {
    const key = asks.map(a => a.id).join(',');
    let v = askView.get(item.id);
    if (!v || v.key !== key) {
      const open = asks.filter(a => !askSettled(a));
      const done = asks.filter(a => askSettled(a));
      const order = [...open, ...done].map(a => a.id);
      v = { key, order, shown: new Set(order.slice(0, ASK_SHOWN_FIRST)), expanded: false };
      askView.set(item.id, v);
    }
    return v;
  }

  /** A prompt and a quote that say the same thing (ignoring case, whitespace, Markdown marks, the quote marks
   *  and the punctuation round the ends) are one thing: only the prompt is shown. */
  const askSameText = (a, b) => {
    const key = (x) => String(x).replace(/[*_\x60]/g, '').replace(/\s+/g, ' ').trim().toLowerCase()
      .replace(/^[\s"'“”‘’.,;:!?…—–-]+|[\s"'“”‘’.,;:!?…—–-]+$/g, '');
    return key(a) === key(b);
  };

  const askUiOf = (id) => {
    if (!askUi.has(id)) askUi.set(id, { busy: false, error: null, noteOpen: false, draft: '' });
    return askUi.get(id);
  };

  const askIsAnswer = (a) => !!a && typeof a === 'object' && ASK_STATE_WORDS[a.state] !== undefined;

  /** The asks of a debrief that are well formed; anything else on the wire is ignored, not rendered. */
  function debriefAsks(item) {
    const list = Array.isArray(item?.asks) ? item.asks : [];
    return list.filter(a => a && typeof a.id === 'string' && a.id && typeof a.prompt === 'string' && a.prompt
      && typeof a.quote === 'string' && Number.isInteger(a.section_index) && a.section_index >= 0
      && ASK_KINDS.has(a.kind));
  }

  /** The answer an ask shows right now: what a POST said on this device, else the payload's. */
  function askAnswer(ask) {
    if (askLocal.has(ask.id)) return askLocal.get(ask.id);
    return askIsAnswer(ask.answer) ? ask.answer : null;
  }

  /** The earlier ask this one repeats, as `{ id, debrief, answer }` (the earlier ask's own latest answer, or null),
   *  or null: no link, a link this device broke, or a `repeats` that is not well formed (ignored, not rendered). */
  function askRepeats(ask) {
    const r = ask.repeats;
    if (askBroken.has(ask.id) || !r || typeof r !== 'object' || typeof r.ask_id !== 'string' || !r.ask_id) return null;
    const d = r.debrief;
    if (!d || typeof d !== 'object' || typeof d.date !== 'string') return null;
    return { id: r.ask_id, debrief: d, answer: askIsAnswer(r.answer) ? r.answer : null };
  }

  /** The earlier ask's answer when this ask has none of its own and its link stands: `{ answer, link }`, else null.
   *  It is the TWIN's answer, shown as such; it is never copied into `ask.answer`. */
  function askCarried(ask) {
    if (askAnswer(ask) !== null) return null;
    const link = askRepeats(ask);
    return link && link.answer ? { answer: link.answer, link } : null;
  }

  /** Answered for the counts and the list's order: the reader's own answer, or an earlier Done / Wrong carried
   *  forward. A carried Not yet is still an open question. */
  function askSettled(ask) {
    if (askAnswer(ask) !== null) return true;
    const c = askCarried(ask);
    return !!c && c.answer.state !== 'not_yet';
  }

  /** The state an ask shows: its own answer's, else a carried Done / Wrong's, else 'open'. */
  function askShownState(ask) {
    const own = askAnswer(ask);
    if (own) return own.state;
    const c = askCarried(ask);
    return c && c.answer.state !== 'not_yet' ? c.answer.state : 'open';
  }

  /** "Mon 2 Nov": the day the earlier answer was given, in the reader's own time zone (contract §5). */
  function askDayWords(iso) {
    const d = parseUtc(iso);
    if (!d) return null;
    const p = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
      timeZone: 'America/Chicago', weekday: 'short', day: 'numeric', month: 'short',
    }).formatToParts(d).map(x => [x.type, x.value]));
    return `${p.weekday} ${p.day} ${p.month}`;
  }

  /** What the carried answer says, in words, with its day: "You said done on Mon 2 Nov". */
  function askCarriedWords(answer) {
    const day = askDayWords(answer.answered_at_utc);
    const on = day ? ` on ${day}` : '';
    if (answer.state === 'done') return `You said done${on}`;
    if (answer.state === 'wrong') return `You said that was wrong${on}`;
    return `Asked before \u2014 you said not yet${on}`;
  }

  /** { n, answered } for a debrief's asks. */
  function askCounts(item) {
    const asks = debriefAsks(item);
    return { n: asks.length, answered: asks.filter(a => askSettled(a)).length };
  }

  /** "5 asks · 1 answered" for Today, or null when nothing was asked (or the asks were never read). */
  function askSummary(item) {
    const { n, answered } = askCounts(item);
    return n > 0 ? `${n} ${n === 1 ? 'ask' : 'asks'} · ${answered} answered` : null;
  }

  /** Why a POST did not save, in words (never a status code on its own). */
  function askErrorWords(err) {
    if (err instanceof HttpError && err.status === 404) return 'This ask is no longer in the debrief.';
    if (err instanceof HttpError && err.status === 409) return 'This ask does not repeat an earlier one any more.';
    if (err instanceof HttpError && err.status === 422) return 'That could not be saved as written.';
    if (err instanceof HttpError && err.status === 503) return 'The answers could not be saved just now.';
    return 'There was no connection, so it was not saved.';
  }

  /** POST one answer. A failure says so and leaves the old answer exactly as it was. */
  async function answerAsk(ask, next, note = null) {
    const ui = askUiOf(ask.id);
    if (ui.busy) return;
    ui.busy = true;
    ui.error = null;
    redrawAsk(ask.id);
    try {
      const body = { ask_id: ask.id, state: next };
      if (note) body.note = note;
      const res = await apiPost('/debrief/ask', body);
      telemetryAction('ask_answer', `ask:${ask.id}`);
      const saved = res && Array.isArray(res.results) ? res.results[0]?.answer : undefined;
      if (saved === undefined) throw new HttpError(0, 'the answer came back without its result', null);
      askLocal.set(ask.id, askIsAnswer(saved) ? saved : null);
      ui.noteOpen = false;
      ui.draft = '';
      if (next !== 'open') revealNextAsk(ask.id);
    } catch (err) {
      ui.error = `${askErrorWords(err)} It still shows what it showed before.`;
    } finally {
      ui.busy = false;
      redrawAsk(ask.id);
      syncAskViews();
    }
  }

  /** "Not the same thing": POST the break. Only a confirmed 200 (or a 409: the server has no link either) drops the
   *  link here; a failure says so and leaves the card exactly as it was. */
  async function breakAskLink(ask) {
    const ui = askUiOf(ask.id);
    if (ui.busy) return;
    ui.busy = true;
    ui.error = null;
    redrawAsk(ask.id);
    try {
      let ok = false;
      try {
        const res = await apiPost('/debrief/ask/break', { ask_id: ask.id });
        telemetryAction('ask_break', `ask:${ask.id}`);
        ok = !!res && Array.isArray(res.results) && res.results[0]?.repeats === null;
        if (!ok) throw new HttpError(0, 'the break came back without its result', null);
      } catch (err) {
        if (!(err instanceof HttpError && err.status === 409)) throw err;
      }
      askBroken.add(ask.id);
    } catch (err) {
      ui.error = `${askErrorWords(err)} It still shows what it showed before.`;
    } finally {
      ui.busy = false;
      redrawAsk(ask.id);
      syncAskViews();
    }
  }

  /** The 44 px "Not the same thing" control of an ask whose link is showing. */
  function askBreakButton(ask, ui) {
    return el('button', {
      class: 'btn btn--ghost debrief-ask__break', type: 'button', text: 'Not the same thing',
      dataset: { askBreak: ask.id }, disabled: ui.busy,
      'aria-label': `Not the same thing as the earlier ask: ${ask.prompt}`,
      on: { click: () => breakAskLink(ask) },
    });
  }

  /** An ask answered by its earlier twin: the answer as the twin's, and the way to say it is not the same thing. */
  function askCarriedDone(ask, carried, ui) {
    return el('div', { class: 'debrief-ask__done debrief-ask__done--carried' }, [
      el('div', { class: 'debrief-ask__result' }, [
        el('span', { class: 'debrief-ask__chip', text: ASK_STATE_WORDS[carried.answer.state] }),
        el('span', { class: 'debrief-ask__carried', dataset: { askCarriedWords: '' }, text: askCarriedWords(carried.answer) }),
      ]),
      askBreakButton(ask, ui),
    ]);
  }

  /** The answer controls, or the answered state with its undo. */
  function askControls(ask, ans, ui, item) {
    if (ans) {
      return el('div', { class: 'debrief-ask__done' }, [
        el('div', { class: 'debrief-ask__result' }, [
          el('span', { class: 'debrief-ask__chip', text: ASK_STATE_WORDS[ans.state] }),
          ans.note ? el('span', { class: 'debrief-ask__notetext', text: ans.note }) : null,
        ]),
        el('button', {
          class: 'btn btn--ghost debrief-ask__undo', type: 'button', text: 'Undo',
          dataset: { askUndo: ask.id }, disabled: ui.busy,
          'aria-label': `Undo your answer: ${ask.prompt}`,
          on: { click: () => answerAsk(ask, 'open') },
        }),
      ]);
    }
    return el('div', { class: 'debrief-ask__actions', role: 'group', 'aria-label': 'Your answer' },
      ASK_ACTIONS.map(a => el('button', {
        class: 'btn debrief-ask__btn', type: 'button', text: a.label,
        dataset: { askAction: a.state }, disabled: ui.busy,
        'aria-pressed': 'false', 'aria-label': `${a.label}: ${ask.prompt}`,
        on: {
          click: () => {
            if (a.state === 'discuss') {
              telemetryAction('ask_discuss', telemetryDebriefRef(item));
              openJoinSheet(item, { ask });
              return;
            }
            answerAsk(ask, a.state);
          },
        },
      })));
  }

  /** The note field "That's wrong" opens: optional words, at most 500 characters, Save / Cancel. */
  function askNoteEditor(ask, ui) {
    const area = el('textarea', {
      class: 'debrief-ask__field', rows: 3, maxlength: String(ASK_NOTE_MAX), placeholder: 'What was wrong? (optional)',
      'aria-label': `What was wrong about: ${ask.prompt}`, dataset: { askNote: ask.id },
      on: { input: () => { ui.draft = area.value; count.textContent = `${area.value.length} / ${ASK_NOTE_MAX}`; } },
    });
    area.value = ui.draft;
    const count = el('span', { class: 'meta debrief-ask__count', text: `${area.value.length} / ${ASK_NOTE_MAX}` });
    return el('div', { class: 'debrief-ask__noteform' }, [
      area,
      el('div', { class: 'debrief-ask__noterow' }, [
        count,
        el('button', {
          class: 'btn btn--ghost', type: 'button', text: 'Cancel', dataset: { askNoteCancel: ask.id }, disabled: ui.busy,
          on: { click: () => { ui.noteOpen = false; ui.draft = ''; redrawAsk(ask.id); } },
        }),
        el('button', {
          class: 'btn debrief-ask__save', type: 'button', text: 'Save', dataset: { askNoteSave: ask.id }, disabled: ui.busy,
          on: { click: () => answerAsk(ask, 'wrong', area.value.trim().slice(0, ASK_NOTE_MAX) || null) },
        }),
      ]),
    ]);
  }

  /** One ask in the list: what it asks, the sentence it came from, and the way to answer it. */
  function debriefAskItem(item, ask) {
    askIndex.set(ask.id, { item, ask });
    const ui = askUiOf(ask.id);
    const ans = askAnswer(ask);
    const carried = askCarried(ask);                       // the TWIN's answer, when this ask has none of its own
    const closed = carried && carried.answer.state !== 'not_yet';
    const dataset = { askId: ask.id, askState: askShownState(ask), askKind: ask.kind };
    if (carried) dataset.askCarried = carried.answer.state;
    return el('li', {
      class: 'debrief-ask', id: `ask-${ask.id}`, tabindex: '-1', 'aria-busy': String(ui.busy),
      dataset,
    }, [
      el('p', { class: 'debrief-ask__prompt', text: ask.prompt }),
      askSameText(ask.prompt, ask.quote) ? null
        : el('p', { class: 'debrief-ask__quote', title: ask.quote }, ['“', ...mdInline(ask.quote), '”']),
      carried && !closed ? el('p', { class: 'debrief-ask__carried', dataset: { askCarriedWords: '' }, text: askCarriedWords(carried.answer) }) : null,
      closed ? askCarriedDone(ask, carried, ui)
        : ui.noteOpen && !ans ? askNoteEditor(ask, ui) : askControls(ask, ans, ui, item),
      carried && !closed && !ui.noteOpen ? askBreakButton(ask, ui) : null,
      ui.busy ? el('p', { class: 'meta debrief-ask__saving', role: 'status', text: 'Saving…' }) : null,
      ui.error ? el('p', { class: 'state state--note debrief-ask__error', role: 'alert', dataset: { askError: ask.id }, text: ui.error }) : null,
    ]);
  }

  /** Redraw one ask in place (no repaint of the page, so scroll and the typing in other fields survive). */
  function redrawAsk(id, focusField = false) {
    const known = askIndex.get(id);
    const old = document.getElementById(`ask-${id}`);
    if (!known || !old) return;
    const had = old.contains(document.activeElement);
    const fresh = debriefAskItem(known.item, known.ask);
    old.replaceWith(fresh);
    if (focusField) fresh.querySelector('textarea')?.focus();
    else if (had) fresh.focus();
  }

  /** Counts in the list's header and the state on every mark in the text, after any answer changes. */
  function syncAskViews() {
    const first = askIndex.values().next().value;
    if (first) {
      const { n, answered } = askCounts(first.item);
      for (const h of document.querySelectorAll('[data-asks-answered]')) {
        h.textContent = answered ? `${answered} of ${n} answered` : '';
        h.hidden = !answered;
      }
    }
    for (const m of document.querySelectorAll('[data-ask-mark]')) {
      const known = askIndex.get(m.dataset.askMark);
      m.dataset.askState = known ? askShownState(known.ask) : 'open';
    }
  }

  /** Scroll the list item for an ask to the top of the page's one scroller, and focus it. */
  function goToAsk(id) {
    const main = $('#app-main');
    let target = document.getElementById(`ask-${id}`);
    if (!target && askIndex.has(id)) {                  // a marked sentence of an ask the list is not showing
      const v = askView.get(askIndex.get(id).item.id);
      if (v) { v.expanded = true; drawAskList(askIndex.get(id).item); }
      target = document.getElementById(`ask-${id}`);
    }
    if (!main || !target) return;
    const top = target.getBoundingClientRect().top - main.getBoundingClientRect().top + main.scrollTop;
    main.scrollTop = Math.max(0, top - 8);
    target.focus({ preventScroll: true });
  }

  /** The "Asked of you (n)" block at the top of the reading view, or one honest line when there is none. */
  function debriefAsksSection(item, isToday, filterPillar = null) {
    const allAsks = debriefAsks(item);
    askIndex.clear();
    if (!allAsks.length) {
      if (isToday !== true) return null;
      return el('p', { class: 'meta debrief-asks__none', dataset: { asksNone: item?.asks_extracted === true ? 'read' : 'unread' },
        text: item?.asks_extracted === true
          ? 'Nothing in this debrief asks anything of you.'
          : 'What this debrief asks of you has not been read yet.' });
    }
    const asks = filterPillar ? allAsks.filter(a => pillarMatches(a, filterPillar)) : allAsks;
    if (filterPillar && !asks.length) {
      return el('p', {
        class: 'meta debrief-asks__none',
        dataset: { asksPillarEmpty: filterPillar },
        text: `No asks in ${pillarInfo(filterPillar).label} (${allAsks.length} in other pillars).`,
      });
    }
    const n = asks.length;
    const answered = asks.filter(a => askSettled(a)).length;
    const done = el('span', { class: 'meta debrief-asks__answered', dataset: { asksAnswered: '' },
      text: answered ? `${answered} of ${n} answered` : '' });
    done.hidden = !answered;
    for (const a of asks) askIndex.set(a.id, { item, ask: a });
    const view = askViewOf(item, asks);
    const list = el('ul', { class: 'debrief-asks__list', id: `asks-list-${item.id}`, dataset: { asksList: '' } });
    const box = el('section', { class: 'debrief-asks', dataset: { debriefAsks: String(item.id) }, 'aria-label': 'Asked of you' }, [
      el('div', { class: 'debrief-asks__head' }, [
        el('h3', { class: 'debrief-asks__title reading__section', dataset: { asksTitle: '' }, text: `Asked of you (${n})` }),
        done,
      ]),
      list,
    ]);
    if (asks.length > ASK_SHOWN_FIRST) {
      box.append(el('button', {
        class: 'btn btn--ghost debrief-asks__toggle', type: 'button', dataset: { asksToggle: '' },
        'aria-controls': list.id,
        on: { click: () => { view.expanded = !view.expanded; drawAskList(item); if (!view.expanded) box.querySelector('[data-asks-toggle]').scrollIntoView({ block: 'nearest' }); } },
      }));
    }
    list.replaceChildren(...askRows(item, asks, view));
    syncAskToggle(box, asks, view);
    return box;
  }

  /** The list items to draw: all of them when expanded, else the ones shown, in the frozen order. */
  function askRows(item, asks, view) {
    const byId = new Map(asks.map(a => [a.id, a]));
    return view.order.filter(id => view.expanded || view.shown.has(id)).map(id => debriefAskItem(item, byId.get(id)));
  }

  function syncAskToggle(box, asks, view) {
    const t = box.querySelector('[data-asks-toggle]');
    if (!t) return;
    t.textContent = view.expanded ? 'Show fewer' : `Show all ${asks.length}`;
    t.setAttribute('aria-expanded', String(view.expanded));
  }

  /** Redraw the whole list for a debrief after it was expanded or collapsed (the frozen order is kept). */
  function drawAskList(item) {
    const box = document.querySelector('[data-debrief-asks]');
    const list = box && box.querySelector('[data-asks-list]');
    const asks = debriefAsks(item);
    const view = askViewOf(item, asks);
    if (!list) return;
    list.replaceChildren(...askRows(item, asks, view));
    syncAskToggle(box, asks, view);
  }

  /** After an ask is answered, bring the next unanswered one that the collapsed list is hiding in BELOW the
   *  items already there: nothing above it moves, so the reader's place is kept. */
  function revealNextAsk(id) {
    const known = askIndex.get(id);
    const view = known && askView.get(known.item.id);
    const list = document.querySelector('[data-asks-list]');
    if (!view || view.expanded || !list) return;
    const asks = debriefAsks(known.item);
    const byId = new Map(asks.map(a => [a.id, a]));
    const next = view.order.find(x => !view.shown.has(x) && !askSettled(byId.get(x)));
    if (!next) return;
    view.shown.add(next);
    const later = view.order.slice(view.order.indexOf(next) + 1).map(x => document.getElementById(`ask-${x}`)).find(Boolean);
    const li = debriefAskItem(known.item, byId.get(next));
    if (later) later.before(li); else list.append(li);
  }

  /** The text of every text node under `root` as one string with a map back to (node, offset): Markdown
   *  marks (`*`, `_`, the backtick) dropped and whitespace collapsed, the same way for the quote, so a quote
   *  that carries Markdown still finds its rendered words. A line break or a new block counts as a space. */
  function askFlatten(root) {
    const chars = [];
    const at = [];
    let lastBlock = null;
    let broke = false;
    const push = (ch, where) => {
      if (/\s/.test(ch)) {
        if (!chars.length || chars[chars.length - 1] === ' ') return;
        chars.push(' ');
        at.push(where);
        return;
      }
      if (ch === '*' || ch === '_' || ch === MD_TICK) return;
      chars.push(ch);
      at.push(where);
    };
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      if (n.nodeType === Node.ELEMENT_NODE) { if (n.tagName === 'BR') broke = true; continue; }
      const block = n.parentElement ? n.parentElement.closest('p, li, h4') : null;
      if (chars.length && (broke || block !== lastBlock)) push(' ', null);
      broke = false;
      lastBlock = block;
      for (let i = 0; i < n.data.length; i++) push(n.data[i], [n, i]);
    }
    return { text: chars.join(''), at };
  }

  function askNormalise(s) {
    const out = [];
    for (const ch of String(s)) {
      if (/\s/.test(ch)) { if (out.length && out[out.length - 1] !== ' ') out.push(' '); continue; }
      if (ch === '*' || ch === '_' || ch === MD_TICK) continue;
      out.push(ch);
    }
    return out.join('').trim();
  }

  /** Mark the quote in the rendered `body`: each run of its text becomes a link to the ask's list item.
   *  Returns the number of runs marked (0 when the words are not in the rendered text, or are already
   *  inside another ask's mark). Never changes the text: only wraps nodes already there. */
  function markAskQuote(body, ask) {
    const q = askNormalise(ask.quote);
    if (q.length < 3) return 0;
    const flat = askFlatten(body);
    const start = flat.text.indexOf(q);
    if (start < 0) return 0;
    const runs = new Map();
    for (let i = start; i < start + q.length; i++) {
      const w = flat.at[i];
      if (!w) continue;
      const [node, off] = w;
      const r = runs.get(node);
      if (r) { r.from = Math.min(r.from, off); r.to = Math.max(r.to, off + 1); } else runs.set(node, { from: off, to: off + 1 });
    }
    if (!runs.size || [...runs.keys()].some(n => n.parentElement && n.parentElement.closest('.ask-mark'))) return 0;
    let made = 0;
    for (const [node, r] of runs) {
      let target = node;
      if (r.to < node.length) node.splitText(r.to);
      if (r.from > 0) target = node.splitText(r.from);
      const link = el('a', {
        class: 'ask-mark', href: `#ask-${ask.id}`, title: `Asked of you: ${ask.prompt}`,
        dataset: { askMark: ask.id, askState: askShownState(ask), askKind: ask.kind },
        on: { click: (ev) => { ev.preventDefault(); goToAsk(ask.id); } },
      });
      target.parentNode.insertBefore(link, target);
      link.appendChild(target);
      made += 1;
    }
    return made;
  }

  /** Mark every ask of section `i` in its rendered text (called once per section, as it is built). */
  function debriefAsksMark(body, item, i) {
    for (const ask of debriefAsks(item)) {
      if (ask.section_index !== i) continue;
      const n = markAskQuote(body, ask);
      body.dataset.askMarks = String((Number(body.dataset.askMarks) || 0) + (n ? 1 : 0));
      if (!n) body.dataset.askUnmarked = String((Number(body.dataset.askUnmarked) || 0) + 1);
    }
  }

  /**
   * The reading view (`?tab=debrief`): the WHOLE debrief, every section open, in the page's one
   * scroll — no panel of its own that scrolls, no height cap. `state.debriefRead` says whether it
   * is the latest or the earlier one from today.
   */
  function renderDebrief() {
    const key = state.debriefRead;
    const view = state.views[key] || {};
    const payload = view.data;
    const item = Array.isArray(payload?.results) ? payload.results[0] : null;
    const back = el('button', {
      class: 'btn btn--ghost debrief-read__back', type: 'button', 'aria-label': 'Back to Today',
      dataset: { debriefBack: '' }, on: { click: () => setTab('today') },
    }, [el('span', { class: 'debrief-read__arrow', 'aria-hidden': 'true' }, icon('<path d="M15 6l-6 6 6 6" />', 18)),
        el('span', { text: 'Today' })]);
    const modeSwitch = item && item.has_audio === true && Array.isArray(item.sections) && item.sections.length > 0
      ? el('div', { class: 'segmented segmented--compact', role: 'tablist', 'aria-label': 'Debrief view mode', dataset: { debriefModeBar: '' } }, [
          el('button', {
            class: `seg ${state.debriefMode !== 'listen' ? 'is-on' : ''}`, type: 'button', role: 'tab',
            'aria-selected': String(state.debriefMode !== 'listen'), dataset: { debriefMode: 'read' },
            text: 'Read', on: { click: () => { state.debriefMode = 'read'; telemetryAction('debrief_mode_read', telemetryDebriefRef(item)); paint(); } },
          }),
          el('button', {
            class: `seg ${state.debriefMode === 'listen' ? 'is-on' : ''}`, type: 'button', role: 'tab',
            'aria-selected': String(state.debriefMode === 'listen'), dataset: { debriefMode: 'listen' },
            text: 'Listen', on: { click: () => {
              state.debriefMode = 'listen';
              state.debriefOpen.delete(item.id);
              telemetryAction('debrief_mode_listen', telemetryDebriefRef(item));
              paint();
              const here = audioCurrentSection(item);
              if (here >= 0) scrollDebriefTo(here);
            } },
          }),
        ])
      : null;
    const historyBtn = el('button', {
      class: 'btn btn--ghost debrief-read__history', type: 'button',
      'aria-label': 'Browse past debriefs', dataset: { debriefHistory: '' },
      text: 'History',
      on: { click: () => openDebriefHistory() },
    });
    const topActions = el('div', { class: 'debrief-read__actions' }, [modeSwitch, historyBtn]);
    const topBar = el('div', { class: 'debrief-read__top' }, [back, topActions]);
    const page = el('section', { class: 'debrief-read', dataset: { screen: 'debrief' } }, [topBar]);
    if (!item) {
      if (view.error && !view.data) {
        page.append(el('div', { class: 'reading debrief-read__plate', role: 'alert' }, [
          el('h2', { class: 'debrief__title', text: 'That debrief could not be loaded' }),
          el('p', { class: 'state state--note', text: 'That is a gap, not a quiet day.' }),
          el('button', { class: 'btn btn--retry', type: 'button', text: 'Try again',
                         on: { click: () => VIEWS.debrief.load() } }),
        ]));
      } else if (view.loading || !payload) {
        page.append(skeletons(3));
      } else {
        page.append(el('div', { class: 'reading debrief-read__plate', role: 'status' }, [
          el('h2', { class: 'debrief__title', text: 'No debrief to show' }),
          el('p', { class: 'state state--note', text: 'There is no debrief for this one. That is unknown, not a quiet day.' }),
        ]));
      }
      return page;
    }
    const sections = Array.isArray(item.sections) ? item.sections : [];
    const isListen = state.debriefMode === 'listen';
    // Listen mode ALWAYS renders all sections in original spoken order so audio chapters stay 100% synced.
    const activeFilter = isListen ? null : state.pillar;
    const secCounts = item?.pillar_counts?.sections || null;
    const hasAnyPillar = secCounts && PILLAR_ORDER.some(k => (Number(secCounts[k]) || 0) > 0);
    const visibleSections = sections
      .map((s, origIdx) => ({ s, origIdx }))
      .filter(x => !activeFilter || pillarMatches(x.s, activeFilter));
    const activePlay = !!(audioPlayer.key === audioKey(item) && audioPlayer.el && !audioPlayer.el.paused && !audioPlayer.el.ended);
    const plate = el('article', {
      class: 'reading debrief-read__plate',
      dataset: { debriefReading: String(item.id), mode: isListen ? 'listen' : 'read', playing: String(activePlay) },
    }, [
      el('header', { class: 'debrief-read__head' }, [
        el('h2', { class: 'debrief__title', text: debriefTitle(item, payload.today || payload.date) }),
        el('div', { class: 'debrief__bar' }, [
          el('span', { class: 'meta', text: `${sections.length} ${sections.length === 1 ? 'section' : 'sections'}` }),
          el('button', {
            class: 'debrief-join-btn', type: 'button',
            dataset: { debriefJoin: '' },
            'aria-label': 'Join briefing with voice or text',
            on: { click: () => openJoinSheet(item) },
          }, [icon(MIC_GLYPH, 16), el('span', { text: 'Join' })]),
        ]),
        debriefAudioControl(item, 'read'),
        !isListen && hasAnyPillar
          ? pillarBar(secCounts, { label: 'Filter debrief by pillar', showZero: true })
          : null,
        isListen && state.pillar
          ? el('p', { class: 'meta debrief-pillar-note', dataset: { listenOrderNote: '' }, text: 'Listening plays all sections in spoken order.' })
          : null,
      ]),
      ...(key === 'debrief' ? debriefNotes(payload, item) : []),
      debriefAsksSection(item, item.is_today, activeFilter),
      ...(visibleSections.length
        ? visibleSections.map(x => debriefReadSection(item, x.s, x.origIdx, sections.length))
        : [el('div', { class: 'empty empty--quiet', dataset: { pillarEmpty: activeFilter || 'none' } }, [
            el('p', { class: 't3', text: `No ${pillarInfo(activeFilter).label} sections in this debrief` }),
            el('p', { class: 'sub', text: `${sections.length} ${sections.length === 1 ? 'section' : 'sections'} in other pillars.` }),
            el('button', {
              class: 'btn btn--ghost', type: 'button', dataset: { pillarShowAll: '' },
              text: 'Show all sections',
              on: { click: () => setPillar(null) },
            }),
          ])]),
    ]);
    page.append(plate);
    if (item.has_audio === true && audioChapters(item)) {
      // W-52 + W-70: mark the section being heard and track playing state for Listen focus mode
      audioPlayer.listeners.add(() => {
        if (!plate.isConnected) return false;
        const a = audioPlayer.key === audioKey(item) ? audioPlayer.el : null;
        plate.dataset.playing = String(!!a && !a.paused && !a.ended);
        const here = audioCurrentSection(item);
        for (const s of plate.querySelectorAll('.debrief-read__section')) {
          if (Number(s.dataset.debriefSection) === here) s.setAttribute('aria-current', 'true');
          else s.removeAttribute('aria-current');
        }
        return true;
      });
    }
    return page;
  }

  /* ---------------------------------------------------------------------------
     13b. Weekly self-improvement proposals (W-63) — Approve · Not now · Never
     ------------------------------------------------------------------------ */
  const PROPOSAL_KIND_LABELS = {
    slow_answer: 'Slow answers',
    resend: 'Re-sends',
    job_failed: 'Failed jobs',
    correction: 'Corrections',
    ask_wrong: 'Marked wrong',
    ask_back: 'Asked again',
    ask_ignored: 'Unanswered asks',
  };
  const PROPOSAL_STATE_CHIPS = {
    approve: 'Approved',
    not_now: 'Held 30 days',
    never: 'Dismissed forever',
  };
  const PROPOSAL_APPROVED_NOTE = 'Approved — not applied: applying an approved change is not built yet';

  function proposalAnswer(item) {
    if (state.proposals.local.has(item.id)) return state.proposals.local.get(item.id).answer;
    const a = item.answer;
    if (a && typeof a === 'object' && typeof a.state === 'string') return a;
    return null;
  }

  function proposalApply(item) {
    if (state.proposals.local.has(item.id)) {
      const loc = state.proposals.local.get(item.id);
      return {
        status: loc.apply_status || null,
        note: loc.apply_note || null,
        appliedAtUtc: loc.applied_at_utc || null,
        kaneoTicket: loc.kaneo_ticket || null,
      };
    }
    return {
      status: typeof item.apply_status === 'string' ? item.apply_status : null,
      note: typeof item.apply_note === 'string' ? item.apply_note : null,
      appliedAtUtc: typeof item.applied_at_utc === 'string' ? item.applied_at_utc : null,
      kaneoTicket: typeof item.kaneo_ticket === 'string' ? item.kaneo_ticket : null,
    };
  }

  function proposalChipLabel(ans, applyInfo) {
    if (ans.state === 'approve') {
      if (applyInfo.status === 'applied') return 'Applied';
      if (applyInfo.status === 'failed') return 'Apply failed';
      if (applyInfo.status === 'queued_kaneo') {
        return applyInfo.kaneoTicket ? `Queued · ${applyInfo.kaneoTicket}` : 'Queued on Kaneo';
      }
    }
    return PROPOSAL_STATE_CHIPS[ans.state] || ans.state;
  }

  function proposalUiOf(pid) {
    let u = state.proposals.ui.get(pid);
    if (!u) { u = { busy: false, error: null }; state.proposals.ui.set(pid, u); }
    return u;
  }

  function proposalsUnansweredCount(data) {
    const items = Array.isArray(data?.results) ? data.results : [];
    if (!items.length) return 0;
    return items.filter(p => !proposalAnswer(p)).length;
  }

  /** Today's single-line proposals link (W-63): shown ONLY while at least one proposal is unanswered. */
  function todayProposalsLine(view) {
    const n = proposalsUnansweredCount(view?.data);
    if (!n) return null;
    const label = n === 1
      ? '1 way the agent could work better'
      : `${n} ways the agent could work better`;
    return el('button', {
      class: 'today__proposals', type: 'button',
      dataset: { todayProposals: String(n) },
      'aria-label': `${label}. Open weekly proposals.`,
      on: { click: () => setTab('proposals') },
    }, [
      el('span', { class: 'today__proposals-text', text: label }),
      el('span', { class: 'today__proposals-chev', 'aria-hidden': 'true', text: '›' }),
    ]);
  }

  async function submitProposalAnswer(pid, nextState) {
    const ui = proposalUiOf(pid);
    if (ui.busy) return;
    ui.busy = true;
    ui.error = null;
    paint();
    try {
      const res = await fetch(API_BASE + '/proposal', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        cache: 'no-store',
        body: JSON.stringify({ proposal_id: pid, state: nextState }),
      });
      telemetryAction('proposal_answer', `proposal:${pid}`);
      const text = await res.text();
      let json = null;
      try { json = text ? JSON.parse(text) : null; } catch { /* handled below */ }
      if (!res.ok) throw new HttpError(res.status, json?.error?.detail || json?.detail || res.statusText, json);
      const row0 = Array.isArray(json?.results) && json.results[0] ? json.results[0] : {};
      const saved = row0.answer || null;
      const applyPatch = {
        apply_status: typeof row0.apply_status === 'string' ? row0.apply_status : null,
        apply_note: typeof row0.apply_note === 'string' ? row0.apply_note : null,
        applied_at_utc: typeof row0.applied_at_utc === 'string' ? row0.applied_at_utc : null,
        kaneo_ticket: typeof row0.kaneo_ticket === 'string' ? row0.kaneo_ticket : null,
      };
      state.proposals.local.set(pid, { answer: saved, ...applyPatch });
      const cached = state.views['proposals']?.data;
      if (cached && Array.isArray(cached.results)) {
        cached.results = cached.results.map(p => (p.id === pid ? { ...p, answer: saved, ...applyPatch } : p));
        cached.unanswered_count = proposalsUnansweredCount(cached);
      }
      ui.busy = false;
      paint();
      showToast(nextState === 'open' ? 'Answer cleared' : (PROPOSAL_STATE_CHIPS[nextState] || 'Saved'));
    } catch (err) {
      ui.busy = false;
      ui.error = `Could not save (${err?.message || 'network error'}). Previous state kept.`;
      paint();
    }
  }

  function proposalDateSpan(firstIso, lastIso) {
    const a = askDayWords(firstIso);
    const b = askDayWords(lastIso);
    if (a && b && a !== b) return `${a} – ${b}`;
    return b || a || '';
  }

  function renderProposalCard(item) {
    const ans = proposalAnswer(item);
    const applyInfo = proposalApply(item);
    const ui = proposalUiOf(item.id);
    const kindLabel = PROPOSAL_KIND_LABELS[item.kind] || item.kind;
    const span = proposalDateSpan(item.first_at_utc, item.last_at_utc);
    const touches = Array.isArray(item.touches) ? item.touches : [];

    const approveNote = applyInfo.note || PROPOSAL_APPROVED_NOTE;
    const controls = ans
      ? el('div', { class: 'proposal-card__done', dataset: { proposalDone: ans.state } }, [
          el('div', { class: 'proposal-card__done-row' }, [
            el('span', {
              class: 'proposal-card__chip',
              dataset: { applyStatus: applyInfo.status || 'none' },
              text: proposalChipLabel(ans, applyInfo),
            }),
            el('button', {
              class: 'btn btn--ghost proposal-card__undo', type: 'button', disabled: ui.busy,
              dataset: { proposalUndo: item.id }, text: 'Undo',
              on: { click: () => submitProposalAnswer(item.id, 'open') },
            }),
          ]),
          ans.state === 'approve'
            ? el('p', {
                class: 'proposal-card__inert',
                dataset: { proposalInert: '', proposalApplyNote: '' },
                text: approveNote,
              })
            : null,
        ])
      : el('div', { class: 'proposal-card__done' }, [
          el('div', { class: 'proposal-card__actions' }, [
            el('button', {
              class: 'proposal-card__btn', type: 'button', disabled: ui.busy,
              dataset: { proposalAction: 'approve', proposalTarget: item.id }, text: 'Approve',
              on: { click: () => submitProposalAnswer(item.id, 'approve') },
            }),
            el('button', {
              class: 'proposal-card__btn', type: 'button', disabled: ui.busy,
              dataset: { proposalAction: 'not_now', proposalTarget: item.id }, text: 'Not now',
              on: { click: () => submitProposalAnswer(item.id, 'not_now') },
            }),
            el('button', {
              class: 'proposal-card__btn', type: 'button', disabled: ui.busy,
              dataset: { proposalAction: 'never', proposalTarget: item.id }, text: 'Never',
              on: { click: () => submitProposalAnswer(item.id, 'never') },
            }),
          ]),
          applyInfo.note
            ? el('p', {
                class: 'proposal-card__inert',
                dataset: { proposalApplyNote: '' },
                text: applyInfo.note,
              })
            : null,
        ]);

    return el('li', {
      class: 'proposal-card',
      dataset: {
        proposalId: item.id,
        proposalState: ans ? ans.state : 'open',
        applyStatus: applyInfo.status || 'none',
      },
      'aria-busy': String(ui.busy),
    }, [
      el('div', { class: 'proposal-card__why' }, [
        el('span', { class: 'proposal-card__kind', text: `${kindLabel} · ${item.count}` }),
        pillarTag(item.pillar),
        span ? el('span', { class: 'proposal-card__dates', text: span }) : null,
      ]),
      item.quote ? el('blockquote', { class: 'proposal-card__quote', text: `“${item.quote}”` }) : null,
      el('p', { class: 'proposal-card__change', text: item.change }),
      touches.length
        ? el('div', { class: 'proposal-card__touches' }, touches.map(t =>
            el('span', { class: 'proposal-card__touch', text: `touches ${t}` })))
        : null,
      el('p', { class: 'proposal-card__meta' }, [el('strong', { text: 'Test: ' }), item.test]),
      el('p', { class: 'proposal-card__meta' }, [el('strong', { text: 'Undo: ' }), item.undo]),
      controls,
      ui.busy ? el('p', { class: 'meta', role: 'status', text: 'Saving…' }) : null,
      ui.error ? el('p', { class: 'state state--note proposal-card__error', role: 'alert', text: ui.error }) : null,
    ]);
  }

  function renderProposals(view) {
    const page = el('section', { class: 'proposals', dataset: { screen: 'proposals' } });
    page.append(el('div', { class: 'proposals__head' }, [
      el('button', {
        class: 'btn btn--ghost proposals__back', type: 'button',
        dataset: { proposalsBack: '' }, text: '← Today',
        on: { click: () => setTab('today') },
      }),
      view?.data?.week ? el('span', { class: 'meta', text: `Week ${view.data.week}` }) : null,
      el('button', {
        class: 'btn btn--ghost', type: 'button',
        dataset: { proposalsFeedback: '' }, text: 'Send feedback',
        on: { click: () => openFeedbackSheet() },
      }),
    ]));

    if (view?.error && !view?.data) {
      page.append(errorPanel(view.error, () => load('proposals')));
      return page;
    }
    if (view?.loading && !view?.data) {
      page.append(skeletons(2));
      return page;
    }
    const payload = view?.data || {};
    const items = Array.isArray(payload.results) ? payload.results : [];
    const counts = payload.friction_counts && typeof payload.friction_counts === 'object'
      ? payload.friction_counts : {};
    const notMeasured = payload.not_measured && typeof payload.not_measured === 'object'
      ? payload.not_measured : {};

    const chips = Object.entries(counts).map(([k, n]) => {
      const lbl = PROPOSAL_KIND_LABELS[k] || k;
      const skipped = Object.prototype.hasOwnProperty.call(notMeasured, k);
      return el('li', {
        class: 'proposals__count-chip',
        dataset: { frictionKind: k, nonzero: String(!skipped && Number(n) > 0) },
        text: skipped ? `${lbl}: not measured` : `${lbl}: ${Number(n) || 0}`,
      });
    });

    page.append(el('div', { class: 'proposals__summary', dataset: { proposalsSummary: '' } }, [
      el('p', { class: 'proposals__line', text: payload.line || 'No weekly proposals yet.' }),
      chips.length ? el('ul', { class: 'proposals__counts' }, chips) : null,
    ]));

    if (items.length) {
      const propCounts = {};
      for (const k of [...PILLAR_ORDER, 'unclassified']) propCounts[k] = 0;
      for (const p of items) propCounts[pillarKeyOf(p)] += 1;
      const distinctPillars = Object.values(propCounts).filter(n => n > 0).length;
      if (distinctPillars > 1) {
        page.append(pillarBar(propCounts, { label: 'Filter proposals by pillar', showZero: false }));
      }
      const shownProps = state.pillar && distinctPillars > 1
        ? items.filter(p => pillarMatches(p, state.pillar))
        : items;
      if (shownProps.length) {
        page.append(el('ul', { class: 'proposals__list', dataset: { proposalsList: '' } }, shownProps.map(renderProposalCard)));
      } else {
        page.append(el('div', { class: 'empty empty--quiet', dataset: { pillarEmpty: state.pillar || 'none' } }, [
          el('p', { class: 't3', text: `No proposals in ${pillarInfo(state.pillar).label}` }),
          el('p', { class: 'sub', text: `${items.length} in other pillars.` }),
          el('button', {
            class: 'btn btn--ghost', type: 'button', dataset: { pillarShowAll: '' },
            text: 'Show all pillars',
            on: { click: () => setPillar(null) },
          }),
        ]));
      }
    } else {
      page.append(el('div', { class: 'empty empty--quiet', dataset: { proposalsEmpty: '' } }, [
        el('p', { class: 't3', text: payload.status === 'not_reported' ? 'No proposals run yet' : 'No proposals this week' }),
        el('p', { class: 'sub', text: payload.line || 'Nothing in the last 14 days matched an unused capability.' }),
      ]));
    }
    return page;
  }

  /* ---------------------------------------------------------------------------
     12b. Screen: Watch (/media, W-103)
     ------------------------------------------------------------------------ */

  const WATCH_MODES = [
    { id: 'all', label: 'All' },
    { id: 'bedtime', label: 'Before bed' },
    { id: 'podcast', label: 'Podcasts' },
    { id: 'youtube', label: 'Videos' },
  ];

  const WATCH_DURATIONS = [
    { id: null, label: 'All' },
    { id: 'quick', label: 'Quick ≤10m' },
    { id: 'standard', label: '10–25m' },
    { id: 'deep', label: '25m+' },
  ];

  function formatMediaDuration(sec) {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec <= 0) return '';
    const mins = Math.max(1, Math.round(sec / 60));
    if (mins < 60) return `${mins} min`;
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    return m ? `${h}h ${m}m` : `${h}h`;
  }

  function mediaStreamUrl(videoId, kind = 'video') {
    return `${API_BASE}/media/${encodeURIComponent(videoId)}/stream?kind=${encodeURIComponent(kind)}`;
  }

  function setMediaSleepTimer(mins) {
    clearMediaSleepTimer();
    const n = Number(mins) || 0;
    if (n > 0) {
      state.media.sleepMinutes = n;
      state.media.sleepEndsAt = Date.now() + n * 60_000;
      state.media.sleepTimeout = setTimeout(() => {
        const audioEl = document.querySelector('#settings-sheet [data-watch-audio]');
        if (audioEl && typeof audioEl.pause === 'function') audioEl.pause();
        clearMediaSleepTimer();
        showToast('Sleep timer paused playback');
        if (state.settingsOpen && state.media.playerItem) renderSheet();
      }, n * 60_000);
      telemetryAction('watch_sleep', `sleep:${n}`);
    } else {
      telemetryAction('watch_sleep', 'sleep:0');
    }
    if (state.settingsOpen && state.media.playerItem) renderSheet();
  }

  function pickTopBedtimeItem(items) {
    const bed = items.filter(it => it && it.bedtime_fit === true);
    if (!bed.length) return null;
    const pool = state.pillar ? bed.filter(it => pillarMatches(it, state.pillar)) : bed;
    const src = pool.length ? pool : bed;
    return src.slice().sort((a, b) => {
      const aR = a.ad_free_audio_ready ? 1 : 0;
      const bR = b.ad_free_audio_ready ? 1 : 0;
      if (aR !== bR) return bR - aR;
      const aP = a.media_kind === 'podcast' ? 1 : 0;
      const bP = b.media_kind === 'podcast' ? 1 : 0;
      if (aP !== bP) return bP - aP;
      return (Number(a.duration_seconds) || 9999) - (Number(b.duration_seconds) || 9999);
    })[0];
  }

  function openMediaPlayer(item, preferredMode = null) {
    if (!item) return;
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();
    state.media.playerItem = item;
    if (preferredMode) {
      state.media.playerMode = preferredMode;
    } else if (item.media_kind === 'podcast') {
      state.media.playerMode = 'audio';
    } else {
      state.media.playerMode = item.ad_free_video_ready ? 'video' : 'auto';
    }
    state.media.inlineMounted = false;
    state.media.takeawayDraft = '';
    state.media.busy = false;
    state.media.error = null;
    telemetryAction('watch_open_player', `video:${String(item.video_id).toLowerCase()}`);
    openSheet();
  }

  function openMediaSaveSheet() {
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();
    state.media.saveOpen = true;
    state.media.saveUrl = '';
    state.media.savePillar = state.pillar && state.pillar !== 'unclassified' ? state.pillar : '';
    state.media.saveAutoDl = true;
    state.media.busy = false;
    state.media.error = null;
    openSheet();
  }

  function openMediaChannelsSheet() {
    state.crossref = { open: null, data: null, error: null, loading: false };
    state.history = { ...state.history, open: false };
    if (state.join.open) { joinStopRec(false); joinStopVoice(); }
    state.join = { ...state.join, open: false };
    prepStopAll();
    state.prep = { ...state.prep, open: false };
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();
    state.media.channelsOpen = true;
    state.media.channelsLoading = true;
    state.media.busy = false;
    state.media.error = null;
    openSheet();
    apiGet('/media/channels')
      .then(d => {
        state.media.channels = Array.isArray(d?.results) ? d.results : [];
        state.media.channelsLoading = false;
        renderSheet();
      })
      .catch(e => {
        state.media.channelsLoading = false;
        state.media.error = e?.message || 'Could not load trusted channels.';
        renderSheet();
      });
  }

  async function mediaPrepareDownload(item, kind = 'video') {
    if (!item || state.media.busy) return;
    state.media.busy = true;
    state.media.error = null;
    if (state.settingsOpen && state.media.playerItem?.video_id === item.video_id) renderSheet();
    try {
      const res = await apiPost('/media/download', { video_id: item.video_id, kind });
      const out = res?.results?.[0] || {};
      const ready = out.download_status === 'ready';
      if (ready && state.media.playerItem?.video_id === item.video_id) {
        if (kind === 'video') state.media.playerItem.ad_free_video_ready = true;
        if (kind === 'audio') state.media.playerItem.ad_free_audio_ready = true;
        state.media.playerItem.download_status = 'ready';
        state.media.playerMode = kind;
      } else {
        item.download_status = out.download_status || 'downloading';
      }
      telemetryAction('watch_download', `video:${String(item.video_id).toLowerCase()}`);
      showToast(ready ? `Audio/video ${kind} ready` : `Preparing ${kind} on homelab…`);
      load('media', { quiet: true });
    } catch (err) {
      const msg = err?.message || 'Download could not start.';
      state.media.error = msg;
      showToast(msg, { tone: 'warn' });
    } finally {
      state.media.busy = false;
      if (state.settingsOpen && state.media.playerItem?.video_id === item.video_id) renderSheet();
    }
  }

  async function mediaMarkState(item, nextState, takeaway = '') {
    if (!item || state.media.busy) return;
    state.media.busy = true;
    state.media.error = null;
    if (state.settingsOpen && state.media.playerItem?.video_id === item.video_id) renderSheet();
    try {
      const payload = { video_id: item.video_id, state: nextState };
      if (nextState === 'watched' && takeaway.trim()) payload.takeaway = takeaway.trim();
      await apiPost('/media/state', payload);
      telemetryAction(`watch_${nextState}`, `video:${String(item.video_id).toLowerCase()}`);
      if (state.settingsOpen && state.media.playerItem?.video_id === item.video_id) closeSheet();
      showToast(nextState === 'watched' ? 'Marked completed — pillar progress saved' : 'Removed from Watch shelf');
      load('media');
    } catch (err) {
      const msg = err?.message || 'Could not update Watch state.';
      state.media.error = msg;
      showToast(msg, { tone: 'warn' });
      if (state.settingsOpen && state.media.playerItem?.video_id === item.video_id) renderSheet();
    } finally {
      state.media.busy = false;
    }
  }

  async function mediaOpenInEngage(item) {
    if (!item || state.media.busy) return;
    state.media.busy = true;
    state.media.error = null;
    if (state.settingsOpen) renderSheet();
    try {
      const res = await apiPost('/media/engage', { video_id: item.video_id });
      const out = res?.results?.[0] || {};
      item.in_engage = true;
      item.can_follow_in_engage = false;
      if (out.engage_url) item.engage_url = out.engage_url;
      if (state.media.playerItem?.video_id === item.video_id) {
        state.media.playerItem.in_engage = true;
        state.media.playerItem.can_follow_in_engage = false;
      }
      telemetryAction('watch_engage_follow', `video:${String(item.video_id).toLowerCase()}`);
      showToast('Added to Engage — tap Open in Engage to view & take notes');
      load('media', { quiet: true });
    } catch (err) {
      const msg = err?.message || 'Could not follow podcast in Engage.';
      state.media.error = msg;
      showToast(msg, { tone: 'warn' });
    } finally {
      state.media.busy = false;
      if (state.settingsOpen) renderSheet(); else paint('watch');
    }
  }

  async function mediaSubmitSave(rawUrl) {
    const m = state.media;
    const raw = String(rawUrl || '').trim();
    if (!raw) { m.error = 'Paste a YouTube video URL first.'; renderSheet(); return; }
    m.busy = true;
    m.error = null;
    renderSheet();
    try {
      const payload = { url: raw, auto_download: m.saveAutoDl };
      if (m.savePillar) payload.pillar = m.savePillar;
      await apiPost('/media/save', payload);
      telemetryAction('watch_save_link', m.savePillar ? `pillar:${m.savePillar}` : 'pillar:auto');
      closeSheet();
      showToast('Saved to Watch shelf');
      load('media');
    } catch (err) {
      m.error = err?.message || 'Could not save link.';
      renderSheet();
    } finally {
      m.busy = false;
    }
  }

  async function mediaSubmitChannelAdd(rawInput) {
    const m = state.media;
    const val = String(rawInput || '').trim();
    if (!val) { m.error = 'Enter a @handle, channel URL, or UC… id.'; renderSheet(); return; }
    m.busy = true;
    m.error = null;
    renderSheet();
    try {
      const res = await apiPost('/media/channel', { action: 'add', input: val, pillar: m.chanPillar });
      m.channels = Array.isArray(res?.results) ? res.results : m.channels;
      m.chanInput = '';
      showToast('Trusted channel added');
    } catch (err) {
      m.error = err?.message || 'Could not add channel.';
    } finally {
      m.busy = false;
      renderSheet();
    }
  }

  async function mediaSubmitChannelRemove(channelId) {
    const m = state.media;
    m.busy = true;
    m.error = null;
    renderSheet();
    try {
      const res = await apiPost('/media/channel', { action: 'remove', channel_id: channelId });
      m.channels = Array.isArray(res?.results) ? res.results : m.channels;
    } catch (err) {
      m.error = err?.message || 'Could not remove channel.';
    } finally {
      m.busy = false;
      renderSheet();
    }
  }

  function renderMediaPlayerSheet(frag) {
    const item = state.media.playerItem;
    if (!item) return;
    const isPodcast = item.media_kind === 'podcast';
    const dur = formatMediaDuration(item.duration_seconds);
    const when = relOf(item.published_at_utc) || '';
    const box = el('div', { class: 'watch-player', dataset: { watchPlayer: item.video_id } });
    box.append(el('div', { class: 'watch-card__top' }, [
      pillarTag(item.pillar),
      isPodcast ? el('span', { class: 'watch-badge watch-badge--pod', dataset: { watchKind: 'podcast' }, text: 'Podcast' }) : null,
      item.bedtime_fit ? el('span', { class: 'watch-badge watch-badge--bed', text: 'Bedtime ✓' }) : null,
      el('span', { class: 'watch-card__meta', text: [item.channel_title, dur, when].filter(Boolean).join(' · ') }),
    ]));
    box.append(el('h3', { class: 't3', text: item.title }));
    if (item.discovery_reason) box.append(el('p', { class: 'watch-card__why watch-card__reason', text: item.discovery_reason }));
    if (item.why_it_matters) box.append(el('p', { class: 'watch-card__why', text: item.why_it_matters }));

    const curMode = isPodcast
      ? 'audio'
      : (state.media.playerMode === 'auto'
          ? (item.ad_free_video_ready ? 'video' : 'inline')
          : state.media.playerMode);

    if (!isPodcast) {
      box.append(el('div', { class: 'watch-player__modes', role: 'tablist', 'aria-label': 'Playback mode' }, [
        el('button', {
          class: `seg ${curMode === 'inline' ? 'is-on' : ''}`, type: 'button', role: 'tab',
          'aria-selected': String(curMode === 'inline'), dataset: { playerMode: 'inline' },
          text: 'Inline (No-Feed)',
          on: { click: () => { state.media.playerMode = 'inline'; renderSheet(); } },
        }),
        el('button', {
          class: `seg ${curMode === 'video' ? 'is-on' : ''}`, type: 'button', role: 'tab',
          'aria-selected': String(curMode === 'video'), dataset: { playerMode: 'video' },
          text: item.ad_free_video_ready ? 'Ad-free Video ✓' : 'Ad-free Video',
          on: { click: () => { state.media.playerMode = 'video'; renderSheet(); } },
        }),
        el('button', {
          class: `seg ${curMode === 'audio' ? 'is-on' : ''}`, type: 'button', role: 'tab',
          'aria-selected': String(curMode === 'audio'), dataset: { playerMode: 'audio' },
          text: item.ad_free_audio_ready ? 'Audio Only ✓' : 'Audio Only',
          on: { click: () => { state.media.playerMode = 'audio'; renderSheet(); } },
        }),
      ]));
    }

    const stage = el('div', {
      class: `watch-player__stage ${curMode === 'audio' ? 'watch-player__stage--audio' : ''}`,
      dataset: { watchStage: curMode },
    });
    if (curMode === 'video') {
      if (item.ad_free_video_ready) {
        stage.append(el('video', {
          class: 'watch-player__video',
          controls: true,
          playsinline: true,
          preload: 'metadata',
          src: mediaStreamUrl(item.video_id, 'video'),
          dataset: { watchVideo: item.video_id },
        }));
      } else {
        stage.append(el('div', { class: 'watch-player__facade' }, [
          el('p', { class: 'sub', text: 'Download locally with SponsorBlock (sponsor segments stripped, 720p MP4).' }),
          el('button', {
            class: 'btn', type: 'button', disabled: state.media.busy,
            dataset: { watchPrepareVideo: item.video_id },
            text: item.download_status === 'downloading' ? 'Preparing on homelab…' : 'Prepare ad-free video',
            on: { click: () => mediaPrepareDownload(item, 'video') },
          }),
        ]));
      }
    } else if (curMode === 'audio') {
      if (item.ad_free_audio_ready) {
        stage.append(el('audio', {
          class: 'watch-player__audio',
          controls: true,
          preload: 'metadata',
          src: mediaStreamUrl(item.video_id, 'audio'),
          dataset: { watchAudio: item.video_id },
        }));
      } else {
        stage.append(el('div', { class: 'watch-player__facade' }, [
          el('p', { class: 'sub', text: isPodcast ? 'Cache this podcast episode locally (M4A) for instant before-bed listening.' : 'Extract SponsorBlock-cleaned audio (M4A) for screen-off listening.' }),
          el('button', {
            class: 'btn', type: 'button', disabled: state.media.busy,
            dataset: { watchPrepareAudio: item.video_id },
            text: item.download_status === 'downloading' ? 'Preparing on homelab…' : 'Prepare audio',
            on: { click: () => mediaPrepareDownload(item, 'audio') },
          }),
        ]));
      }
    } else {
      if (state.media.inlineMounted) {
        stage.append(el('iframe', {
          class: 'watch-player__iframe',
          src: item.embed_url,
          title: item.title,
          allow: 'fullscreen; encrypted-media; picture-in-picture',
          referrerpolicy: 'strict-origin-when-cross-origin',
          allowfullscreen: true,
          dataset: { watchIframe: item.video_id },
        }));
      } else {
        stage.append(el('div', { class: 'watch-player__facade' }, [
          el('p', { class: 'sub', text: 'Distraction-free privacy embed (no YouTube feed, no Shorts, no autoplay).' }),
          el('button', {
            class: 'btn', type: 'button',
            dataset: { watchLoadInline: item.video_id },
            text: 'Load inline player',
            on: { click: () => { state.media.inlineMounted = true; telemetryAction('watch_load_inline', `video:${String(item.video_id).toLowerCase()}`); renderSheet(); } },
          }),
        ]));
      }
    }
    box.append(stage);

    if (curMode === 'audio') {
      box.append(el('div', { class: 'watch-sleep', dataset: { watchSleepBar: '' } }, [
        el('span', { class: 'meta', text: state.media.sleepMinutes ? `Sleep timer: ${state.media.sleepMinutes}m active` : 'Sleep timer' }),
        el('div', { class: 'watch-sleep__btns', role: 'group', 'aria-label': 'Sleep timer duration' },
          [0, 15, 30].map(m => el('button', {
            class: `pillar-pill ${state.media.sleepMinutes === m ? 'is-on' : ''}`,
            type: 'button',
            'aria-pressed': String(state.media.sleepMinutes === m),
            dataset: { watchSleep: String(m) },
            text: m === 0 ? 'Off' : `${m}m`,
            on: { click: () => setMediaSleepTimer(m) },
          }))),
      ]));
    }

    if (isPodcast) {
      box.append(el('div', { class: 'watch-engage-bar', dataset: { watchPlayerEngage: item.video_id } }, [
        el('span', {
          class: 'sub',
          text: item.in_engage ? 'Open in Engage for full transcript & timestamped notes.' : 'Discovered show — follow in Engage to view transcript & take notes.',
        }),
        item.in_engage
          ? el('a', {
              class: 'btn btn--ghost',
              href: item.engage_url || 'https://engage.example.com/',
              target: '_blank',
              rel: 'noopener noreferrer',
              dataset: { watchEngageLink: item.video_id },
              text: 'Open in Engage (notes) ↗',
            })
          : (item.can_follow_in_engage
              ? el('button', {
                  class: 'btn btn--ghost', type: 'button', disabled: state.media.busy,
                  dataset: { watchEngageFollow: item.video_id },
                  text: state.media.busy ? 'Adding…' : 'Follow & open Engage ↗',
                  on: { click: () => mediaOpenInEngage(item) },
                })
              : null),
      ]));
    }

    if (state.media.error) {
      box.append(el('p', { class: 'state state--note', text: state.media.error }));
    }

    const takeawayInput = el('input', {
      class: 'watch-takeaway__input',
      type: 'text',
      maxlength: 280,
      placeholder: 'Optional 1-line takeaway or next step…',
      'aria-label': 'Progression takeaway',
      dataset: { watchTakeawayInput: '' },
      on: { input: (ev) => { state.media.takeawayDraft = ev.target.value; } },
    });
    takeawayInput.value = state.media.takeawayDraft || '';
    box.append(el('div', { class: 'watch-takeaway' }, [
      item.takeaway_prompt ? el('p', { class: 'sub', text: item.takeaway_prompt }) : null,
      takeawayInput,
      el('div', { class: 'watch-takeaway__row' }, [
        el('button', {
          class: 'btn', type: 'button', disabled: state.media.busy,
          dataset: { watchMarkWatched: item.video_id },
          text: state.media.busy ? 'Saving…' : (isPodcast ? 'Mark listened ✓' : 'Mark watched ✓'),
          on: { click: () => mediaMarkState(item, 'watched', takeawayInput.value) },
        }),
        el('button', {
          class: 'btn btn--ghost', type: 'button', disabled: state.media.busy,
          dataset: { watchDismissSheet: item.video_id },
          text: 'Dismiss',
          on: { click: () => mediaMarkState(item, 'dismissed') },
        }),
        el('button', { class: 'btn btn--close join-done', type: 'button', text: 'Close', on: { click: closeSheet } }),
      ]),
    ]));
    frag.append(box);
  }

  function renderMediaSaveSheet(frag) {
    const m = state.media;
    const box = el('div', { class: 'watch-player', dataset: { watchSaveSheet: '' } });
    box.append(el('p', { class: 'sub', text: 'Paste a YouTube video link to watch intentionally later. Shorts are blocked automatically.' }));
    const urlInput = el('input', {
      class: 'watch-form__input',
      type: 'url',
      placeholder: 'https://www.youtube.com/watch?v=…',
      'aria-label': 'YouTube video URL',
      dataset: { watchSaveUrl: '' },
      on: { input: (ev) => { m.saveUrl = ev.target.value; } },
    });
    urlInput.value = m.saveUrl || '';
    box.append(urlInput);

    box.append(el('div', { class: 'pillar-bar', role: 'group', 'aria-label': 'Pick pillar for saved video' },
      PILLARS.map(p => el('button', {
        class: `pillar-pill ${m.savePillar === p.slug ? 'is-on' : ''}`,
        type: 'button',
        'aria-pressed': String(m.savePillar === p.slug),
        dataset: { watchSavePillar: p.slug },
        on: { click: () => { m.savePillar = (m.savePillar === p.slug ? '' : p.slug); renderSheet(); } },
      }, [pillarDot(p.slug), el('span', { text: p.short })]))));

    if (m.error) box.append(el('p', { class: 'state state--note', dataset: { watchSaveError: '' }, text: m.error }));

    box.append(el('div', { class: 'watch-takeaway__row' }, [
      el('button', {
        class: 'btn', type: 'button', disabled: m.busy,
        dataset: { watchSaveSubmit: '' },
        text: m.busy ? 'Saving…' : 'Save to Watch shelf',
        on: { click: () => mediaSubmitSave(urlInput.value) },
      }),
      el('button', { class: 'btn btn--close join-done', type: 'button', text: 'Cancel', on: { click: closeSheet } }),
    ]));
    frag.append(box);
  }

  function renderMediaChannelsSheet(frag) {
    const m = state.media;
    const box = el('div', { class: 'watch-player', dataset: { watchChannelsSheet: '' } });
    box.append(el('div', { class: 'watch-engage-bar' }, [
      el('span', { class: 'sub', text: 'Podcast shows sync from Engage + nightly goal discovery.' }),
      el('a', {
        class: 'btn btn--ghost',
        href: 'https://engage.example.com/',
        target: '_blank',
        rel: 'noopener noreferrer',
        text: 'Open Engage ↗',
      }),
    ]));
    box.append(el('p', { class: 'sub', text: 'Trusted YouTube channels polled via RSS and sorted into your 5 pillars.' }));
    if (m.error) box.append(el('p', { class: 'state state--note', text: m.error }));

    const inp = el('input', {
      class: 'watch-form__input',
      type: 'text',
      placeholder: '@handle, channel URL, or UC… id',
      'aria-label': 'YouTube channel handle or URL',
      dataset: { watchChanInput: '' },
      on: { input: (ev) => { m.chanInput = ev.target.value; } },
    });
    inp.value = m.chanInput || '';
    box.append(inp);
    box.append(el('div', { class: 'pillar-bar', role: 'group', 'aria-label': 'Pillar for channel' },
      PILLARS.map(p => el('button', {
        class: `pillar-pill ${m.chanPillar === p.slug ? 'is-on' : ''}`,
        type: 'button',
        'aria-pressed': String(m.chanPillar === p.slug),
        dataset: { watchChanPillar: p.slug },
        on: { click: () => { m.chanPillar = p.slug; renderSheet(); } },
      }, [pillarDot(p.slug), el('span', { text: p.short })]))));
    box.append(el('div', { class: 'watch-takeaway__row' }, [
      el('button', {
        class: 'btn', type: 'button', disabled: m.busy,
        dataset: { watchChanAdd: '' },
        text: m.busy ? 'Adding…' : 'Add trusted channel',
        on: { click: () => mediaSubmitChannelAdd(inp.value) },
      }),
      el('button', { class: 'btn btn--close join-done', type: 'button', text: 'Close', on: { click: closeSheet } }),
    ]));

    if (m.channelsLoading) {
      box.append(skeletons(2));
    } else if (m.channels.length) {
      box.append(el('ul', { class: 'watch-chan-list', dataset: { watchChanList: '' } }, m.channels.map(ch =>
        el('li', { class: 'watch-chan-row' }, [
          el('span', { class: 'pillar-sheet__main' }, [
            el('span', { class: 'pillar-sheet__title' }, [pillarDot(ch.pillar), el('span', { text: ch.title || ch.channel_id })]),
            el('span', { class: 'pillar-sheet__desc', text: [ch.handle, pillarInfo(ch.pillar).short].filter(Boolean).join(' · ') }),
          ]),
          el('button', {
            class: 'btn btn--ghost', type: 'button', disabled: m.busy,
            dataset: { watchChanRemove: ch.channel_id },
            text: 'Remove',
            on: { click: () => mediaSubmitChannelRemove(ch.channel_id) },
          }),
        ]))));
    }
    frag.append(box);
  }

  function renderWatch(view) {
    const page = el('section', { class: 'watch', dataset: { screen: 'watch' } });
    const payload = view.data;
    if (view.loading && !payload) { page.append(skeletons(3)); return page; }
    if (view.error && !payload) { page.append(errorPanel(view.error, () => load('media'))); return page; }

    page.append(notesStrip(payload));
    const items = Array.isArray(payload?.results) ? payload.results : [];
    const byPillar = payload?.counts?.by_pillar || {};
    const mom = payload?.momentum || {};

    page.append(el('div', { class: 'watch-head' }, [
      el('div', { class: 'watch-tools' }, [
        el('div', { class: 'watch-tools__btns' }, [
          el('button', {
            class: 'btn', type: 'button', dataset: { watchSaveOpen: '' },
            text: '+ Save link',
            on: { click: openMediaSaveSheet },
          }),
          el('button', {
            class: 'btn btn--ghost', type: 'button', dataset: { watchChannelsOpen: '' },
            text: `Channels (${Number(payload?.channels_count) || 0})`,
            on: { click: openMediaChannelsSheet },
          }),
        ]),
      ]),
      el('div', { class: 'watch-dur-bar', role: 'group', 'aria-label': 'Filter by mode', dataset: { watchModeBar: '' } },
        WATCH_MODES.map(m => el('button', {
          class: `pillar-pill ${state.watchMode === m.id ? 'is-on' : ''}`,
          type: 'button',
          'aria-pressed': String(state.watchMode === m.id),
          dataset: { watchMode: m.id },
          text: m.id === 'bedtime' && (Number(payload?.counts?.bedtime) || 0) > 0
            ? `${m.label} (${payload.counts.bedtime})`
            : m.label,
          on: {
            click: () => {
              state.watchMode = (state.watchMode === m.id && m.id !== 'all') ? 'all' : m.id;
              telemetryAction('watch_mode_filter', `mode:${state.watchMode}`);
              paint('watch');
            },
          },
        }))),
      pillarBar(byPillar, { label: 'Filter Watch shelf by pillar' }),
      el('div', { class: 'watch-dur-bar', role: 'group', 'aria-label': 'Filter by length', dataset: { watchDurBar: '' } },
        WATCH_DURATIONS.map(d => el('button', {
          class: `pillar-pill ${state.watchDuration === d.id ? 'is-on' : ''}`,
          type: 'button',
          'aria-pressed': String(state.watchDuration === d.id),
          dataset: { watchDur: d.id || 'all' },
          text: d.label,
          on: {
            click: () => {
              state.watchDuration = (state.watchDuration === d.id ? null : d.id);
              telemetryAction('watch_dur_filter', `dur:${state.watchDuration || 'all'}`);
              paint('watch');
            },
          },
        }))),
    ]));

    if ((Number(mom.week_watched) || 0) > 0) {
      const recent = Array.isArray(mom.recent) ? mom.recent : [];
      const momBox = el('div', { class: 'watch-momentum', dataset: { watchMomentum: '' } }, [
        el('div', { class: 'watch-momentum__head' }, [
          el('span', {
            class: 'sub',
            text: `7-day progression: ${mom.week_watched} completed · ${Number(mom.week_minutes) || 0} min`,
          }),
          recent.length
            ? el('button', {
                class: 'btn btn--ghost', type: 'button',
                'aria-expanded': String(state.watchRecentOpen),
                dataset: { watchRecentToggle: '' },
                text: state.watchRecentOpen ? 'Hide takeaways' : `Takeaways (${recent.length})`,
                on: { click: () => { state.watchRecentOpen = !state.watchRecentOpen; paint('watch'); } },
              })
            : null,
        ]),
      ]);
      if (state.watchRecentOpen && recent.length) {
        momBox.append(el('ul', { class: 'watch-momentum__recent', dataset: { watchRecentList: '' } }, recent.map(r =>
          el('li', { class: 'watch-momentum__item' }, [
            el('strong', { text: `${pillarInfo(r.pillar).short}: ` }),
            el('span', { text: r.title }),
            r.takeaway ? el('span', { text: ` — “${r.takeaway}”` }) : null,
          ]))));
      }
      page.append(momBox);
    }

    if (payload?.status === 'not_reported' && !items.length) {
      page.append(el('div', { class: 'empty', dataset: { watchNotReported: '' } }, [
        el('p', { class: 't3', text: 'Curated Watch shelf has not run yet' }),
        el('p', { class: 'sub', text: payload.reason || 'Waiting for the first scheduled curation pass.' }),
      ]));
      return page;
    }

    const topBed = state.watchMode === 'all' ? pickTopBedtimeItem(items) : null;
    if (topBed) {
      const bedDur = formatMediaDuration(topBed.duration_seconds);
      page.append(el('div', { class: 'watch-bedtime', dataset: { watchBedtimeCard: topBed.video_id } }, [
        el('div', { class: 'watch-bedtime__head' }, [
          el('p', { class: 'watch-bedtime__title', text: 'Before bed · Wind-down pick' }),
          el('span', { class: 'watch-badge watch-badge--bed', text: topBed.ad_free_audio_ready ? 'Audio ready ✓' : 'Calm pick' }),
        ]),
        el('p', {
          class: 'watch-bedtime__pick',
          text: [topBed.title, topBed.channel_title, bedDur].filter(Boolean).join(' · '),
        }),
        el('div', { class: 'watch-bedtime__actions' }, [
          el('button', {
            class: 'btn', type: 'button', dataset: { watchBedtimeListen: topBed.video_id },
            text: 'Listen now',
            on: { click: () => openMediaPlayer(topBed, 'audio') },
          }),
          el('button', {
            class: 'btn btn--ghost', type: 'button', dataset: { watchBedtimeFilter: '' },
            text: `All bedtime (${Number(payload?.counts?.bedtime) || 1})`,
            on: { click: () => { state.watchMode = 'bedtime'; paint('watch'); } },
          }),
        ]),
      ]));
    }

    let visible = items.filter(it => {
      if (state.pillar && !pillarMatches(it, state.pillar)) return false;
      if (state.watchDuration && it.duration_bucket !== state.watchDuration) return false;
      if (state.watchMode === 'bedtime') return it.bedtime_fit === true;
      if (state.watchMode === 'podcast') return it.media_kind === 'podcast';
      if (state.watchMode === 'youtube') return it.media_kind !== 'podcast';
      return true;
    });
    if (state.watchMode === 'bedtime') {
      visible = visible.slice().sort((a, b) => {
        const aR = a.ad_free_audio_ready ? 1 : 0;
        const bR = b.ad_free_audio_ready ? 1 : 0;
        if (aR !== bR) return bR - aR;
        return (Number(a.duration_seconds) || 9999) - (Number(b.duration_seconds) || 9999);
      });
    }

    if (!visible.length) {
      const otherN = items.length;
      page.append(el('div', { class: 'empty empty--quiet', dataset: { pillarEmpty: state.pillar || state.watchDuration || state.watchMode || 'none' } }, [
        el('p', {
          class: 't3',
          text: state.pillar
            ? `No curated picks in ${pillarInfo(state.pillar).label} right now`
            : 'No picks match this filter',
        }),
        el('p', {
          class: 'sub',
          text: otherN > 0
            ? `${otherN} curated ${otherN === 1 ? 'pick is' : 'picks are'} ready in other filters.`
            : 'You are caught up on your finite shelf — no infinite feed to scroll.',
        }),
        otherN > 0
          ? el('button', {
              class: 'btn btn--ghost', type: 'button', dataset: { watchClearFilters: '' },
              text: 'Show all picks',
              on: { click: () => { state.watchDuration = null; state.watchMode = 'all'; setPillar(null); } },
            })
          : null,
      ]));
      return page;
    }

    page.append(el('ul', { class: 'watch-list', dataset: { watchList: '' } }, visible.map(it => {
      const isPodcast = it.media_kind === 'podcast';
      const dur = formatMediaDuration(it.duration_seconds);
      const when = relOf(it.published_at_utc) || '';
      const originLabel = it.origin === 'inbox' ? 'Saved'
        : (it.origin === 'frontier' ? 'Frontier'
        : (it.origin === 'engage' ? 'Engage'
        : (it.origin === 'discovery' ? 'Discovered' : '')));
      const metaParts = [it.channel_title, dur, when, originLabel].filter(Boolean);
      return el('li', { class: 'card watch-card', dataset: { watchCard: it.video_id, pillar: it.pillar || 'unclassified' } }, [
        el('div', { class: 'watch-card__top' }, [
          pillarTag(it.pillar),
          isPodcast ? el('span', { class: 'watch-badge watch-badge--pod', dataset: { watchKind: 'podcast' }, text: 'Podcast' }) : null,
          it.bedtime_fit ? el('span', { class: 'watch-badge watch-badge--bed', dataset: { watchBedBadge: it.video_id }, text: 'Bedtime ✓' }) : null,
          !isPodcast && it.ad_free_video_ready ? el('span', { class: 'watch-badge', text: 'Ad-free ✓' }) : null,
          el('span', { class: 'watch-card__meta', text: metaParts.join(' · ') }),
        ]),
        el('h3', { class: 'watch-card__title', text: it.title }),
        it.discovery_reason ? el('p', { class: 'watch-card__why watch-card__reason', text: it.discovery_reason }) : null,
        it.why_it_matters ? el('p', { class: 'watch-card__why', text: it.why_it_matters }) : null,
        el('div', { class: 'watch-card__actions' }, isPodcast ? [
          el('button', {
            class: 'btn', type: 'button', dataset: { watchPlay: it.video_id },
            text: it.ad_free_audio_ready ? 'Listen ready ✓' : 'Listen',
            on: { click: () => openMediaPlayer(it, 'audio') },
          }),
          it.in_engage
            ? el('a', {
                class: 'btn btn--ghost',
                href: it.engage_url || 'https://engage.example.com/',
                target: '_blank',
                rel: 'noopener noreferrer',
                dataset: { watchEngageLink: it.video_id },
                text: 'Open in Engage ↗',
              })
            : (it.can_follow_in_engage
                ? el('button', {
                    class: 'btn btn--ghost', type: 'button', disabled: state.media.busy,
                    dataset: { watchEngageFollow: it.video_id },
                    text: 'Follow & open Engage ↗',
                    on: { click: () => mediaOpenInEngage(it) },
                  })
                : null),
          !it.ad_free_audio_ready
            ? el('button', {
                class: 'btn btn--ghost', type: 'button',
                dataset: { watchAudioBtn: it.video_id },
                text: 'Cache audio',
                on: { click: () => mediaPrepareDownload(it, 'audio') },
              })
            : null,
          el('button', {
            class: 'btn btn--ghost', type: 'button',
            dataset: { watchWatchedBtn: it.video_id },
            text: 'Listened ✓',
            on: { click: () => mediaMarkState(it, 'watched') },
          }),
          el('button', {
            class: 'btn btn--ghost', type: 'button',
            dataset: { watchDismissBtn: it.video_id },
            text: 'Dismiss',
            on: { click: () => mediaMarkState(it, 'dismissed') },
          }),
        ] : [
          el('button', {
            class: 'btn', type: 'button', dataset: { watchPlay: it.video_id },
            text: it.ad_free_video_ready ? 'Play ad-free' : 'Watch',
            on: { click: () => openMediaPlayer(it) },
          }),
          !it.ad_free_video_ready
            ? el('button', {
                class: 'btn btn--ghost', type: 'button',
                dataset: { watchPrepBtn: it.video_id },
                text: it.download_status === 'downloading' ? 'Preparing…' : 'Prepare ad-free',
                on: { click: () => mediaPrepareDownload(it, 'video') },
              })
            : null,
          el('button', {
            class: 'btn btn--ghost', type: 'button',
            dataset: { watchAudioBtn: it.video_id },
            text: it.ad_free_audio_ready ? 'Audio ✓' : 'Audio',
            on: { click: () => openMediaPlayer(it, 'audio') },
          }),
          el('button', {
            class: 'btn btn--ghost', type: 'button',
            dataset: { watchWatchedBtn: it.video_id },
            text: 'Watched ✓',
            on: { click: () => mediaMarkState(it, 'watched') },
          }),
          el('button', {
            class: 'btn btn--ghost', type: 'button',
            dataset: { watchDismissBtn: it.video_id },
            text: 'Dismiss',
            on: { click: () => mediaMarkState(it, 'dismissed') },
          }),
        ]),
      ]);
    })));
    page.append(el('p', {
      class: 'watch-boundary',
      dataset: { watchBoundary: '' },
      text: `End of finite shelf (${visible.length} shown · Shorts stripped · no autoplay).`,
    }));
    return page;
  }

  function renderToday() {
    const queueWrap = state.views['queue'] || {};
    const debriefWrap = state.views['debrief'] || {};
    const proposalsWrap = state.views['proposals'] || {};
    const rows = Array.isArray(queueWrap.data?.results) ? queueWrap.data.results : [];
    const open = rows.filter(r => !state.dismissed.has(queueItemKey(r)) && (!state.pillar || pillarMatches(r, state.pillar)));
    // readNotes() returns {notes, missing, worst, canBeQuiet}. It does not count, and
    // reaching for a `.ok` property here produced a confident "0/0 feeds reporting" —
    // an invented number, which is the one thing this repo's rules refuse to render.
    const notes = readNotes(queueWrap.data);
    const reporting = notes.notes.filter(n =>
      ['ok', 'partial'].includes(String(n.status || '').toLowerCase())).length;
    const total = notes.notes.length;

    const name = queueWrap.data?.display_name;      // null/undefined → greet without one
    const part = daypart();

    const wrap = el('section', { class: 'today', dataset: { screen: 'today' } }, [
      el('div', { class: 'today__greeting' }, [
        el('h2', { class: 'today__greeting-text', text: name ? `${part.label}, ${name}` : part.label }),
        pillarLensControl(),
      ]),
      // W-46: the latest debrief is the first thing on Today, directly under the greeting.
      debriefCard(debriefWrap),
      // W-63: one compact line only while a weekly proposal is unanswered; keeps waiting list above y=640.
      todayProposalsLine(proposalsWrap),
      // W-41: what is waiting, directly under the debrief, as the Queue's own rows.
      todayWaiting(queueWrap),
      el('div', { class: 'today__counts' }, [
        // W-41: the tile is the way in to the Queue, so it is a button (44 px+ by its padding)
        // with a name that says where it goes, not a number you cannot tap.
        el('button', {
          class: 'count count--link', type: 'button',
          'aria-label': `${open.length} ${open.length === 1 ? 'thing' : 'things'} waiting on you. Open the queue.`,
          dataset: { go: 'queue' },
          on: { click: () => openQueue() },
        }, [
          el('span', { class: 'count__glyph', 'aria-hidden': 'true' },
            icon('<rect x="3" y="5" width="18" height="16" rx="2" /><path d="M3 10h18M8 3v4M16 3v4" />', 18)),
          // W-8: this is the bounded "needs you today" set the read model chose — a
          // complete answer (at most 7), not a page of a longer list, so it is a plain
          // number. The rest is under the fold on Records, with its own exact count.
          el('span', { class: 'count__n', text: String(open.length) }),
          el('span', { class: 'count__k', text: state.pillar
            ? `waiting in ${pillarInfo(state.pillar).short}`
            : (open.length === 1 ? 'thing waiting on you' : 'things waiting on you') }),
        ]),
        el('div', { class: 'count' }, [
          el('span', { class: 'count__glyph', 'aria-hidden': 'true' },
            icon('<path d="M4 6h16v12H4z" /><path d="M4 7l8 6 8-6" />', 18)),
          el('span', { class: 'count__n', text: total ? `${reporting}/${total}` : '0/0' }),
          el('span', { class: 'count__k', text: notes.missing ? 'feeds reporting · holes declared' : 'feeds reporting' }),
        ]),
      ]),
    ]);

    /* The deck. Stacked Today modules for weather, calendar, mail, meals, and watch: the home is a set of MODULES you move through, each with its own tinted
     plate, centred title and glyph. One module has data behind it — weather (open-meteo,
     refreshed by readmodel/weather.py). The debrief is the card above and what is waiting is
     the list under it; the app's own brief left Today with W-46 (it is under Records). A
     second module would be a card with nothing behind it. */
    const weatherWrap = state.views['weather'] || {};
    const weatherData = weatherWrap.data || null;
    const weatherRow = (weatherData?.results || [])[0] || null;
    const weatherStatus = String(weatherData?.status || '');
    const weatherBody = () => {
      if (weatherWrap.error) {
        return el('p', {
          class: 'state state--note',
          text: 'The weather snapshot could not be read just now. That is an outage, not a clear sky.',
        });
      }
      if (!weatherData && weatherWrap.loading) {
        return el('p', { class: 'state', text: 'Loading the weather…' });
      }
      if (weatherStatus === 'not_reported' || (!weatherData && !weatherWrap.loading)) {
        return el('p', {
          class: 'state state--note',
          text: 'No weather snapshot yet: the collector has not run. That is unknown, not “clear”.',
        });
      }
      if (weatherStatus === 'unusable_stamp') {
        return el('p', {
          class: 'state state--note',
          text: 'The snapshot’s timestamp is malformed, so it is not shown. That is a collector defect, not calm weather.',
        });
      }
      const temp = Number(weatherRow.temperature_c);
      // The server decides freshness; the client only renders it. `partial` stays visible
      // as a caption rather than being coloured over.
      const observed = relOf(weatherRow.occurred_at_utc) || 'at an unknown time';
      return el('div', { class: 'weather', dataset: { weatherStatus: weatherStatus || 'unknown' } }, [
        el('div', { class: 'weather__now' }, [
          el('span', { class: 'weather__temp', text: formatTemp(temp) }),
          el('span', { class: 'weather__summary', text: weatherRow.summary || 'condition not reported' }),
        ]),
        el('p', {
          class: 'weather__meta',
          // The instant comes from the row the client is reading (rule 9); the age is a
          // rendering of it, not a second number from a different clock.
          text: `observed ${observed}${weatherStatus === 'partial' ? ' · stale snapshot' : ''}`,
        }),
      ]);
    };
    const weatherGlyph = weatherRow?.is_day
      ? '<circle cx="12" cy="12" r="4" /><path d="M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5L19 19M19 5l-1.5 1.5M6.5 17.5L5 19" />'
      : '<path d="M20 14.5A8 8 0 0 1 9.5 4a7 7 0 1 0 10.5 10.5z" />';
    const calGlyph = '<rect x="3" y="5" width="18" height="16" rx="2" /><path d="M3 10h18M8 3v4M16 3v4" />';
    const calWrap = state.views['calendar'] || {};
    const calData = calWrap.data || null;
    const calRows = Array.isArray(calData?.results) ? calData.results : [];
    const calStatus = String(calData?.status || '');
    const calEventWhen = (ev) => {
      const d = parseUtc(ev?.start_at_utc);
      if (!d) return 'time unknown';
      const localDay = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'America/Chicago', year: 'numeric', month: '2-digit', day: '2-digit',
      }).format(d);
      const isToday = calData?.today ? localDay === calData.today : false;
      const dayLbl = isToday ? 'Today' : new Intl.DateTimeFormat('en-US', {
        timeZone: 'America/Chicago', weekday: 'short',
      }).format(d);
      if (ev.all_day === true) return `${dayLbl} · All day`;
      const clk = debriefClock(ev.start_at_utc);
      return isToday ? (clk || 'Today') : `${dayLbl} ${clk || ''}`.trim();
    };
    const calendarBody = () => {
      if (calWrap.error && !calData) {
        return el('p', {
          class: 'state state--note',
          text: 'Your calendar could not be read just now. That is an outage, not a free day.',
        });
      }
      if (!calData && calWrap.loading) {
        return el('p', { class: 'state', text: 'Loading your schedule…' });
      }
      if (calStatus === 'not_reported' || (!calData && !calWrap.loading)) {
        return el('p', {
          class: 'state state--note',
          text: 'Calendar feed is not reporting. That is unknown, not a free day.',
        });
      }
      if (!calRows.length) {
        const win = Number(calData?.window_days) || 3;
        return el('p', {
          class: 'state',
          text: `Nothing scheduled in the next ${win} days.${calStatus === 'partial' ? ' (Rolling window only.)' : ''}`,
        });
      }
      const shown = calRows.slice(0, 4);
      const extra = calRows.length - shown.length;
      const list = el('ul', { class: 'cal-list', dataset: { calList: '' } }, shown.map(ev => {
        const xrefN = Number(ev.crossref_count) || 0;
        const inner = [
          el('span', { class: 'cal-row__main' }, [
            el('span', { class: 'cal-row__title', text: ev.title || '(untitled event)' }),
            el('span', { class: 'cal-row__when', text: calEventWhen(ev) }),
          ]),
          xrefN > 0 ? el('span', { class: 'cal-row__badge', text: `${xrefN} linked` }) : null,
        ];
        if (xrefN > 0) {
          return el('li', { class: 'cal-item' }, [
            el('button', {
              class: 'cal-row cal-row--link', type: 'button',
              dataset: { calCrossref: String(ev.id) },
              'aria-label': `${ev.title}, ${calEventWhen(ev)}, ${xrefN} related messages`,
              on: { click: () => openCrossref(ev.id) },
            }, inner),
          ]);
        }
        return el('li', { class: 'cal-item' }, [
          el('button', {
            class: 'cal-row cal-row--link', type: 'button',
            dataset: { calEvent: String(ev.id), calPrep: String(ev.id) },
            'aria-label': `Prep for ${ev.title || 'event'}, ${calEventWhen(ev)}`,
            on: { click: () => openPrepSheet({ eventId: ev.id, query: ev.title || '', eventTitle: ev.title || null, autoRun: true }) },
          }, inner),
        ]);
      }));
      return el('div', { class: 'cal-module', dataset: { calendarStatus: calStatus || 'unknown' } }, [
        list,
        extra > 0 ? el('p', { class: 'cal-module__more meta', text: `+ ${extra} more in the next ${Number(calData?.window_days) || 3} days` }) : null,
      ]);
    };

    const mailGlyph = '<path d="M4 6h16v12H4z" /><path d="M4 7l8 6 8-6" />';
    const mailWrap = state.views['mail'] || {};
    const mailData = mailWrap.data || null;
    const mailRows = Array.isArray(mailData?.results) ? mailData.results : [];
    const mailStatus = String(mailData?.status || '');
    const mailBody = () => {
      if (mailWrap.error && !mailData) {
        return el('p', {
          class: 'state state--note',
          text: 'Your mail could not be read just now. That is an outage, not an empty inbox.',
        });
      }
      if (!mailData && mailWrap.loading) {
        return el('p', { class: 'state', text: 'Loading recent mail…' });
      }
      if (mailStatus === 'not_reported' || (!mailData && !mailWrap.loading)) {
        return el('p', {
          class: 'state state--note',
          text: 'Email feed is not reporting. That is unknown, not an empty inbox.',
        });
      }
      if (!mailRows.length) {
        return el('p', {
          class: 'state',
          text: `No recent emails imported.${mailStatus === 'partial' ? ' (On-demand importer.)' : ''}`,
        });
      }
      const shown = mailRows.slice(0, 3);
      return el('div', { class: 'cal-module', dataset: { mailStatus: mailStatus || 'unknown' } }, [
        el('ul', { class: 'cal-list', dataset: { mailList: '' } }, shown.map(m => {
          const when = relOf(m.occurred_at_utc) || '';
          const sub = [m.sender, when].filter(Boolean).join(' · ');
          return el('li', { class: 'cal-item' }, [
            el('button', {
              class: 'cal-row cal-row--link mail-row', type: 'button',
              dataset: { mailItem: String(m.id) },
              on: { click: () => openMailDetail(m) },
            }, [
              el('span', { class: 'cal-row__main' }, [
                el('span', { class: 'cal-row__title', text: m.subject || '(no subject)' }),
                sub ? el('span', { class: 'cal-row__when', text: sub }) : null,
              ]),
            ]),
          ]);
        })),
      ]);
    };

    const mealsGlyph = '<path d="M4 3v7a2 2 0 0 0 2 2h1v9M7 3v7M10 3v7a2 2 0 0 1-2 2M16 3v18M16 3c2.2 0 4 2 4 5s-1.8 5-4 5" />';
    const mealsWrap = state.views['meals'] || {};
    const mealsData = mealsWrap.data || null;
    const mealsRows = Array.isArray(mealsData?.results) ? mealsData.results : [];
    const mealsStatus = String(mealsData?.status || '');
    const mealsUrl = mealsData?.app_url || 'https://meals.example.com';
    const mealsBody = () => {
      if (mealsWrap.error && !mealsData) {
        return el('p', {
          class: 'state state--note',
          text: 'The meal plan could not be read from meals.example.com just now. That is an outage, not an empty week.',
        });
      }
      if (!mealsData && mealsWrap.loading) {
        return el('p', { class: 'state', text: 'Loading this week’s dinners…' });
      }
      if (mealsStatus === 'not_reported' || (!mealsData && !mealsWrap.loading)) {
        return el('p', {
          class: 'state state--note',
          text: 'Meal app (meals.example.com) is not reporting. Dinner plan is unknown, not empty.',
        });
      }
      const upcoming = mealsRows.filter(d => !d.is_past);
      const shown = (upcoming.length ? upcoming : mealsRows).slice(0, 3);
      const planned = Number(mealsData?.week?.planned ?? mealsRows.filter(d => d.picked).length);
      const totalDays = Number(mealsData?.week?.total_days ?? mealsRows.length);
      if (!shown.length || planned === 0) {
        return el('div', { class: 'cal-module', dataset: { mealsStatus: mealsStatus || 'unknown' } }, [
          el('p', { class: 'state', text: 'No dinners picked this week yet.' }),
          el('div', { class: 'meals-module__foot' }, [
            el('a', {
              class: 'meals-module__link', href: mealsUrl, target: '_blank', rel: 'noopener noreferrer',
              text: 'Plan on meals.example.com ↗',
            }),
          ]),
        ]);
      }
      return el('div', { class: 'cal-module', dataset: { mealsStatus: mealsStatus || 'unknown' } }, [
        el('ul', { class: 'cal-list', dataset: { mealsList: '' } }, shown.map(d => {
          const dayLbl = d.is_today ? 'Tonight' : (d.weekday || '');
          const title = d.picked ? (d.dinner || d.name || 'Planned') : 'Not picked yet';
          const sub = [
            dayLbl,
            d.evening_load ? `${d.evening_load} evening` : '',
            d.warn ? 'quick swap?' : '',
          ].filter(Boolean).join(' · ');
          return el('li', { class: 'cal-item' }, [
            el('button', {
              class: 'cal-row cal-row--link meal-row', type: 'button',
              dataset: { mealDay: String(d.date || '') },
              'aria-label': `${dayLbl}: ${title}. Open week meal plan.`,
              on: { click: () => openMealsSheet() },
            }, [
              el('span', { class: 'cal-row__main' }, [
                el('span', { class: 'cal-row__title', text: title }),
                sub ? el('span', { class: 'cal-row__when', text: sub }) : null,
              ]),
            ]),
          ]);
        })),
        el('div', { class: 'meals-module__foot' }, [
          el('span', { class: 'meta', text: `${planned}/${totalDays} planned` }),
          el('a', {
            class: 'meals-module__link', href: mealsUrl, target: '_blank', rel: 'noopener noreferrer',
            text: 'meals.example.com ↗',
          }),
        ]),
      ]);
    };

    const watchGlyph = '<rect x="3" y="5" width="18" height="14" rx="2.5" /><polygon points="10,9 16,12 10,15" />';
    const mediaWrap = state.views['media'] || {};
    const mediaData = mediaWrap.data || null;
    const mediaRows = Array.isArray(mediaData?.results) ? mediaData.results : [];
    const mediaStatus = String(mediaData?.status || '');
    const watchBody = () => {
      if (mediaWrap.error && !mediaData) {
        return el('p', {
          class: 'state state--note',
          text: 'Curated Watch shelf could not be read just now. That is an outage, not an empty shelf.',
        });
      }
      if (!mediaData && mediaWrap.loading) {
        return el('p', { class: 'state', text: 'Loading curated picks…' });
      }
      if (mediaStatus === 'not_reported' || (!mediaData && !mediaWrap.loading)) {
        return el('p', {
          class: 'state state--note',
          text: 'Media curator has not run yet. Watch shelf is unknown, not empty.',
        });
      }
      const focused = state.pillar ? mediaRows.filter(it => pillarMatches(it, state.pillar)) : mediaRows;
      const shown = focused.slice(0, 3);
      if (!shown.length) {
        return el('div', { class: 'cal-module', dataset: { watchModStatus: mediaStatus || 'unknown' } }, [
          el('p', {
            class: 'state',
            text: state.pillar
              ? `No picks in ${pillarInfo(state.pillar).short} right now (${mediaRows.length} in other pillars).`
              : 'Finite Watch shelf is clear — zero Shorts, no feed to scroll.',
          }),
          el('div', { class: 'meals-module__foot' }, [
            el('button', {
              class: 'btn btn--ghost', type: 'button',
              dataset: { todayWatchOpen: '' },
              text: 'Open Watch shelf →',
              on: { click: () => setTab('watch') },
            }),
          ]),
        ]);
      }
      return el('div', { class: 'cal-module', dataset: { watchModStatus: mediaStatus || 'unknown' } }, [
        el('ul', { class: 'cal-list', dataset: { watchModList: '' } }, shown.map(it => {
          const isPod = it.media_kind === 'podcast';
          const dur = formatMediaDuration(it.duration_seconds);
          const sub = [
            isPod ? 'Podcast' : '',
            pillarInfo(it.pillar).short,
            dur,
            isPod ? (it.bedtime_fit ? 'Bedtime ✓' : '') : (it.ad_free_video_ready ? 'Ad-free ✓' : ''),
          ].filter(Boolean).join(' · ');
          return el('li', { class: 'cal-item' }, [
            el('button', {
              class: 'watch-mod-row', type: 'button',
              dataset: { watchModItem: it.video_id },
              on: { click: () => openMediaPlayer(it) },
            }, [
              el('span', { class: 'cal-row__main' }, [
                el('span', { class: 'cal-row__title', text: it.title }),
                sub ? el('span', { class: 'cal-row__when', text: sub }) : null,
              ]),
            ]),
          ]);
        })),
        el('div', { class: 'meals-module__foot' }, [
          el('span', { class: 'meta', text: `${mediaRows.length} curated` }),
          el('button', {
            class: 'btn btn--ghost', type: 'button',
            dataset: { todayWatchOpen: '' },
            text: 'Open Watch shelf →',
            on: { click: () => setTab('watch') },
          }),
        ]),
      ]);
    };

    const deck = el('div', { class: 'deck' });
    const module = (label, glyph, body) => el('section', { class: 'module' }, [
      el('div', { class: 'module__head' }, [
        el('span', { class: 'module__glyph', 'aria-hidden': 'true' }, icon(glyph, 16)),
        el('h3', { class: 'module__title', text: label }),
      ]),
      body,
    ]);

    deck.append(module('Weather', weatherGlyph, weatherBody()));
    deck.append(module('Up next', calGlyph, calendarBody()));
    deck.append(module('Mail', mailGlyph, mailBody()));
    deck.append(module('Meals', mealsGlyph, mealsBody()));
    deck.append(module('Watch', watchGlyph, watchBody()));
    wrap.append(deck);
    return wrap;
  }

  const RECORD_TABS = [
    { id: 'queue', label: 'Queue' },
    { id: 'timeline', label: 'Timeline' },
    { id: 'ledger', label: 'Ledger' },
    { id: 'prep', label: 'Prep' },
    { id: 'infra', label: 'Infra' },
    // W-46: the app's own brief left Today; its reading view lives here until it is retired.
    { id: 'brief', label: 'Brief' },
  ];

  function renderRecordsPrep(view) {
    const frag = document.createDocumentFragment();
    const wrap = el('section', { class: 'prep-hub', dataset: { screen: 'prep' } });
    const p = state.prep;
    const jobs = Array.isArray(view?.data?.results)
      ? view.data.results
      : (Array.isArray(p.jobs) ? p.jobs : []);

    // Quick launch bar right at the top of Records -> Prep
    const quickInput = el('input', {
      class: 'join-input', type: 'text', placeholder: 'Prep me for… (person or event)',
      maxlength: '300', disabled: p.busy, dataset: { prepHubInput: '' },
      'aria-label': 'Start a new relationship or event prep',
      on: {
        input: () => { p.query = quickInput.value; },
        keydown: (ev) => {
          if (ev.key === 'Enter' && !ev.shiftKey) {
            ev.preventDefault();
            openPrepSheet({ query: quickInput.value, autoRun: true });
          }
        },
      },
    });
    quickInput.value = p.query || '';
    wrap.append(el('div', { class: 'join-composer prep-hub__bar' }, [
      quickInput,
      el('button', {
        class: 'btn join-send', type: 'button', text: 'Prep',
        disabled: p.busy, dataset: { prepHubSubmit: '' },
        on: { click: () => openPrepSheet({ query: quickInput.value, autoRun: true }) },
      }),
      el('button', {
        class: 'btn btn--ghost prep-hub__voice', type: 'button', text: 'Voice',
        disabled: p.busy, dataset: { prepHubVoice: '' },
        on: { click: () => openPrepSheet() },
      }),
    ]));

    // Active running jobs on the server
    const running = jobs.filter(j => j && j.status === 'running');
    if (running.length) {
      wrap.append(el('div', { class: 'prep-hub__group' }, [
        el('h3', { class: 't4 prep-hub__h', text: 'In progress' }),
        ...running.map(j => el('button', {
          class: 'card prep-hub__card prep-hub__card--running', type: 'button',
          dataset: { prepHubJob: j.job_id },
          on: { click: () => prepOpenJob(j.job_id) },
        }, [
          el('div', { class: 'prep-progress__top' }, [
            el('span', { class: 'prep-pulse', 'aria-hidden': 'true' }),
            el('strong', { class: 'prep-progress__title', text: `Prepping ${j.target || 'brief'}…` }),
            el('span', { class: 'meta', text: j.started_at_utc ? (relOf(j.started_at_utc) || 'running') : 'running' }),
          ]),
          el('p', { class: 'meta prep-hub__sub', text: prepPhaseText(p.elapsedSec, j.depth_used, j.phase) }),
        ])),
      ]));
    }

    // Completed & failed saved briefs from the server
    const saved = jobs.filter(j => j && j.status !== 'running');
    if (view?.loading && !jobs.length) {
      wrap.append(skeletons(3));
    } else if (!saved.length && !running.length) {
      wrap.append(el('div', { class: 'empty', role: 'status' }, [
        el('p', { class: 't3', text: 'No prep briefs yet' }),
        el('p', { class: 'sub', text: 'Type someone’s name above or tap any upcoming calendar block to generate a text + audio prep brief that stays saved here.' }),
      ]));
    } else if (saved.length) {
      wrap.append(el('div', { class: 'prep-hub__group' }, [
        el('h3', { class: 't4 prep-hub__h', text: `Saved briefs (${saved.length})` }),
        ...saved.map(j => {
          const isFailed = j.status === 'failed';
          const when = j.finished_at_utc || j.started_at_utc;
          const bits = [
            j.depth_used === 'deep' ? 'Deep dive' : 'Quick prep',
            j.has_audio ? 'Audio' : null,
            when ? (relOf(when) || dayClockOf(when)) : null,
          ].filter(Boolean);
          return el('button', {
            class: 'card prep-hub__card', type: 'button',
            dataset: { prepHubJob: j.job_id, prepHubStatus: j.status },
            on: { click: () => prepOpenJob(j.job_id, { autoPlay: false }) },
          }, [
            el('div', { class: 'prep-hub__top' }, [
              el('span', { class: 't4 prep-hub__title', text: j.target || 'Prep brief' }),
              j.has_audio ? el('span', { class: 'history-item__audio', text: 'Audio' }) : null,
            ]),
            isFailed
              ? el('p', { class: 'meta prep-hub__err', text: j.error || 'Failed — tap to retry' })
              : (j.summary ? el('p', { class: 'sub prep-hub__summary', text: j.summary }) : null),
            el('span', { class: 'meta prep-hub__meta', text: bits.join(' · ') }),
          ]);
        }),
      ]));
    }

    frag.append(wrap);
    return frag;
  }

  function renderLedger(view) {
    const frag = document.createDocumentFragment();
    const wrap = el('section', { class: 'ledger', dataset: { screen: 'ledger' } });
    const payload = view?.data || null;
    const counts = payload?.counts || { open: 0, entries: 0, total: 0 };

    const kinds = [
      { id: 'open', label: `Open (${fmtInt(counts.open || 0)})` },
      { id: 'entries', label: `Logged (${fmtInt(counts.entries || 0)})` },
      { id: 'all', label: `All (${fmtInt(counts.total || 0)})` },
    ];
    wrap.append(el('div', {
      class: 'segmented segmented--compact ledger__filters', role: 'tablist', 'aria-label': 'Ledger filter',
    }, kinds.map(k => el('button', {
      class: `seg ${state.ledgerKind === k.id ? 'is-on' : ''}`, type: 'button', role: 'tab',
      'aria-selected': String(state.ledgerKind === k.id),
      dataset: { ledgerKind: k.id }, text: k.label,
      on: { click: () => { state.ledgerKind = k.id; paint(); load('ledger'); } },
    }))));

    if (counts?.by_pillar) {
      wrap.append(pillarBar(counts.by_pillar, { label: 'Filter ledger by pillar', showZero: true, scroll: true }));
    }

    if (payload) wrap.append(notesStrip(payload));

    if (view?.error && !payload) {
      wrap.append(errorPanel(view.error, () => load('ledger')));
      frag.append(wrap);
      return frag;
    }
    if (view?.loading && !payload) {
      wrap.append(skeletons(3));
      frag.append(wrap);
      return frag;
    }
    if (!payload || payload.status === 'not_reported') {
      wrap.append(el('div', { class: 'empty empty--unknown', dataset: { ledgerEmpty: '' } }, [
        el('p', { class: 't3', text: 'Family Ledger is not reporting' }),
        el('p', { class: 'sub', text: payload?.reason || 'The ledger feed has not reported. That is unknown, not empty.' }),
      ]));
      frag.append(wrap);
      return frag;
    }
    const items = (Array.isArray(payload.results) ? payload.results : [])
      .filter(it => !state.dismissed.has(`event:${it.id}`) && (!state.pillar || pillarMatches(it, state.pillar)));
    if (!items.length) {
      const otherLedger = state.pillar && counts?.by_pillar ? pillarCountsSum(counts.by_pillar, state.pillar) : 0;
      if (state.pillar && otherLedger > 0) {
        wrap.append(el('div', { class: 'empty empty--quiet', dataset: { ledgerEmpty: '', pillarEmpty: state.pillar } }, [
          el('p', { class: 't3', text: `No ledger items in ${pillarInfo(state.pillar).label}` }),
          el('p', { class: 'sub', text: `${otherLedger} in other pillars.` }),
          el('button', {
            class: 'btn btn--ghost', type: 'button', dataset: { pillarShowAll: '' },
            text: 'Show all pillars',
            on: { click: () => setPillar(null) },
          }),
        ]));
      } else {
        wrap.append(el('div', { class: 'empty empty--quiet', dataset: { ledgerEmpty: '' } }, [
          el('p', { class: 't3', text: state.ledgerKind === 'open' ? 'No open household loops' : 'No ledger items' }),
          el('p', { class: 'sub', text: 'Nothing matching this filter in the Family Ledger right now.' }),
        ]));
      }
      frag.append(wrap);
      return frag;
    }

    const list = el('ul', { class: 'ledger__list', dataset: { ledgerList: '' } }, items.map(it => {
      const isOpen = it.entry_kind === 'open_item';
      const askPrompt = `About this Family Ledger item (${it.ledger_date}): ${it.text}`;
      return el('li', {
        class: 'ledger-card',
        dataset: { ledgerId: String(it.id), ledgerKind: it.entry_kind, pillar: pillarKeyOf(it) },
      }, [
        el('div', { class: 'ledger-card__top' }, [
          el('span', { class: 'ledger-card__badge', text: isOpen ? 'Open loop' : 'Logged' }),
          pillarTag(it.pillar),
          el('span', { class: 'ledger-card__date', text: it.ledger_date || '' }),
        ]),
        el('p', { class: 'ledger-card__text', text: it.text }),
        el('div', { class: 'ledger-card__actions' }, [
          el('button', {
            class: 'ledger-card__ask', type: 'button',
            dataset: { ledgerAsk: String(it.id) }, text: 'Ask Join',
            on: {
              click: () => {
                const deb = state.views['debrief']?.data?.results?.[0] || { id: null, kind: 'catchup', slot: 'afternoon', sections: [] };
                openJoinSheet(deb);
                state.join.draft = askPrompt.slice(0, 900);
                renderSheet();
              },
            },
          }),
          el('button', {
            class: 'btn btn--ghost btn--dismiss', type: 'button',
            'aria-label': `Dismiss ledger item from ${it.ledger_date || 'Family Ledger'}`,
            dataset: { ledgerDismiss: String(it.id) }, text: '×',
            on: {
              click: () => dismiss({ kind: 'event', id: it.id, title: it.text }),
            },
          }),
        ]),
      ]);
    }));
    wrap.append(list);
    if (state.dismissed.size) wrap.append(undoRow());
    frag.append(wrap);
    return frag;
  }

  /**
   * Records holds the surfaces that used to be tabs. The renderers are unchanged — what
   * changed is that they are no longer the first thing the reader meets. The debrief and
   * what is waiting come first on Today; the working surfaces are one level down.
   */
  function renderRecords() {
    const frag = document.createDocumentFragment();
    const searchInput = el('input', {
      class: 'search-input', type: 'search', placeholder: 'Search debriefs, mail, SMS, ledger…',
      maxlength: '120', dataset: { recordsSearch: '' },
      'aria-label': 'Search all local records',
      on: {
        input: () => {
          state.search.query = searchInput.value;
          if (!searchInput.value.trim() && state.search.active) runRecordsSearch('');
        },
        keydown: (ev) => {
          if (ev.key === 'Enter') { ev.preventDefault(); runRecordsSearch(searchInput.value); }
        },
      },
    });
    searchInput.value = state.search.query || '';
    frag.append(el('div', { class: 'search-bar' }, [
      searchInput,
      state.search.active
        ? el('button', {
            class: 'btn btn--ghost search-clear', type: 'button', dataset: { recordsSearchClear: '' },
            text: 'Clear', on: { click: () => runRecordsSearch('') },
          })
        : null,
      el('button', {
        class: 'btn search-go', type: 'button', dataset: { recordsSearchGo: '' },
        text: 'Search', on: { click: () => runRecordsSearch(searchInput.value) },
      }),
    ]));

    if (state.search.active) {
      frag.append(renderSearchPanel());
      return frag;
    }

    frag.append(el('div', { class: 'segmented segmented--records', role: 'tablist', 'aria-label': 'Records' },
      RECORD_TABS.map(t => el('button', {
        class: `seg ${state.recordsTab === t.id ? 'is-on' : ''}`,
        type: 'button', role: 'tab',
        'aria-selected': String(state.recordsTab === t.id),
        dataset: { recordsTab: t.id },
        text: t.label,
        on: { click: () => { state.recordsTab = t.id; telemetrySyncSurface(); telemetryAction('records_tab', `tab:records/${t.id}`); paint('records'); load(t.id); } },
      }))));
    const view = state.views[cacheKey(state.recordsTab)] || {};
    if (state.recordsTab === 'timeline') frag.append(renderTimeline(view));
    else if (state.recordsTab === 'ledger') frag.append(renderLedger(view));
    else if (state.recordsTab === 'prep') frag.append(renderRecordsPrep(view));
    else if (state.recordsTab === 'infra') frag.append(renderInfra(view));
    else if (state.recordsTab === 'brief') frag.append(renderBrief(view));
    else frag.append(renderQueue(view));
    return frag;
  }

  /* ---------------------------------------------------------------------------
     14. Shell: tabs, header, sheet, paint
     ------------------------------------------------------------------------ */

  // Two destinations, not four. The recovered reference has one home surface and a
  // secondary area; the old shell made the reader choose between three dashboards
  // before reading anything.
  const TABS = [
    { id: 'today', label: 'Today' },
    { id: 'watch', label: 'Watch' },
    { id: 'records', label: 'Records' },
  ];

  // A screen is composed from cached route payloads, so a payload arriving must
  // repaint the screen that consumes it — not just the screen whose id it shares.
  const SCREEN_DEPS = {
    today: ['weather', 'calendar', 'mail', 'meals', 'media', 'debrief', 'queue', 'proposals'],
    watch: ['media'],
    records: ['queue', 'fold', 'timeline', 'ledger', 'prep', 'infra', 'brief'],
    debrief: ['debrief', 'debrief_earlier'],
    proposals: ['proposals'],
  };

  const VIEWS = {
    // Today is the home: the latest debrief, then what is waiting (W-46). Records holds the
    // surfaces the old shell put on tabs — same renderers, one level down.
    today: {
      title: 'lifeos', sub: '',
      load: () => { load('weather'); load('calendar'); load('mail'); load('meals'); load('media'); load('debrief'); load('queue'); load('proposals'); },
    },
    watch: {
      title: 'Watch', sub: '5 pillars · YouTube & Podcasts · before-bed ready',
      load: () => load('media'),
    },
    // The full-height reading view of a debrief; reached from Today, deep-linkable.
    debrief: {
      title: 'Debrief', sub: '',
      load: () => {
        if (state.debriefRead === 'debrief_earlier' && state.debriefEarlier) {
          load('debrief_earlier', state.debriefEarlier);
        } else {
          load('debrief');
        }
      },
    },
    proposals: {
      title: 'Proposals', sub: 'Weekly suggestions · nothing auto-applied',
      load: () => load('proposals'),
    },
    records: {
      title: 'Records', sub: 'Everything the overlay knows',
      load: () => load(state.recordsTab),
    },
    // Still routable: `?tab=queue|timeline|infra|brief` deep-links, the harness, and
    // the deployed probe all address these directly.
    queue:    { title: 'Queue',    sub: 'Waiting on me',        load: () => load('queue') },
    timeline: { title: 'Timeline', sub: 'Everything, one axis', load: () => load('timeline') },
    ledger:   { title: 'Family Ledger', sub: 'Household loops & notes', load: () => load('ledger') },
    infra:    { title: 'Infra',    sub: 'What is collecting',   load: () => load('infra') },
    brief:    { title: 'Brief',    sub: 'Not generated yet',    load: () => load('brief') },
    ask:      { title: 'Ask',      sub: 'Not in v1',            load: () => null },
  };

  function buildTabs() {
    const bar = $('#app-tabs');
    bar.replaceChildren();
    for (const t of TABS) {
      bar.append(el('button', {
        class: 'tab', type: 'button', role: 'tab',
        'aria-selected': String(state.tab === t.id),
        dataset: { tab: t.id },
        on: { click: () => setTab(t.id) },
      }, [
        el('span', { class: 'tab__icon' }, [icon(TAB_ICONS[t.id], 20)]),
        el('span', { class: 'tab__label', text: t.label }),
        // Fix #7 — `hidden` is set up front. An empty badge span with a background
        // still painted an 18x18 teal dot on Timeline and Infra (measured: w=18 h=18,
        // hidden=false, bg rgb(10,95,125), text "") — which reads as "unread" and means
        // nothing. Only Queue ever fills this, and settings says what it counts.
        el('span', { class: 'tab__badge', dataset: { badge: t.id }, hidden: true }),
      ]));
    }
  }

  function setTab(id) {
    if (!VIEWS[id]) return;
    const changed = state.tab !== id;
    state.tab = id;
    closeSheet();
    telemetrySyncSurface();
    if (changed) telemetryAction('tab_switch', `tab:${id}`);
    paint();
    if (changed || !state.views[cacheKey(id)]?.data) VIEWS[id].load();
    // scroll back to the thumb zone
    const main = $('#app-main');
    if (main) main.scrollTop = 0;
  }

  function cacheKey(id) {
    if (id === 'timeline') return `timeline:${state.timelineRange}`;
    if (id === 'ledger') return `ledger:${state.ledgerKind}`;
    if (id === 'watch') return 'media';
    return id;
  }

  function pathFor(id, opts = {}) {
    switch (id) {
      case 'queue': {
        // W-8: the queue the client shows first is the bounded "needs you today" set the
        // read model chose (`v_needs_you`). One request, at most 7 rows, no cursor.
        const q = new URLSearchParams({ section: 'top' });
        if (state.pillar) q.set('pillar', state.pillar);
        return `/inbox?${q.toString()}`;
      }
      case 'fold': {
        // Everything else, one tap away. `before` is the API's input name; its VALUE is
        // the opaque `cursor` the previous page returned, not an id.
        const q = new URLSearchParams({ section: 'fold', limit: '50' });
        if (state.pillar) q.set('pillar', state.pillar);
        if (opts.before) q.set('before', String(opts.before));
        return `/inbox?${q.toString()}`;
      }
      case 'timeline': {
        const w = timelineWindow();
        return `/timeline?from=${encodeURIComponent(w.from)}&to=${encodeURIComponent(w.to)}&limit=200`;
      }
      case 'infra': return '/infra';
      case 'brief': return '/brief/latest';
      // W-46: the debrief the reader should see now, and one named debrief of today. The date is
      // the payload's own `today` (a local calendar day), never one the client worked out.
      case 'debrief': return '/debrief/latest';
      case 'debrief_earlier': {
        const q = new URLSearchParams({ date: opts.date, kind: opts.kind });
        if (opts.slot) q.set('slot', opts.slot);
        return `/debrief?${q.toString()}`;
      }
      case 'weather': return '/weather';
      case 'meals': return '/meals';
      case 'media': return '/media';
      case 'calendar': return '/calendar?days=3';
      case 'mail': return '/mail?limit=6';
      case 'proposals': return '/proposals';
      case 'ledger': {
        const q = new URLSearchParams({ kind: state.ledgerKind, limit: '40' });
        if (state.pillar) q.set('pillar', state.pillar);
        return `/ledger?${q.toString()}`;
      }
      case 'prep': return '/prep/list?limit=20';
      default: return null;
    }
  }

  // One in-flight GET per key. Without this, a re-fetch started by dismiss() can land
  // after an undo() and silently re-apply the server's view of a row the user has just
  // restored — the classic race, and it made undo look broken.
  const inflight = new Map();

  /** Mirror the last payload per route for the harness. Read-only, never rendered. */
  function exposeForTests(key, data) {
    const bag = (window.__lifeos_views = window.__lifeos_views || {});
    bag[key] = data;
  }

  async function load(id, opts = {}) {
    const p = pathFor(id, opts);
    if (!p) return;
    const key = cacheKey(id);
    const prior = state.views[key];
    state.views[key] = { ...(prior || {}), loading: true, error: null };
    if (!opts.quiet) paint(id);

    const token = (inflight.get(key) || 0) + 1;
    inflight.set(key, token);
    try {
      const data = await apiGet(p);
      if (inflight.get(key) !== token) return;      // superseded: drop the answer
      if (id === 'fold' && opts.before && prior?.data?.results?.length) {
        // Page 2 must not evict page 1: "Load older" reads as append, and replacing
        // the list the reader is looking at is the bug that makes a feed unusable.
        state.views[key] = {
          data: { ...data, results: [...prior.data.results, ...(data.results || [])] },
          loading: false, error: null, ts: Date.now(),
        };
      } else {
        state.views[key] = { data, loading: false, error: null, ts: Date.now() };
      }
      // Kept for `check_web.py`: it asserts no payload ever exposes a raw
      // `occurred_at` (§4 rule 6). Cheap, and the alternative is a test that greps
      // source instead of inspecting what actually arrived over the wire.
      exposeForTests(key, data);
    } catch (err) {
      if (inflight.get(key) !== token) return;
      state.views[key] = { data: prior?.data || null, loading: false, error: err, ts: Date.now() };
    }
    // Today and Records are composed from other routes' payloads, so a payload
    // landing must repaint the screen that consumes it, not merely the screen that
    // shares its id.
    const deps = SCREEN_DEPS[state.tab];
    // The fold belongs to the queue screen, which is not a composed screen: its answer must
    // repaint whichever screen shows it.
    if ((deps && deps.includes(id)) || id === 'fold') paint(); else paint(id);
  }


  async function loadHealth() {
    try {
      state.health = await apiGet('/health');
      state.healthError = null;
    } catch (err) {
      state.health = null;
      state.healthError = err;
    }
    if (state.tab === 'infra' || state.settingsOpen) paint();
  }

  /* --- the settings bottom sheet (a panel, not a page) ------------------- */

  function openSheet() {
    state.settingsOpen = true;
    telemetrySyncSurface();
    renderSheet();
    const sb0 = $('#sheet-body');
    if (sb0) sb0.scrollTop = 0;
    $('#settings-sheet').hidden = false;
    $('#sheet-scrim').hidden = false;
    requestAnimationFrame(() => {
      $('#settings-sheet').classList.add('is-open');
      $('#settings-sheet').setAttribute('aria-hidden', 'false');
      (( $('#sheet-body button, #sheet-body [tabindex]') || $('#settings-sheet')));
    });
    // focus trap entry
    const first = $('#sheet-body').querySelector('button, [tabindex="0"]') || $('#settings-sheet');
    first && first.focus?.();
    document.addEventListener('keydown', onSheetKey);
  }

  function closeSheet() {
    if (!state.settingsOpen) return;
    state.settingsOpen = false;
    const sheet = $('#settings-sheet');
    sheet.classList.remove('is-open');
    sheet.setAttribute('aria-hidden', 'true');
    $('#sheet-scrim').hidden = true;
    setTimeout(() => { if (!state.settingsOpen) sheet.hidden = true; }, 180);
    document.removeEventListener('keydown', onSheetKey);
    if (state.crossref.open) state.crossref = { open: null, data: null, error: null, loading: false };
    if (state.history.open) state.history = { ...state.history, open: false };
    if (state.join.open) {
      joinStopRec(false);
      joinStopVoice();
      state.join = { ...state.join, open: false };
    }
    if (state.feedback.open) {
      feedbackStopRec(false);
      state.feedback = { ...state.feedback, open: false };
    }
    if (state.prep.open) {
      prepStopAll();
      state.prep.open = false;
      syncPrepDock();
    }
    state.mailDetail = null;
    state.mealsSheetOpen = false;
    state.pillarSheetOpen = false;
    resetMediaSheets();
    telemetrySyncSurface();
  }

  function onSheetKey(e) {
    // Escape is the one gesture that must work; swipe-down is a nice extra.
    if (e.key === 'Escape') { e.preventDefault(); closeSheet(); return; }
    if (e.key !== 'Tab') return;
    const f = [...$('#settings-sheet').querySelectorAll('button, [tabindex="0"], a[href]')]
      .filter(n => !n.disabled);
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  function renderSheet() {
    const body = $('#sheet-body');
    const titleEl = $('#sheet-title');
    const frag = document.createDocumentFragment();

    if (state.crossref.open) {
      if (titleEl) titleEl.textContent = 'Cross-references';
      renderCrossref(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.history.open) {
      if (titleEl) titleEl.textContent = 'Past debriefs';
      renderDebriefHistory(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.join.open) {
      if (titleEl) titleEl.textContent = state.join.ask ? 'Discuss item' : 'Join briefing';
      renderJoinSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.feedback.open) {
      if (titleEl) titleEl.textContent = 'Send feedback';
      renderFeedbackSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.prep.open) {
      if (titleEl) titleEl.textContent = 'Prep brief';
      renderPrepSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.mailDetail) {
      if (titleEl) titleEl.textContent = 'Email';
      renderMailDetail(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.mealsSheetOpen) {
      if (titleEl) titleEl.textContent = 'Dinner plan';
      renderMealsSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.media.playerItem) {
      if (titleEl) titleEl.textContent = 'Watch';
      renderMediaPlayerSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.media.saveOpen) {
      if (titleEl) titleEl.textContent = 'Save YouTube link';
      renderMediaSaveSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.media.channelsOpen) {
      if (titleEl) titleEl.textContent = 'Trusted channels';
      renderMediaChannelsSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (state.pillarSheetOpen) {
      if (titleEl) titleEl.textContent = 'Focus on a pillar';
      renderPillarSheet(frag);
      body.replaceChildren(frag);
      return;
    }
    if (titleEl) titleEl.textContent = 'Settings';

    const curRate = audioPlayer.rate || audioRateRead();
    const curFollow = audioPlayer.follow === null ? audioFollowRead() : audioPlayer.follow;

    frag.append(el('div', { class: 'sheet__group' }, [
      el('h3', { class: 'sheet__h t4', text: 'Playback & listening' }),
      el('div', { class: 'row row--static row--stack' }, [
        el('span', { class: 'row__k', text: 'Playback speed' }),
        el('div', { class: 'segmented segmented--compact segmented--grid', role: 'group', 'aria-label': 'Default playback speed' },
          [1, 1.25, 1.5, 2].map(r => el('button', {
            class: `seg ${curRate === r ? 'is-on' : ''}`, type: 'button',
            'aria-pressed': String(curRate === r), dataset: { settingsRate: String(r) },
            text: audioRateLabel(r),
            on: { click: () => { audioRateSet(r); renderSheet(); } },
          }))),
      ]),
      el('button', {
        class: 'row', type: 'button', dataset: { settingsFollow: String(curFollow) },
        'aria-pressed': String(curFollow),
        on: { click: () => { audioFollowSet(!curFollow); renderSheet(); } },
      }, [
        el('span', { class: 'row__k', text: 'Auto-follow playing section' }),
        el('span', { class: 'row__v', text: curFollow ? 'On' : 'Off' }),
      ]),
      el('div', { class: 'row row--static row--stack' }, [
        el('span', { class: 'row__k', text: 'Join voice' }),
        el('div', { class: 'segmented segmented--compact segmented--voices', role: 'group', 'aria-label': 'Join voice' },
          JOIN_VOICES.map(v => el('button', {
            class: `seg ${joinVoiceRead() === v ? 'is-on' : ''}`, type: 'button',
            'aria-pressed': String(joinVoiceRead() === v), dataset: { settingsVoice: v },
            text: v,
            on: { click: () => { joinVoiceSet(v); renderSheet(); } },
          }))),
      ]),
      el('div', { class: 'row row--static' }, [
        el('span', { class: 'row__k', text: 'Temperature unit' }),
        el('div', { class: 'segmented segmented--compact', role: 'group', 'aria-label': 'Temperature unit' },
          ['F', 'C'].map(u => el('button', {
            class: `seg ${tempUnitRead() === u ? 'is-on' : ''}`, type: 'button',
            'aria-pressed': String(tempUnitRead() === u), dataset: { settingsTemp: u },
            text: `°${u}`,
            on: { click: () => { tempUnitSet(u); renderSheet(); } },
          }))),
      ]),
    ]));

    frag.append(el('div', { class: 'sheet__group' }, [
      el('h3', { class: 'sheet__h t4', text: 'Coverage & surfaces' }),
      el('button', {
        class: 'row', type: 'button', dataset: { settingsPrep: '' },
        on: { click: () => openPrepSheet() },
      }, [
        el('span', { class: 'row__k', text: 'Prep for someone' }),
        el('span', { class: 'row__v', text: (() => {
          if (state.prep.busy) return `Prepping ${state.prep.pendingLabel || '…'} (${state.prep.elapsedSec}s)`;
          if (state.prep.result?.target) return `Ready · ${state.prep.result.target}`;
          const rec = prepRecentRead()[0];
          return rec?.target ? `Recent · ${rec.target}` : 'text + audio';
        })() }),
      ]),
      el('button', {
        class: 'row', type: 'button', dataset: { settingsHistory: '' },
        on: { click: () => openDebriefHistory() },
      }, [
        el('span', { class: 'row__k', text: 'Past debriefs' }),
        el('span', { class: 'row__v', text: '30-day archive' }),
      ]),
      el('button', {
        class: 'row', type: 'button', dataset: { settingsProposals: '' },
        on: { click: () => setTab('proposals') },
      }, [
        el('span', { class: 'row__k', text: 'Weekly proposals' }),
        el('span', { class: 'row__v', text: (() => {
          const n = proposalsUnansweredCount(state.views['proposals']?.data);
          return n ? `${n} waiting` : 'review';
        })() }),
      ]),
      el('button', {
        class: 'row', type: 'button', dataset: { settingsLedger: '' },
        on: { click: () => { state.recordsTab = 'ledger'; setTab('records'); } },
      }, [
        el('span', { class: 'row__k', text: 'Family Ledger' }),
        el('span', { class: 'row__v', text: 'household hub' }),
      ]),
      el('button', { class: 'row', type: 'button', on: { click: () => { state.recordsTab = 'infra'; setTab('records'); } } }, [
        el('span', { class: 'row__k', text: 'Coverage notes' }),
        el('span', { class: 'row__v', text: `${notesSummary()} · always on` }),
      ]),
      el('button', { class: 'row', type: 'button', on: { click: () => setTab('brief') } }, [
        el('span', { class: 'row__k', text: 'Daily brief' }),
        el('span', { class: 'row__v', text: 'not generated' }),
      ]),
      el('button', { class: 'row', type: 'button', on: { click: () => setTab('ask') } }, [
        el('span', { class: 'row__k', text: 'Ask' }),
        el('span', { class: 'row__v', text: 'not in v1' }),
      ]),
    ]));

    const telPaused = telemetryIsPaused();
    frag.append(el('div', { class: 'sheet__group' }, [
      el('h3', { class: 'sheet__h t4', text: 'Feedback & backlog' }),
      el('button', {
        class: 'row', type: 'button',
        dataset: { settingsFeedback: '' },
        on: { click: () => openFeedbackSheet() },
      }, [
        el('span', { class: 'row__k', text: 'Send feedback to backlog' }),
        el('span', { class: 'row__v', text: 'Voice or text ›' }),
      ]),
    ]));

    frag.append(el('div', { class: 'sheet__group' }, [
      el('h3', { class: 'sheet__h t4', text: 'Privacy & usage' }),
      el('button', {
        class: 'row', type: 'button',
        dataset: { settingsTelemetryPause: String(telPaused) },
        'aria-pressed': String(telPaused),
        'aria-label': telPaused ? 'Resume usage telemetry' : 'Pause usage telemetry',
        on: { click: () => { telemetrySetPaused(!telPaused); renderSheet(); } },
      }, [
        el('span', { class: 'row__k', text: 'Usage telemetry' }),
        el('span', { class: 'row__v', text: telPaused ? 'Paused' : 'On' }),
      ]),
    ]));

    frag.append(el('div', { class: 'sheet__group' }, [
      el('details', { class: 'why' }, [
        el('summary', { class: 't4', text: 'Diagnostics & field names' }),
        el('div', { class: 'why__body sub' }, [
          el('div', { class: 'kv' }, [
            kv('API', API_BASE || 'same origin'),
            kv('Read model', state.health
              ? `ok · ${state.health.db ? `${fmtInt(state.health.db.event)} events` : 'counts hidden'}`
              : (state.healthError ? `unreachable (${state.healthError.message})` : '…')),
            kv('Newest event', state.health?.newest_event_utc
              ? [stamp(state.health.newest_event_utc), relOf(state.health.newest_event_utc)]
                  .filter(Boolean).join(' · ')
              : 'unknown'),
            kv('Dismissed this session', String(state.dismissed.size)),
            briefDiagnostic() ? kv('Brief source', briefDiagnostic()) : null,
            kv('Build', 'no build step · no CDN · no framework'),
          ]),
          kv('Times', 'occurred_at_utc, time_basis (utc | local_naive)'),
          kv('Feed status', 'connection.status, source_health.visibility'),
          kv('Coverage', 'source_health.window_start / window_end'),
          kv('Coverage notes', 'data_notes[] on every response'),
          kv('Queue', 'v_inbox (event.has_action, conflict.*)'),
          kv('Timeline', 'v_timeline, grouped by hour_bucket'),
          kv('Cross-references', 'v_crossref.match_basis'),
          kv('Brief', 'brief, brief_topic'),
        ]),
      ]),
      el('button', {
        class: 'btn btn--ghost btn--block', type: 'button', text: 'Reload everything',
        on: { click: () => { state.views = {}; state.crossref = { open: null, data: null, error: null, loading: false }; loadHealth(); closeSheet(); setTab('today'); } },
      }),
    ]));

    frag.append(el('button', {
      class: 'btn btn--close btn--block', type: 'button', text: 'Close',
      on: { click: closeSheet },
    }));

    body.replaceChildren(frag);
  }

  function kv(k, v) {
    return el('div', { class: 'kv__row' }, [
      el('span', { class: 'kv__k meta', text: k }),
      el('span', { class: 'kv__v', text: v }),
    ]);
  }

  /**
   * The brief endpoint may send a `diagnostic` bag naming tables/rows/writer. That is
   * the right level of detail for this sheet and the wrong level for the screen, so it
   * is rendered here only.
   */
  function briefDiagnostic() {
    const d = state.views['brief']?.data?.diagnostic;
    if (!d || typeof d !== 'object') return null;
    const parts = [];
    if (Array.isArray(d.tables) && d.tables.length) parts.push(d.tables.join(', '));
    if (typeof d.rows === 'number') parts.push(`${d.rows} rows`);
    if (d.scheduled === false) parts.push('no generator scheduled');
    return parts.length ? parts.join(' · ') : null;
  }

  function notesSummary() {
    const view = state.views[cacheKey(state.tab)];
    const info = readNotes(view?.data);
    if (info.missing) return 'unreported';
    const dead = info.notes.filter(n => String(n.status).toLowerCase() === 'dead').length;
    const partial = info.notes.filter(n => String(n.status).toLowerCase() === 'partial').length;
    if (!info.notes.length) return 'none';
    return [dead ? `${dead} dead` : null, partial ? `${partial} partial` : null,
            (!dead && !partial) ? 'all ok' : null].filter(Boolean).join(', ');
  }

  /* --- paint ------------------------------------------------------------- */

  function paint(only) {
    const id = state.tab;
    if (only && only !== id) { updateBadges(); return; }

    const meta = VIEWS[id];
    $('#screen-title').textContent = meta.title;
    $('#screen-sub').textContent = id === 'queue' ? subForQueue() : meta.sub;

    // The debrief and proposals views belong to Today: Today stays selected in the dock while open.
    for (const b of document.querySelectorAll('.tab')) {
      b.setAttribute('aria-selected', String(b.dataset.tab === ((id === 'debrief' || id === 'proposals') ? 'today' : id)));
    }

    const main = $('#app-main');
    const view = state.views[cacheKey(id)] || {};

    if (id === 'ask') { main.replaceChildren(renderAsk()); updateBadges(); return; }

    let node;
    try {
      if (id === 'today') node = renderToday();
      else if (id === 'watch') node = renderWatch(view);
      else if (id === 'records') node = renderRecords();
      else if (id === 'debrief') node = renderDebrief();
      else if (id === 'proposals') node = renderProposals(view);
      else if (id === 'queue') node = renderQueue(view);
      else if (id === 'timeline') node = renderTimeline(view);
      else if (id === 'ledger') node = renderLedger(view);
      else if (id === 'infra') node = renderInfra(view);
      else if (id === 'brief') node = renderBrief(view);
      else node = errorPanel(new Error('unknown tab'));
    } catch (err) {
      // A renderer throwing must not produce a blank screen: it produces a loud one.
      console.error(err);
      node = el('div', { class: 'empty empty--broken' }, [
        el('span', { class: 'chip chip--broke', text: 'RENDER FAILED' }),
        el('p', { class: 't3', text: 'This screen could not be drawn.' }),
        el('p', { class: 'meta', text: String(err && err.message || err) }),
      ]);
    }
    main.replaceChildren(node);
    updateBadges();
    syncMiniPlayer();
  }

  function subForQueue() {
    const v = state.views[cacheKey('queue')];
    const rows = Array.isArray(v?.data?.results) ? v.data.results : null;
    if (!rows) return 'Waiting on me';
    const n = rows.filter(r => !state.dismissed.has(queueItemKey(r))).length;
    const info = readNotes(v.data);
    const trouble = info.missing ? 'coverage unknown'
      : info.notes.some(x => String(x.status).toLowerCase() === 'dead') ? 'a collector is down'
      : info.notes.some(x => String(x.status).toLowerCase() === 'partial') ? 'declared holes'
      : 'all feeds reporting';
    return n ? `${n} open · ${trouble}` : `nothing open · ${trouble}`;
  }

  function updateBadges() {
    const v = state.views[cacheKey('queue')];
    const rows = Array.isArray(v?.data?.results) ? v.data.results : [];
    const n = rows.filter(r => !state.dismissed.has(queueItemKey(r))).length;
    // The count lives on the destination the reader can act on. With two tabs, the
    // number belongs to Records — Today previews it in its own counts grid.
    const b = document.querySelector('.tab__badge[data-badge="records"]');
    if (b) {
      b.textContent = n ? String(n) : '';
      b.hidden = !n;
    }
  }

  /* ---------------------------------------------------------------------------
     15. Boot
     ------------------------------------------------------------------------ */

  let pollHandle = null;

  function boot() {
    buildTabs();

    $('#settings-open').addEventListener('click', () => {
      state.crossref = { open: null, data: null, error: null, loading: false };
      state.history = { ...state.history, open: false };
      if (state.join.open) { joinStopRec(false); joinStopVoice(); }
      state.join = { ...state.join, open: false };
      state.mailDetail = null;
      state.mealsSheetOpen = false;
      state.pillarSheetOpen = false;
      resetMediaSheets();
      openSheet();
    });
    $('#sheet-scrim').addEventListener('click', closeSheet);

    // swiping down on the sheet's grip closes it — the phone gesture people expect
    const sheet = $('#settings-sheet');
    let startY = null;
    sheet.addEventListener('touchstart', (e) => {
      if (e.target.closest('.sheet__body')) return;
      startY = e.touches[0].clientY;
    }, { passive: true });
    sheet.addEventListener('touchmove', (e) => {
      if (startY === null) return;
      const dy = e.touches[0].clientY - startY;
      if (dy > 0) sheet.style.transform = `translateY(${dy}px)`;
    }, { passive: true });
    sheet.addEventListener('touchend', () => {
      const m = /translateY\((\d+)/.exec(sheet.style.transform || '');
      sheet.style.transform = '';
      if (m && Number(m[1]) > 70) closeSheet();
      startY = null;
    });

    // a11y live region for dismissals; created here so index.html stays plain
    document.body.append(el('div', { id: 'sr-live', class: 'sr-only', 'aria-live': 'polite' }));

    // PWA wiring is optional: the app is fully usable without the manifest. The
    // manifest is linked from index.html, not injected, so it works before JS runs.
    // The service worker only ever caches the shell (see sw.js); a cached queue would
    // be a stale queue, which is the one thing this UI must not show.
    try {
      if ('serviceWorker' in navigator && location.protocol === 'https:') {
        const hadController = !!navigator.serviceWorker.controller;
        let reloaded = false;
        navigator.serviceWorker.addEventListener('controllerchange', () => {
          if (hadController && !reloaded) { reloaded = true; location.reload(); }
        });
        navigator.serviceWorker.register('./sw.js', { updateViaCache: 'none' }).catch(() => { /* not fatal */ });
      }
    } catch { /* nothing here is load-bearing */ }

    loadHealth();
    prepSyncList({ quiet: true });
    const params = new URLSearchParams(location.search);
    const startTab = params.get('tab');
    state.tab = VIEWS[startTab] ? startTab : 'today';
    stampDaypart();   // the wash is a claim about time of day; set it before anything paints
    paint();
    telemetryStart();
    VIEWS[state.tab].load?.();

    // Keep the queue fresh without ever showing a stale one: no-store, re-fetch.
    pollHandle = setInterval(() => {
      if (document.hidden || state.settingsOpen) return;
      loadHealth();
      if (state.tab === 'queue' || state.tab === 'today') load('queue', { quiet: true });
      // A catch-up can land while the app is open: Today asks for latest debrief, calendar, and mail.
      if (state.tab === 'today') { load('debrief', { quiet: true }); load('calendar', { quiet: true }); load('mail', { quiet: true }); load('media', { quiet: true }); }
      if (state.tab === 'watch') load('media', { quiet: true });
      // W-49: the reading view refreshes the same way, and the reader's open/shut sections survive it.
      if (state.tab === 'debrief' && state.debriefRead === 'debrief') load('debrief', { quiet: true });
      stampDaypart();
    }, POLL_MS);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) prepSyncList({ quiet: true });
      if (!document.hidden && (state.tab === 'queue' || state.tab === 'today')) load('queue', { quiet: true });
      if (!document.hidden && state.tab === 'today') { load('debrief', { quiet: true }); load('calendar', { quiet: true }); load('mail', { quiet: true }); load('media', { quiet: true }); }
      if (!document.hidden && state.tab === 'watch') load('media', { quiet: true });
      if (!document.hidden && state.tab === 'debrief' && state.debriefRead === 'debrief') load('debrief', { quiet: true });
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
