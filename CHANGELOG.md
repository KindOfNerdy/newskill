# Changelog

All notable changes to Newskill. Versions before 14.0 were developed in a private repository.

## [Unreleased]
- Interface in English and German: follows the browser language, every user can change it under Profile › Appearance, admins set the fallback under Admin › General
- Notifications are sent in the recipient's language
- Dates follow the interface language
- Mailboxes: clicking the name or card opens the mailbox
- Admin and profile: the overview and its group come first in the sidebar
- Texts about groups name the login provider in general instead of Pocket ID
- Admin: the confirmations for "Delete user" and "Reset API token" work again
- Docker images now come from GitHub: `ghcr.io/kindofnerdy/newskill`, for `linux/amd64` and `linux/arm64`
- The Docker image keeps the database in the data volume without setting `DATABASE_URL`
- The version in the footer links to this repository by default (`REPO_URL`)
- Licensed under AGPL-3.0
