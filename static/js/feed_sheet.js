(function () {
  var pendingOpen = false;
  var tickTimer = null;

  function hostDialog() {
    return document.getElementById('feed-dialog');
  }

  function sheet() {
    return document.querySelector('#feed-sheet-host [data-feed-sheet], #feed-menu');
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

  function paintClock(node, minutesName, secondsName, seconds) {
    var parts = clockParts(seconds);
    var minutes = node.querySelector('[data-minutes="' + minutesName + '"]');
    var secs = node.querySelector('[data-seconds="' + secondsName + '"]');
    if (minutes) minutes.textContent = String(parts.minutes);
    if (secs) secs.textContent = String(parts.seconds);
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

  function tickBreast() {
    var node = document.getElementById('feed-breast');
    if (!node) return;
    var side = node.getAttribute('data-running-side') || '';
    var started = Date.parse(node.getAttribute('data-server-now') || '');
    var extra = 0;
    if (side && !Number.isNaN(started)) {
      extra = Math.max(0, Math.round((Date.now() + sheetOffset(node) - started) / 1000));
    }
    var left = Number(node.getAttribute('data-left') || 0) + (side === 'left' ? extra : 0);
    var right = Number(node.getAttribute('data-right') || 0) + (side === 'right' ? extra : 0);
    paintClock(node, 'left', 'left', left);
    paintClock(node, 'right', 'right', right);
    var totalMinutes = node.querySelector('[data-total-minutes]');
    var totalSeconds = node.querySelector('[data-total-seconds]');
    var total = clockParts(left + right);
    if (totalMinutes) totalMinutes.textContent = String(total.minutes);
    if (totalSeconds) totalSeconds.textContent = String(total.seconds);
  }

  function bindTick() {
    if (tickTimer) window.clearInterval(tickTimer);
    tickBreast();
    tickTimer = window.setInterval(tickBreast, 250);
  }

  function load(url) {
    var dialog = hostDialog();
    if (!dialog || !window.htmx) return;
    pendingOpen = true;
    htmx.ajax('GET', url, { target: '#feed-sheet-host', swap: 'innerHTML' });
  }

  document.addEventListener('click', function (event) {
    var opener = event.target.closest && event.target.closest('[data-open-feed]');
    if (opener) {
      if (opener.tagName === 'A') event.preventDefault();
      var dialog = hostDialog();
      if (!dialog) return;
      var kind = opener.getAttribute('data-feed-kind');
      var id = opener.getAttribute('data-event-id');
      if (kind) {
        var sheetUrl = dialog.getAttribute('data-sheet-url') + '?kind=' + encodeURIComponent(kind);
        if (id) sheetUrl += '&event=' + encodeURIComponent(id);
        load(sheetUrl);
      } else {
        load(dialog.getAttribute('data-menu-url'));
      }
      return;
    }
    var choice = event.target.closest && event.target.closest('#feed-menu [data-feed-kind]');
    if (choice) {
      var menuDialog = hostDialog();
      load(menuDialog.getAttribute('data-sheet-url') + '?kind='
        + encodeURIComponent(choice.getAttribute('data-feed-kind')));
      return;
    }
    if (event.target.closest && event.target.closest('[data-close-feed]')) {
      var openDialog = hostDialog();
      if (openDialog && openDialog.close) openDialog.close();
      return;
    }
    var node = document.querySelector('#feed-sheet-host .feed-sheet');
    if (!node || !node.contains(event.target)) return;
    var toggle = event.target.closest('[data-toggle-picker]');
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
    var wheelButton = event.target.closest('.wheel-col button');
    if (wheelButton) {
      var column = wheelButton.parentElement;
      column.querySelectorAll('button').forEach(function (button) {
        button.setAttribute('aria-pressed', button === wheelButton ? 'true' : 'false');
      });
      writeStart(node);
      return;
    }
    var pencil = event.target.closest('[data-edit-minutes]');
    if (pencil) {
      var field = node.querySelector(
        '[data-minute-input="' + pencil.getAttribute('data-edit-minutes') + '"]'
      );
      if (field) {
        field.hidden = false;
        field.focus();
      }
      return;
    }
    if (event.target.closest('[data-show-amount]')) {
      var amount = node.querySelector('[data-amount-entry]');
      if (amount) amount.hidden = false;
      return;
    }
    var yes = event.target.closest('[data-use-last]');
    if (yes) {
      var entry = node.querySelector('[data-amount-entry]');
      if (entry) entry.hidden = false;
      var volume = node.querySelector('input[name="volume"]');
      var unit = node.querySelector('select[name="unit"]');
      if (volume) volume.value = yes.getAttribute('data-use-last');
      if (unit) unit.value = 'ml';
    }
  });

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches || !form.matches('[data-feed-form]')) return;
    var node = form.closest('.feed-sheet') || form;
    writeStart(node);
  });

  var dialog = hostDialog();
  if (dialog) {
    dialog.addEventListener('click', function (event) {
      if (event.target === dialog && dialog.close) dialog.close();
    });
  }

  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail && event.detail.target;
    if (!target || target.id !== 'feed-sheet-host') return;
    bindTick();
    var config = event.detail.requestConfig || {};
    var verb = String(config.verb || '').toLowerCase();
    if (verb && verb !== 'get') {
      var root = document.getElementById('activity');
      if (root && window.htmx && root.getAttribute('data-partial-url')) {
        htmx.ajax('GET', root.getAttribute('data-partial-url'), {
          target: '#activity',
          swap: 'innerHTML',
        });
      }
    }
    if (pendingOpen) {
      pendingOpen = false;
      var openDialog = hostDialog();
      if (openDialog && openDialog.showModal && !openDialog.open) openDialog.showModal();
    }
  });

  function closeFeed() {
    var openDialog = hostDialog();
    if (openDialog && openDialog.close) openDialog.close();
  }

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') tickBreast();
  });
  window.addEventListener('pageshow', tickBreast);

  document.body.addEventListener('close-feed', closeFeed);

  document.body.addEventListener('htmx:afterRequest', function (event) {
    if (!event.detail.successful) return;
    var form = event.detail.elt;
    if (!form || !form.matches || !form.matches('[data-feed-form]')) return;
    closeFeed();
  });
})();
