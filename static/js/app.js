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

  document.addEventListener('DOMContentLoaded', function () {
    document.body.addEventListener('refresh-timeline', refreshTimeline);
  });
})();
