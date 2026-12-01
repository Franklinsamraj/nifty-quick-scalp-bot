/* Shared left navigation for every dashboard page.
   Include with <script src="/assets/nav.js" defer></script>. Self-contained:
   it injects its own styles and works in light and dark themes.

   Desktop: a compact icon rail that expands to show labels and section names.
   The toggle (or the "[" key) switches between the two; the choice is
   remembered per browser. Collapsed items show their label on hover.
   Narrow screens: a top bar with a menu button.

   Page finder: the rail's search button, Ctrl+K / Cmd+K or "/" opens a
   palette of every page by section, searchable by name and description.
   A star pins a page to the top of the rail (remembered per browser). */
(function () {
  'use strict';
  if (document.getElementById('app-nav')) return;
  var SECTIONS = [
    { title: 'Trading', color: '#22c55e', blurb: 'Watch and run today', links: [
      { href: '/overview', label: 'Overview', desc: 'Career, today, this week and month — every total at a glance', isNew: true, icon: 'M12 3a9 9 0 100 18 9 9 0 000-18zm0 4v5l3 2', stroke: true, match: ['/overview'] },
      { href: '/updated', label: 'Dashboard', desc: 'Open positions, strategy cards, charts, the register and banked trades', icon: 'M3 13h8V3H3zm0 8h8v-6H3zm10 0h8V11h-8zm0-18v6h8V3z', match: ['/updated'] },
      { href: '/strategy', label: 'Strategies', desc: 'Deploy variations and edit their saved parameters', icon: 'M4 6h16M4 12h10M4 18h6', stroke: true, match: ['/strategy'] },
      { href: '/stock-options', label: 'Stock options', desc: 'The smart-money picks traded in stock options: paper book, simulator and trades', isNew: true, icon: 'M4 18l5-6 4 3 7-9M15 6h5v5', stroke: true, match: ['/stock-options'] },
      { href: '/equity', label: 'Equity intraday', desc: 'The picks traded in the stock itself: paper book, simulator and the Zerodha executor (dry run or live)', isNew: true, icon: 'M4 20V9m5 11V4m5 16v-8m5 8v-5', stroke: true, match: ['/equity'] },
      { href: '/trades', label: 'Trade log', desc: 'Every trade by day, with exits and edits', icon: 'M4 5h16M4 10h16M4 15h16M4 20h10', stroke: true, match: ['/trades'] },
      { href: '/record', label: 'Record', desc: 'Results across days: equity, drawdown, day by day, exits and premium bands', isNew: true, icon: 'M4 20V10m6 10V4m6 16v-7m4 7H2', stroke: true, match: ['/record'] }
    ] },
    { title: 'Research', color: '#a78bfa', blurb: 'Replay, test and learn', links: [
      { href: '/screener', label: 'Stock screener', desc: 'Momentum score and a paper Supertrend strategy for every F&O stock, with day replay (display only)', isNew: true, icon: 'M3 3h18v4H3zM6 10h12v4H6zM10 17h4v4h-4z', stroke: true, match: ['/screener'] },
      { href: '/setups', label: 'The setups', desc: 'Every strategy and deployment ranked in option points, with a keep or drop verdict', isNew: true, icon: 'M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z', stroke: true, match: ['/setups'] },
      { href: '/rulebook', label: 'Rulebook lab', desc: 'What if you had followed a rule? Replay real legs with time, day and loss rules', isNew: true, icon: 'M5 4h11l3 3v13H5zM9 9h6M9 13h6M9 17h3', stroke: true, match: ['/rulebook'] },
      { href: '/clock', label: 'The clock', desc: 'When the money is made: P&L by half-hour, weekday and the stop-entering curve', isNew: true, icon: 'M12 3a9 9 0 100 18 9 9 0 000-18zm0 3v6h5', stroke: true, match: ['/clock'] },
      { href: '/funnel', label: 'Signal funnel', desc: 'What became of every entry signal: blocked, refused, unfilled, green or red', isNew: true, icon: 'M3 4h18l-7 8v6l-4 2v-8z', stroke: true, match: ['/funnel'] },
      { href: '/simulation', label: 'Simulator', desc: 'Replay a session with a strategy, no broker involved', icon: 'M5 3v18l15-9z', match: ['/simulation'] }
    ] },
    { title: 'System', color: '#60a5fa', blurb: 'Controls, governance and access', links: [
      { href: '/', label: 'Classic controls', desc: 'The original control page: modes, tokens, per-strategy controls', icon: 'M12 8a4 4 0 100 8 4 4 0 000-8zm0-6v3m0 14v3M2 12h3m14 0h3M4.9 4.9l2.1 2.1m10 10l2.1 2.1m0-14.2L17 7m-10 10l-2.1 2.1', stroke: true, match: ['/'] },
      { href: '/admin', label: 'Admin', desc: 'Governance, credentials check and operational health', icon: 'M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6z', stroke: true, match: ['/admin'] }
    ] }
  ];
  var ALL = [];
  SECTIONS.forEach(function (section) { section.links.forEach(function (link) { link.section = section; ALL.push(link); }); });
  var KEY = 'qs-nav-wide', PINS = 'qs-nav-pins';
  var path = location.pathname.replace(/\/+$/, '') || '/';
  var MONO = 'ui-monospace,SFMono-Regular,Menlo,Consolas,monospace';
  var css = [
    ':root{--nav-w:64px;--nav-wide:220px}',
    'body.nav-wide{--nav-w:var(--nav-wide)}',
    /* Tokens follow the page's own resolved color-scheme (see syncScheme). */
    '#app-nav,#app-atlas{--nav-bg:#ffffff;--nav-fg:#16213a;--nav-muted:#6b7794;--nav-line:#e1e6f2;--nav-on:#eef0fd;--nav-accent:#4f46e5;--nav-tip:#16213a;--nav-tipfg:#fff;--nav-panel:#f6f7fb}',
    '#app-nav.nav-dark,#app-atlas.nav-dark{--nav-bg:#0c0f16;--nav-fg:#e8ecf6;--nav-muted:#7d879f;--nav-line:#1d2333;--nav-on:#171c2b;--nav-accent:#a78bfa;--nav-tip:#1f2638;--nav-tipfg:#e8ecf6;--nav-panel:#11151f}',
    '#app-nav{position:fixed;inset:0 auto 0 0;width:var(--nav-w);background:var(--nav-bg);border-right:1px solid var(--nav-line);display:flex;flex-direction:column;flex-wrap:nowrap;align-items:stretch;gap:0;padding:0;margin:0;z-index:1000;font:13px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;transition:width .16s ease}',
    '#app-nav .nav-brand{display:flex;align-items:center;gap:10px;padding:14px 16px 10px;color:var(--nav-fg);font-weight:800;letter-spacing:.4px;white-space:nowrap;overflow:hidden}',
    '#app-nav .nav-brand i{width:32px;height:32px;border-radius:9px;background:linear-gradient(135deg,var(--nav-accent),#22d3ee);color:#fff;display:inline-flex;align-items:center;justify-content:center;flex:none;font-style:normal;font-size:11px;font-weight:900}',
    '#app-nav .nav-brand small{display:block;font-weight:500;color:var(--nav-muted);font-size:10.5px;letter-spacing:.2px}',
    '#app-nav .nav-text{transition:opacity .12s}',
    '#app-nav-wide,#app-nav-find{margin:2px 12px 6px;height:28px;border:1px solid var(--nav-line);border-radius:8px;background:transparent;color:var(--nav-muted);cursor:pointer;display:flex;align-items:center;justify-content:center;gap:6px;font:600 10.5px/1 ' + MONO + ';letter-spacing:.8px;text-transform:uppercase;white-space:nowrap;overflow:hidden}',
    '#app-nav-find{justify-content:flex-start;padding:0 9px;text-transform:none;letter-spacing:.2px;font-size:12px}',
    '#app-nav-find kbd{margin-left:auto;font:600 10px ' + MONO + ';border:1px solid var(--nav-line);border-radius:5px;padding:1px 5px}',
    '#app-nav-wide:hover,#app-nav-find:hover{color:var(--nav-fg);border-color:var(--nav-accent)}',
    '#app-nav-wide svg,#app-nav-find svg{width:14px;height:14px;flex:none;transition:transform .16s}',
    'body.nav-wide #app-nav-wide svg{transform:rotate(180deg)}',
    '#app-nav .nav-sec{margin:8px 0 0}',
    '#app-nav .nav-sec h6{margin:0;padding:4px 22px;color:var(--nav-muted);font:700 9.5px/1.6 ' + MONO + ';letter-spacing:1.2px;text-transform:uppercase;white-space:nowrap;overflow:hidden;height:20px}',
    '#app-nav .nav-sec.pinned h6{color:#f59e0b}',
    '#app-nav .nav-list,#app-nav .nav-sec{width:100%;min-width:0;box-sizing:border-box}',
    '#app-nav ul{list-style:none;margin:0;padding:0 10px;display:grid;grid-template-columns:minmax(0,1fr);gap:2px;width:100%;box-sizing:border-box}',
    '#app-nav a{position:relative;display:flex;align-items:center;gap:12px;height:38px;padding:0 11px;border-radius:10px;color:var(--nav-muted);text-decoration:none;font-weight:600;white-space:nowrap}',
    '#app-nav a:hover{color:var(--nav-fg);background:var(--nav-on);text-decoration:none}',
    '#app-nav a[aria-current="page"]{color:var(--nav-accent);background:var(--nav-on)}',
    '#app-nav a[aria-current="page"]::before{content:"";position:absolute;left:-10px;top:9px;bottom:9px;width:3px;border-radius:0 3px 3px 0;background:var(--nav-accent);box-shadow:0 0 10px var(--nav-accent)}',
    '#app-nav svg{width:18px;height:18px;flex:none}',
    '#app-nav .nav-foot{margin-top:auto;padding:10px 16px 14px;color:var(--nav-muted);font:600 10px/1.4 ' + MONO + ';letter-spacing:.6px;text-transform:uppercase;border-top:1px solid var(--nav-line);white-space:nowrap;overflow:hidden}',
    '#app-nav-toggle{display:none}',
    /* collapsed rail: icons only, labels on hover */
    'body:not(.nav-wide) #app-nav .nav-text,body:not(.nav-wide) #app-nav .nav-brand div,body:not(.nav-wide) #app-nav .nav-foot span{opacity:0;pointer-events:none}',
    'body:not(.nav-wide) #app-nav .nav-sec h6{font-size:0;padding:0;margin:6px 18px;height:1px;background:var(--nav-line)}',
    'body:not(.nav-wide) #app-nav .nav-sec.pinned h6{background:#f59e0b}',
    'body:not(.nav-wide) #app-nav a{justify-content:center;padding:0;gap:0}',
    'body:not(.nav-wide) #app-nav .nav-text{position:absolute;width:0;overflow:hidden}',
    'body:not(.nav-wide) #app-nav a:hover::after{content:attr(data-label);position:absolute;left:calc(100% + 12px);top:50%;transform:translateY(-50%);background:var(--nav-tip);color:var(--nav-tipfg);padding:5px 10px;border-radius:8px;font-size:12px;font-weight:600;white-space:nowrap;box-shadow:0 6px 18px rgba(0,0,0,.25);pointer-events:none}',
    'body:not(.nav-wide) #app-nav-wide span,body:not(.nav-wide) #app-nav-find span,body:not(.nav-wide) #app-nav-find kbd{display:none}',
    'body:not(.nav-wide) #app-nav-find{justify-content:center;padding:0}',
    'body.has-app-nav{padding-left:calc(var(--nav-w) + 16px)!important;transition:padding-left .16s ease}',
    /* ---------- page finder ---------- */
    '#app-atlas{position:fixed;inset:0;z-index:3000;background:rgba(4,6,10,.6);backdrop-filter:blur(4px);display:flex;align-items:flex-start;justify-content:center;padding:5vh 16px;font:13px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}',
    '#app-atlas[hidden]{display:none}',
    '#app-atlas .at-dlg{width:min(1100px,100%);max-height:88vh;display:flex;flex-direction:column;background:var(--nav-bg);color:var(--nav-fg);border:1px solid var(--nav-line);border-radius:16px;box-shadow:0 30px 80px rgba(0,0,0,.5);overflow:hidden}',
    '#app-atlas .at-rainbow{height:3px;background:linear-gradient(90deg,#22c55e,#a78bfa,#60a5fa,#f59e0b,#ef4444)}',
    '#app-atlas .at-head{display:flex;gap:12px;align-items:center;padding:12px 14px;border-bottom:1px solid var(--nav-line)}',
    '#app-atlas .at-title{font:800 12px ' + MONO + ';letter-spacing:2px;white-space:nowrap}#app-atlas .at-title small{display:block;font-weight:500;letter-spacing:.3px;color:var(--nav-muted)}',
    '#app-atlas input{flex:1;min-width:0;border:1px solid var(--nav-line);background:var(--nav-panel);color:var(--nav-fg);border-radius:10px;padding:9px 12px;font:13px ' + MONO + ';outline:none}',
    '#app-atlas input:focus{border-color:var(--nav-accent)}',
    '#app-atlas .at-keys{color:var(--nav-muted);font:11px ' + MONO + ';white-space:nowrap}',
    '#app-atlas .at-x{border:1px solid var(--nav-line);background:transparent;color:var(--nav-fg);border-radius:9px;width:32px;height:32px;cursor:pointer;font-size:16px}',
    '#app-atlas .at-chips{display:flex;flex-wrap:wrap;gap:6px;padding:10px 14px;border-bottom:1px solid var(--nav-line)}',
    '#app-atlas .at-chip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--nav-line);background:transparent;color:var(--nav-fg);border-radius:999px;padding:4px 11px;font:700 11px ' + MONO + ';letter-spacing:.8px;text-transform:uppercase;cursor:pointer}',
    '#app-atlas .at-chip i{width:8px;height:8px;border-radius:50%;display:inline-block}',
    '#app-atlas .at-chip b{color:var(--nav-muted);font-weight:600}',
    '#app-atlas .at-chip.on{background:var(--nav-fg);color:var(--nav-bg)}#app-atlas .at-chip.on b{color:inherit}',
    '#app-atlas .at-body{overflow:auto;padding:12px 14px;display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,300px),1fr));gap:12px;align-items:start}',
    '#app-atlas .at-col{border:1px solid var(--nav-line);border-radius:14px;background:var(--nav-panel);overflow:hidden}',
    '#app-atlas .at-colh{display:flex;gap:10px;align-items:center;padding:10px 12px;border-bottom:1px solid var(--nav-line)}',
    '#app-atlas .at-colh .sq{width:30px;height:30px;border-radius:9px;display:flex;align-items:center;justify-content:center;color:#fff;flex:none}',
    '#app-atlas .at-colh .sq svg{width:16px;height:16px}',
    '#app-atlas .at-colh b{display:block;font:800 11.5px ' + MONO + ';letter-spacing:1.2px;text-transform:uppercase}',
    '#app-atlas .at-colh small{color:var(--nav-muted)}#app-atlas .at-colh .n{margin-left:auto;font:700 11px ' + MONO + ';border:1px solid var(--nav-line);border-radius:999px;padding:1px 8px}',
    '#app-atlas .at-row{display:flex;gap:10px;align-items:center;padding:8px 12px;cursor:pointer;color:inherit;text-decoration:none;border-left:3px solid transparent}',
    '#app-atlas .at-row:hover,#app-atlas .at-row.act{background:var(--nav-on);text-decoration:none}',
    '#app-atlas .at-row.act{border-left-color:var(--nav-accent)}',
    '#app-atlas .at-row .ic{width:28px;height:28px;border-radius:8px;border:1px solid var(--nav-line);display:flex;align-items:center;justify-content:center;flex:none}',
    '#app-atlas .at-row .ic svg{width:15px;height:15px}',
    '#app-atlas .at-row .tx{min-width:0;flex:1}',
    '#app-atlas .at-row .tx b{display:flex;gap:6px;align-items:center;font-weight:700}',
    '#app-atlas .at-row .tx small{display:block;color:var(--nav-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}',
    '#app-atlas .badge{font:800 9px ' + MONO + ';letter-spacing:.6px;border-radius:5px;padding:1px 5px;color:#fff;background:#ef4444}',
    '#app-atlas .badge.here{background:#16a34a}',
    '#app-atlas .star{border:0;background:transparent;color:var(--nav-muted);cursor:pointer;font-size:16px;line-height:1;padding:4px}',
    '#app-atlas .star.on{color:#f59e0b}',
    '#app-atlas .at-foot{display:flex;justify-content:space-between;gap:10px;padding:8px 14px;border-top:1px solid var(--nav-line);color:var(--nav-muted);font:11px ' + MONO + '}',
    '#app-atlas .at-none{grid-column:1/-1;color:var(--nav-muted);text-align:center;padding:24px}',
    '@media (max-width:860px){',
    ' body.has-app-nav{padding-left:16px!important;padding-top:52px!important}',
    ' #app-nav{inset:0 0 auto 0;width:auto!important;height:52px;flex-direction:row;align-items:center;border-right:0;border-bottom:1px solid var(--nav-line)}',
    ' #app-nav .nav-brand{padding:0 12px;flex:1}#app-nav .nav-brand div{opacity:1!important}#app-nav .nav-brand small,#app-nav .nav-foot,#app-nav-wide{display:none}',
    ' #app-nav-find{margin:0 4px;height:36px;width:40px;justify-content:center;padding:0}#app-nav-find span,#app-nav-find kbd{display:none!important}',
    ' #app-nav-toggle{display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;margin-right:6px;border:0;background:transparent;color:var(--nav-fg);cursor:pointer;border-radius:9px}',
    ' #app-nav .nav-list{display:none;position:absolute;top:52px;left:0;right:0;background:var(--nav-bg);border-bottom:1px solid var(--nav-line);padding:4px 0 12px;box-shadow:0 10px 24px rgba(0,0,0,.18)}',
    ' #app-nav.open .nav-list{display:block}',
    ' #app-nav .nav-list .nav-text{opacity:1!important;position:static!important;width:auto!important}',
    ' #app-nav .nav-list a{justify-content:flex-start!important;padding:0 11px!important;gap:12px!important}',
    ' #app-nav .nav-list a::after{display:none}',
    ' #app-nav .nav-list h6{font-size:9.5px!important;height:20px!important;background:none!important;padding:4px 22px!important;margin:0!important}',
    ' #app-atlas{padding:0}#app-atlas .at-dlg{max-height:100vh;height:100%;border-radius:0}#app-atlas .at-keys,#app-atlas .at-title small{display:none}',
    '}'
  ].join('\n');
  var style = document.createElement('style');
  style.id = 'app-nav-style';
  style.textContent = css;
  document.head.appendChild(style);

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function icon(link) {
    return '<svg viewBox="0 0 24 24" aria-hidden="true" ' +
      (link.stroke ? 'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"'
                   : 'fill="currentColor"') + '><path d="' + link.icon + '"/></svg>';
  }
  function stored() {
    try { var v = localStorage.getItem(KEY); return v === null ? null : v === '1'; } catch (e) { return null; }
  }
  function remember(wide) {
    try { localStorage.setItem(KEY, wide ? '1' : '0'); } catch (e) {}
  }
  function pins() {
    try {
      var list = JSON.parse(localStorage.getItem(PINS) || '[]');
      return Array.isArray(list) ? list.filter(function (href) { return ALL.some(function (l) { return l.href === href; }); }) : [];
    } catch (e) { return []; }
  }
  function setPins(list) { try { localStorage.setItem(PINS, JSON.stringify(list)); } catch (e) {} }
  function isHere(link) { return link.match.indexOf(path) >= 0; }
  var SEARCH = 'M11 4a7 7 0 100 14 7 7 0 000-14zm9 16l-4.3-4.3';

  function railLinks(links) {
    return links.map(function (link) {
      return '<li><a href="' + link.href + '" data-label="' + esc(link.label) + '"' + (isHere(link) ? ' aria-current="page"' : '') + '>' +
        icon(link) + '<span class="nav-text">' + esc(link.label) + '</span></a></li>';
    }).join('');
  }
  function railHtml() {
    var pinned = pins().map(function (href) { return ALL.filter(function (l) { return l.href === href; })[0]; });
    return (pinned.length ? '<div class="nav-sec pinned"><h6>★ Pinned</h6><ul>' + railLinks(pinned) + '</ul></div>' : '') +
      SECTIONS.map(function (section) {
        return '<div class="nav-sec"><h6>' + esc(section.title) + '</h6><ul>' + railLinks(section.links) + '</ul></div>';
      }).join('');
  }
  var nav = document.createElement('nav');
  nav.id = 'app-nav';
  nav.setAttribute('aria-label', 'Main');
  var mac = /Mac|iPhone|iPad/.test(navigator.platform || '');
  nav.innerHTML = '<div class="nav-brand"><i aria-hidden="true">QS</i><div>Quick Scalp<small>Algo console</small></div></div>' +
    '<button id="app-nav-find" type="button" title="Find a page (' + (mac ? '⌘' : 'Ctrl') + '+K or /)" aria-label="Find a page" aria-haspopup="dialog">' +
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="' + SEARCH + '"/></svg><span>Find a page</span><kbd>' + (mac ? '⌘K' : 'Ctrl K') + '</kbd></button>' +
    '<button id="app-nav-toggle" type="button" aria-label="Menu" aria-expanded="false" aria-controls="app-nav-list">' +
    '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>' +
    '<button id="app-nav-wide" type="button" title="Expand or collapse the menu ( [ )" aria-label="Expand menu" aria-pressed="false">' +
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/></svg><span>Collapse</span></button>' +
    '<div class="nav-list" id="app-nav-list">' + railHtml() + '</div><div class="nav-foot"><span>Live and paper side by side</span></div>';

  /* ---------- page finder ---------- */
  var atlas = document.createElement('div');
  atlas.id = 'app-atlas';
  atlas.hidden = true;
  atlas.innerHTML = '<div class="at-dlg" role="dialog" aria-modal="true" aria-label="Find a page"><div class="at-rainbow"></div>' +
    '<div class="at-head"><div class="at-title">PAGES<small>' + ALL.length + ' pages · ' + SECTIONS.length + ' sections</small></div>' +
    '<input id="app-atlas-q" type="search" placeholder="Find a page — search names and what they do" aria-label="Search pages" autocomplete="off">' +
    '<span class="at-keys">↑ ↓ · ↵ open · Esc</span><button type="button" class="at-x" aria-label="Close">×</button></div>' +
    '<div class="at-chips" id="app-atlas-chips"></div><div class="at-body" id="app-atlas-body"></div>' +
    '<div class="at-foot"><span>★ pins a page to the top of the left rail · click a colour above to open one section</span><span>' + ALL.length + ' pages</span></div></div>';
  var view = { section: null, active: 0 };
  function matches(link, query) {
    if (view.section && link.section.title !== view.section) return false;
    if (!query) return true;
    var hay = (link.label + ' ' + link.desc + ' ' + link.section.title).toLowerCase();
    return query.split(/\s+/).every(function (word) { return hay.indexOf(word) >= 0; });
  }
  function renderAtlas() {
    var query = (document.getElementById('app-atlas-q').value || '').trim().toLowerCase(), pinned = pins();
    document.getElementById('app-atlas-chips').innerHTML =
      '<button type="button" class="at-chip' + (view.section ? '' : ' on') + '" data-sec=""><i style="background:linear-gradient(135deg,#22c55e,#a78bfa,#f59e0b)"></i>All <b>' + ALL.length + '</b></button>' +
      SECTIONS.map(function (section) {
        return '<button type="button" class="at-chip' + (view.section === section.title ? ' on' : '') + '" data-sec="' + esc(section.title) + '"><i style="background:' + section.color + '"></i>' +
          esc(section.title) + ' <b>' + section.links.length + '</b></button>';
      }).join('');
    var shown = 0;
    var html = SECTIONS.map(function (section) {
      var rows = section.links.filter(function (link) { return matches(link, query); });
      if (!rows.length) return '';
      return '<div class="at-col"><div class="at-colh"><span class="sq" style="background:' + section.color + '">' + icon(section.links[0]) + '</span>' +
        '<div><b style="color:' + section.color + '">' + esc(section.title) + '</b><small>' + esc(section.blurb) + '</small></div><span class="n">' + rows.length + '</span></div>' +
        rows.map(function (link) {
          var index = shown++, on = pinned.indexOf(link.href) >= 0;
          return '<a class="at-row' + (index === view.active ? ' act' : '') + '" href="' + link.href + '" data-i="' + index + '">' +
            '<span class="ic" style="color:' + section.color + '">' + icon(link) + '</span>' +
            '<span class="tx"><b>' + esc(link.label) + (isHere(link) ? '<span class="badge here">HERE</span>' : link.isNew ? '<span class="badge">NEW</span>' : '') + '</b>' +
            '<small>' + esc(link.desc) + '</small></span>' +
            '<button type="button" class="star' + (on ? ' on' : '') + '" data-pin="' + link.href + '" aria-pressed="' + on + '" title="' + (on ? 'Unpin' : 'Pin to the left rail') + '">' + (on ? '★' : '☆') + '</button></a>';
        }).join('') + '</div>';
    }).join('');
    document.getElementById('app-atlas-body').innerHTML = html || '<div class="at-none">No page matches “' + esc(query) + '”.</div>';
    view.count = shown;
  }
  function openAtlas() {
    syncScheme();
    view.active = 0;
    atlas.hidden = false;
    var input = document.getElementById('app-atlas-q');
    input.value = '';
    renderAtlas();
    setTimeout(function () { input.focus(); }, 0);
  }
  function closeAtlas() { atlas.hidden = true; }
  function moveActive(step) {
    if (!view.count) return;
    view.active = (view.active + step + view.count) % view.count;
    Array.prototype.forEach.call(atlas.querySelectorAll('.at-row'), function (row) {
      var on = Number(row.getAttribute('data-i')) === view.active;
      row.classList.toggle('act', on);
      if (on) row.scrollIntoView({ block: 'nearest' });
    });
  }
  window.QSNav = { open: openAtlas, close: closeAtlas };

  function syncScheme() {
    var scheme = getComputedStyle(document.documentElement).colorScheme || '';
    var dark = scheme.indexOf('dark') >= 0 && scheme.indexOf('light') < 0;
    if (!scheme || scheme === 'normal') dark = matchMedia('(prefers-color-scheme: dark)').matches;
    nav.classList.toggle('nav-dark', dark);
    atlas.classList.toggle('nav-dark', dark);
  }
  function setWide(wide, save) {
    document.body.classList.toggle('nav-wide', wide);
    var button = document.getElementById('app-nav-wide');
    button.setAttribute('aria-pressed', wide ? 'true' : 'false');
    button.setAttribute('aria-label', wide ? 'Collapse menu' : 'Expand menu');
    if (save) remember(wide);
    // Charts and grids size from their container; let them re-measure.
    setTimeout(function () { try { window.dispatchEvent(new Event('resize')); } catch (e) {} }, 180);
  }
  function typing(target) {
    var tag = (target && target.tagName) || '';
    return /^(INPUT|TEXTAREA|SELECT)$/.test(tag) || (target && target.isContentEditable);
  }
  function mount() {
    document.body.insertBefore(nav, document.body.firstChild);
    document.body.appendChild(atlas);
    document.body.classList.add('has-app-nav');
    var saved = stored();
    setWide(saved === null ? false : saved, false);
    syncScheme();
    new MutationObserver(syncScheme).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class', 'style'] });
    try { matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncScheme); } catch (e) {}
    document.getElementById('app-nav-wide').addEventListener('click', function () {
      setWide(!document.body.classList.contains('nav-wide'), true);
    });
    document.getElementById('app-nav-find').addEventListener('click', openAtlas);
    document.addEventListener('keydown', function (event) {
      if ((event.ctrlKey || event.metaKey) && !event.altKey && String(event.key).toLowerCase() === 'k') {
        event.preventDefault();
        if (atlas.hidden) openAtlas(); else closeAtlas();
        return;
      }
      if (!atlas.hidden) {
        if (event.key === 'Escape') { event.preventDefault(); closeAtlas(); }
        else if (event.key === 'ArrowDown') { event.preventDefault(); moveActive(1); }
        else if (event.key === 'ArrowUp') { event.preventDefault(); moveActive(-1); }
        else if (event.key === 'Enter') {
          var row = atlas.querySelector('.at-row.act');
          if (row) { event.preventDefault(); location.href = row.getAttribute('href'); }
        }
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey || typing(event.target)) return;
      if (event.key === '/') { event.preventDefault(); openAtlas(); return; }
      if (event.key === '[') setWide(!document.body.classList.contains('nav-wide'), true);
    });
    document.getElementById('app-atlas-q').addEventListener('input', function () { view.active = 0; renderAtlas(); });
    atlas.addEventListener('click', function (event) {
      if (event.target === atlas || (event.target.closest && event.target.closest('.at-x'))) { closeAtlas(); return; }
      var chip = event.target.closest && event.target.closest('.at-chip');
      if (chip) { view.section = chip.getAttribute('data-sec') || null; view.active = 0; renderAtlas(); return; }
      var star = event.target.closest && event.target.closest('.star');
      if (star) {
        event.preventDefault(); event.stopPropagation();
        var href = star.getAttribute('data-pin'), list = pins(), at = list.indexOf(href);
        if (at >= 0) list.splice(at, 1); else list.push(href);
        setPins(list);
        document.getElementById('app-nav-list').innerHTML = railHtml();
        renderAtlas();
      }
    });
    var toggle = document.getElementById('app-nav-toggle');
    toggle.addEventListener('click', function () {
      var open = nav.classList.toggle('open');
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
  }
  if (document.body) mount(); else document.addEventListener('DOMContentLoaded', mount);
})();
