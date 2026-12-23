// IMAP folders of a mailbox for a <select>, used by the feed forms and the mailbox settings.

// Returns the folder names, throws an Error with the text to show.
async function fetchFolders(accountId) {
  let data;
  try {
    data = await (await fetch(`/accounts/${accountId}/folders`)).json();
  } catch (e) {
    throw new Error(NK_TEXT.connection_error);
  }
  if (data.error) throw new Error(NK_TEXT.error + ' ' + data.error);
  return data.folders;
}

// The folder keep is always offered and selected, even if the server does not list it – otherwise saving
// would silently switch to another one (for a feed this deletes the articles).
function fillFolders(select, folders, keep, placeholder) {
  select.innerHTML = '';
  if (placeholder) select.add(new Option(placeholder, ''));
  (keep && !folders.includes(keep) ? [keep, ...folders] : folders).forEach(f => select.add(new Option(f, f)));
  select.value = keep || '';
}
