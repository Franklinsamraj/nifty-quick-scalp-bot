/* Shared left navigation for every dashboard page.
   Include with <script src="/assets/nav.js" defer></script>. Self-contained:
   it injects its own styles and works in light and dark themes.

   Desktop: a compact icon rail that expands to show labels and section names.
   The toggle (or the "[" key) switches between the two; the choice is
   remembered per browser. Collapsed items show their label on hover.
   Narrow screens: a top bar with a menu button. */
(function () {
  'use strict';
  if (document.getElementById('app-nav')) return;
  var SECTIONS = [
    { title: 'Trading', links: [
      { href: '/overview', label: 'Overview', icon: 'M12 3a9 9 0 100 18 9 9 0 000-18zm0 4v5l3 2', stroke: true, match: ['/overview'] },
      { href: '/updated', label: 'Dashboard', icon: 'M3 13h8V3H3zm0 8h8v-6H3zm10 0h8V11h-8zm0-18v6h8V3z', match: ['/updated'] },
      { href: '/strategy', label: 'Strategies', icon: 'M4 6h16M4 12h10M4 18h6', stroke: true, match: ['/strategy'] },
      { href: '/trades', label: 'Trade log', icon: 'M4 5h16M4 10h16M4 15h16M4 20h10', stroke: true, match: ['/trades'] },
      { href: '/record', label: 'Record', icon: 'M4 20V10m6 10V4m6 16v-7m4 7H2', stroke: true, match: ['/record'] }
    ] },
    { title: 'Research', links: [
      { href: '/simulation', label: 'Simulator', icon: 'M5 3v18l15-9z', match: ['/simulation'] }
    ] },
    { title: 'System', links: [
      { href: '/', label: 'Classic controls', icon: 'M12 8a4 4 0 100 8 4 4 0 000-8zm0-6v3m0 14v3M2 12h3m14 0h3M4.9 4.9l2.1 2.1m10 10l2.1 2.1m0-14.2L17 7m-10 10l-2.1 2.1', stroke: true, match: ['/'] },
      { href: '/admin', label: 'Admin', icon: 'M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6z', stroke: true, match: ['/admin'] }
    ] }
  ];
  var KEY = 'qs-nav-wide';
  var path = location.pathname.replace(/\/+$/, '') || '/';
  var css = [
    ':root{--nav-w:64px;--nav-wide:220px}',
    'body.nav-wide{--nav-w:var(--nav-wide)}',
    /* Tokens follow the page's own resolved color-scheme (see syncScheme). */
    '#app-nav{--nav-bg:#ffffff;--nav-fg:#16213a;--nav-muted:#6b7794;--nav-line:#e1e6f2;--nav-on:#eef0fd;--nav-accent:#4f46e5;--nav-tip:#16213a;--nav-tipfg:#fff}',
    '#app-nav.nav-dark{--nav-bg:#0c0f16;--nav-fg:#e8ecf6;--nav-muted:#7d879f;--nav-line:#1d2333;--nav-on:#171c2b;--nav-accent:#a78bfa;--nav-tip:#1f2638;--nav-tipfg:#e8ecf6}',
    '#app-nav{position:fixed;inset:0 auto 0 0;width:var(--nav-w);background:var(--nav-bg);border-right:1px solid var(--nav-line);display:flex;flex-direction:column;flex-wrap:nowrap;align-items:stretch;gap:0;padding:0;margin:0;z-index:1000;font:13px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;transition:width .16s ease}',
    '#app-nav .nav-brand{display:flex;align-items:center;gap:10px;padding:14px 16px 10px;color:var(--nav-fg);font-weight:800;letter-spacing:.4px;white-space:nowrap;overflow:hidden}',
    '#app-nav .nav-brand i{width:32px;height:32px;border-radius:9px;background:linear-gradient(135deg,var(--nav-accent),#22d3ee);color:#fff;display:inline-flex;align-items:center;justify-content:center;flex:none;font-style:normal;font-size:11px;font-weight:900}',
    '#app-nav .nav-brand small{display:block;font-weight:500;color:var(--nav-muted);font-size:10.5px;letter-spacing:.2px}',
    '#app-nav .nav-text{transition:opacity .12s}',
    '#app-nav-wide{margin:2px 12px 6px;height:26px;border:1px solid var(--nav-line);border-radius:8px;background:transparent;color:var(--nav-muted);cursor:pointer;display:flex;align-items:center;justify-content:center;gap:6px;font:600 10.5px/1 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.8px;text-transform:uppercase}',
    '#app-nav-wide:hover{color:var(--nav-fg);border-color:var(--nav-accent)}',
    '#app-nav-wide svg{width:14px;height:14px;transition:transform .16s}',
    'body.nav-wide #app-nav-wide svg{transform:rotate(180deg)}',
    '#app-nav .nav-sec{margin:8px 0 0}',
    '#app-nav .nav-sec h6{margin:0;padding:4px 22px;color:var(--nav-muted);font:700 9.5px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:1.2px;text-transform:uppercase;white-space:nowrap;overflow:hidden;height:20px}',
    '#app-nav .nav-list,#app-nav .nav-sec{width:100%;min-width:0;box-sizing:border-box}',
    '#app-nav ul{list-style:none;margin:0;padding:0 10px;display:grid;grid-template-columns:minmax(0,1fr);gap:2px;width:100%;box-sizing:border-box}',
    '#app-nav a{position:relative;display:flex;align-items:center;gap:12px;height:38px;padding:0 11px;border-radius:10px;color:var(--nav-muted);text-decoration:none;font-weight:600;white-space:nowrap}',
    '#app-nav a:hover{color:var(--nav-fg);background:var(--nav-on);text-decoration:none}',
    '#app-nav a[aria-current="page"]{color:var(--nav-accent);background:var(--nav-on)}',
    '#app-nav a[aria-current="page"]::before{content:"";position:absolute;left:-10px;top:9px;bottom:9px;width:3px;border-radius:0 3px 3px 0;background:var(--nav-accent);box-shadow:0 0 10px var(--nav-accent)}',
    '#app-nav svg{width:18px;height:18px;flex:none}',
    '#app-nav .nav-foot{margin-top:auto;padding:10px 16px 14px;color:var(--nav-muted);font:600 10px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.6px;text-transform:uppercase;border-top:1px solid var(--nav-line);white-space:nowrap;overflow:hidden}',
    '#app-nav-toggle{display:none}',
    /* collapsed rail: icons only, labels on hover */
    'body:not(.nav-wide) #app-nav .nav-text,body:not(.nav-wide) #app-nav .nav-brand div,body:not(.nav-wide) #app-nav .nav-foot span{opacity:0;pointer-events:none}',
    'body:not(.nav-wide) #app-nav .nav-sec h6{font-size:0;padding:0;margin:6px 18px;height:1px;background:var(--nav-line)}',
    'body:not(.nav-wide) #app-nav a{justify-content:center;padding:0;gap:0}',
    'body:not(.nav-wide) #app-nav .nav-text{position:absolute;width:0;overflow:hidden}',
    'body:not(.nav-wide) #app-nav a:hover::after{content:attr(data-label);position:absolute;left:calc(100% + 12px);top:50%;transform:translateY(-50%);background:var(--nav-tip);color:var(--nav-tipfg);padding:5px 10px;border-radius:8px;font-size:12px;font-weight:600;white-space:nowrap;box-shadow:0 6px 18px rgba(0,0,0,.25);pointer-events:none}',
    'body:not(.nav-wide) #app-nav-wide span{display:none}',
    'body.has-app-nav{padding-left:calc(var(--nav-w) + 16px)!important;transition:padding-left .16s ease}',
    '@media (max-width:860px){',
    ' body.has-app-nav{padding-left:16px!important;padding-top:52px!important}',
    ' #app-nav{inset:0 0 auto 0;width:auto!important;height:52px;flex-direction:row;align-items:center;border-right:0;border-bottom:1px solid var(--nav-line)}',
    ' #app-nav .nav-brand{padding:0 12px;flex:1}#app-nav .nav-brand div{opacity:1!important}#app-nav .nav-brand small,#app-nav .nav-foot,#app-nav-wide{display:none}',
    ' #app-nav-toggle{display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;margin-right:6px;border:0;background:transparent;color:var(--nav-fg);cursor:pointer;border-radius:9px}',
    ' #app-nav .nav-list{display:none;position:absolute;top:52px;left:0;right:0;background:var(--nav-bg);border-bottom:1px solid var(--nav-line);padding:4px 0 12px;box-shadow:0 10px 24px rgba(0,0,0,.18)}',
    ' #app-nav.open .nav-list{display:block}',
    ' #app-nav .nav-list .nav-text{opacity:1!important;position:static!important;width:auto!important}',
    ' #app-nav .nav-list a{justify-content:flex-start!important;padding:0 11px!important;gap:12px!important}',
    ' #app-nav .nav-list a::after{display:none}',
    ' #app-nav .nav-list h6{font-size:9.5px!important;height:20px!important;background:none!important;padding:4px 22px!important;margin:0!important}',
    '}'
  ].join('\n');
  var style = document.createElement('style');
  style.id = 'app-nav-style';
  style.textContent = css;
  document.head.appendChild(style);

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
  var nav = document.createElement('nav');
  nav.id = 'app-nav';
  nav.setAttribute('aria-label', 'Main');
  nav.innerHTML = '<div class="nav-brand"><i aria-hidden="true">QS</i><div>Quick Scalp<small>Algo console</small></div></div>' +
    '<button id="app-nav-toggle" type="button" aria-label="Menu" aria-expanded="false" aria-controls="app-nav-list">' +
    '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>' +
    '<button id="app-nav-wide" type="button" title="Expand or collapse the menu ( [ )" aria-label="Expand menu" aria-pressed="false">' +
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/></svg><span>Collapse</span></button>' +
    '<div class="nav-list" id="app-nav-list">' + SECTIONS.map(function (section) {
      return '<div class="nav-sec"><h6>' + section.title + '</h6><ul>' + section.links.map(function (link) {
        var on = link.match.indexOf(path) >= 0;
        return '<li><a href="' + link.href + '" data-label="' + link.label + '"' + (on ? ' aria-current="page"' : '') + '>' +
          icon(link) + '<span class="nav-text">' + link.label + '</span></a></li>';
      }).join('') + '</ul></div>';
    }).join('') + '</div><div class="nav-foot"><span>Live and paper side by side</span></div>';
  function syncScheme() {
    var scheme = getComputedStyle(document.documentElement).colorScheme || '';
    var dark = scheme.indexOf('dark') >= 0 && scheme.indexOf('light') < 0;
    if (!scheme || scheme === 'normal') dark = matchMedia('(prefers-color-scheme: dark)').matches;
    nav.classList.toggle('nav-dark', dark);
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
  function mount() {
    document.body.insertBefore(nav, document.body.firstChild);
    document.body.classList.add('has-app-nav');
    var saved = stored();
    setWide(saved === null ? false : saved, false);
    syncScheme();
    new MutationObserver(syncScheme).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class', 'style'] });
    try { matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncScheme); } catch (e) {}
    document.getElementById('app-nav-wide').addEventListener('click', function () {
      setWide(!document.body.classList.contains('nav-wide'), true);
    });
    document.addEventListener('keydown', function (event) {
      var tag = (event.target && event.target.tagName) || '';
      if (event.key !== '[' || event.ctrlKey || event.metaKey || event.altKey) return;
      if (/^(INPUT|TEXTAREA|SELECT)$/.test(tag) || (event.target && event.target.isContentEditable)) return;
      setWide(!document.body.classList.contains('nav-wide'), true);
    });
    var toggle = document.getElementById('app-nav-toggle');
    toggle.addEventListener('click', function () {
      var open = nav.classList.toggle('open');
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
  }
  if (document.body) mount(); else document.addEventListener('DOMContentLoaded', mount);
})();
