// Small progressive enhancements. Inline scripts are blocked by the Content-Security-Policy.
document.addEventListener('click', function (e) {
  var el = e.target.closest('[data-confirm]');
  if (el && !window.confirm(el.getAttribute('data-confirm'))) { e.preventDefault(); }
});
document.addEventListener('change', function (e) {
  var el = e.target.closest('[data-autosubmit]');
  if (el && el.form) { el.form.submit(); }
});
