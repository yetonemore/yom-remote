// Connection route: how this page reaches its bridge, read from the address it
// was loaded from. Header shows a short tag; the Machines modal says it in words.
var YomrConnRoute = (function () {
  var YOMG_HOSTS = ['gateway.example.com'];
  var ROUTES = {
    local: ['Local', 'This computer'],
    lan: ['LAN', 'Direct on the home network'],
    tailnet: ['Tailnet', 'Direct over Tailscale'],
    yomg: ['YOMG', 'Through YOMG (internet)'],
    direct: ['Direct', 'Direct to '],
  };
  function ipv4(host) {
    var m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
    return m ? [+m[1], +m[2], +m[3], +m[4]] : null;
  }
  function classify(host) {
    host = String(host || '').toLowerCase().replace(/^\[|\]$/g, '');
    if (YOMG_HOSTS.indexOf(host) !== -1) return 'yomg';
    if (host === 'localhost' || host === '::1') return 'local';
    if (/\.ts\.net$/.test(host)) return 'tailnet';
    if (/\.(local|lan|home\.arpa)$/.test(host)) return 'lan';
    var ip = ipv4(host);
    if (ip) {
      if (ip[0] === 127) return 'local';
      if (ip[0] === 100 && ip[1] >= 64 && ip[1] <= 127) return 'tailnet';
      if (ip[0] === 10 || (ip[0] === 172 && ip[1] >= 16 && ip[1] <= 31) ||
          (ip[0] === 192 && ip[1] === 168)) return 'lan';
    }
    return 'direct';
  }
  var route = classify(location.hostname);
  var offline = false;
  function paint() {
    var r = ROUTES[route];
    var tag = offline ? 'Offline' : r[0];
    var words = offline ? 'No connection right now — retrying'
      : r[1] + (route === 'direct' ? location.hostname : '');
    document.querySelectorAll('[data-conn-route]').forEach(function (el) {
      el.textContent = tag;
      el.className = 'conn-route conn-route-' + (offline ? 'offline' : route);
      el.title = 'Connection: ' + words;
      el.hidden = false;
    });
    var detail = document.getElementById('conn-route-detail');
    if (detail) {
      detail.textContent = 'Connection: ' + words;
      detail.hidden = false;
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', paint);
  else paint();
  return {
    route: function () { return route; },
    classify: classify,
    setOffline: function (value) {
      if (offline === !!value) return;
      offline = !!value;
      paint();
    },
  };
})();

// Request failures describe this connection, not whether the host is powered on.
(function () {
  var failures = 0;
  var pending = false;
  var timer = null;
  var generation = 0;
  var banner = document.getElementById('reconnect-banner');
  var text = document.getElementById('reconnect-text');
  if (!banner || !text) return;

  function show(message) {
    banner.hidden = false;
    text.textContent = message;
    YomrConnRoute.setOffline(true);
    if (typeof setMachineState === 'function') setMachineState('unavailable');
  }
  function recovered() {
    generation += 1;
    failures = 0;
    banner.hidden = true;
    YomrConnRoute.setOffline(false);
    if (timer !== null) { clearInterval(timer); timer = null; }
    if (typeof setMachineState === 'function') {
      setMachineState(document.getElementById('turn-poll') ? 'busy' : 'online');
    }
  }
  function probe() {
    if (pending || failures < 2) return;
    pending = true;
    var current = generation;
    var abort = new AbortController();
    var timeout = setTimeout(function () { abort.abort(); }, 3000);
    fetch('/health', {cache: 'no-store', signal: abort.signal})
      .then(function (response) {
        if (!response.ok) throw new Error('health unavailable');
        return response.json();
      }).then(function (health) {
        if (current !== generation) return;
        if (health.ok === true && health.db_ok !== false) {
          show('Connection interrupted — retrying…');
          // Reachable health does not prove the failed chat operation recovered.
          // Let normal polling recover without discarding the composer draft.
        } else {
          show('Bridge temporarily unavailable — retrying…');
        }
      }).catch(function () {
        if (current === generation) show('Bridge unreachable — reconnecting…');
      }).finally(function () { clearTimeout(timeout); pending = false; });
  }
  function failed() {
    failures += 1;
    if (failures < 2) return;
    show('Connection interrupted — retrying…');
    probe();
    if (timer === null) timer = setInterval(probe, 5000);
  }
  document.body.addEventListener('htmx:sendError', failed);
  document.body.addEventListener('htmx:timeout', failed);
  document.body.addEventListener('htmx:responseError', function (event) {
    if (event.detail && event.detail.xhr && event.detail.xhr.status >= 500) failed();
  });
  document.body.addEventListener('htmx:afterOnLoad', function (event) {
    var xhr = event.detail && event.detail.xhr;
    if (xhr && xhr.status >= 200 && xhr.status < 400) recovered();
  });
})();
