(function () {
  document.addEventListener('htmx:beforeSwap', function (event) {
    var xhr = event.detail && event.detail.xhr;
    if (!xhr) return;
    if (xhr.getResponseHeader && xhr.getResponseHeader('X-Swap-Error') === '1') {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  function historyPartialTarget() {
    if (document.getElementById('nara-day-detail')) return '#nara-day-detail';
    if (document.getElementById('nara-week-grid')) return '#nara-week-grid';
    return document.getElementById('range-panel') ? '#range-panel' : '#timeline';
  }

  function syncHistoryPartialUrl() {
    var tab = document.getElementById('history-tab');
    var panel = document.querySelector('#range-panel [data-range]');
    if (!tab || !panel) return;
    var current = tab.getAttribute('data-partial-url') || '';
    var base = current.split('?')[0];
    if (!base) return;
    var next = base + '?range=' + encodeURIComponent(panel.getAttribute('data-range') || '24h');
    var filterQs = panel.getAttribute('data-filter-qs') || '';
    var kind = panel.getAttribute('data-kind') || '';
    if (filterQs) {
      next += '&' + filterQs;
    } else if (kind) {
      next += '&kind=' + encodeURIComponent(kind);
    }
    tab.setAttribute('data-partial-url', next);
    tab.setAttribute('data-kind', kind);
  }

  function refreshTimeline() {
    var tab = document.getElementById('history-tab');
    if (!tab || !window.htmx) return;
    var url = tab.getAttribute('data-partial-url');
    if (!url) return;
    var target = historyPartialTarget();
    if (!document.querySelector(target)) return;
    htmx.ajax('GET', url, { target: target, swap: 'innerHTML' });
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

  function paintBars() {
    document.querySelectorAll('[data-bar-pct]').forEach(function (node) {
      var pct = Number(node.getAttribute('data-bar-pct') || 0);
      if (Number.isNaN(pct)) pct = 0;
      if (pct < 0) pct = 0;
      if (pct > 100) pct = 100;
      node.style.width = pct + '%';
    });
  }

  function paintWeekBlocks() {
    document.querySelectorAll('[data-top-pct][data-height-pct]').forEach(function (node) {
      var top = Number(node.getAttribute('data-top-pct') || 0);
      var height = Number(node.getAttribute('data-height-pct') || 0);
      if (Number.isNaN(top)) top = 0;
      if (Number.isNaN(height)) height = 1.5;
      if (top < 0) top = 0;
      if (top > 99) top = 99;
      if (height < 1) height = 1;
      if (top + height > 100) height = Math.max(1, 100 - top);
      node.style.top = top + '%';
      node.style.height = height + '%';
    });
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
      var openFilters =
        event.target.closest && event.target.closest('[data-open-history-filters]');
      if (openFilters) {
        var filterDialog = document.getElementById('history-filters-dialog');
        if (filterDialog && filterDialog.showModal) filterDialog.showModal();
        return;
      }
      var closeFilters =
        event.target.closest && event.target.closest('[data-close-history-filters]');
      if (closeFilters) {
        var openFilterDialog = document.getElementById('history-filters-dialog');
        if (openFilterDialog && openFilterDialog.close) openFilterDialog.close();
        return;
      }
      if (event.target && event.target.id === 'history-filters-dialog') {
        if (event.target.close) event.target.close();
        return;
      }
      var open =
        event.target.closest &&
        event.target.closest('#open-summary, .open-summary');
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

    document.body.addEventListener('htmx:afterSwap', function () {
      syncHistoryPartialUrl();
      paintLiveTimers();
      paintBars();
      paintWeekBlocks();
    });
    window.addEventListener('pageshow', function () {
      paintLiveTimers();
      paintBars();
      paintWeekBlocks();
    });
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') paintLiveTimers();
    });
    window.setInterval(function () {
      if (document.visibilityState === 'visible') paintLiveTimers();
    }, 1000);
    paintLiveTimers();
    paintBars();
    paintWeekBlocks();
  });

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(function () {});
  }
})();
