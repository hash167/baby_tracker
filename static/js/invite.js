(function () {
  var key = 'pending_invite_token';
  function readHash() {
    var hash = window.location.hash
      ? decodeURIComponent(window.location.hash.slice(1))
      : '';
    if (hash.indexOf('token=') === 0) hash = hash.slice(6);
    return hash;
  }
  function submitToken(sourceForm, token) {
    var form = document.createElement('form');
    form.method = 'post';
    form.action = sourceForm.action;
    var csrf = sourceForm.querySelector('[name=csrfmiddlewaretoken]');
    if (csrf) form.appendChild(csrf.cloneNode(true));
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'token';
    input.value = token;
    form.appendChild(input);
    document.body.appendChild(form);
    form.submit();
  }
  function applyInviteHash() {
    var hash = readHash();
    if (hash) sessionStorage.setItem(key, hash);
    var shown = document.querySelector('input[name="token"]');
    if (hash && shown && shown.value && shown.value !== hash && shown.form) {
      submitToken(shown.form, hash);
      return;
    }
    var field = document.getElementById('invite-token');
    if (!field) return;
    var token = hash || sessionStorage.getItem(key) || '';
    if (token) field.value = token;
    if (field.form && !field.form.dataset.inviteBound) {
      field.form.dataset.inviteBound = '1';
      field.form.addEventListener('submit', function () {
        sessionStorage.removeItem(key);
      });
    }
  }
  applyInviteHash();
  window.addEventListener('hashchange', applyInviteHash);
})();
