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
    document.body.addEventListener('click', function (event) {
      var ask = event.target.closest && event.target.closest('[data-ask-delete]');
      if (!ask) return;
      var box = ask.parentElement;
      var form = box && box.querySelector('[data-delete-form]');
      if (form) form.hidden = false;
      ask.hidden = true;
    });
  });
})();
