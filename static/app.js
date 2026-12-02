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
const drawer = document.querySelector('[data-drawer]');
if (drawer) {
  const close = drawer.querySelector('[aria-label="Close connection details"]');
  drawer.focus();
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
