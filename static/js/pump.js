(function () {
  var pendingOpen = false;
  var tickTimer = null;

  function dialog() {
    return document.getElementById('pump-dialog');
  }

  function sheet() {
    return document.getElementById('pump-sheet');
  }

  function pressed(picker, part) {
    return picker.querySelector(
      '[data-part="' + part + '"] button[aria-pressed="true"]'
    );
  }

  function localValue(picker) {
    var day = pressed(picker, 'day');
    var hour = pressed(picker, 'hour');
    var minute = pressed(picker, 'minute');
    var ampm = pressed(picker, 'ampm');
    if (!day || !hour || !minute || !ampm) return '';
    var h = Number(hour.getAttribute('data-value')) % 12;
    if (ampm.getAttribute('data-value') === 'PM') h += 12;
    return day.getAttribute('data-value') + 'T'
      + String(h).padStart(2, '0') + ':' + minute.getAttribute('data-value');
  }

  function writeStart(node) {
    var picker = node.querySelector('.wheel[data-picker="start"]');
    var input = node.querySelector('#pump-start-value');
    if (!picker || !input || picker.hidden) return;
    var value = localValue(picker);
    if (value) input.value = value;
  }

  function clock(seconds) {
    var whole = Math.max(0, Math.floor(seconds));
    return {
      hours: Math.floor(whole / 3600),
      minutes: Math.floor((whole % 3600) / 60),
      seconds: whole % 60,
    };
  }

  function sheetOffset(node) {
    var stamp = node.getAttribute('data-server-now') || '';
    if (node._liveStamp !== stamp) {
      node._liveStamp = stamp;
      var serverNow = Date.parse(stamp);
      node._liveOffset = Number.isNaN(serverNow) ? 0 : serverNow - Date.now();
    }
    return node._liveOffset || 0;
  }

  function tick() {
    var node = sheet();
    if (!node) return;
    var running = node.getAttribute('data-running') || '';
    var started = Date.parse(node.getAttribute('data-server-now') || '');
    var extra = 0;
    if (running && !Number.isNaN(started)) {
      extra = Math.max(0, Math.round((Date.now() + sheetOffset(node) - started) / 1000));
    }
    var left = Number(node.getAttribute('data-left') || 0);
    var right = Number(node.getAttribute('data-right') || 0);
    var total = Number(node.getAttribute('data-total') || 0);
    if (running === 'left') left += extra;
    if (running === 'right') right += extra;
    if (running === 'total') total += extra;
    var overridden = node.getAttribute('data-duration');
    var shown = !running && overridden !== null && overridden !== ''
      ? Number(overridden)
      : (left + right + total);
    if (Number.isNaN(shown) || shown < 0) shown = 0;
    var parts = clock(shown);
    var hours = node.querySelector('#pump-hours');
    var minutes = node.querySelector('#pump-minutes');
    var secondsEl = node.querySelector('#pump-seconds');
    var label = node.querySelector('#pump-total-time');
    if (hours) hours.textContent = String(parts.hours);
    if (minutes) minutes.textContent = String(parts.minutes);
    if (secondsEl) secondsEl.textContent = String(parts.seconds);
    if (label) {
      label.textContent = parts.hours + ' H ' + parts.minutes + ' M ' + parts.seconds + ' S';
    }
    sumAmounts(node);
  }

  function sumAmounts(node) {
    var output = node.querySelector('#pump-ml-total');
    if (!output) return;
    var mode = node.getAttribute('data-mode') || 'sides';
    var values = [];
    node.querySelectorAll('[data-pump-ml]').forEach(function (input) {
      if (input.closest('[hidden]')) return;
      var name = input.getAttribute('data-pump-ml');
      if (mode === 'total' && name !== 'total') return;
      if (mode !== 'total' && name === 'total') return;
      var text = (input.value || '').trim();
      if (text === '') return;
      var number = Number(text);
      if (!Number.isNaN(number)) values.push(number);
    });
    if (!values.length) {
      output.textContent = '—';
      return;
    }
    var sum = values.reduce(function (total, value) { return total + value; }, 0);
    output.textContent = String(Math.round(sum * 10) / 10) + ' mL';
  }

  function stopTick() {
    if (tickTimer) {
      window.clearInterval(tickTimer);
      tickTimer = null;
    }
  }

  function bindTick() {
    stopTick();
    tick();
    tickTimer = window.setInterval(tick, 250);
  }

  function fillKey(form) {
    var key = form.querySelector('input[name="idempotency_key"]');
    if (key && !key.value && window.crypto && crypto.randomUUID) {
      key.value = crypto.randomUUID();
    }
  }

  function load(url) {
    var host = dialog();
    if (!host || !window.htmx) return;
    pendingOpen = true;
    htmx.ajax('GET', url, {
      source: host,
      target: '#pump-sheet-host',
      swap: 'innerHTML',
    });
  }

  function setMode(node, mode) {
    if (mode === 'total') {
      var totalInput = node.querySelector('#pump-save input[name="total_ml"]');
      var leftInput = node.querySelector('#pump-save input[name="left_ml"]');
      var rightInput = node.querySelector('#pump-save input[name="right_ml"]');
      if (totalInput && !totalInput.value.trim()) {
        var leftText = leftInput ? leftInput.value.trim() : '';
        var rightText = rightInput ? rightInput.value.trim() : '';
        var leftVal = leftText !== '' ? Number(leftText) : null;
        var rightVal = rightText !== '' ? Number(rightText) : null;
        var hasLeft = leftVal !== null && Number.isFinite(leftVal) && leftVal >= 0;
        var hasRight = rightVal !== null && Number.isFinite(rightVal) && rightVal >= 0;
        if (hasLeft || hasRight) {
          var sum = (hasLeft ? leftVal : 0) + (hasRight ? rightVal : 0);
          totalInput.value = Number.isInteger(sum) ? String(sum) : String(Number(sum.toFixed(2)));
        }
      }
    }
    node.setAttribute('data-mode', mode);
    node.querySelectorAll('[data-pump-mode]').forEach(function (button) {
      button.setAttribute(
        'aria-pressed',
        button.getAttribute('data-pump-mode') === mode ? 'true' : 'false'
      );
    });
    node.querySelectorAll('[data-mode-panel], [data-amount-panel]').forEach(function (panel) {
      var name = panel.getAttribute('data-mode-panel')
        || panel.getAttribute('data-amount-panel');
      panel.hidden = name !== mode;
    });
    var input = node.querySelector('#pump-save input[name="mode"]');
    if (input) input.value = mode;
    var modeInput = node.querySelector('#pump-mode input[name="mode"]');
    if (modeInput) modeInput.value = mode;
    tick();
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (target && target.id === 'pump-dialog' && target.close) {
      stopTick();
      target.close();
      return;
    }
    var opener = target && target.closest && target.closest('[data-open-pump]');
    if (opener) {
      if (opener.tagName === 'A') event.preventDefault();
      var host = dialog();
      if (!host) return;
      var url = host.getAttribute('data-sheet-url');
      var pumpId = opener.getAttribute('data-pump-id');
      if (pumpId) url += '?event=' + encodeURIComponent(pumpId);
      load(url);
      return;
    }
    if (target && target.closest && target.closest('[data-close-pump]')) {
      stopTick();
      var openDialog = dialog();
      if (openDialog && openDialog.close) openDialog.close();
      return;
    }
    var node = sheet();
    if (!node || !node.contains(target)) return;
    if (node.getAttribute('data-editable') !== '1') return;
    var modeButton = target.closest('[data-pump-mode]');
    if (modeButton) {
      var next = modeButton.getAttribute('data-pump-mode');
      if (node.getAttribute('data-open') === '1') {
        var modeForm = node.querySelector('#pump-mode');
        var hidden = modeForm && modeForm.querySelector('input[name="mode"]');
        if (hidden) hidden.value = next;
        if (modeForm) fillKey(modeForm);
        if (modeForm && modeForm.requestSubmit) modeForm.requestSubmit();
        return;
      }
      setMode(node, next);
      return;
    }
    if (target.closest('[data-edit-duration]')) {
      var entry = node.querySelector('[data-duration-entry]');
      if (entry) {
        entry.hidden = false;
        [
          ['total_hours', '#pump-hours'],
          ['total_minutes', '#pump-minutes'],
          ['total_seconds', '#pump-seconds'],
        ].forEach(function (pair) {
          var input = entry.querySelector('input[name="' + pair[0] + '"]');
          var shown = node.querySelector(pair[1]);
          if (input && !input.value && shown) {
            input.value = (shown.textContent || '0').trim();
          }
        });
        var first = entry.querySelector('input');
        if (first) first.focus();
      }
      return;
    }
    var toggle = target.closest('[data-toggle-picker]');
    if (toggle) {
      var picker = node.querySelector('[data-picker="start"]');
      var action = node.querySelector('[data-row-action="start"]');
      var open = picker && picker.hidden;
      if (picker) picker.hidden = !open;
      if (action) action.hidden = !open;
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      writeStart(node);
      return;
    }
    var wheelButton = target.closest('.wheel-col button');
    if (!wheelButton) return;
    var column = wheelButton.parentElement;
    column.querySelectorAll('button').forEach(function (button) {
      button.setAttribute('aria-pressed', button === wheelButton ? 'true' : 'false');
    });
    writeStart(node);
  });

  document.addEventListener('input', function (event) {
    var node = sheet();
    if (!node || !node.contains(event.target)) return;
    if (event.target.matches && event.target.matches('[data-pump-ml]')) sumAmounts(node);
  });

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches) return;
    if (form.closest('#pump-sheet-host')) fillKey(form);
    if (!form.matches('[data-pump-form]')) return;
    var node = sheet();
    if (node) writeStart(node);
  }, true);

  document.addEventListener('close', function (event) {
    if (event.target && event.target.id === 'pump-dialog') stopTick();
  }, true);

  document.body.addEventListener('htmx:beforeSwap', function (event) {
    var target = event.detail && event.detail.target;
    var xhr = event.detail && event.detail.xhr;
    if (!target || target.id !== 'pump-sheet-host' || !xhr) return;
    if (xhr.status === 400 || xhr.status === 409 || xhr.status === 500) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail && event.detail.target;
    if (!target || target.id !== 'pump-sheet-host') return;
    bindTick();
    if (pendingOpen) {
      pendingOpen = false;
      var openDialog = dialog();
      if (openDialog && openDialog.showModal && !openDialog.open) openDialog.showModal();
    }
  });

  function closePump() {
    stopTick();
    var openDialog = dialog();
    if (openDialog && openDialog.close) openDialog.close();
  }

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') tick();
  });
  window.addEventListener('pageshow', tick);
  document.body.addEventListener('close-pump', closePump);
  document.body.addEventListener('htmx:afterRequest', function (event) {
    var xhr = event.detail && event.detail.xhr;
    var ok = Boolean(xhr && xhr.status >= 200 && xhr.status < 300);
    var target = event.detail && event.detail.target;
    if (!ok) {
      if (pendingOpen && ((target && target.id === 'pump-sheet-host')
          || (event.detail.elt && event.detail.elt.id === 'pump-dialog'))) {
        pendingOpen = false;
      }
      return;
    }
    var form = event.detail.elt;
    if (!form || !form.matches || !form.matches('[data-pump-form]')) return;
    closePump();
  });
})();
