(function () {
  document.addEventListener('htmx:beforeSwap', function (event) {
    var xhr = event.detail && event.detail.xhr;
    if (!xhr) return;
    if (xhr.getResponseHeader && xhr.getResponseHeader('X-Swap-Error') === '1') {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });
})();
