// ABOUTME: Select mode for bulk retract on Search (#117) and Recent (#124): ticks, sticky bar, modal.
// ABOUTME: Selected ids live in a Set that survives Show more and clears on a new query or a retract.
(function () {
  'use strict';

  var RETRACT_PATH = '/experiences/retract';
  var selected = new Set();

  // The page's one [data-select-scope] container: #results on Search, #feed on Recent.
  function results() { return document.querySelector('[data-select-scope]'); }

  function boxes() {
    var r = results();
    return r ? r.querySelectorAll('input[data-select-id]') : [];
  }

  function render() {
    var r = results();
    if (!r) return;
    var on = r.classList.contains('is-selecting');
    var toggle = r.querySelector('[data-testid="select-toggle"]');
    if (toggle) toggle.setAttribute('aria-pressed', on ? 'true' : 'false');
    var bar = r.querySelector('[data-testid="retract-bar"]');
    if (!bar) return;
    var n = selected.size;
    bar.setAttribute('data-selected-count', String(n));
    bar.querySelectorAll('[data-selected-count-text]').forEach(function (el) {
      el.textContent = String(n);
    });
    var open = bar.querySelector('[data-testid="retract-open"]');
    if (open) open.disabled = n === 0;
  }

  function enterSelect() {
    var r = results();
    if (r) r.classList.add('is-selecting');
    render();
  }

  function exitSelect() {
    selected.clear();
    boxes().forEach(function (b) { b.checked = false; });
    var r = results();
    if (r) r.classList.remove('is-selecting');
    render();
  }

  // After Show more re-renders #results: re-tick from the Set and drop any id
  // whose row is no longer on the page, so the bar never counts a hidden row.
  function resyncAfterShowMore() {
    var present = new Set();
    boxes().forEach(function (b) {
      var id = b.getAttribute('data-select-id');
      present.add(id);
      b.checked = selected.has(id);
    });
    selected.forEach(function (id) { if (!present.has(id)) selected.delete(id); });
    render();
  }

  function clearModal() {
    var host = document.getElementById('modal-host');
    if (host) host.innerHTML = '';
  }

  function showError(message) {
    var status = document.getElementById('retract-status');
    if (!status) return;
    var note = document.createElement('div');
    note.className = 'notification is-danger';
    note.setAttribute('data-testid', 'retract-error');
    note.setAttribute('role', 'alert');
    note.textContent = message;
    status.innerHTML = '';
    status.appendChild(note);
  }

  function openModal() {
    if (selected.size === 0) return;
    var params = new URLSearchParams();
    selected.forEach(function (id) { params.append('id', id); });
    htmx.ajax('GET', RETRACT_PATH + '?' + params.toString(),
      { target: '#modal-host', swap: 'innerHTML' });
  }

  document.addEventListener('click', function (e) {
    var el = e.target.closest && e.target.closest(
      '[data-testid="select-toggle"], [data-testid="select-cancel"], [data-testid="retract-open"]');
    if (!el) return;
    var which = el.getAttribute('data-testid');
    if (which === 'select-toggle') {
      var r = results();
      if (r && r.classList.contains('is-selecting')) exitSelect(); else enterSelect();
    } else if (which === 'select-cancel') {
      exitSelect();
    } else {
      openModal();
    }
  });

  document.addEventListener('change', function (e) {
    var box = e.target;
    if (!box.matches || !box.matches('input[data-select-id]')) return;
    var id = box.getAttribute('data-select-id');
    if (box.checked) selected.add(id); else selected.delete(id);
    render();
  });

  document.body.addEventListener('htmx:afterSwap', function (e) {
    var target = e.detail.target;
    // Only a swap of the whole scope (Search's new query or Show more) resyncs;
    // Recent's Load-more swaps an inner element and its fresh rows start unticked.
    if (!target || target !== results() || e.target !== target) return;
    var source = e.detail.requestConfig && e.detail.requestConfig.elt;
    if (source && source.matches && source.matches('[data-testid="show-more"]')) {
      resyncAfterShowMore();
    } else {
      // A new query: the old selection must never carry over to other rows.
      exitSelect();
      var status = document.getElementById('retract-status');
      if (status) status.innerHTML = '';
    }
  });

  document.body.addEventListener('htmx:historyRestore', exitSelect);

  document.body.addEventListener('brain:retracted', function (e) {
    var ids = (e.detail && e.detail.ids) || [];
    var r = results();
    var removed = 0;
    if (r) {
      ids.forEach(function (id) {
        r.querySelectorAll('[data-result-id="' + CSS.escape(id) + '"]').forEach(function (row) {
          var section = row.closest('section');
          row.remove();
          removed += 1;
          // Recent's Timeline: drop a day header whose rows are all gone, except
          // the last one, which the next Load-more may continue (cont) into.
          var sections = r.querySelectorAll('section');
          var last = sections[sections.length - 1];
          if (section && section !== last && r.contains(section) &&
              !section.querySelector('[data-result-id]')) {
            section.remove();
          }
        });
      });
      var count = r.querySelector('[data-results-count]');
      if (count) {
        var n = Math.max(0, (parseInt(count.textContent, 10) || 0) - removed);
        count.textContent = String(n);
        var noun = r.querySelector('[data-results-noun]');
        if (noun) noun.textContent = n === 1 ? 'result' : 'results';
      }
    }
    clearModal();
    exitSelect();
  });

  function onRetractFailure(e) {
    var path = (e.detail.pathInfo && e.detail.pathInfo.requestPath) || '';
    if (path.indexOf(RETRACT_PATH) !== 0) return;
    clearModal();
    var xhr = e.detail.xhr;
    if (e.type === 'htmx:sendError' || !xhr || !xhr.status) {
      showError('Could not reach the server. Reload to see what changed.');
    } else {
      showError('Nothing was retracted. ' + (xhr.responseText || ('Error ' + xhr.status + '.')));
    }
  }

  document.body.addEventListener('htmx:responseError', onRetractFailure);
  document.body.addEventListener('htmx:sendError', onRetractFailure);
})();
