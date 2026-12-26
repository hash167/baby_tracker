(function () {
  var pendingOpen = false;
  var tickTimer = null;

  function hostDialog() {
    return document.getElementById('feed-dialog');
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
    var input = node.querySelector('#feed-start-value');
    if (!picker || !input || picker.hidden) return;
    var value = localValue(picker);
    if (value) input.value = value;
  }

  function clockParts(seconds) {
    var whole = Math.max(0, Math.floor(seconds));
    return {
      minutes: Math.floor(whole / 60),
      seconds: whole % 60,
    };
  }

  function paintPart(node, value) {
    if (!node || node === document.activeElement) return;
    if (node.tagName === 'INPUT') node.value = String(value);
    else node.textContent = String(value);
  }

  function paintClock(node, minutesName, secondsName, seconds) {
    var parts = clockParts(seconds);
    paintPart(node.querySelector('[data-minutes="' + minutesName + '"]'), parts.minutes);
    paintPart(node.querySelector('[data-seconds="' + secondsName + '"]'), parts.seconds);
  }

  function readSide(node, side) {
    var minutes = node.querySelector('[data-minutes="' + side + '"]');
    var seconds = node.querySelector('[data-seconds="' + side + '"]');
    var minuteValue = Number(minutes && (minutes.value !== undefined ? minutes.value : minutes.textContent));
    var secondValue = Number(seconds && (seconds.value !== undefined ? seconds.value : seconds.textContent));
    if (!Number.isFinite(minuteValue)) minuteValue = 0;
    if (!Number.isFinite(secondValue)) secondValue = 0;
    return Math.max(0, Math.floor(minuteValue) * 60 + Math.floor(secondValue));
  }

  function sideIsEditing(node, side) {
    var active = document.activeElement;
    if (!active || !node.contains(active)) return false;
    return active.getAttribute('data-minutes') === side || active.getAttribute('data-seconds') === side;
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

  function runningExtra(node) {
    var side = node.getAttribute('data-running-side') || '';
    var started = Date.parse(node.getAttribute('data-server-now') || '');
    if (!side || Number.isNaN(started)) return 0;
    return Math.max(0, Math.round((Date.now() + sheetOffset(node) - started) / 1000));
  }

  function paintTotal(node, left, right) {
    var total = clockParts(left + right);
    paintPart(node.querySelector('[data-total-minutes]'), total.minutes);
    paintPart(node.querySelector('[data-total-seconds]'), total.seconds);
  }

  function syncEditedClock(node) {
    var left = readSide(node, 'left');
    var right = readSide(node, 'right');
    var side = node.getAttribute('data-running-side') || '';
    var extra = runningExtra(node);
    node.setAttribute('data-left', String(side === 'left' ? Math.max(0, left - extra) : left));
    node.setAttribute('data-right', String(side === 'right' ? Math.max(0, right - extra) : right));
    paintTotal(node, left, right);
  }

  function tickBreast() {
    var node = document.getElementById('feed-breast');
    if (!node) return;
    if (node.getAttribute('data-clock-edited') === '1') {
      paintTotal(node, readSide(node, 'left'), readSide(node, 'right'));
      return;
    }
    var side = node.getAttribute('data-running-side') || '';
    var extra = runningExtra(node);
    var leftLive = Number(node.getAttribute('data-left') || 0) + (side === 'left' ? extra : 0);
    var rightLive = Number(node.getAttribute('data-right') || 0) + (side === 'right' ? extra : 0);
    var left = sideIsEditing(node, 'left') ? readSide(node, 'left') : leftLive;
    var right = sideIsEditing(node, 'right') ? readSide(node, 'right') : rightLive;
    if (!sideIsEditing(node, 'left')) paintClock(node, 'left', 'left', leftLive);
    if (!sideIsEditing(node, 'right')) paintClock(node, 'right', 'right', rightLive);
    paintTotal(node, left, right);
  }

  function stopTick() {
    if (tickTimer) {
      window.clearInterval(tickTimer);
      tickTimer = null;
    }
  }

  function bindTick() {
    stopTick();
    tickBreast();
    tickTimer = window.setInterval(tickBreast, 250);
  }

  function fillKey(form) {
    var key = form.querySelector('input[name="idempotency_key"]');
    if (key && !key.value && window.crypto && crypto.randomUUID) {
      key.value = crypto.randomUUID();
    }
  }

  function load(url) {
    var dialog = hostDialog();
    if (!dialog || !window.htmx) return;
    pendingOpen = true;
    htmx.ajax('GET', url, {
      source: dialog,
      target: '#feed-sheet-host',
      swap: 'innerHTML',
    });
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (target && target.id === 'feed-dialog' && target.close) {
      stopTick();
      target.close();
      return;
    }
    var opener = target && target.closest && target.closest('[data-open-feed]');
    if (opener) {
      if (opener.tagName === 'A') event.preventDefault();
      var dialog = hostDialog();
      if (!dialog) return;
      var sheetUrl = dialog.getAttribute('data-sheet-url');
      var kind = opener.getAttribute('data-feed-kind');
      var id = opener.getAttribute('data-event-id');
      var params = [];
      if (kind) params.push('kind=' + encodeURIComponent(kind));
      if (id) params.push('event=' + encodeURIComponent(id));
      if (params.length) sheetUrl += '?' + params.join('&');
      load(sheetUrl);
      return;
    }
    var choice = target && target.closest && target.closest('#feed-menu [data-feed-kind]');
    if (choice) {
      var menuDialog = hostDialog();
      if (!menuDialog) return;
      load(menuDialog.getAttribute('data-sheet-url') + '?kind='
        + encodeURIComponent(choice.getAttribute('data-feed-kind')));
      return;
    }
    if (target && target.closest && target.closest('[data-close-feed]')) {
      stopTick();
      var openDialog = hostDialog();
      if (openDialog && openDialog.close) openDialog.close();
      return;
    }
    var node = document.querySelector('#feed-sheet-host .feed-sheet');
    if (!node || !node.contains(target)) return;
    var toggle = target.closest('[data-toggle-picker]');
    if (toggle) {
      var name = toggle.getAttribute('data-toggle-picker');
      var picker = node.querySelector('[data-picker="' + name + '"]');
      var action = node.querySelector('[data-row-action="' + name + '"]');
      var open = picker && picker.hidden;
      if (picker) picker.hidden = !open;
      if (action) action.hidden = !open;
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open && picker) {
        picker.querySelectorAll('button[aria-pressed="true"]').forEach(function (button) {
          button.scrollIntoView({ block: 'center' });
        });
      }
      writeStart(node);
      return;
    }
    var wheelButton = target.closest('.wheel-col button');
    if (wheelButton) {
      var column = wheelButton.parentElement;
      column.querySelectorAll('button').forEach(function (button) {
        button.setAttribute('aria-pressed', button === wheelButton ? 'true' : 'false');
      });
      writeStart(node);
      return;
    }
    if (target.closest('[data-show-amount]')) {
      var amount = node.querySelector('[data-amount-entry]');
      if (amount) amount.hidden = false;
      return;
    }
    var yes = target.closest('[data-use-last]');
    if (!yes) return;
    var entry = node.querySelector('[data-amount-entry]');
    if (entry) entry.hidden = false;
    var volume = node.querySelector('input[name="volume"]');
    var unit = node.querySelector('select[name="unit"]');
    if (volume) volume.value = yes.getAttribute('data-use-last');
    if (unit) unit.value = 'ml';
  });

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches) return;
    if (form.matches('[data-feed-form]') || form.closest('#feed-sheet-host')) {
      fillKey(form);
    }
    if (!form.matches('[data-feed-form]')) return;
    var node = form.closest('.feed-sheet') || form;
    writeStart(node);
    if (form.id !== 'breast-save') return;
    var sheet = document.getElementById('feed-breast');
    if (!sheet) return;
    var runningSide = sheet.getAttribute('data-running-side') || '';
    if (runningSide || sheet.getAttribute('data-clock-edited') !== '1') {
      sheet.querySelectorAll('.clock-part').forEach(function (input) {
        input.disabled = true;
      });
    }
  }, true);

  document.addEventListener('focusin', function (event) {
    var field = event.target;
    if (!field || !field.classList || !field.classList.contains('clock-part')) return;
    if (field.select) field.select();
  });

  document.addEventListener('input', function (event) {
    var field = event.target;
    if (!field || !field.classList || !field.classList.contains('clock-part')) return;
    var node = document.getElementById('feed-breast');
    if (!node || !node.contains(field)) return;
    if (node.getAttribute('data-running-side')) return;
    node.setAttribute('data-clock-edited', '1');
    var flag = node.querySelector('[data-clock-edited]');
    if (flag) flag.value = '1';
    syncEditedClock(node);
  });

  document.addEventListener('close', function (event) {
    if (event.target && event.target.id === 'feed-dialog') {
      stopTick();
    }
  }, true);

  document.body.addEventListener('htmx:beforeSwap', function (event) {
    var target = event.detail && event.detail.target;
    var xhr = event.detail && event.detail.xhr;
    if (!target || target.id !== 'feed-sheet-host' || !xhr) return;
    if (xhr.status === 400 || xhr.status === 409 || xhr.status === 500) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail && event.detail.target;
    if (!target || target.id !== 'feed-sheet-host') return;
    bindTick();
    var config = event.detail.requestConfig || {};
    var verb = String(config.verb || '').toLowerCase();
    var xhr = event.detail.xhr;
    var ok = !xhr || (xhr.status >= 200 && xhr.status < 400);
    if (verb && verb !== 'get' && ok) {
      document.body.dispatchEvent(new CustomEvent('refresh-timeline'));
    }
    if (pendingOpen) {
      pendingOpen = false;
      var openDialog = hostDialog();
      if (openDialog && openDialog.showModal && !openDialog.open) openDialog.showModal();
    }
  });

  function closeFeed() {
    stopTick();
    var openDialog = hostDialog();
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

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') tickBreast();
  });
  window.addEventListener('pageshow', tickBreast);
  document.body.addEventListener('close-feed', closeFeed);
  function enableClockInputs() {
    var sheet = document.getElementById('feed-breast');
    if (!sheet) return;
    sheet.querySelectorAll('.clock-part').forEach(function (input) {
      input.disabled = false;
    });
  }

  document.body.addEventListener('htmx:sendError', function () {
    enableClockInputs();
    if (pendingOpen) pendingOpen = false;
  });

  document.body.addEventListener('refresh-timeline', refreshHistory);
  document.body.addEventListener('htmx:afterRequest', function (event) {
    enableClockInputs();
    var xhr = event.detail && event.detail.xhr;
    var ok = Boolean(xhr && xhr.status >= 200 && xhr.status < 300);
    var target = event.detail && event.detail.target;
    if (!ok) {
      if (pendingOpen && ((target && target.id === 'feed-sheet-host')
          || (event.detail.elt && event.detail.elt.id === 'feed-dialog'))) {
        pendingOpen = false;
      }
      return;
    }
    var form = event.detail.elt;
    if (!form || !form.matches || !form.matches('[data-feed-form]')) return;
    var trigger = xhr.getResponseHeader('HX-Trigger') || '';
    if (trigger.indexOf('close-feed') === -1) return;
    closeFeed();
    refreshHistory();
  });
})();
