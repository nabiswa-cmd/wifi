/* =========================================================
   LOGIC ISP   Signal buttons
   File: static/js/signal-buttons.js
   Pair with: static/css/signal-buttons.css

   Gives every button, link-button and clickable tile the same behaviour:
   Wi-Fi signal on hover, rain while the click is being processed.

   It works with no change to templates or page scripts:

     * Buttons are found automatically (including ones added later) and get
       a small decoration layer inside them.
     * A click starts the rain. The rain keeps going while
         - a fetch()/XMLHttpRequest started by that click is still running,
         - a form that the click submitted is waiting for the next page,
         - a link that the click followed is waiting for the next page,
       and always shows for at least MIN_MS so every click gives feedback.
     * While a click is still being processed, further clicks on the same
       button (and further submits of the same form) are ignored, so nothing
       is sent twice.
     * Page scripts that already add/remove the "is-loading" class (the
       subscriptions pages do) get the rain too.

   Opt out:  <button data-sb="off">

   Optional API for your own code:
     SignalButtons.run(button, promiseOrFunction)  -> promise (rain while it runs)
     var done = SignalButtons.begin(button);  ...  done();
     SignalButtons.enhance(element)   // only needed for exotic markup
   ========================================================= */
(function (global) {
  'use strict';
  if (global.SignalButtons) return;

  var doc = global.document;

  // What counts as a "button". Add a selector here to include more elements.
  var SELECTOR = [
    'button', '[role="button"]', '.btn', '.chip', '.button', '.inline-action',
    'a.stat-tile', 'a.fab', 'a.buy-btn', 'a.lp-btn-link'
  ].join(',');

  var VOID = { INPUT: 1, IMG: 1, TEXTAREA: 1, SELECT: 1, HR: 1, BR: 1, SVG: 1, svg: 1, OPTION: 1 };

  var MIN_MS = 700;          // rain always shows at least this long after a click
  var CTX_MS = 400;          // a request started this soon after a click belongs to it
  var NAV_CAP = 12000;       // safety: stop waiting for a link that never navigates (e.g. a download)
  var SUBMIT_CAP = 30000;    // same for a form submit
  var PENDING_CAP = 60000;   // same for a request that never settles

  var WIFI_SVG =
    '<svg viewBox="0 0 64 64" focusable="false">' +
      '<path class="sb-arc-s" d="M23 42 Q32 33 41 42"/>' +
      '<circle class="sb-dot" cx="32" cy="52" r="4"/>' +
      '<path class="sb-arc-m" d="M14 31 Q32 15 50 31"/>' +
      '<path class="sb-arc-l" d="M5 20 Q32 -4 59 20"/>' +
    '</svg>';

  /* ---------- small helpers ---------- */

  function directChild(el, cls) {
    var kids = el.children;
    for (var i = 0; i < kids.length; i++) {
      if (kids[i].classList && kids[i].classList.contains(cls)) return kids[i];
    }
    return null;
  }

  function buildFx() {
    var fx = doc.createElement('span');
    fx.className = 'sb-fx';
    fx.setAttribute('aria-hidden', 'true');
    fx.innerHTML = '<span class="sb-wifi">' + WIFI_SVG + '</span><span class="sb-rain"></span>';
    return fx;
  }

  function rainOf(el) {
    var fx = directChild(el, 'sb-fx');
    return fx ? directChild(fx, 'sb-rain') : null;
  }

  function hasDrops(el) {
    var rain = rainOf(el);
    return !!(rain && rain.firstChild);
  }

  function buildRain(el) {
    var rain = rainOf(el);
    if (!rain) return;
    rain.textContent = '';
    var w = el.offsetWidth || 120;
    var h = el.offsetHeight || 40;
    var count = Math.max(6, Math.min(32, Math.round(w / 10)));
    rain.style.setProperty('--sb-fall', (h + 20) + 'px');
    for (var i = 0; i < count; i++) {
      var drop = doc.createElement('span');
      drop.className = 'sb-drop';
      drop.style.left = (Math.random() * 100) + '%';
      drop.style.animationDelay = (Math.random() * 0.8) + 's';
      drop.style.animationDuration = (0.45 + Math.random() * 0.45) + 's';
      rain.appendChild(drop);
    }
  }

  function clearRain(el) {
    var rain = rainOf(el);
    if (rain) rain.textContent = '';
  }

  /* ---------- screen-reader announcement ---------- */

  var live = null;
  function announce(on) {
    if (!doc.body) return;
    if (!live) {
      live = doc.createElement('div');
      live.className = 'sb-live';
      live.setAttribute('role', 'status');
      live.setAttribute('aria-live', 'polite');
      doc.body.appendChild(live);
    }
    live.textContent = on ? 'Processing request' : '';
  }

  /* ---------- enhancing elements ---------- */

  function skippable(el) {
    if (!el || el.nodeType !== 1) return true;
    if (VOID[el.tagName]) return true;
    if (el.getAttribute('data-sb') === 'off') return true;
    if (el.closest && el.closest('.sb-fx')) return true;
    return false;
  }

  function ensure(el) {
    if (skippable(el)) return;
    var s = el.__sb;
    if (!s) {
      s = el.__sb = { pending: 0, sticky: false, t0: 0, minTimer: null, capTimer: null };
      el.classList.add('sb');
      // Only add position:relative when the element has no positioning of its
      // own, so fixed/absolute buttons (floating call button, close buttons) keep theirs.
      var pos = global.getComputedStyle(el).position;
      if (!pos || pos === 'static') el.classList.add('sb-rel');
    }
    var fx = directChild(el, 'sb-fx');
    if (!fx) {
      el.appendChild(buildFx());
      if (el.classList.contains('is-loading')) buildRain(el);
    } else {
      // A page script may have copied innerHTML back; keep exactly one layer.
      var kids = el.children;
      var seen = false;
      for (var i = kids.length - 1; i >= 0; i--) {
        if (kids[i].classList && kids[i].classList.contains('sb-fx')) {
          if (seen) el.removeChild(kids[i]); else seen = true;
        }
      }
    }
  }

  /* ---------- loading state ---------- */

  function busy(el) {
    var s = el.__sb;
    return !!(s && (s.sticky || s.pending > 0));
  }

  function start(el) {
    var s = el.__sb;
    if (!s) return;
    s.t0 = Date.now();
    if (s.minTimer) { clearTimeout(s.minTimer); s.minTimer = null; }
    el.classList.add('is-loading');
    el.setAttribute('aria-busy', 'true');
    if (!hasDrops(el)) buildRain(el);
    announce(true);
  }

  function stop(el) {
    var s = el.__sb;
    if (s) {
      if (s.minTimer) { clearTimeout(s.minTimer); s.minTimer = null; }
      if (s.capTimer) { clearTimeout(s.capTimer); s.capTimer = null; }
      s.sticky = false;
      s.pending = 0;
    }
    el.classList.remove('is-loading');
    el.removeAttribute('aria-busy');
    clearRain(el);
    if (!doc.querySelector('.sb.is-loading')) announce(false);
  }

  // Called whenever something that kept the button busy has finished.
  function release(el) {
    var s = el.__sb;
    if (!s || busy(el)) return;
    var wait = Math.max(0, MIN_MS - (Date.now() - s.t0));
    if (s.minTimer) clearTimeout(s.minTimer);
    s.minTimer = setTimeout(function () {
      s.minTimer = null;
      if (!busy(el)) stop(el);
    }, wait);
  }

  function armCap(el, ms) {
    var s = el.__sb;
    if (!s) return;
    if (s.capTimer) clearTimeout(s.capTimer);
    s.capTimer = setTimeout(function () {
      s.capTimer = null;
      s.sticky = false;
      s.pending = 0;
      var form = el.form || (el.closest && el.closest('form'));
      if (form) form.removeAttribute('data-sb-busy');
      release(el);
    }, ms);
  }

  function holdSticky(el, ms) {
    var s = el.__sb;
    if (!s) return;
    s.sticky = true;
    armCap(el, ms);
  }

  // Start loading and keep it going until the returned function is called.
  function begin(el) {
    ensure(el);
    var s = el.__sb;
    if (!s) return function () {};
    start(el);
    s.pending++;
    armCap(el, PENDING_CAP);
    var ended = false;
    return function end() {
      if (ended) return;
      ended = true;
      s.pending = Math.max(0, s.pending - 1);
      release(el);
    };
  }

  function run(el, work) {
    var end = begin(el);
    var p;
    try {
      p = Promise.resolve(typeof work === 'function' ? work() : work);
    } catch (err) {
      end();
      return Promise.reject(err);
    }
    p.then(end, end);
    return p;
  }

  /* ---------- click handling ---------- */

  var ctx = null;   // the click that is currently being processed
  var ctxTimer = null;

  function nearestButton(target) {
    if (!target || !target.closest) return null;
    var el = target.closest(SELECTOR);
    if (!el || skippable(el)) return null;
    ensure(el);
    return el.__sb ? el : null;
  }

  function isDisabled(el) {
    return !!(el.disabled || el.getAttribute('aria-disabled') === 'true');
  }

  function isNavigation(a, e) {
    if (a.tagName !== 'A') return false;
    var href = a.getAttribute('href');
    if (!href) return false;
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return false;
    if (a.hasAttribute('download')) return false;
    var target = a.getAttribute('target');
    if (target && target !== '_self') return false;
    if (/^(#|javascript:|mailto:|tel:|sms:|whatsapp:)/i.test(href)) return false;
    return true;
  }

  doc.addEventListener('click', function (e) {
    var el = nearestButton(e.target);
    if (!el || isDisabled(el)) return;

    // Still processing the previous click: ignore this one (no double submit).
    if (busy(el)) {
      e.preventDefault();
      e.stopImmediatePropagation();
      return;
    }

    ctx = { el: el };
    if (ctxTimer) clearTimeout(ctxTimer);
    ctxTimer = setTimeout(function () { ctx = null; }, CTX_MS);

    var form = el.form || (el.closest && el.closest('form'));
    if (form) form.__sbLast = el;

    start(el);

    // Decide after every other handler had its say.
    setTimeout(function () {
      if (!e.defaultPrevented && isNavigation(el, e)) holdSticky(el, NAV_CAP);
      release(el);
    }, 0);
  }, true);

  /* ---------- form submits ---------- */

  // Capture: a form that is already waiting must not be sent again.
  doc.addEventListener('submit', function (e) {
    var form = e.target;
    if (form && form.getAttribute && form.getAttribute('data-sb-busy') === '1') {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }, true);

  doc.addEventListener('submit', function (e) {
    var form = e.target;
    setTimeout(function () {
      if (e.defaultPrevented || !form || !form.getAttribute) return;
      var btn = e.submitter || form.__sbLast || form.querySelector('button[type="submit"], button:not([type])');
      if (!btn) return;
      ensure(btn);
      if (!btn.__sb) return;
      var tgt = btn.getAttribute('formtarget') || form.getAttribute('target');
      if (tgt && tgt !== '_self') return;           // opens elsewhere: this page stays as it is
      start(btn);
      form.setAttribute('data-sb-busy', '1');
      holdSticky(btn, SUBMIT_CAP);
    }, 0);
  });

  /* ---------- requests started by a click ---------- */

  function track(onSettle) {
    var c = ctx;
    if (!c || !c.el || !c.el.__sb) return;
    var end = begin(c.el);
    onSettle(end);
  }

  if (typeof global.fetch === 'function') {
    var nativeFetch = global.fetch;
    global.fetch = function () {
      var p = nativeFetch.apply(this, arguments);
      try { track(function (end) { p.then(end, end); }); } catch (err) { /* never break fetch */ }
      return p;
    };
  }

  if (global.XMLHttpRequest && global.XMLHttpRequest.prototype) {
    var nativeSend = global.XMLHttpRequest.prototype.send;
    global.XMLHttpRequest.prototype.send = function () {
      var xhr = this;
      try { track(function (end) { xhr.addEventListener('loadend', end); }); } catch (err) { /* never break XHR */ }
      return nativeSend.apply(this, arguments);
    };
  }

  /* ---------- leaving / returning to the page ---------- */

  global.addEventListener('pageshow', function (e) {
    if (!e.persisted) return;
    var all = doc.querySelectorAll('.sb.is-loading');
    for (var i = 0; i < all.length; i++) stop(all[i]);
    var forms = doc.querySelectorAll('form[data-sb-busy]');
    for (var j = 0; j < forms.length; j++) forms[j].removeAttribute('data-sb-busy');
  });

  /* ---------- keep up with the page ---------- */

  function syncExternalClass(el) {
    var loading = el.classList.contains('is-loading');
    var drops = hasDrops(el);
    if (loading && !drops) buildRain(el);        // a page script added is-loading itself
    else if (!loading && drops) clearRain(el);   // ...or removed it
  }

  function scan(root) {
    if (root.matches && root.matches(SELECTOR)) ensure(root);
    var list = root.querySelectorAll ? root.querySelectorAll(SELECTOR) : [];
    for (var i = 0; i < list.length; i++) ensure(list[i]);
  }

  function observe() {
    if (!global.MutationObserver) return;
    new MutationObserver(function (records) {
      var todo = [];
      function add(el) { if (todo.indexOf(el) === -1) todo.push(el); }
      records.forEach(function (m) {
        var t = m.target;
        if (m.type === 'attributes') {
          if (t.__sb) syncExternalClass(t);
          return;
        }
        if (t.nodeType === 1 && t.closest && t.closest('.sb-fx')) return;
        var host = t.nodeType === 1 && t.closest ? t.closest(SELECTOR) : null;
        if (host) add(host);                       // its contents changed: keep the layer
        for (var i = 0; i < m.addedNodes.length; i++) {
          var n = m.addedNodes[i];
          if (n.nodeType !== 1 || (n.classList && n.classList.contains('sb-fx'))) continue;
          if (n.matches && n.matches(SELECTOR)) add(n);
          if (n.querySelectorAll) {
            var inner = n.querySelectorAll(SELECTOR);
            for (var k = 0; k < inner.length; k++) add(inner[k]);
          }
        }
      });
      todo.forEach(ensure);
    }).observe(doc.documentElement, {
      childList: true, subtree: true, attributes: true, attributeFilter: ['class']
    });
  }

  // Start right away (buttons already parsed are enhanced now, the rest are
  // caught by the observer as the page finishes loading) and sweep once more
  // when the document is ready.
  scan(doc);
  observe();
  if (doc.readyState === 'loading') {
    doc.addEventListener('DOMContentLoaded', function () { scan(doc); });
  }

  global.SignalButtons = { enhance: ensure, begin: begin, run: run };
})(window);
