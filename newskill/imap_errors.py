"""Understandable texts for typical IMAP errors – for the folder list, feed status and notifications.
Unknown errors keep their wording so that nothing gets lost."""
import imaplib
import socket
import ssl

from imapclient.exceptions import LoginError

from flask_babel import lazy_gettext as _l

LOGIN    = _l("Login failed – check user name and password. Many providers require an app password for this.")
FOLDER   = _l("Folder not found – was it renamed or deleted?")
CERT     = _l("The server's certificate is invalid.")
NO_TLS   = _l("No encrypted connection possible – Newskill needs IMAPS (usually port 993).")
HOST     = _l("Server not found – check the address.")
REFUSED  = _l("The server refuses the connection – check the port (IMAPS usually 993).")
TIMEOUT  = _l("The server does not answer – check address and port.")

# What the worker stores in Feed.last_error for a known cause. The text is looked up when it is shown,
# so every reader gets it in their own language.
CODES = {"@imap/login": LOGIN, "@imap/folder": FOLDER, "@imap/cert": CERT, "@imap/no-tls": NO_TLS,
         "@imap/host": HOST, "@imap/refused": REFUSED, "@imap/timeout": TIMEOUT}

# Order matters: subclasses before their base classes (SSLCertVerificationError before SSLError)
_BY_TYPE = [
    (LoginError, LOGIN),
    (ssl.SSLCertVerificationError, CERT),
    (ssl.SSLError, NO_TLS),
    (socket.gaierror, HOST),
    (ConnectionRefusedError, REFUSED),
    (TimeoutError, TIMEOUT),          # socket.timeout has been an alias since Python 3.10
]

# For errors that only arrive as text (the server's IMAP responses, re-wrapped errors)
_BY_MESSAGE = [
    (("authenticationfailed", "invalid credentials", "login failed", "authentication failed",
      "incorrect username or password"), LOGIN),
    (("nonexistent", "does not exist", "doesn't exist", "unknown mailbox", "no such mailbox",
      "mailbox not found"), FOLDER),
    (("certificate_verify_failed", "certificate verify failed"), CERT),
    (("wrong_version_number", "[ssl", "eof occurred in violation of protocol"), NO_TLS),
    (("name or service not known", "nodename nor servname", "[errno 8]", "[errno -2]", "[errno -3]",
      "getaddrinfo failed"), HOST),
    (("connection refused", "[errno 111]", "[errno 61]"), REFUSED),
    (("timed out",), TIMEOUT),
]

# Sentences that versions before v14.0 stored in Feed.last_error (German only); the update turns them into codes.
FORMER_GERMAN_TEXTS = {
    "@imap/login":   "Anmeldung fehlgeschlagen – Benutzer und Passwort prüfen. Viele Anbieter brauchen dafür ein App-Passwort.",
    "@imap/folder":  "Ordner nicht gefunden – wurde er umbenannt oder gelöscht?",
    "@imap/cert":    "Das Zertifikat des Servers ist ungültig.",
    "@imap/no-tls":  "Keine verschlüsselte Verbindung möglich – Newskill braucht IMAPS (meist Port 993).",
    "@imap/host":    "Server nicht gefunden – Adresse prüfen.",
    "@imap/refused": "Der Server lehnt die Verbindung ab – Port prüfen (IMAPS meist 993).",
    "@imap/timeout": "Der Server antwortet nicht – Adresse und Port prüfen.",
}


def _known(exc):
    """The message constant for a known cause, else None."""
    for cls, message in _BY_TYPE:
        if isinstance(exc, cls):
            return message
    # Text search only for IMAP and network errors, otherwise e.g. a DB error "does not exist" would become a
    # folder error (IMAPClientError inherits from imaplib.IMAP4.error)
    if isinstance(exc, (imaplib.IMAP4.error, OSError)):
        low = str(exc).lower()
        for needles, message in _BY_MESSAGE:
            if any(n in low for n in needles):
                return message
    return None


def friendly(exc, fallback=None):
    """Text for an IMAP error: known causes in plain language, otherwise `fallback` or the original message."""
    message = _known(exc)
    return str(message) if message is not None else (fallback or str(exc))


def stored(exc):
    """What to keep in Feed.last_error: the code of a known cause, else the original message."""
    message = _known(exc)
    return next(code for code, m in CODES.items() if m is message) if message is not None else str(exc)


def text(value):
    """Display text for a stored Feed.last_error (see stored()); None stays None."""
    if value is None:
        return None
    return str(CODES[value]) if value in CODES else value
