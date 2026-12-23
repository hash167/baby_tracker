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
    if (dirty) {
      block.open = true;
    } else {
      var radios = block.querySelectorAll('input[type="radio"]');
      for (var i = 0; i < radios.length; i++) radios[i].checked = false;
    }
  }

  function fillKey(form) {
    var key = form.querySelector('input[name="idempotency_key"]');
    if (key && !key.value && window.crypto && crypto.randomUUID) {
      key.value = crypto.randomUUID();
    }
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (target && target.id === 'diaper-dialog' && target.close) {
      target.close();
      return;
    }
    var opener = target && target.closest && target.closest('[data-open-diaper]');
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
    if (target && target.closest && target.closest('[data-close-diaper]')) {
      var openDialog = dialog();
      if (openDialog && openDialog.close) openDialog.close();
      return;
    }
    var button = target && target.closest && target.closest('[data-diaper-flag]');
    var node = sheet();
    if (!button || !node || !node.contains(button)) return;
    if (node.getAttribute('data-editable') !== '1') return;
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

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches || !form.matches('[data-diaper-form]')) return;
    fillKey(form);
  }, true);

  document.body.addEventListener('htmx:beforeSwap', function (event) {
    var target = event.detail && event.detail.target;
    var xhr = event.detail && event.detail.xhr;
    if (!target || target.id !== 'diaper-sheet-host' || !xhr) return;
    if (xhr.status === 400 || xhr.status === 409 || xhr.status === 500) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail && event.detail.target;
    if (!target || target.id !== 'diaper-sheet-host') return;
    if (pendingOpen) {
      pendingOpen = false;
      var openDialog = dialog();
      if (openDialog && openDialog.showModal && !openDialog.open) openDialog.showModal();
    }
  });

  function closeDiaper() {
    var openDialog = dialog();
    if (openDialog && openDialog.close) openDialog.close();
  }

  function refreshHistory() {
    var tab = document.getElementById('history-tab');
    var timeline = document.getElementById('timeline');
    if (!tab || !timeline || !window.htmx) return;
    var url = tab.getAttribute('data-partial-url');
    if (!url) return;
    htmx.ajax('GET', url, { target: '#timeline', swap: 'innerHTML' });
  }

  document.body.addEventListener('close-diaper', closeDiaper);
  document.body.addEventListener('refresh-timeline', refreshHistory);
  document.body.addEventListener('htmx:afterRequest', function (event) {
    var xhr = event.detail && event.detail.xhr;
    var ok = Boolean(xhr && xhr.status >= 200 && xhr.status < 300);
    var target = event.detail && event.detail.target;
    if (!ok) {
      if (pendingOpen && ((target && target.id === 'diaper-sheet-host')
          || (event.detail.elt && event.detail.elt.id === 'diaper-dialog'))) {
        pendingOpen = false;
      }
      return;
    }
    var form = event.detail.elt;
    if (!form || !form.matches || !form.matches('[data-diaper-form]')) return;
    closeDiaper();
  });
})();
