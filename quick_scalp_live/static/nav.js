/* Shared left navigation for every dashboard page.
   Include with <script src="/assets/nav.js" defer></script>. Self-contained:
   it injects its own styles, works in light and dark themes, and collapses to
   a top bar with a menu button on narrow screens. */
(function () {
  'use strict';
  if (document.getElementById('app-nav')) return;
  var LINKS = [
    { href: '/updated', label: 'Dashboard', icon: 'M3 13h8V3H3zm0 8h8v-6H3zm10 0h8V11h-8zm0-18v6h8V3z', match: ['/updated'] },
    { href: '/strategy', label: 'Strategies', icon: 'M4 6h16M4 12h10M4 18h6', stroke: true, match: ['/strategy'] },
    { href: '/simulation', label: 'Simulator', icon: 'M5 3v18l15-9z', match: ['/simulation'] },
    { href: '/trades', label: 'Trade log', icon: 'M4 5h16M4 10h16M4 15h16M4 20h10', stroke: true, match: ['/trades'] },
    { href: '/', label: 'Classic controls', icon: 'M12 8a4 4 0 100 8 4 4 0 000-8zm0-6v3m0 14v3M2 12h3m14 0h3M4.9 4.9l2.1 2.1m10 10l2.1 2.1m0-14.2L17 7m-10 10l-2.1 2.1', stroke: true, match: ['/'] },
    { href: '/admin', label: 'Admin', icon: 'M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6z', stroke: true, match: ['/admin'] }
  ];
  var path = location.pathname.replace(/\/+$/, '') || '/';
  var css = [
    ':root{--nav-w:212px}',
    /* Tokens follow the page's own resolved color-scheme (see syncScheme). */
    '#app-nav{--nav-bg:#ffffff;--nav-fg:#16213a;--nav-muted:#6b7794;--nav-line:#e1e6f2;--nav-on:#eef0fd;--nav-accent:#4f46e5}',
    '#app-nav.nav-dark{--nav-bg:#111829;--nav-fg:#e6ebf7;--nav-muted:#8f9bb8;--nav-line:#263050;--nav-on:#1e2747;--nav-accent:#818cf8}',
    '#app-nav{position:fixed;inset:0 auto 0 0;width:var(--nav-w);background:var(--nav-bg);border-right:1px solid var(--nav-line);display:flex;flex-direction:column;z-index:1000;font:14px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}',
    '#app-nav .nav-brand{display:flex;align-items:center;gap:10px;padding:18px 18px 14px;color:var(--nav-fg);font-weight:700;letter-spacing:.2px}',
    '#app-nav .nav-brand i{width:28px;height:28px;border-radius:8px;background:var(--nav-accent);color:#fff;display:inline-flex;align-items:center;justify-content:center;flex:none;font-style:normal;font-size:11px;font-weight:800}',
    '#app-nav .nav-brand small{display:block;font-weight:500;color:var(--nav-muted);font-size:11px}',
    '#app-nav ul{list-style:none;margin:6px 0;padding:0 10px;display:grid;gap:2px}',
    '#app-nav a{display:flex;align-items:center;gap:11px;padding:9px 10px;border-radius:9px;color:var(--nav-muted);text-decoration:none;font-weight:600;font-size:13.5px}',
    '#app-nav a:hover{color:var(--nav-fg);background:var(--nav-on);text-decoration:none}',
    '#app-nav a[aria-current="page"]{color:var(--nav-accent);background:var(--nav-on)}',
    '#app-nav svg{width:18px;height:18px;flex:none}',
    '#app-nav .nav-foot{margin-top:auto;padding:12px 18px;color:var(--nav-muted);font-size:11px;border-top:1px solid var(--nav-line)}',
    '#app-nav-toggle{display:none}',
    'body.has-app-nav{padding-left:calc(var(--nav-w) + 16px)!important}',
    '@media (max-width:860px){',
    ' body.has-app-nav{padding-left:16px!important;padding-top:52px!important}',
    ' #app-nav{inset:0 0 auto 0;width:auto;height:52px;flex-direction:row;align-items:center;border-right:0;border-bottom:1px solid var(--nav-line)}',
    ' #app-nav .nav-brand{padding:0 12px;flex:1}#app-nav .nav-brand small,#app-nav .nav-foot{display:none}',
    ' #app-nav-toggle{display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;margin-right:6px;border:0;background:transparent;color:var(--nav-fg);cursor:pointer;border-radius:9px}',
    ' #app-nav ul{display:none;position:absolute;top:52px;left:0;right:0;background:var(--nav-bg);border-bottom:1px solid var(--nav-line);padding:8px 10px 12px;margin:0;box-shadow:0 10px 24px rgba(0,0,0,.18)}',
    ' #app-nav.open ul{display:grid}',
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
  var nav = document.createElement('nav');
  nav.id = 'app-nav';
  nav.setAttribute('aria-label', 'Main');
  nav.innerHTML = '<div class="nav-brand"><i aria-hidden="true">QS</i><div>Quick Scalp<small>Algo console</small></div></div>' +
    '<button id="app-nav-toggle" type="button" aria-label="Menu" aria-expanded="false" aria-controls="app-nav-list">' +
    '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button>' +
    '<ul id="app-nav-list">' + LINKS.map(function (link) {
      var on = link.match.indexOf(path) >= 0;
      return '<li><a href="' + link.href + '"' + (on ? ' aria-current="page"' : '') + '>' + icon(link) +
        '<span>' + link.label + '</span></a></li>';
    }).join('') + '</ul><div class="nav-foot">Live and paper run side by side</div>';
  function syncScheme() {
    var scheme = getComputedStyle(document.documentElement).colorScheme || '';
    var dark = scheme.indexOf('dark') >= 0 && scheme.indexOf('light') < 0;
    if (!scheme || scheme === 'normal') dark = matchMedia('(prefers-color-scheme: dark)').matches;
    nav.classList.toggle('nav-dark', dark);
  }
  function mount() {
    document.body.insertBefore(nav, document.body.firstChild);
    document.body.classList.add('has-app-nav');
    syncScheme();
    new MutationObserver(syncScheme).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class', 'style'] });
    try { matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncScheme); } catch (e) {}
    var toggle = document.getElementById('app-nav-toggle');
    toggle.addEventListener('click', function () {
      var open = nav.classList.toggle('open');
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
  }
  if (document.body) mount(); else document.addEventListener('DOMContentLoaded', mount);
})();
