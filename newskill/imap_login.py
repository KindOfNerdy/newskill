"""Signing in to a mailbox – for the worker and the folder list."""
import logging

from imapclient.exceptions import IMAPClientError

from newskill import config

log = logging.getLogger("app")


def sign_in(client, user, password):
    """Login, then introduce Newskill via the IMAP ID command (RFC 2971) if the server offers it.
    Some providers (e.g. 163.com, 126.com) only let clients open a folder after that."""
    client.login(user, password)
    try:
        if client.has_capability("ID"):
            client.id_({"name": "Newskill", "version": config.APP_VERSION})
    except IMAPClientError as e:      # only a courtesy: whether the mailbox works is decided by the next command
        log.info(f"IMAP ID not accepted: {e}")
