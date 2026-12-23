(function () {
  var clockTimer = null;
  var reviseInFlight = false;
  var offset = 0;
  var pendingOpen = false;

  function sheet() {
    return document.getElementById('sleep-sheet');
  }

  function pressed(picker, part) {
    if (!picker) return null;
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
    var hh = String(h).padStart(2, '0');
    var mm = minute.getAttribute('data-value');
    return day.getAttribute('data-value') + 'T' + hh + ':' + mm;
  }

  function zonedParts(ms, zone) {
    var map = {};
    new Intl.DateTimeFormat('en-US', {
      timeZone: zone,
      hourCycle: 'h23',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    }).formatToParts(new Date(ms)).forEach(function (part) {
      if (part.type !== 'literal') map[part.type] = part.value;
    });
    return Date.UTC(
      Number(map.year),
      Number(map.month) - 1,
      Number(map.day),
      Number(map.hour) % 24,
      Number(map.minute),
      Number(map.second)
    );
  }

  function epochFromLocal(value, zone) {
    if (!value) return NaN;
    var date = value.slice(0, 10).split('-');
    var time = value.slice(11).split(':');
    var utc = Date.UTC(
      Number(date[0]),
      Number(date[1]) - 1,
      Number(date[2]),
      Number(time[0]),
      Number(time[1]),
      0
    );
    return utc - (zonedParts(utc, zone) - utc);
  }

  function phrase(picker) {
    var day = pressed(picker, 'day');
    var hour = pressed(picker, 'hour');
    var minute = pressed(picker, 'minute');
    var ampm = pressed(picker, 'ampm');
    if (!day || !hour || !minute || !ampm) return '';
    var clock = hour.textContent.trim() + ':' + minute.textContent.trim()
      + ' ' + ampm.textContent.trim();
    var dayText = day.textContent.trim();
    if (dayText === 'Today') return 'Today ' + clock;
    return dayText + ' · ' + clock;
  }

  function paint(node) {
    var clock = node.querySelector('#sleep-clock');
    if (!clock) return;
    var total = 0;
    var start = Date.parse(node.getAttribute('data-start') || '');
    var endRaw = node.getAttribute('data-end') || '';
    var chosen = node.getAttribute('data-end-chosen') === '1';
    var running = node.getAttribute('data-running') === '1';
    if (!Number.isNaN(start) && chosen && endRaw) {
      total = Math.round((Date.parse(endRaw) - start) / 1000);
    } else if (!Number.isNaN(start) && running && !chosen) {
      total = Math.round((Date.now() + offset - start) / 1000);
    }
    if (Number.isNaN(total) || total < 0) total = 0;
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var seconds = total % 60;
    clock.innerHTML = hours + ' <span class="unit">H</span>  '
      + minutes + ' <span class="unit">M</span>  '
      + seconds + ' <span class="unit">S</span>';
  }

  function writeFields(node) {
    var startPicker = node.querySelector('.wheel[data-picker="start"]');
    var endPicker = node.querySelector('.wheel[data-picker="end"]');
    var zone = node.getAttribute('data-zone');
    var running = node.getAttribute('data-running') === '1';
    var chosen = node.getAttribute('data-end-chosen') === '1';
    var startTouched = node.getAttribute('data-start-touched') === '1';
    var endTouched = node.getAttribute('data-end-touched') === '1';
    if (startTouched) {
      var startLocal = localValue(startPicker);
      var startInput = node.querySelector('#sleep-start-value');
      if (startInput) startInput.value = startLocal;
      if (running || chosen) {
        var startMs = epochFromLocal(startLocal, zone);
        if (!Number.isNaN(startMs)) {
          node.setAttribute('data-start', new Date(startMs).toISOString());
        }
      }
    }
    if (endTouched) {
      var endInput = node.querySelector('#sleep-end-value');
      if (chosen) {
        var endLocal = localValue(endPicker);
        if (endInput) endInput.value = endLocal;
        var endMs = epochFromLocal(endLocal, zone);
        if (!Number.isNaN(endMs)) {
          node.setAttribute('data-end', new Date(endMs).toISOString());
        }
      } else {
        if (endInput) endInput.value = '';
        node.setAttribute('data-end', '');
      }
    }
    var startLabel = node.querySelector('[data-start-label]');
    var endLabel = node.querySelector('[data-end-label]');
    var startOpen = node.querySelector('[data-row-action="start"]');
    var endOpen = node.querySelector('[data-row-action="end"]');
    if (startLabel) {
      startLabel.hidden = startOpen && !startOpen.hidden;
      if (!startLabel.hidden && startTouched) startLabel.textContent = phrase(startPicker);
    }
    if (endLabel) {
      endLabel.hidden = endOpen && !endOpen.hidden;
      if (!endLabel.hidden && endTouched) {
        endLabel.textContent = chosen ? phrase(endPicker) : 'Add';
      }
    }
    paint(node);
  }

  function refreshActivity() {
    var root = document.getElementById('activity');
    if (!root || !window.htmx || !root.getAttribute('data-partial-url')) return;
    var markerUrl = root.getAttribute('data-marker-url');
    if (markerUrl) {
      fetch(markerUrl, { credentials: 'same-origin' })
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (body) {
          if (body && body.marker && root) root.setAttribute('data-marker', body.marker);
        })
        .catch(function () {});
    }
    htmx.ajax('GET', root.getAttribute('data-partial-url'), {
      target: '#activity',
      swap: 'innerHTML',
    });
  }

  function refreshTimeline() {
    var root = document.getElementById('history-tab');
    var target = document.getElementById('timeline');
    if (!root || !target || !window.htmx || !root.getAttribute('data-partial-url')) return;
    var markerUrl = root.getAttribute('data-marker-url');
    if (markerUrl) {
      fetch(markerUrl, { credentials: 'same-origin' })
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (body) {
          if (body && body.marker && root) root.setAttribute('data-marker', body.marker);
        })
        .catch(function () {});
    }
    htmx.ajax('GET', root.getAttribute('data-partial-url'), {
      target: '#timeline',
      swap: 'innerHTML',
    });
  }

  function bindClock() {
    if (clockTimer) window.clearInterval(clockTimer);
    var node = sheet();
    if (!node) return;
    var parsedNow = Date.parse(node.getAttribute('data-server-now') || '');
    offset = Number.isNaN(parsedNow) ? 0 : parsedNow - Date.now();
    paint(node);
    clockTimer = window.setInterval(function () {
      var current = sheet();
      if (!current) return;
      if (current.getAttribute('data-running') === '1'
          && current.getAttribute('data-end-chosen') !== '1') {
        paint(current);
      }
    }, 250);
  }

  function csrf(node) {
    var input = node && node.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) return input.value;
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    if (match) return decodeURIComponent(match[1]);
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  function reviseRunningStart(node) {
    if (!window.htmx || reviseInFlight) return;
    if (node.getAttribute('data-editable') !== '1') return;
    if (node.getAttribute('data-running') !== '1') return;
    if (node.getAttribute('data-start-touched') !== '1') return;
    if (node.getAttribute('data-end-chosen') === '1') return;
    writeFields(node);
    var notes = node.querySelector('#sleep-notes');
    reviseInFlight = true;
    htmx.ajax('POST', node.getAttribute('data-act-url'), {
      target: '#sleep-sheet-host',
      swap: 'innerHTML',
      values: {
        csrfmiddlewaretoken: csrf(node),
        action: 'revise',
        occurred_at: node.querySelector('#sleep-start-value').value,
        ended_at: '',
        notes: notes ? notes.value : '',
        version: node.getAttribute('data-version') || '',
        event_id: node.getAttribute('data-event-id') || '',
        idempotency_key: window.crypto && crypto.randomUUID
          ? crypto.randomUUID()
          : String(Date.now()),
      },
    });
  }

  function syncSleepForm(form, node) {
    writeFields(node);
    var key = form.querySelector('input[name="idempotency_key"]');
    if (key && !key.value && window.crypto && crypto.randomUUID) {
      key.value = crypto.randomUUID();
    }
    var formType = form.getAttribute('data-sleep-form');
    if (formType === 'start' || formType === 'stop') {
      var dest = form.querySelector('input[name="occurred_at"]');
      var source = node.querySelector('#sleep-start-value');
      if (dest) {
        dest.value = node.getAttribute('data-start-touched') === '1' && source
          ? source.value
          : '';
      }
    }
  }

  function setPicker(node, name) {
    if (node.getAttribute('data-editable') !== '1') return;
    var panels = node.querySelectorAll('[data-picker]');
    var open = false;
    panels.forEach(function (panel) {
      if (panel.getAttribute('data-picker') === name && panel.hidden) open = true;
    });
    panels.forEach(function (panel) { panel.hidden = true; });
    node.querySelectorAll('[data-row-action]').forEach(function (action) {
      action.hidden = true;
    });
    node.querySelectorAll('[data-toggle-picker]').forEach(function (toggle) {
      toggle.setAttribute('aria-expanded', 'false');
    });
    if (open) {
      panels.forEach(function (panel) {
        if (panel.getAttribute('data-picker') === name) panel.hidden = false;
      });
      var action = node.querySelector('[data-row-action="' + name + '"]');
      if (action) action.hidden = false;
      var toggle = node.querySelector('[data-toggle-picker="' + name + '"]');
      if (toggle) toggle.setAttribute('aria-expanded', 'true');
      var wheel = node.querySelector('.wheel[data-picker="' + name + '"]');
      if (wheel) {
        wheel.querySelectorAll('button[aria-pressed="true"]').forEach(function (button) {
          button.scrollIntoView({ block: 'center' });
        });
      }
    }
    writeFields(node);
    if (name === 'start' && !open) reviseRunningStart(node);
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (target && target.id === 'sleep-dialog' && target.close) {
      target.close();
      return;
    }
    var opener = target && target.closest && target.closest('[data-open-sleep]');
    if (opener) {
      if (opener.tagName === 'A') event.preventDefault();
      var dialog = document.getElementById('sleep-dialog');
      if (!dialog || !window.htmx) return;
      pendingOpen = true;
      var url = dialog.getAttribute('data-sheet-url');
      var sleepId = opener.getAttribute('data-sleep-id');
      if (sleepId) url += '?event=' + encodeURIComponent(sleepId);
      htmx.ajax('GET', url, {
        source: dialog,
        target: '#sleep-sheet-host',
        swap: 'innerHTML',
      });
      return;
    }
    if (target && target.closest && target.closest('[data-close-sleep]')) {
      var openDialog = document.getElementById('sleep-dialog');
      if (openDialog && openDialog.close) openDialog.close();
      return;
    }
    var node = sheet();
    if (!node || !node.contains(target)) return;
    if (node.getAttribute('data-editable') !== '1') return;
    var toggle = target.closest('[data-toggle-picker]');
    if (toggle) {
      setPicker(node, toggle.getAttribute('data-toggle-picker'));
      return;
    }
    if (target.closest('[data-clear-end]')) {
      node.setAttribute('data-end-chosen', '0');
      node.setAttribute('data-end-touched', '1');
      writeFields(node);
      return;
    }
    var choice = target.closest('.wheel-col button');
    if (!choice) return;
    var column = choice.parentElement;
    column.querySelectorAll('button').forEach(function (button) {
      button.setAttribute('aria-pressed', button === choice ? 'true' : 'false');
    });
    var picker = choice.closest('[data-picker]');
    if (picker && picker.getAttribute('data-picker') === 'end') {
      node.setAttribute('data-end-chosen', '1');
      node.setAttribute('data-end-touched', '1');
    } else if (picker && picker.getAttribute('data-picker') === 'start') {
      node.setAttribute('data-start-touched', '1');
    }
    writeFields(node);
  });

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form.matches || !form.matches('[data-sleep-form]')) return;
    var node = sheet();
    if (!node) return;
    syncSleepForm(form, node);
  }, true);

  document.addEventListener('htmx:configRequest', function (event) {
    var form = event.detail && event.detail.elt;
    if (!form || !form.matches || !form.matches('[data-sleep-form]')) return;
    var node = sheet();
    if (!node) return;
    syncSleepForm(form, node);
    var params = event.detail.parameters;
    if (!params) return;
    var key = form.querySelector('input[name="idempotency_key"]');
    if (key) params.idempotency_key = key.value;
    var formType = form.getAttribute('data-sleep-form');
    if (formType === 'start' || formType === 'stop') {
      var dest = form.querySelector('input[name="occurred_at"]');
      params.occurred_at = dest ? dest.value : '';
    } else if (formType === 'save') {
      var startInput = node.querySelector('#sleep-start-value');
      var endInput = node.querySelector('#sleep-end-value');
      if (startInput) params.occurred_at = startInput.value;
      if (endInput) params.ended_at = endInput.value;
    }
  });

  document.addEventListener('close', function (event) {
    if (event.target && event.target.id === 'sleep-dialog') {
      reviseInFlight = false;
    }
  }, true);

  document.body.addEventListener('htmx:beforeSwap', function (event) {
    var target = event.detail && event.detail.target;
    var xhr = event.detail && event.detail.xhr;
    if (!target || target.id !== 'sleep-sheet-host' || !xhr) return;
    if (xhr.status === 400 || xhr.status === 409 || xhr.status === 500) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });

  document.body.addEventListener('htmx:afterSwap', function (event) {
    var target = event.detail && event.detail.target;
    if (!target || target.id !== 'sleep-sheet-host') return;
    bindClock();
    var config = event.detail.requestConfig || {};
    var verb = String(config.verb || '').toLowerCase();
    var xhr = event.detail.xhr;
    var ok = !xhr || (xhr.status >= 200 && xhr.status < 400);
    if (verb && verb !== 'get' && ok) refreshActivity();
    if (pendingOpen) {
      pendingOpen = false;
      var openDialog = document.getElementById('sleep-dialog');
      if (openDialog && openDialog.showModal && !openDialog.open) openDialog.showModal();
    }
  });

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState !== 'visible') return;
    var current = sheet();
    if (current) paint(current);
  });
  window.addEventListener('pageshow', function () {
    var current = sheet();
    if (current) paint(current);
  });

  document.body.addEventListener('close-sleep', function () {
    reviseInFlight = false;
    var openDialog = document.getElementById('sleep-dialog');
    if (openDialog && openDialog.close) openDialog.close();
  });

  document.body.addEventListener('refresh-timeline', function () {
    refreshTimeline();
  });

  document.body.addEventListener('htmx:afterRequest', function (event) {
    var config = event.detail && event.detail.requestConfig;
    var params = config && config.parameters;
    if (params && params.action === 'revise') {
      reviseInFlight = false;
    }
    var target = event.detail && event.detail.target;
    if (!event.detail.successful) {
      if (pendingOpen && ((target && target.id === 'sleep-sheet-host')
          || (event.detail.elt && event.detail.elt.id === 'sleep-dialog'))) {
        pendingOpen = false;
      }
      return;
    }
    var form = event.detail.elt;
    if (!form || !form.getAttribute || form.getAttribute('data-sleep-form') !== 'save') {
      return;
    }
    reviseInFlight = false;
    var openDialog = document.getElementById('sleep-dialog');
    if (openDialog && openDialog.close) openDialog.close();
  });
})();
