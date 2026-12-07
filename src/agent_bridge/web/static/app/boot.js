// Apply the saved appearance before first paint (no flash of the wrong
// scheme). Classic script on purpose: modules are deferred. The full logic
// lives in appearance.js; this only mirrors its storage read.
// Pre-engine copy for the classic screens (templates/base.html, the token
// gate). /app/ uses the bundle's boot.js at yom-themes/kit/boot.js, which also
// paints the cached resolved theme; P4 moves these pages onto it.
(function () {
  try {
    var root = document.documentElement;
    var raw = localStorage.getItem('yom-appearance');
    var saved = raw ? JSON.parse(raw) : {};
    var machine = root.dataset.machineId || localStorage.getItem('yom-last-machine') || location.host || '';
    if (machine) {
      try { localStorage.setItem('yom-last-machine', machine); } catch (e) {}
    }
    var a = Object.assign(
      { theme: 'classic', scheme: 'dark', font: 16, density: 'default' },
      saved.default || {},
      (saved.machines || {})[machine] || {}
    );
    root.dataset.uiTheme = a.theme || 'classic';
    root.dataset.theme = a.theme || 'classic';
    root.dataset.scheme = a.scheme || 'dark';
    root.dataset.density = a.density || 'default';
    root.style.fontSize = (a.font || 16) + 'px';
  } catch (e) { /* defaults from the markup */ }
})();
