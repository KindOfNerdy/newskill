// Text to the clipboard, with a short confirmation on the button: ✓, or ✓ Copied! if the button has text.
// Fallback via execCommand for browsers without the Clipboard API (e.g. without HTTPS), prompt() as a last resort.
function copyText(btn, text) {
  const orig = btn.innerHTML;
  const label = btn.textContent.trim() ? ' ' + NK_TEXT.copied : '';
  const ok = () => { btn.innerHTML = '<i class="mdi mdi-check"></i>' + label; setTimeout(() => btn.innerHTML = orig, 2000); };
  if (navigator.clipboard) navigator.clipboard.writeText(text).then(ok).catch(() => _copyFallback(text, ok));
  else _copyFallback(text, ok);
}
function _copyFallback(text, ok) {
  const ta = document.createElement('textarea'); ta.value = text;
  ta.style.cssText = 'position:fixed;opacity:0'; document.body.appendChild(ta);
  ta.focus(); ta.select();
  try { document.execCommand('copy'); ok(); } catch { prompt(NK_TEXT.address, text); }
  document.body.removeChild(ta);
}
