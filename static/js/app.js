(function () {
  document.addEventListener('htmx:beforeSwap', function (event) {
    var xhr = event.detail && event.detail.xhr;
    if (!xhr) return;
    if (xhr.getResponseHeader && xhr.getResponseHeader('X-Swap-Error') === '1') {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  function refreshTimeline() {
    var tab = document.getElementById('history-tab');
    var timeline = document.getElementById('timeline');
    if (!tab || !timeline || !window.htmx) return;
    var url = tab.getAttribute('data-partial-url');
    if (!url) return;
    htmx.ajax('GET', url, { target: '#timeline', swap: 'innerHTML' });
  }

  function formatDuration(seconds) {
    var total = Math.max(0, Math.round(seconds));
    var secs = total % 60;
    var minutes = Math.floor(total / 60);
    var hours = Math.floor(minutes / 60);
    minutes = minutes % 60;
    if (hours) return hours + 'h ' + minutes + 'm';
    if (secs) return minutes + 'm ' + secs + 's';
    return minutes + 'm';
  }

  function paintLiveTimers() {
    document.querySelectorAll('[data-live-timer]').forEach(function (node) {
      var stamp = node.getAttribute('data-server-now') || '';
      var serverNow = Date.parse(stamp);
      var started = Date.parse(node.getAttribute('data-started-at') || '');
      var base = Number(node.getAttribute('data-base-seconds') || 0);
      if (Number.isNaN(base)) base = 0;
      if (node._liveStamp !== stamp) {
        node._liveStamp = stamp;
        node._liveOffset = Number.isNaN(serverNow) ? 0 : serverNow - Date.now();
      }
      var extra = 0;
      if (node.getAttribute('data-running') === '1' && !Number.isNaN(started)) {
        extra = Math.round((Date.now() + node._liveOffset - started) / 1000);
        if (extra < 0) extra = 0;
      }
      node.textContent = formatDuration(base + extra);
    });
  }

  function refreshActivity() {
    var root = document.getElementById('activity');
    if (!root || !window.htmx || !root.getAttribute('data-partial-url')) return;
    htmx.ajax('GET', root.getAttribute('data-partial-url'), {
      source: root,
      target: '#activity',
      swap: 'innerHTML',
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    document.body.addEventListener('refresh-timeline', refreshTimeline);
    document.body.addEventListener('refresh-timeline', refreshActivity);
    document.body.addEventListener('click', function (event) {
      var ask = event.target.closest && event.target.closest('[data-ask-delete]');
      if (ask) {
        var box = ask.parentElement;
        var form = box && box.querySelector('[data-delete-form]');
        if (form) form.hidden = false;
        ask.hidden = true;
        return;
      }
      var open = event.target.closest && event.target.closest('#open-summary');
      if (open) {
        var dialog = document.getElementById('summary-sheet');
        if (dialog && dialog.showModal) dialog.showModal();
      }
      var close = event.target.closest && event.target.closest('[data-close-sheet]');
      if (close) {
        var sheet = document.getElementById('summary-sheet');
        if (sheet && sheet.close) sheet.close();
      }
    });

    var summarySheet = document.getElementById('summary-sheet');
    if (summarySheet) {
      summarySheet.addEventListener('click', function (event) {
        if (event.target === summarySheet && summarySheet.close) summarySheet.close();
      });
    }

    document.body.addEventListener('htmx:afterSwap', paintLiveTimers);
    window.addEventListener('pageshow', paintLiveTimers);
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') paintLiveTimers();
    });
    window.setInterval(function () {
      if (document.visibilityState === 'visible') paintLiveTimers();
    }, 1000);
    paintLiveTimers();
  });
})();
