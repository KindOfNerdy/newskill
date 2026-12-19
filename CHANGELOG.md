# Changelog

All notable changes to Newskill. Versions before 14.0 were developed in a private repository.

## [Unreleased]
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
