document.querySelectorAll('[data-open]').forEach(button => {
  button.addEventListener('click', () => document.getElementById(button.dataset.open).showModal());
});
document.querySelectorAll('[data-close]').forEach(button => {
  button.addEventListener('click', () => button.closest('dialog').close());
});
document.querySelectorAll('[data-auto-open]').forEach(dialog => dialog.showModal());
document.querySelectorAll('[data-submit]').forEach(select => {
  select.addEventListener('change', () => select.form.requestSubmit());
});
const bulkMove = document.querySelector('#bulk-move');
if (bulkMove) {
  const rows = [...document.querySelectorAll('[form="bulk-move"]')];
  const selectPage = document.querySelector('[data-select-page]');
  const status = bulkMove.querySelector('[data-selection-count]');
  const stage = bulkMove.elements.target_stage;
  const move = bulkMove.querySelector('button');
  const syncSelection = () => {
    const count = rows.filter(row => row.checked).length;
    selectPage.checked = count === rows.length;
    selectPage.indeterminate = count > 0 && count < rows.length;
    status.textContent = `${count} selected`;
    move.disabled = count === 0 || !stage.value;
  };
  selectPage.hidden = false;
  status.hidden = false;
  selectPage.addEventListener('change', () => {
    rows.forEach(row => { row.checked = selectPage.checked; });
    syncSelection();
  });
  rows.forEach(row => row.addEventListener('change', syncSelection));
  stage.addEventListener('change', syncSelection);
  window.addEventListener('pageshow', syncSelection);
  syncSelection();
}
const drawer = document.querySelector('[data-drawer]');
if (drawer) {
  const close = drawer.querySelector('[aria-label="Close connection details"]');
  const header = close.closest('.drawer-top');
  drawer.focus();
  drawer.addEventListener('focusin', event => {
    const target = event.target;
    if (target === drawer || header.contains(target)) return;
    requestAnimationFrame(() => {
      if (document.activeElement !== target) return;
      const top = parseFloat(getComputedStyle(drawer).scrollPaddingTop);
      const overlap = drawer.getBoundingClientRect().top + top - target.getBoundingClientRect().top;
      if (overlap > 0) drawer.scrollTop -= Math.ceil(overlap);
    });
  });
  // Keep keyboard focus inside the modal detail panel.
  document.addEventListener('keydown', event => {
    if (document.querySelector('dialog[open]')) return;
    if (event.key === 'Escape') close.click();
    if (event.key !== 'Tab') return;
    const focusable = [...drawer.querySelectorAll('a, button, input, select, textarea')];
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && (document.activeElement === first || document.activeElement === drawer)) {
      last.focus(); event.preventDefault();
    } else if (!event.shiftKey && document.activeElement === last) {
      first.focus(); event.preventDefault();
    }
  });
  document.querySelector('.drawer-backdrop').addEventListener('click', () => close.click());
}
document.querySelectorAll('form').forEach(form => {
  form.addEventListener('submit', () => {
    // Prevent double clicks without removing the submitter's form data.
    form.querySelectorAll('button:not([type="button"])').forEach(button => {
      button.setAttribute('aria-busy', 'true');
    });
  });
});
const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
if (timeZone && !document.cookie.split('; ').includes(`relay_tz=${timeZone}`)) {
  // Follow-ups are due by the browser's calendar day, not the server's.
  const secure = location.protocol === 'https:' ? '; SameSite=None; Secure' : '; SameSite=Lax';
  document.cookie = `relay_tz=${timeZone}; path=/; max-age=31536000${secure}`;
  if (document.cookie.includes(`relay_tz=${timeZone}`) && !document.querySelector('.notice') && !sessionStorage.getItem('relay-tz-reload')) {
    sessionStorage.setItem('relay-tz-reload', '1');
    location.reload();
  }
}
document.querySelector('[data-autofocus]')?.focus();
document.querySelectorAll('.next-choices').forEach(choices => {
  const dateInput = choices.querySelector('.pick-date input[type="date"]');
  const dateChoice = choices.querySelector('[data-date-choice]');
  const sync = () => { dateInput.required = dateChoice.checked; };
  dateInput.addEventListener('input', () => { dateChoice.checked = true; sync(); });
  choices.addEventListener('change', sync);
  sync();
});
