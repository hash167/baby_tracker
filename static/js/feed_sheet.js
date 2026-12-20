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
    var extra = runningExtra(node);
    var leftLive = Number(node.getAttribute('data-left') || 0) + (side === 'left' ? extra : 0);
    var rightLive = Number(node.getAttribute('data-right') || 0) + (side === 'right' ? extra : 0);
    var left = sideIsEditing(node, 'left') ? readSide(node, 'left') : leftLive;
    var right = sideIsEditing(node, 'right') ? readSide(node, 'right') : rightLive;
    if (!sideIsEditing(node, 'left')) paintClock(node, 'left', 'left', leftLive);
    if (!sideIsEditing(node, 'right')) paintClock(node, 'right', 'right', rightLive);
    paintTotal(node, left, right);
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
    htmx.ajax('GET', url, {
      source: dialog,
      target: '#feed-sheet-host',
      swap: 'innerHTML',
    });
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
    if (form.id !== 'breast-save') return;
    var sheet = document.getElementById('feed-breast');
    if (!sheet || sheet.getAttribute('data-clock-edited') === '1') return;
    sheet.querySelectorAll('.clock-part').forEach(function (input) {
      input.disabled = true;
    });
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
    node.setAttribute('data-clock-edited', '1');
    var flag = node.querySelector('[data-clock-edited]');
    if (flag) flag.value = '1';
    syncEditedClock(node);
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
