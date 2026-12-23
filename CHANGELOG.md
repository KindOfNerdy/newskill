# Changelog

All notable changes to Newskill. Versions before 14.0 were developed in a private repository.

## [Unreleased]
- Plus addresses: a feed can collect the mails to one address such as `name+golem@example.com` instead of a whole folder. Newskill suggests the address when you create the feed
- Mailboxes: choose the folder for plus addresses. One filter rule for everything with a plus in the recipient is enough
- Mailboxes: detect new plus addresses and suggest them under My feeds (off by default)
- Mailboxes: prefixes create feeds automatically, each with its own category and visibility, e.g. `name+tech-golem@example.com` in "Tech"
- Notifications: new event for automatically created feeds

## [14.2]
- Local accounts: Newskill now runs without an OIDC provider, with username and password. The first admin account needs a setup token from the container log
- OIDC and local accounts work side by side and can be switched on and off under Admin › Security; existing installations keep OIDC only until an admin changes it
- Admin › Users: invite users by link, set one-time passwords, edit name, email, groups and admin rights of local accounts
- Admin › Groups: create groups by hand
- `flask reset-password <username>` in the container helps locked-out admins
- Mailboxes: Newskill introduces itself to the mail server (IMAP `ID`), which providers such as 163.com require
- New variables `LOCAL_LOGIN` and `OIDC_LOGIN` fix a login method; secure cookies now follow `BASE_URL` unless `HTTPS` is set
- OIDC: the address in `OIDC_DISCOVERY_URL` must now match the provider's issuer. If you use an internal host name there, set `OIDC_ISSUER`
- OIDC: a cancelled or expired login shows a message instead of "Server error"
- Articles: text the newsletter hides (inbox preview, hidden duplicates) no longer shows up in feed readers; existing articles are cleaned up after the update

## [14.1]
- Mailboxes: changing the server, port or user name, or testing the connection against another server, now asks for the password again
- Connection test and folder list give up after 15 seconds instead of waiting for an unreachable server
- Worker log lines are labelled as worker output again
- Code split from one large `app.py` into the `newskill/` package, no change in behaviour

## [14.0]
- Interface in English and German: follows the browser language, every user can change it under Profile › Appearance, admins set the fallback under Admin › General
- Notifications are sent in the recipient's language
- Dates follow the interface language
- Mailboxes: clicking the name or card opens the mailbox
- Admin and profile: the overview and its group come first in the sidebar
- Docker images now come from GitHub: `ghcr.io/kindofnerdy/newskill`, for `linux/amd64` and `linux/arm64`
- The Docker image keeps the database in the data volume without setting `DATABASE_URL`
- The version in the footer links to this repository by default (`REPO_URL`)
- Licensed under AGPL-3.0
