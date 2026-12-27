/* DIB Radar — NSE Daily Double Inside Bar (F&O) dashboard */
(function () {
  'use strict';

  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const MONTHS_LONG = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  const WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
  const WEEKDAYS_SHORT = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const REDUCED_MOTION = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const POLL_MS = 30000;

  // History-window wording follows meta.windowMonths (12 in the 1-year edition, 3 in the original).
  function windowWord(meta) {
    const w = Number((meta && meta.windowMonths) || 3);
    return w === 12 ? '1-year' : (w === 1 ? '1-month' : `${w}-month`);
  }
  function windowMonthsText(meta) {
    const w = Number((meta && meta.windowMonths) || 3);
    return w === 12 ? '1 year' : `${w} months`;
  }

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const inr2 = new Intl.NumberFormat('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const inr0 = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 0 });

  const ICON_CARET = '<svg class="caret" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>';

  const CSV_HEADERS = [
    'nse_symbol', 'company_name', 'formation_date', 'next_trading_day',
    'mother_open', 'mother_high', 'mother_low', 'mother_close',
    'ib1_open', 'ib1_high', 'ib1_low', 'ib1_close',
    'ib2_open', 'ib2_high', 'ib2_low', 'ib2_close',
    'ib1_range_contraction_pct', 'ib2_range_contraction_pct',
    'series', 'mother_date', 'ib1_date', 'ib2_date',
    'mother_volume', 'ib1_volume', 'ib2_volume',
    'mother_range', 'ib1_range', 'ib2_range',
    'ib1_range_pct_of_mother', 'ib2_range_pct_of_ib1',
    'ca_status', 'ca_notes'
  ];

  const state = {
    data: null,
    status: null,
    historyDates: [],
    historySet: new Set(),
    byDate: new Map(),
    rowsByKey: new Map(),
    allRows: [],
    selectedDate: null,
    dayFilter: 'all',
    historyTab: 'by-date',
    currentView: 'compact',
    histView: 'compact',
    allView: 'compact',
    search: '',
    expanded: new Set(),
    drawerRef: null,
    drawerTrigger: null,
    refreshBusy: false,
    pollBusy: false,
    pollTimer: null
  };

  // ------------------------------------------------------------------ helpers
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
  }

  function parseISO(iso) {
    if (!iso) return null;
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso));
    if (!m) return null;
    return new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  }

  function fmtDate(iso) {
    const d = parseISO(iso);
    if (!d) return '—';
    return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`;
  }

  function fmtLong(iso) {
    const d = parseISO(iso);
    if (!d) return '—';
    return `${d.getUTCDate()} ${MONTHS_LONG[d.getUTCMonth()]} ${d.getUTCFullYear()}`;
  }

  function fmtShort(iso) {
    const d = parseISO(iso);
    if (!d) return '—';
    return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}`;
  }

  function fmtShortY(iso) {
    const d = parseISO(iso);
    if (!d) return '—';
    return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${String(d.getUTCFullYear()).slice(-2)}`;
  }

  function weekday(iso) {
    const d = parseISO(iso);
    return d ? WEEKDAYS[d.getUTCDay()] : '';
  }

  function weekdayShort(iso) {
    const d = parseISO(iso);
    return d ? WEEKDAYS_SHORT[d.getUTCDay()] : '';
  }

  function isNum(v) {
    return typeof v === 'number' && Number.isFinite(v);
  }

  function price(v) {
    const n = Number(v);
    return Number.isFinite(n) ? inr2.format(n) : '—';
  }

  function pct(v, digits) {
    const n = Number(v);
    if (!Number.isFinite(n)) return '—';
    return n.toFixed(digits == null ? 2 : digits) + '%';
  }

  function intFmt(v) {
    const n = Number(v);
    return Number.isFinite(n) ? inr0.format(n) : '—';
  }

  function plural(n, one, many) {
    return n === 1 ? one : (many == null ? one + 's' : many);
  }

  function normalizeText(v) {
    return String(v == null ? '' : v).toLowerCase().trim();
  }

  // -------------------------------------------------------------------- state
  function initFromData() {
    const d = state.data;
    const curDate = d.current ? d.current.date : null;
    const hist = (d.watchlists || []).filter((w) => w.date !== curDate);
    state.historyDates = hist;
    state.historySet = new Set(hist.map((w) => w.date));
    state.byDate = new Map((d.watchlists || []).map((w) => [w.date, w]));
    state.rowsByKey = new Map();
    for (const wl of (d.watchlists || [])) {
      for (const r of (wl.rows || [])) {
        state.rowsByKey.set(`${r.watchlist_date}|${r.symbol}`, r);
      }
    }
    state.allRows = (d.formations || []).slice().sort((a, b) => {
      if (a.watchlist_date !== b.watchlist_date) return a.watchlist_date < b.watchlist_date ? -1 : 1;
      return a.symbol < b.symbol ? -1 : a.symbol > b.symbol ? 1 : 0;
    });
    if (!state.selectedDate || !state.historySet.has(state.selectedDate)) {
      const withStocks = hist.filter((w) => w.count > 0);
      const fallback = withStocks.length ? withStocks[withStocks.length - 1] : hist[hist.length - 1];
      state.selectedDate = fallback ? fallback.date : null;
    }
  }

  function renderAll() {
    if (!state.data) return;
    renderHeaderBits();
    renderHero();
    renderCurrent();
    renderStats();
    renderHistory();
    renderAllFormations();
    renderActivity();
    renderMethod();
    renderPerStock();
    renderFooter();
    applyStatus(state.status, true);
  }

  function renderHeaderBits() {
    setSeg('data-current-view', state.currentView);
    setSeg('data-hist-view', state.histView);
    setSeg('data-all-view', state.allView);
    setSeg('data-day-filter', state.dayFilter);
    setHistoryTab(state.historyTab);
  }

  function setSeg(attr, value) {
    $$('[' + attr + ']').forEach((btn) => {
      btn.classList.toggle('active', btn.getAttribute(attr) === value);
    });
  }

  function metaChip(label, value) {
    return `<span class="meta-chip">${esc(label)} <strong>${esc(value)}</strong></span>`;
  }

  // --------------------------------------------------------------------- hero
  function renderHero() {
    const d = state.data;
    const m = d.meta;
    const cur = d.current;
    const n = cur.count;

    const title = $('#hero-title');
    title.innerHTML = n
      ? `${n} F&amp;O ${plural(n, 'stock')} formed a <em>Daily Double Inside Bar</em> before the next session.`
      : `No F&amp;O stock formed a <em>Daily Double Inside Bar</em> before the next session.`;

    $('#hero-lede').textContent = n
      ? `The next-session watchlist for ${fmtLong(cur.date)} (${weekday(cur.date)}) is built only from daily candles completed through ${fmtLong(m.dataThrough)}. Every qualifying F&O stock is listed — no ranking, no discretionary filtering.`
      : `No F&O stock completed the strict pattern on ${fmtLong(m.dataThrough)}, so the watchlist for ${fmtLong(cur.date)} is empty. This is a valid scan result, not missing data.`;

    $('#hero-meta').innerHTML = [
      metaChip('Data through', fmtDate(m.dataThrough)),
      metaChip('F&O universe', `${m.universeCount} stocks`),
      metaChip('History', `${m.historyWatchlistCount} watchlists`)
    ].join('');

    $('#hero-year').textContent = String(cur.date || '').slice(0, 4) || 'F&O';
    $('#hero-next-date').textContent = fmtShort(cur.date);
    $('#hero-next-weekday').textContent = weekday(cur.date) || '';
    $('#hero-count').textContent = String(n);
    $('#hero-formation-label').textContent = `Formed ${fmtDate(cur.formationDate)}`;
    $('#hero-window-label').textContent = `${windowWord(m)} archive: ${m.historyWatchlistCount} watchlists`;

    document.title = n
      ? `DIB Radar — ${n} F&O ${plural(n, 'stock')} for ${fmtDate(cur.date)}`
      : `DIB Radar — No DIB qualifiers for ${fmtDate(cur.date)}`;
  }

  // ------------------------------------------------------------------ current
  function renderCurrent() {
    const d = state.data;
    const m = d.meta;
    const cur = d.current;
    const n = cur.count;
    const rows = cur.rows || [];

    $('#current-heading').textContent = n ? `Watchlist for ${fmtDate(cur.date)}` : `No qualifiers for ${fmtDate(cur.date)}`;
    $('#current-sub').textContent = n
      ? `The ${n} F&O ${plural(n, 'stock')} whose strict Daily Double Inside Bar completed on ${fmtDate(cur.formationDate)}, for the next NSE session on ${fmtDate(cur.date)}.`
      : `No F&O stock completed a strict Daily Double Inside Bar on ${fmtDate(cur.formationDate)}, so there is no next-session watchlist for ${fmtDate(cur.date)}.`;

    const wrap = $('#current-table-wrap');
    if (!rows.length) {
      wrap.innerHTML = emptyState(
        `No F&amp;O stocks qualified for ${esc(fmtDate(cur.date))}`,
        `No F&amp;O stock completed the strict three-candle pattern on ${esc(fmtDate(cur.formationDate))}. This is a valid zero-stock result; the dashboard refreshes after the next completed session.`
      );
      $('#download-current').disabled = true;
    } else {
      $('#download-current').disabled = false;
      wrap.innerHTML = state.currentView === 'full' ? fullTable(rows, 'current') : compactTable(rows, 'current', false);
    }
    $('#download-current').title = `Download ${n} ${plural(n, 'formation')} as CSV`;

    const verified = m.caVerifiedFormations;
    const unverified = m.caUnverifiedFormations || 0;
    const caLine = unverified
      ? `${verified} of ${m.totalFormations} formations are corporate-action verified; ${unverified} remain flagged unverified in their details.`
      : (n ? `All ${n} formation${n === 1 ? '' : 's'} passed NSE corporate-action verification for the Mother, IB1, IB2 and watchlist dates.` : '');
    $('#current-footnote').innerHTML =
      `Rules-based watchlist for information only — not investment advice or a buy/sell recommendation. ` +
      `Only completed daily candles through <strong>${esc(fmtDate(m.dataThrough))}</strong> are used; missing candles are never filled or interpolated. ${esc(caLine)}`;
  }

  // -------------------------------------------------------------------- stats
  function renderStats() {
    const m = state.data.meta;
    const zero = m.zeroStockCount || 0;
    const cards = [
      {
        cls: 'accent',
        value: m.nextCount,
        label: 'Stocks on next-session watchlist',
        note: `For ${fmtDate(m.nextSession)} · formed ${fmtDate(m.dataThrough)}`
      },
      {
        cls: '',
        value: m.totalFormations,
        label: `Formations in ${windowMonthsText(m)}`,
        note: `Across ${m.historyWatchlistCount} historical watchlists`
      },
      {
        cls: 'accent',
        value: m.uniqueStocks,
        label: 'Unique F&O stocks',
        note: `Of ${m.universeCount} stocks in the F&O universe`
      },
      {
        cls: '',
        value: m.watchlistCount,
        label: 'Watchlist dates',
        note: `${m.historyWatchlistCount} historical + ${m.watchlistCount - m.historyWatchlistCount} next session`
      },
      {
        cls: 'gold',
        value: m.zeroStockCount,
        label: 'Zero-stock dates',
        note: zero ? 'Valid watchlist dates with no qualifying F&O stock' : 'Every watchlist date had at least one qualifier'
      },
      {
        cls: 'gold',
        value: m.caVerifiedFormations,
        label: 'CA-verified formations',
        note: `${m.caExcluded} excluded · ${m.caFlagsCount} CA flag${m.caFlagsCount === 1 ? '' : 's'}`
      }
    ];
    $('#stats-grid').innerHTML = cards.map((c) => `
      <article class="stat-card ${c.cls}">
        <div class="stat-value">${esc(intFmt(c.value))}</div>
        <div class="stat-label">${esc(c.label)}</div>
        <div class="stat-note">${esc(c.note)}</div>
      </article>`).join('');
  }

  // ------------------------------------------------------------- table pieces
  function hlStack(high, low) {
    return `<div class="hl-stack" title="High ${esc(price(high))} / Low ${esc(price(low))}">
      <span class="hi"><b>H</b>${esc(price(high))}</span>
      <span class="lo"><b>L</b>${esc(price(low))}</span>
    </div>`;
  }

  function contractionCell(value) {
    const n = Number(value);
    const width = Number.isFinite(n) ? Math.max(4, Math.min(100, n)) : 4;
    return `<div class="contraction">
      <div class="contraction-top"><span>${esc(pct(value))}</span></div>
      <div class="range-bar" aria-hidden="true"><i style="width:${width.toFixed(1)}%"></i></div>
    </div>`;
  }

  function symCell(r) {
    const ref = `${r.watchlist_date}|${r.symbol}`;
    return `<div class="sym-cell">
      <button type="button" class="sym-code sym-link" data-open-detail="${esc(ref)}" title="Open formation details for ${esc(r.symbol)}">${esc(r.symbol)}</button>
      <span class="sym-name">${esc(r.company_name)}</span>
    </div>`;
  }

  function symOnly(r) {
    const ref = `${r.watchlist_date}|${r.symbol}`;
    return `<button type="button" class="sym-link" data-open-detail="${esc(ref)}" title="Open formation details for ${esc(r.symbol)}">${esc(r.symbol)}</button>`;
  }

  function inlineCandle(label, date, o, h, l, c, range, volume) {
    return `<div class="di-block">
      <h4>${esc(label)}</h4>
      <div class="di-date">${esc(fmtDate(date))}</div>
      <div class="di-prices">
        <span><b>O</b>${esc(price(o))}</span><span><b>H</b>${esc(price(h))}</span>
        <span><b>L</b>${esc(price(l))}</span><span><b>C</b>${esc(price(c))}</span>
      </div>
      <div class="di-range">Range ${esc(price(range))} · Vol ${esc(intFmt(volume))}</div>
    </div>`;
  }

  function inlineDetail(r) {
    const caCls = r.ca_status === 'VERIFIED' ? 'pill-green' : 'pill-amber';
    return `<div class="detail-inline">
      ${inlineCandle('Mother (M)', r.mother_date, r.mother_open, r.mother_high, r.mother_low, r.mother_close, r.mother_range, r.mother_volume)}
      ${inlineCandle('Inside bar 1 (IB1)', r.ib1_date, r.ib1_open, r.ib1_high, r.ib1_low, r.ib1_close, r.ib1_range, r.ib1_volume)}
      ${inlineCandle('Inside bar 2 (IB2)', r.ib2_date, r.ib2_open, r.ib2_high, r.ib2_low, r.ib2_close, r.ib2_range, r.ib2_volume)}
      <div class="di-meta di-ca">
        <span class="pill ${caCls}">CA ${esc(r.ca_status)}</span>
        <div>Formed <strong>${esc(fmtDate(r.formation_date))}</strong></div>
        <div>Next session <strong>${esc(fmtDate(r.watchlist_date))}</strong></div>
        <div>Series <strong>${esc(r.series)}</strong></div>
        ${r.ca_notes ? `<div class="di-ca-note">${esc(r.ca_notes)}</div>` : ''}
      </div>
    </div>`;
  }

  function compactRow(r, scope, showDates) {
    const key = `${scope}:${r.watchlist_date}:${r.symbol}`;
    const ref = `${r.watchlist_date}|${r.symbol}`;
    const open = state.expanded.has(key);
    const totalCols = showDates ? 9 : 8;
    const dateCell = showDates
      ? `<td class="nowrap"><div class="date-pair"><span>${esc(fmtShortY(r.formation_date))}</span><span class="arrow">→</span><span>${esc(fmtShortY(r.watchlist_date))}</span></div></td>`
      : '';
    const seriesCls = r.series === 'EQ' ? 'pill-green' : (r.series === 'BE' ? 'pill-blue' : 'pill-muted');
    return `<tr class="data-row ${open ? 'expanded' : ''}">
      <td>${symCell(r)}</td>
      ${dateCell}
      <td><span class="pill ${seriesCls}">${esc(r.series)}</span></td>
      <td>${hlStack(r.mother_high, r.mother_low)}</td>
      <td>${hlStack(r.ib1_high, r.ib1_low)}</td>
      <td>${hlStack(r.ib2_high, r.ib2_low)}</td>
      <td class="num">${contractionCell(r.ib1_contraction_pct)}</td>
      <td class="num">${contractionCell(r.ib2_contraction_pct)}</td>
      <td>
        <div class="row-actions">
          <button type="button" class="link-btn" data-toggle-inline="${esc(key)}" data-row-ref="${esc(ref)}" aria-expanded="${open}" title="${open ? 'Hide OHLC details' : 'Show full OHLC details'}">Details ${ICON_CARET}</button>
        </div>
      </td>
    </tr>${open ? `<tr class="open-row"><td colspan="${totalCols}">${inlineDetail(r)}</td></tr>` : ''}`;
  }

  function compactTable(rows, scope, showDates) {
    return `<div class="table-scroll"><table class="data compact">
      <thead><tr>
        <th>Stock</th>
        ${showDates ? '<th>Formed → next session</th>' : ''}
        <th>Series</th>
        <th>Mother · High / Low</th>
        <th>IB1 · High / Low</th>
        <th>IB2 · High / Low</th>
        <th class="num">IB1 contraction</th>
        <th class="num">IB2 contraction</th>
        <th><span class="sr-only">Details</span></th>
      </tr></thead>
      <tbody>${rows.map((r) => compactRow(r, scope, showDates)).join('')}</tbody>
    </table></div>
    <div class="table-hint">
      <span>Click a symbol for the full formation card, or <strong>Details</strong> to expand OHLC here.</span>
      <span>H = High · L = Low · ₹, unadjusted NSE Bhavcopy</span>
    </div>`;
  }

  function fullRow(r, index) {
    const td = (v) => `<td class="mono num">${esc(price(v))}</td>`;
    return `<tr class="data-row">
      <td class="mono">${String(index + 1).padStart(2, '0')}</td>
      <td>${symOnly(r)}</td>
      <td>${esc(r.company_name)}</td>
      <td class="nowrap">${esc(fmtDate(r.formation_date))}</td>
      <td class="nowrap">${esc(fmtDate(r.watchlist_date))}</td>
      ${td(r.mother_open)}${td(r.mother_high)}${td(r.mother_low)}${td(r.mother_close)}
      ${td(r.ib1_open)}${td(r.ib1_high)}${td(r.ib1_low)}${td(r.ib1_close)}
      ${td(r.ib2_open)}${td(r.ib2_high)}${td(r.ib2_low)}${td(r.ib2_close)}
      <td class="mono num strong">${esc(pct(r.ib1_contraction_pct))}</td>
      <td class="mono num strong">${esc(pct(r.ib2_contraction_pct))}</td>
    </tr>`;
  }

  function fullTable(rows, _scope) {
    return `<div class="table-scroll"><table class="data full">
      <thead><tr>
        <th>#</th><th>NSE Symbol</th><th>Company Name</th><th>Formation Date</th><th>Next Trading Day</th>
        <th class="num">Mother Open</th><th class="num">Mother High</th><th class="num">Mother Low</th><th class="num">Mother Close</th>
        <th class="num">IB1 Open</th><th class="num">IB1 High</th><th class="num">IB1 Low</th><th class="num">IB1 Close</th>
        <th class="num">IB2 Open</th><th class="num">IB2 High</th><th class="num">IB2 Low</th><th class="num">IB2 Close</th>
        <th class="num">IB1 Range Contraction %</th><th class="num">IB2 Range Contraction %</th>
      </tr></thead>
      <tbody>${rows.map((r, i) => fullRow(r, i)).join('')}</tbody>
    </table></div>
    <div class="table-hint">
      <span>All 18 watchlist fields plus row number. Click a symbol for volumes, range percentages and CA verification.</span>
      <span>Contraction = share of the prior candle’s range removed.</span>
    </div>`;
  }

  function emptyState(titleHtml, textHtml, symbol) {
    return `<div class="empty-state">
      <div class="zero-big">${esc(symbol || '0')}</div>
      <h3>${titleHtml}</h3>
      <p>${textHtml}</p>
    </div>`;
  }

  // ------------------------------------------------------------------ history
  function renderHistory() {
    const hist = state.historyDates || [];
    $('#history-sub').textContent = hist.length
      ? `${hist.length} completed watchlist dates, from ${fmtDate(hist[0].date)} to ${fmtDate(hist[hist.length - 1].date)}. Each list uses only candles completed by the prior session; dates with no qualifiers stay in the archive.`
      : 'No historical watchlists yet.';
    renderRail();
    renderSelectedWatchlist();
  }

  function renderRail() {
    const hist = state.historyDates || [];
    const withStocks = hist.filter((w) => w.count > 0).length;
    const zeroCount = hist.length - withStocks;
    let visible = hist.slice().reverse();
    if (state.dayFilter === 'stocks') visible = visible.filter((w) => w.count > 0);
    else if (state.dayFilter === 'zero') visible = visible.filter((w) => w.count === 0);

    $('#rail-sub').textContent = state.dayFilter === 'all'
      ? `${hist.length} dates · ${withStocks} with stocks · ${zeroCount} zero-stock`
      : `Showing ${visible.length} ${state.dayFilter === 'zero' ? 'zero-stock' : 'with-stock'} ${plural(visible.length, 'date')}`;

    const rail = $('#date-rail');
    if (!visible.length) {
      rail.innerHTML = '<div class="rail-empty">No dates match this filter.</div>';
      return;
    }
    rail.innerHTML = visible.map((w) => {
      const active = w.date === state.selectedDate;
      const sub = w.count
        ? `Formed ${fmtShort(w.formationDate)} · ${weekdayShort(w.formationDate)}`
        : `Formed ${fmtShort(w.formationDate)} · no qualifiers`;
      return `<button type="button" class="date-item ${active ? 'active' : ''}" data-date="${esc(w.date)}" aria-pressed="${active}" title="Watchlist for ${esc(fmtDate(w.date))} — formed ${esc(fmtDate(w.formationDate))}">
        <span class="date-main">
          <span class="date-label">${esc(fmtDate(w.date))}</span>
          <span class="date-sub">${esc(sub)}</span>
        </span>
        ${active ? '<span class="date-flag">Viewing</span>' : ''}
        <span class="date-count ${w.count ? '' : 'zero'}">${esc(String(w.count))}</span>
      </button>`;
    }).join('');
    revealActiveRail(rail);
  }

  // Keep the selected date visible inside whichever way the rail scrolls (vertical on
  // desktop, horizontal on narrow screens) after the list is re-rendered.
  function revealActiveRail(rail) {
    const active = rail.querySelector('.date-item.active');
    if (!active) return;
    const rr = rail.getBoundingClientRect();
    const ar = active.getBoundingClientRect();
    if (rail.scrollWidth > rail.clientWidth + 4) {
      if (ar.left < rr.left) rail.scrollLeft -= (rr.left - ar.left) + 10;
      else if (ar.right > rr.right) rail.scrollLeft += (ar.right - rr.right) + 10;
    }
    if (rail.scrollHeight > rail.clientHeight + 4) {
      if (ar.top < rr.top) rail.scrollTop -= (rr.top - ar.top) + 10;
      else if (ar.bottom > rr.bottom) rail.scrollTop += (ar.bottom - rr.bottom) + 10;
    }
  }

  function renderSelectedWatchlist() {
    const wd = state.selectedDate ? state.byDate.get(state.selectedDate) : null;
    const title = $('#wd-title');
    const meta = $('#wd-meta');
    const wrap = $('#wd-table-wrap');
    const d = state.data;

    if (!wd) {
      $('#wd-kicker').textContent = 'Watchlist';
      title.textContent = 'Select a date';
      meta.innerHTML = '';
      wrap.innerHTML = '<div class="empty-state"><p>Choose a watchlist date from the list.</p></div>';
      $('#download-day').disabled = true;
      return;
    }

    $('#wd-kicker').textContent = 'Historical watchlist · pattern formed prior session';
    title.textContent = `Watchlist for ${fmtDate(wd.date)}`;
    meta.innerHTML = [
      `<span class="meta-chip">Pattern formed <strong>${esc(fmtDate(wd.formationDate))}</strong></span>`,
      `<span class="meta-chip">${esc(weekday(wd.date))} session</span>`,
      `<span class="meta-chip"><strong>${wd.count}</strong> qualifying F&amp;O ${esc(plural(wd.count, 'stock'))}</span>`
    ].join('');
    setSeg('data-hist-view', state.histView);

    if (!wd.count) {
      const nextHolidayText = wd.date === d.meta.nextSession ? '' : '';
      wrap.innerHTML = emptyState(
        `No F&amp;O stocks qualified for ${esc(fmtDate(wd.date))}`,
        `No F&amp;O stock completed the strict Daily Double Inside Bar on ${esc(fmtDate(wd.formationDate))}, so this watchlist is empty. A zero-stock watchlist is a valid scan result${nextHolidayText}; data gaps are tracked separately in Method &amp; data.`
      );
    } else {
      wrap.innerHTML = state.histView === 'full' ? fullTable(wd.rows, 'history') : compactTable(wd.rows, 'history', false);
    }
    const btn = $('#download-day');
    btn.disabled = !wd.count;
    btn.title = wd.count
      ? `Download ${wd.count} ${plural(wd.count, 'formation')} for ${fmtDate(wd.date)} as CSV`
      : `No qualifying stocks on ${fmtDate(wd.date)} — nothing to download`;
  }

  function setHistoryTab(tab) {
    state.historyTab = tab === 'all' ? 'all' : 'by-date';
    const byDate = state.historyTab === 'by-date';
    const tabBy = $('#tab-by-date');
    const tabAll = $('#tab-all');
    if (tabBy && tabAll) {
      tabBy.classList.toggle('active', byDate);
      tabBy.setAttribute('aria-selected', byDate ? 'true' : 'false');
      tabAll.classList.toggle('active', !byDate);
      tabAll.setAttribute('aria-selected', !byDate ? 'true' : 'false');
    }
    const pBy = $('#history-by-date');
    const pAll = $('#history-all');
    if (pBy) pBy.hidden = !byDate;
    if (pAll) pAll.hidden = byDate;
  }

  // ----------------------------------------------------------- all formations
  function sortFormationsDesc(rows) {
    return rows.slice().sort((a, b) => {
      if (a.watchlist_date !== b.watchlist_date) return a.watchlist_date < b.watchlist_date ? 1 : -1;
      return a.symbol < b.symbol ? -1 : a.symbol > b.symbol ? 1 : 0;
    });
  }

  function renderAllFormations() {
    const all = sortFormationsDesc(state.data.formations || []);
    const q = state.search.trim();
    const nq = normalizeText(q);
    const filtered = nq
      ? all.filter((r) => normalizeText(r.symbol).includes(nq) || normalizeText(r.company_name).includes(nq))
      : all;

    $('#all-count').textContent = nq
      ? `${filtered.length} of ${all.length} ${plural(all.length, 'formation')} match “${q}”`
      : `${all.length} ${plural(all.length, 'formation')} across ${state.data.meta.historyWatchlistCount} historical watchlists`;
    setSeg('data-all-view', state.allView);

    const wrap = $('#all-table-wrap');
    if (!filtered.length) {
      wrap.innerHTML = emptyState(
        'No matching formations',
        `No F&amp;O symbol or company name matches “${esc(q)}”. Try another search, or clear the box to see all ${all.length} formations.`,
        '?'
      );
      return;
    }
    wrap.innerHTML = state.allView === 'full' ? fullTable(filtered, 'all') : compactTable(filtered, 'all', true);
  }

  // ----------------------------------------------------------------- activity
  function niceMaxFor(maxCount) {
    if (maxCount <= 4) return 4;
    return Math.ceil(maxCount / 4) * 4;
  }

  function renderActivity() {
    const d = state.data;
    const m = d.meta;
    const hist = (d.stats && d.stats.histogram) || [];
    const counts = hist.map((h) => h.count);
    const maxCount = Math.max.apply(null, counts.concat([1]));
    const niceMax = niceMaxFor(maxCount);
    const currentDate = d.current.date;
    const chartEl = $('#activity-chart');
    const scrollBox = chartEl.closest('.chart-scroll');
    const avail = Math.max(260, scrollBox ? scrollBox.clientWidth : 760);
    // On phones/small tablets keep roomy bars and scroll sideways (anchored to the newest
    // dates); on wider screens fit every bar inside the card so nothing is hidden.
    const narrowChart = avail < 600;
    const innerW = narrowChart ? Math.max(1100, hist.length * 20) : avail;
    // More labels are useful on the wide, sideways-scrolling phone chart; on the fitted
    // desktop chart keep them comfortably apart so 249 dates never collide.
    const labelCount = Math.max(3, Math.min(narrowChart ? 64 : 16, Math.floor((innerW - 46) / (narrowChart ? 78 : 52))));
    const labelIdx = new Set();
    if (hist.length <= labelCount) {
      hist.forEach((_, i) => labelIdx.add(i));
    } else {
      for (let k = 0; k < labelCount; k++) labelIdx.add(Math.round((k * (hist.length - 1)) / (labelCount - 1)));
    }

    $('#chart-sub').textContent = `${hist.length} watchlist dates (${m.historyWatchlistCount} historical + ${hist.length - m.historyWatchlistCount} next session) · peak ${maxCount} ${plural(maxCount, 'stock')} on ${fmtDate((hist.reduce((a, b) => (b.count > a.count ? b : a), hist[0] || {}).date))}` + (narrowChart ? ' · Swipe chart sideways for older dates.' : '');

    const grid = [0, 0.25, 0.5, 0.75, 1].map((p) => {
      const v = Math.round(niceMax * p);
      return `<span style="bottom:${(p * 100).toFixed(2)}%" data-v="${v}"></span>`;
    }).join('');

    const edgeZone = Math.max(6, Math.ceil(hist.length * 0.2));
    const bars = hist.map((h, i) => {
      const selected = h.date === state.selectedDate && h.date !== currentDate;
      const isCurrent = h.date === currentDate;
      const height = h.count ? Math.max(2.5, (h.count / niceMax) * 100) : 0;
      const tip = `${fmtShort(h.date)} · ${h.count} ${plural(h.count, 'stock')}`;
      const aria = `Watchlist ${fmtDate(h.date)}: ${h.count} qualifying F&O ${plural(h.count, 'stock')}, pattern formed ${fmtDate(h.formationDate)}`;
      const tipEdge = i < edgeZone ? 'tip-left' : (i >= hist.length - edgeZone ? 'tip-right' : '');
      return `<button type="button" class="bar-col ${h.count === 0 ? 'is-zero' : ''} ${isCurrent ? 'is-current' : ''} ${selected ? 'is-selected' : ''} ${tipEdge}"
        data-chart-date="${esc(h.date)}" data-tip="${esc(tip)}" aria-label="${esc(aria)}" title="${esc(aria)}">
        <span class="bar" style="height:${height.toFixed(2)}%"></span>
      </button>`;
    }).join('');

    const xLabels = hist.map((h, i) => {
      return `<span>${labelIdx.has(i) ? esc(fmtShort(h.date)) : '&nbsp;'}</span>`;
    }).join('');

    chartEl.innerHTML = `<div class="chart-inner ${narrowChart ? 'is-scroll' : 'is-fit'}" style="width:${innerW}px">
      <div class="chart-gridlines" aria-hidden="true">${grid}</div>
      <div class="chart-bars" role="group" aria-label="Watchlist dates; select a bar to open that watchlist">${bars}</div>
      <div class="chart-x" aria-hidden="true">${xLabels}</div>
    </div>`;
    if (scrollBox) scrollBox.scrollLeft = narrowChart ? scrollBox.scrollWidth : 0;

    // Zero-stock days card
    const zeroDates = (m.zeroStockDates || []).slice().reverse();
    $('#zero-sub').textContent = `${zeroDates.length} of ${hist.length} watchlist dates had no qualifying F&amp;O stock`.replace('&amp;', '&');
    const zeroList = $('#zero-list');
    zeroList.innerHTML = zeroDates.length
      ? zeroDates.map((date) => `<button type="button" class="zero-chip" data-open-date="${esc(date)}" title="Open zero-stock watchlist for ${esc(fmtDate(date))}">${esc(fmtShortY(date))}</button>`).join('')
      : '<span class="muted small">Every watchlist date had at least one qualifying F&amp;O stock.</span>';
  }

  // ------------------------------------------------------------------- method
  function renderMethod() {
    const d = state.data;
    const m = d.meta;
    const q = d.quality || {};
    const gaps = q.gaps || [];
    const insuff = q.insufficient || [];

    const parts = [];
    parts.push(`<strong>Coverage:</strong> ${m.universeCount} of ${m.universeCount} F&amp;O stocks have at least three valid candles and were scanned across ${m.sessionsTotal} NSE sessions.`);
    if (gaps.length) {
      for (const g of gaps) {
        parts.push(`<strong>Data gap:</strong> ${esc(g.symbol)} (${esc(g.name)}) has ${g.candles} candles from ${esc(fmtDate(g.firstCandle))} and is missing ${g.missingFormationSessions} formation-window sessions. Missing candles are never filled or interpolated.`);
      }
    }
    if (insuff.length) {
      for (const s of insuff) {
        parts.push(`<strong>Insufficient candles:</strong> ${esc(s.symbol)} has only ${s.candles} valid candles and cannot be scanned.`);
      }
    }
    if (!gaps.length && !insuff.length) {
      parts.push('No formation-window gaps were found in the F&amp;O universe.');
    }
    $('#method-quality').innerHTML = parts.join(' ');

    const rawTotal = m.totalFormations + (m.caExcluded || 0);
    const caBits = [];
    caBits.push(`<strong>${m.caVerifiedFormations}</strong> of ${rawTotal} raw qualifying ${plural(rawTotal, 'formation')} are corporate-action verified.`);
    caBits.push(`${m.caExcluded} ${plural(m.caExcluded, 'formation')} excluded for a price-adjusting action on an inside-bar ex-date.`);
    if (m.caFlagsCount) {
      caBits.push(`${m.caFlagsCount} non-excluding CA ${plural(m.caFlagsCount, 'flag')} recorded on retained formations.`);
    } else {
      caBits.push('No CA flags fall on the Mother, inside-bar or watchlist dates of retained formations.');
    }
    if (m.caUnverifiedFormations) {
      caBits.push(`${m.caUnverifiedFormations} ${plural(m.caUnverifiedFormations, 'formation')} could not be verified and ${m.caUnverifiedFormations === 1 ? 'is' : 'are'} explicitly marked UNVERIFIED in the details.`);
    }
    $('#method-ca').innerHTML = caBits.join(' ');

    $('#source-chips').innerHTML = (m.sources || []).map((s) => `<span class="source-chip">${esc(s)}</span>`).join('');
    $('#method-disclaimer').textContent = `${m.disclaimer} NSE Bhavcopy prices are unadjusted for corporate actions; qualifying formations with a price-adjusting action on an inside-bar ex-date are excluded. Always verify data with NSE or your broker.`;
  }

  // ---------------------------------------------------------- per-stock list
  function perStockRows() {
    const universe = (state.data && state.data.universe) || [];
    const bySym = new Map();
    for (const f of (state.data && state.data.formations) || []) {
      if (!bySym.has(f.symbol)) bySym.set(f.symbol, []);
      bySym.get(f.symbol).push(f);
    }
    return universe.map((u) => {
      const sym = u.symbol;
      const forms = bySym.get(sym) || [];
      forms.sort((a, b) => (a.formation_date < b.formation_date ? -1 : a.formation_date > b.formation_date ? 1 : 0));
      return {
        symbol: sym,
        company_name: u.name || sym,
        formation_count: forms.length,
        formation_dates: forms.map((f) => {
          const wl = f.watchlist_date || f.formation_date;
          return `${fmtShort(f.formation_date)} (${fmtShort(wl)})`;
        })
      };
    });
  }

  function renderPerStock() {
    const wrap = $('#perstock-table-wrap');
    if (!wrap) return;
    if (!state.data || !state.data.universe) {
      wrap.innerHTML = '<p class="muted small">Universe list unavailable.</p>';
      return;
    }
    const rows = perStockRows();
    const body = rows.map((r) => {
      const dates = r.formation_dates.join(' \u00b7 ');
      return `<tr class="data-row"><td class="mono">${esc(r.symbol)}</td><td>${esc(r.company_name)}</td><td class="num">${r.formation_count}</td><td>${esc(dates || '\u2014')}</td></tr>`;
    }).join('');
    wrap.innerHTML = `<table class="data"><thead><tr><th>STOCK</th><th>COMPANY</th><th class="num">FORMATIONS</th><th>FORMATION (\u2192 WATCHLIST)</th></tr></thead><tbody>${body}</tbody></table>`;
  }

  // ------------------------------------------------------------------- footer
  function renderFooter() {
    const m = state.data.meta;
    $('#footer-meta').innerHTML =
      `Data through <strong>${esc(fmtDate(m.dataThrough))}</strong> · next session <strong>${esc(fmtDate(m.nextSession))}</strong><br>` +
      `Dataset v${esc(m.version)} · built ${esc(m.generatedAtIst || '')} · scheduled check 16:00 IST on NSE trading days`;
  }

  // ------------------------------------------------------------------- drawer
  function candleCard(label, date, o, h, l, c, range, volume) {
    return `<div class="drawer-candle">
      <div class="drawer-candle-head">
        <span class="drawer-candle-title">${esc(label)}</span>
        <span class="drawer-candle-date">${esc(fmtDate(date))}</span>
      </div>
      <div class="ohlc-grid">
        <div><div class="k">Open</div><div class="v">${esc(price(o))}</div></div>
        <div><div class="k">High</div><div class="v">${esc(price(h))}</div></div>
        <div><div class="k">Low</div><div class="v">${esc(price(l))}</div></div>
        <div><div class="k">Close</div><div class="v">${esc(price(c))}</div></div>
      </div>
      <div class="drawer-candle-foot"><span>Range ${esc(price(range))}</span><span>Volume ${esc(intFmt(volume))}</span></div>
    </div>`;
  }

  function drawerHtml(r) {
    const d = state.data;
    const isCurrent = r.watchlist_date === d.current.date;
    const caCls = r.ca_status === 'VERIFIED' ? 'pill-green' : 'pill-amber';
    const ruleRows = [
      ['IB1.High', r.ib1_high, '<', 'M.High', r.mother_high],
      ['IB1.Low', r.ib1_low, '>', 'M.Low', r.mother_low],
      ['IB2.High', r.ib2_high, '<', 'IB1.High', r.ib1_high],
      ['IB2.Low', r.ib2_low, '>', 'IB1.Low', r.ib1_low]
    ].map(([la, va, op, lb, vb]) => {
      const ok = op === '<' ? Number(va) < Number(vb) : Number(va) > Number(vb);
      return `<div class="rule-check">
        <code>${esc(la)} ${esc(price(va))} ${op === '<' ? '&lt;' : '&gt;'} ${esc(lb)} ${esc(price(vb))}</code>
        <span class="ok ${ok ? '' : 'bad'}" aria-label="${ok ? 'Passes' : 'Fails'}">${ok ? '✓' : '✕'}</span>
      </div>`;
    }).join('');

    const actions = [
      !isCurrent
        ? `<button type="button" class="btn btn-secondary btn-sm" data-open-date="${esc(r.watchlist_date)}">Open ${esc(fmtDate(r.watchlist_date))} watchlist</button>`
        : `<a class="btn btn-secondary btn-sm" href="#current" data-close-drawer>Next-session watchlist</a>`,
      `<button type="button" class="btn btn-primary btn-sm" data-download-row="${esc(r.watchlist_date + '|' + r.symbol)}">Download CSV row</button>`
    ].join('');

    return `<div class="drawer-badges">
        <span class="pill pill-green">Strict DIB ✓</span>
        <span class="pill ${caCls}">CA ${esc(r.ca_status)}</span>
        <span class="pill pill-blue">${esc(r.series)} series</span>
        <span class="pill pill-amber">${isCurrent ? 'Next session' : 'Historical'} · ${esc(fmtDate(r.watchlist_date))}</span>
      </div>
      ${candleCard('Mother candle (M)', r.mother_date, r.mother_open, r.mother_high, r.mother_low, r.mother_close, r.mother_range, r.mother_volume)}
      ${candleCard('Inside bar 1 (IB1)', r.ib1_date, r.ib1_open, r.ib1_high, r.ib1_low, r.ib1_close, r.ib1_range, r.ib1_volume)}
      ${candleCard('Inside bar 2 (IB2)', r.ib2_date, r.ib2_open, r.ib2_high, r.ib2_low, r.ib2_close, r.ib2_range, r.ib2_volume)}
      <div class="drawer-section-title">Range contraction</div>
      <div class="drawer-contraction">
        <div class="dc">
          <div class="dc-k">IB1 vs Mother</div>
          <div class="dc-v">${esc(pct(r.ib1_contraction_pct))}</div>
          <div class="dc-k">IB1 range is ${esc(pct(r.ib1_range_pct_of_mother))} of M range</div>
        </div>
        <div class="dc">
          <div class="dc-k">IB2 vs IB1</div>
          <div class="dc-v">${esc(pct(r.ib2_contraction_pct))}</div>
          <div class="dc-k">IB2 range is ${esc(pct(r.ib2_range_pct_of_ib1))} of IB1 range</div>
        </div>
      </div>
      <div class="drawer-section-title">Strict rule checks</div>
      <div class="rule-checks">${ruleRows}</div>
      <div class="drawer-section-title">Dates &amp; data</div>
      <div class="drawer-meta-list">
        <div><span>Formation date (IB2)</span><span>${esc(fmtDate(r.formation_date))}</span></div>
        <div><span>Watchlist / next session</span><span>${esc(fmtDate(r.watchlist_date))}</span></div>
        <div><span>IB1 date</span><span>${esc(fmtDate(r.ib1_date))}</span></div>
        <div><span>Mother date</span><span>${esc(fmtDate(r.mother_date))}</span></div>
        <div><span>Series</span><span>${esc(r.series)}</span></div>
        <div><span>CA status</span><span>${esc(r.ca_status)}</span></div>
      </div>
      ${r.ca_notes
        ? `<div class="drawer-note ${r.ca_status === 'VERIFIED' ? '' : 'red'}">${esc(r.ca_notes)}</div>`
        : '<div class="drawer-note">No split, bonus or other corporate-action flags fall on the Mother, IB1, IB2 or watchlist dates. Prices are unadjusted NSE Bhavcopy values.</div>'}
      <div class="drawer-actions">${actions}</div>`;
  }

  function openDrawer(ref, trigger) {
    const r = state.rowsByKey.get(ref);
    if (!r) return;
    state.drawerRef = ref;
    state.drawerTrigger = trigger || document.activeElement;
    const isCurrent = r.watchlist_date === state.data.current.date;
    $('#drawer-kicker').textContent = isCurrent ? 'Next-session watchlist · formation detail' : 'Historical formation detail';
    $('#drawer-title').textContent = r.symbol;
    $('#drawer-sub').textContent = `${r.company_name} · ${r.series} series · formed ${fmtDate(r.formation_date)}`;
    $('#drawer-body').innerHTML = drawerHtml(r);
    const drawer = $('#drawer');
    const overlay = $('#overlay');
    overlay.hidden = false;
    drawer.hidden = false;
    drawer.scrollTop = 0;
    document.body.classList.add('no-scroll');
    window.setTimeout(() => {
      const closeBtn = $('#drawer-close');
      if (closeBtn) closeBtn.focus({ preventScroll: true });
    }, 0);
  }

  function closeDrawer() {
    const drawer = $('#drawer');
    if (!drawer || drawer.hidden) return;
    drawer.hidden = true;
    $('#overlay').hidden = true;
    document.body.classList.remove('no-scroll');
    state.drawerRef = null;
    const trigger = state.drawerTrigger;
    state.drawerTrigger = null;
    if (trigger && document.body.contains(trigger) && typeof trigger.focus === 'function') {
      trigger.focus({ preventScroll: true });
    }
  }

  function trapDrawerFocus(e) {
    if (e.key !== 'Tab') return;
    const drawer = $('#drawer');
    if (!drawer || drawer.hidden) return;
    const focusables = $$('button, a[href], input, select, textarea, [tabindex]:not([tabindex="-1"])', drawer)
      .filter((el) => !el.disabled && el.offsetParent !== null);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  // --------------------------------------------------------------- navigation
  function selectDate(date) {
    if (!state.historySet.has(date)) return;
    state.selectedDate = date;
    renderRail();
    renderSelectedWatchlist();
    renderActivity();
  }

  function openWatchlistDate(date) {
    const d = state.data;
    if (!d) return;
    closeDrawer();
    if (date === d.current.date) {
      const cur = $('#current');
      if (cur) cur.scrollIntoView({ behavior: REDUCED_MOTION ? 'auto' : 'smooth', block: 'start' });
      return;
    }
    if (!state.historySet.has(date)) return;
    state.selectedDate = date;
    state.dayFilter = 'all';
    setSeg('data-day-filter', state.dayFilter);
    setHistoryTab('by-date');
    renderRail();
    renderSelectedWatchlist();
    renderActivity();
    const hist = $('#history');
    if (hist) hist.scrollIntoView({ behavior: REDUCED_MOTION ? 'auto' : 'smooth', block: 'start' });
  }

  // --------------------------------------------------------------------- CSV
  function csvCell(value) {
    if (value == null) return '';
    const s = String(value);
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }

  function csvNum(v) {
    const n = Number(v);
    return Number.isFinite(n) ? String(n) : '';
  }

  function csvDec(v, digits) {
    const n = Number(v);
    if (!Number.isFinite(n)) return '';
    const fixed = n.toFixed(digits);
    return String(Number(fixed));
  }

  function csvRow(r) {
    return [
      r.symbol, r.company_name, r.formation_date, r.watchlist_date,
      csvNum(r.mother_open), csvNum(r.mother_high), csvNum(r.mother_low), csvNum(r.mother_close),
      csvNum(r.ib1_open), csvNum(r.ib1_high), csvNum(r.ib1_low), csvNum(r.ib1_close),
      csvNum(r.ib2_open), csvNum(r.ib2_high), csvNum(r.ib2_low), csvNum(r.ib2_close),
      csvDec(r.ib1_contraction_pct, 4), csvDec(r.ib2_contraction_pct, 4),
      r.series, r.mother_date, r.ib1_date, r.ib2_date,
      csvNum(r.mother_volume), csvNum(r.ib1_volume), csvNum(r.ib2_volume),
      csvNum(r.mother_range), csvNum(r.ib1_range), csvNum(r.ib2_range),
      csvDec(r.ib1_range_pct_of_mother, 4), csvDec(r.ib2_range_pct_of_ib1, 4),
      r.ca_status, r.ca_notes || ''
    ];
  }

  function downloadCsv(filename, rows, rowFn) {
    const lines = [CSV_HEADERS.map(csvCell).join(',')];
    for (const r of rows) {
      const cells = rowFn ? rowFn(r) : csvRow(r);
      lines.push(cells.map(csvCell).join(','));
    }
    const csv = '\ufeff' + lines.join('\r\n') + '\r\n';
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.rel = 'noopener';
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1500);
  }

  function shortSymbolForFile(sym) {
    return String(sym || 'stock').replace(/[^A-Za-z0-9_-]/g, '_');
  }

  // ------------------------------------------------------------------ toasts
  function showToast(message, tone) {
    const wrap = $('#toast-wrap');
    if (!wrap) return;
    const el = document.createElement('div');
    el.className = 'toast' + (tone === 'warn' ? ' warn' : '');
    el.textContent = message;
    wrap.appendChild(el);
    while (wrap.children.length > 3) wrap.firstElementChild.remove();
    window.setTimeout(() => {
      el.style.opacity = '0';
      el.style.transform = 'translateY(6px)';
      el.style.transition = 'opacity .25s ease, transform .25s ease';
      window.setTimeout(() => el.remove(), 300);
    }, 4600);
  }

  // ------------------------------------------------------------- live status
  function applyStatus(st, quiet) {
    if (!state.data) return;
    const dot = $('#status-dot');
    const label = $('#live-label');
    const pill = $('#live-pill');
    const refresh = $('#refresh-btn');
    if (!dot || !label || !pill) return;
    const m = state.data.meta;
    let shown;

    if (!st) {
      shown = {
        dot: 'static',
        text: `Snapshot · ${fmtShort(m.dataThrough)}`,
        title: 'Static snapshot. Live updates are available when the included Python server is running.'
      };
      if (refresh) {
        refresh.disabled = true;
        refresh.title = 'Live refresh requires the included Python server (python3 server.py).';
      }
    } else {
      const status = st.status || 'idle';
      const through = st.dataThrough || m.dataThrough;
      const nextCheck = st.nextScheduledIst ? ` Next scheduled check: ${st.nextScheduledIst}.` : '';
      const lastCheck = st.lastCheckedIst ? ` Last checked: ${st.lastCheckedIst}.` : '';
      if (status === 'updating' || status === 'already_running') {
        shown = { dot: 'updating', text: 'Updating…', title: st.message || 'Checking NSE for the latest Bhavcopy…' };
      } else if (status === 'updated') {
        shown = { dot: 'live', text: `Updated · ${fmtShort(through)}`, title: `${st.message || ''}${lastCheck}${nextCheck}`.trim() };
      } else if (status === 'waiting_for_bhavcopy') {
        shown = {
          dot: 'waiting',
          text: 'Awaiting NSE file',
          title: `${st.message || 'Waiting for NSE Bhavcopy.'}${st.retryAtIst ? ' Next retry: ' + st.retryAtIst + '.' : ''}${nextCheck}`
        };
      } else if (status === 'error') {
        shown = { dot: 'error', text: 'Update issue', title: `${st.message || 'Update failed.'}${lastCheck}${nextCheck}`.trim() };
      } else {
        shown = {
          dot: 'live',
          text: `Live · ${fmtShort(through)}`,
          title: `${st.message || 'Live data loaded.'}${lastCheck}${nextCheck}`.trim()
        };
      }
      if (refresh && !state.refreshBusy) refresh.disabled = false;
    }

    dot.className = 'dot ' + shown.dot;
    label.textContent = shown.text;
    pill.title = shown.title;
    pill.setAttribute('aria-label', 'Data status: ' + shown.text + '. ' + shown.title);
    if (quiet !== true && state.refreshBusy) setRefreshBusy(true);
  }

  async function reloadData() {
    try {
      const res = await fetch('/api/data?ts=' + Date.now(), { cache: 'no-store', headers: { Accept: 'application/json' } });
      if (!res.ok) return false;
      const d = await res.json();
      if (!d || !d.meta) return false;
      if (state.data && d.meta.version === state.data.meta.version) return false;
      state.data = d;
      state.expanded.clear();
      initFromData();
      renderAll();
      showToast(`Dashboard updated · data through ${fmtLong(d.meta.dataThrough)} · ${d.meta.nextCount} on the next-session watchlist.`);
      return true;
    } catch (err) {
      return false;
    }
  }

  async function pollStatus(opts) {
    if (state.pollBusy || !state.data) return;
    state.pollBusy = true;
    try {
      const res = await fetch('/api/status?ts=' + Date.now(), { cache: 'no-store', headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      const st = await res.json();
      state.status = st;
      applyStatus(st);
      const curVersion = state.data.meta.version;
      const newVersion = Number(st.datasetVersion);
      if (Number.isFinite(newVersion) && newVersion > Number(curVersion)) {
        await reloadData();
      }
    } catch (err) {
      state.status = null;
      applyStatus(null);
    } finally {
      state.pollBusy = false;
    }
  }

  function setRefreshBusy(busy) {
    state.refreshBusy = busy;
    const btn = $('#refresh-btn');
    if (!btn) return;
    const label = btn.querySelector('span');
    const svg = btn.querySelector('svg');
    btn.disabled = busy || !state.status;
    if (svg) svg.classList.toggle('spin', busy);
    if (label) label.textContent = busy ? 'Updating…' : 'Refresh';
    if (busy) {
      const dot = $('#status-dot');
      const lbl = $('#live-label');
      if (dot) dot.className = 'dot updating';
      if (lbl) lbl.textContent = 'Updating…';
      const pill = $('#live-pill');
      if (pill) pill.title = 'Checking NSE Bhavcopy and rebuilding the watchlists…';
    }
  }

  async function refreshNow() {
    if (state.refreshBusy) return;
    setRefreshBusy(true);
    let payload = null;
    try {
      const res = await fetch('/api/refresh', { method: 'POST', headers: { Accept: 'application/json' } });
      try {
        payload = await res.json();
      } catch (parseErr) {
        payload = { ok: false, status: 'error', message: `Refresh endpoint returned HTTP ${res.status}.` };
      }
      if (payload && payload.status) {
        state.status = payload;
        applyStatus(payload, true);
      }
      const newVersion = payload ? Number(payload.datasetVersion) : NaN;
      const curVersion = state.data ? Number(state.data.meta.version) : NaN;
      if (Number.isFinite(newVersion) && newVersion > curVersion) {
        await reloadData();
        // reloadData's toast is enough when data changed; still show waiting detail if relevant.
        if (payload.status !== 'updated') {
          showToast(payload.message || 'Refresh finished.', payload.status === 'waiting_for_bhavcopy' ? 'warn' : '');
        }
      } else {
        showToast(payload.message || (payload.ok ? 'Already up to date.' : 'Refresh did not complete.'),
          (payload.status === 'error' || payload.status === 'waiting_for_bhavcopy' || payload.status === 'already_running' || payload.status === 'rate_limited') ? 'warn' : '');
      }
    } catch (err) {
      state.status = null;
      applyStatus(null);
      showToast('Could not reach the update service. Make sure server.py is running, then reload.', 'warn');
    } finally {
      setRefreshBusy(false);
      if (state.status) applyStatus(state.status);
      pollStatus();
    }
  }

  // ------------------------------------------------------------------ events
  function findRowRefForToggle(key) {
    const buttons = $$('[data-toggle-inline]');
    for (const b of buttons) {
      if (b.dataset.toggleInline === key) return b.dataset.rowRef;
    }
    return null;
  }

  function toggleInline(btn) {
    const key = btn.dataset.toggleInline;
    const ref = btn.dataset.rowRef || findRowRefForToggle(key);
    const tr = btn.closest('tr');
    if (!tr || !ref) return;
    if (state.expanded.has(key)) {
      state.expanded.delete(key);
      tr.classList.remove('expanded');
      btn.setAttribute('aria-expanded', 'false');
      btn.title = 'Show full OHLC details';
      const next = tr.nextElementSibling;
      if (next && next.classList.contains('open-row')) next.remove();
    } else {
      const r = state.rowsByKey.get(ref);
      if (!r) return;
      state.expanded.add(key);
      tr.classList.add('expanded');
      btn.setAttribute('aria-expanded', 'true');
      btn.title = 'Hide OHLC details';
      tr.insertAdjacentHTML('afterend', `<tr class="open-row"><td colspan="${tr.children.length}">${inlineDetail(r)}</td></tr>`);
      const openRow = tr.nextElementSibling;
      if (openRow) fitInlineDetail(openRow);
    }
  }

  // The inline OHLC panel is pinned to the visible width of the table's scrollport so it
  // stays readable on phones/tablets instead of stretching across the full wide table.
  function fitInlineDetail(openRow) {
    const scroller = openRow.closest('.table-scroll');
    const inner = openRow.querySelector('.detail-inline');
    const table = openRow.closest('table');
    if (!scroller || !inner || !table) return;
    const avail = scroller.clientWidth;
    const tableW = table.getBoundingClientRect().width;
    inner.style.width = Math.max(220, Math.min(avail, tableW)) + 'px';
  }

  async function boot() {
    bindEvents();

    let d = window.__DIB_DATA__ || null;
    if (!d) {
      try {
        const res = await fetch('/data/data.json?ts=' + Date.now(), { cache: 'no-store', headers: { Accept: 'application/json' } });
        if (res.ok) d = await res.json();
      } catch (err) {
        d = null;
      }
    }
    if (!d || !d.meta || !d.current) {
      const title = $('#hero-title');
      if (title) title.innerHTML = 'Dashboard data could not be loaded.';
      $('#hero-lede').textContent = 'Run “python3 init_data.py” once, then start the site with “python3 server.py” and reload this page.';
      $('#current-table-wrap').innerHTML = '<div class="empty-state"><div class="zero-big">!</div><h3>No dataset found</h3><p>data/data.json is missing or unreadable.</p></div>';
      return;
    }

    state.data = d;
    initFromData();
    renderAll();

    if (window.location.protocol !== 'file:') {
      pollStatus();
      state.pollTimer = window.setInterval(() => pollStatus(), POLL_MS);
    } else {
      applyStatus(null);
    }
  }

  function bindEvents() {
    // One delegated click handler for all dynamic controls.
    document.addEventListener('click', (e) => {
      const el = e.target instanceof Element ? e.target : (e.target && e.target.parentElement);
      if (!el) return;

      const inlineBtn = el.closest('[data-toggle-inline]');
      if (inlineBtn) {
        toggleInline(inlineBtn);
        return;
      }

      const detailBtn = el.closest('[data-open-detail]');
      if (detailBtn) {
        openDrawer(detailBtn.dataset.openDetail, detailBtn);
        return;
      }

      const dateBtn = el.closest('[data-date]');
      if (dateBtn) {
        selectDate(dateBtn.dataset.date);
        return;
      }

      const chartBtn = el.closest('[data-chart-date]');
      if (chartBtn) {
        openWatchlistDate(chartBtn.dataset.chartDate);
        return;
      }

      const openDateBtn = el.closest('[data-open-date]');
      if (openDateBtn) {
        openWatchlistDate(openDateBtn.dataset.openDate);
        return;
      }

      const filterBtn = el.closest('[data-day-filter]');
      if (filterBtn) {
        state.dayFilter = filterBtn.dataset.dayFilter;
        setSeg('data-day-filter', state.dayFilter);
        renderRail();
        return;
      }

      const curViewBtn = el.closest('[data-current-view]');
      if (curViewBtn) {
        state.currentView = curViewBtn.dataset.currentView;
        setSeg('data-current-view', state.currentView);
        renderCurrent();
        return;
      }

      const histViewBtn = el.closest('[data-hist-view]');
      if (histViewBtn) {
        state.histView = histViewBtn.dataset.histView;
        setSeg('data-hist-view', state.histView);
        renderSelectedWatchlist();
        return;
      }

      const allViewBtn = el.closest('[data-all-view]');
      if (allViewBtn) {
        state.allView = allViewBtn.dataset.allView;
        setSeg('data-all-view', state.allView);
        renderAllFormations();
        return;
      }

      if (el.closest('#tab-by-date')) {
        setHistoryTab('by-date');
        return;
      }
      if (el.closest('#tab-all')) {
        setHistoryTab('all');
        renderAllFormations();
        return;
      }

      const rowDl = el.closest('[data-download-row]');
      if (rowDl) {
        const ref = rowDl.dataset.downloadRow;
        const r = state.rowsByKey.get(ref);
        if (r) {
          const name = `dib_${shortSymbolForFile(r.symbol)}_${r.watchlist_date}.csv`;
          downloadCsv(name, [r]);
          showToast(`Downloaded ${r.symbol} ${fmtDate(r.watchlist_date)} CSV.`);
        }
        return;
      }

      if (el.closest('[data-close-drawer]')) {
        closeDrawer();
        return;
      }
      if (el.closest('#drawer-close') || el.closest('#overlay')) {
        closeDrawer();
        return;
      }
    });

    // Downloads
    const dlCurrent = $('#download-current');
    if (dlCurrent) {
      dlCurrent.addEventListener('click', () => {
        if (!state.data) return;
        const cur = state.data.current;
        const rows = cur.rows || [];
        if (!rows.length) {
          showToast('No qualifying F&O stocks on the next-session watchlist.', 'warn');
          return;
        }
        const name = `dib_watchlist_${cur.date}.csv`;
        downloadCsv(name, rows);
        showToast(`Downloaded ${rows.length} ${plural(rows.length, 'formation')} for ${fmtDate(cur.date)}.`);
      });
    }

    const dlDay = $('#download-day');
    if (dlDay) {
      dlDay.addEventListener('click', () => {
        const wd = state.selectedDate ? state.byDate.get(state.selectedDate) : null;
        if (!wd) return;
        if (!wd.count) {
          showToast(`No qualifying F&O stocks on ${fmtDate(wd.date)}.`, 'warn');
          return;
        }
        const name = `dib_watchlist_${wd.date}.csv`;
        downloadCsv(name, wd.rows);
        showToast(`Downloaded ${wd.count} ${plural(wd.count, 'formation')} for ${fmtDate(wd.date)}.`);
      });
    }

    const dlAll = $('#download-all');
    if (dlAll) {
      dlAll.addEventListener('click', () => {
        if (!state.data) return;
        const rows = state.allRows;
        if (!rows.length) {
          showToast('There are no formations to download.', 'warn');
          return;
        }
        downloadCsv('dib_formations_all.csv', rows);
        showToast(`Downloaded all ${rows.length} formations.`);
      });
    }

    const dlPerStock = $('#btn-perstock-csv');
    if (dlPerStock) {
      dlPerStock.addEventListener('click', () => {
        if (!state.data) return;
        const rows = perStockRows();
        if (!rows.length) {
          showToast('No per-stock rows to download.', 'warn');
          return;
        }
        downloadCsv('dib_per_stock.csv', rows, (r) => [
          r.symbol, r.company_name, String(r.formation_count), r.formation_dates.join(' \u00b7 ')
        ]);
        showToast(`Downloaded ${rows.length} per-stock rows.`);
      });
    }

    const search = $('#all-search');
    if (search) {
      search.addEventListener('input', () => {
        state.search = search.value || '';
        renderAllFormations();
      });
    }

    const refresh = $('#refresh-btn');
    if (refresh) refresh.addEventListener('click', refreshNow);

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        const drawer = $('#drawer');
        if (drawer && !drawer.hidden) {
          e.preventDefault();
          closeDrawer();
        }
      } else if (e.key === 'Tab') {
        trapDrawerFocus(e);
      }
    });

    window.addEventListener('focus', () => { if (state.data) pollStatus(); });
    let resizeTimer = null;
    window.addEventListener('resize', () => {
      $$('.open-row').forEach(fitInlineDetail);
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(() => {
        if (state.data) renderActivity();
      }, 140);
    });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && state.data) pollStatus();
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot, { once: true });
  } else {
    boot();
  }
})();
