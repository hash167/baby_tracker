(function () {
  var pendingOpen = false;

  function dialog() {
    return document.getElementById('diaper-dialog');
  }

  function sheet() {
    return document.getElementById('diaper-sheet');
  }

  function load(url) {
    var host = dialog();
    if (!host || !window.htmx) return;
    pendingOpen = true;
    htmx.ajax('GET', url, {
      source: host,
      target: '#diaper-sheet-host',
      swap: 'innerHTML',
    });
  }

  function flag(node, name) {
    return node.querySelector('input[data-flag="' + name + '"]');
  }

  function pressed(node, name) {
    var input = flag(node, name);
    return input && input.value === '1';
  }

  function setFlag(node, name, on) {
    var input = flag(node, name);
    var button = node.querySelector('[data-diaper-flag="' + name + '"]');
    if (input) input.value = on ? '1' : '0';
    if (button) button.setAttribute('aria-pressed', on ? 'true' : 'false');
  }

  function syncTexture(node) {
    var block = node.querySelector('#texture-color');
    if (!block) return;
    var dirty = pressed(node, 'dirty');
    block.hidden = !dirty;
    if (dirty) block.open = true;
  }

  document.addEventListener('click', function (event) {
    var opener = event.target.closest && event.target.closest('[data-open-diaper]');
    if (opener) {
      if (opener.tagName === 'A') event.preventDefault();
      var host = dialog();
      if (!host) return;
      var url = host.getAttribute('data-sheet-url');
      var diaperId = opener.getAttribute('data-diaper-id');
      if (diaperId) url += '?event=' + encodeURIComponent(diaperId);
      load(url);
      return;
    }
    if (event.target.closest && event.target.closest('[data-close-diaper]')) {
      var openDialog = dialog();
      if (openDialog && openDialog.close) openDialog.close();
      return;
    }
    var button = event.target.closest && event.target.closest('[data-diaper-flag]');
    var node = sheet();
    if (!button || !node || !node.contains(button)) return;
    var name = button.getAttribute('data-diaper-flag');
    var next = !pressed(node, name);
    if (name === 'dry') {
      setFlag(node, 'dry', next);
      if (next) {
        setFlag(node, 'wet', false);
        setFlag(node, 'dirty', false);
      }
    } else {
      setFlag(node, name, next);
      if (next) setFlag(node, 'dry', false);
    }
    syncTexture(node);
  });

  var host = dialog();
  if (host) {
    host.addEventListener('click', function (event) {
      if (event.target === host && host.close) host.close();
    });
  }

  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail && event.detail.target;
    if (!target || target.id !== 'diaper-sheet-host') return;
    if (pendingOpen) {
      pendingOpen = false;
      var openDialog = dialog();
      if (openDialog && openDialog.showModal && !openDialog.open) openDialog.showModal();
    }
  });

  document.body.addEventListener('close-diaper', function () {
    var openDialog = dialog();
    if (openDialog && openDialog.close) openDialog.close();
  });
})();
