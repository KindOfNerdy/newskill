# Newskill

[![GitHub stars](https://img.shields.io/github/stars/KindOfNerdy/newskill?style=social)](https://github.com/KindOfNerdy/newskill)

<picture>
  <source media="(prefers-color-scheme: light)" srcset="static/logo/newskill-wordmark-light.svg">
  <img src="static/logo/newskill-wordmark-dark.svg" alt="Newskill" width="360">
</picture>

Newsletter-to-RSS converter for self-hosters. Newskill reads newsletters from your IMAP mailbox and turns folders or plus addresses into RSS feeds you can subscribe to with any feed reader.

## Features

- **IMAP → RSS**: connects to any IMAP mailbox and serves each folder as an RSS feed
- **Plus addresses**: sign up with `name+golem@example.com` and get a feed for it, no folder per newsletter needed; new addresses are suggested, or become feeds by themselves with a prefix you choose
- **Multi-user**: every user manages their own mailboxes, feeds and RSS URLs
- **Local accounts or OIDC login**: username and password, single sign-on with any OIDC provider (tested with [Pocket ID](https://github.com/pocket-id/pocket-id)), or both side by side; new local users join by invitation link
- **Groups**: groups come from the OIDC `groups` claim or are created by an admin; feeds and mailboxes can be shared with a group, managers look after the group's feeds, each group has its own RSS and OPML URLs
- **English and German**: the interface follows the browser language, every user can change it in the profile
- **Web reader**: read newsletters in the app, with six themes, dark and light
- **Clean articles**: scripts, tracking pixels and the newsletter's own styles are removed; lazy-loaded images and relative links still work
- **Feed management**: pause, edit, preview, OPML export
- **Statistics**: articles per week on every feed card; a statistics page with a custom date range, feed comparison and a weekday × hour heatmap
- **Auto-pause**: feeds pause after a configurable number of failed fetches; one click turns them back on
- **Native feed detection**: if a newsletter announces its own RSS, Atom or JSON feed, the feed page suggests it; with your feed reader set in the profile you subscribe in one click
- **Reader-friendly**: RSS and OPML send an `ETag`, unchanged feeds answer `304`
- **Notifications** via [Apprise](https://github.com/caronc/apprise): every user picks the events they want
- **REST API** with a token per user and Swagger UI at `/api/docs`
- **Branding**: your own logo, site title and favicon
- **Fully self-hosted**: icons and fonts are served locally, no page load reaches a third party

## Installation

### 1. Create a directory and configuration

```bash
mkdir newskill && cd newskill
mkdir data
```

Create a `.env` file:

```env
BASE_URL=https://newskill.example.com
SECRET_KEY=                # generate: python -c "import secrets; print(secrets.token_hex(32))"
FERNET_KEY=                # generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
FETCH_INTERVAL=900         # default fetch interval in seconds (can be changed per mailbox)
TZ=Europe/Berlin
```

That is enough for local accounts. To log in via an OIDC provider, add:

```env
OIDC_CLIENT_ID=newskill
OIDC_CLIENT_SECRET=        # from your OIDC provider
OIDC_DISCOVERY_URL=https://auth.example.com/.well-known/openid-configuration
OIDC_ADMIN_GROUP=admin     # OIDC group that grants admin access
```

The callback URL to register with your OIDC provider is `<BASE_URL>/auth/callback`.

### 2. Create `docker-compose.yml`

```yaml
services:
  newskill:
    image: ghcr.io/kindofnerdy/newskill:latest
    container_name: newskill
    restart: unless-stopped
    ports:
      - "8236:8000"
    volumes:
      - ./data:/data
    env_file:
      - .env
```

Images are built for `linux/amd64` and `linux/arm64`.

> **Pre-releases:** replace `latest` with `beta` to get new features earlier. Beta builds can be unstable.

### 3. Start

```bash
docker compose up -d
```

The app listens on `http://localhost:8236`. Put a reverse proxy (Caddy, nginx, Traefik) in front of it and set `BASE_URL` to the public URL.

### 4. First login

**Local accounts:** open the app. On first start it asks for a setup token, which is in the container log:

```bash
docker logs newskill 2>&1 | grep "Setup token"
```

With it you create the admin account. Every restart replaces the token until there is an admin. Further users join by invitation: Admin › Users › Invite user.

**OIDC:** log in with your OIDC account. Members of `OIDC_ADMIN_GROUP` and addresses listed in `ADMIN_EMAILS` become admins. For OIDC accounts the role is checked again on every login and cannot be changed in the app.

Admins configure the instance under `/admin`. With OIDC set up, local accounts are off at first; both can be switched under Admin › Security. An OIDC account and a local account with the same email address stay two separate accounts.

On first start Newskill walks you through it: add a mailbox, create a feed from one of its folders, then add the feed to your reader. A filter rule at your mail provider that moves a newsletter into its own folder keeps things tidy. If your provider supports plus addresses, a single rule is enough: move everything with a plus in the recipient into one folder, and Newskill sorts it into feeds.

> Newskill marks imported mails as read in the mailbox.

### Forgotten password

An admin sets a one-time password under Admin › Users. If no admin can log in any more:

```bash
docker exec newskill flask reset-password <username>
```

It prints a one-time password that is valid for 24 hours and has to be replaced at the next login.

## Reverse proxy

The app needs the `X-Forwarded-Proto` header from your reverse proxy to build correct OIDC callback URLs. Example for **Caddy**:

```
newskill.example.com {
    reverse_proxy localhost:8236
}
```

## Branding

Upload a logo and favicon under Admin › General, or place the files in `/data/branding/`:

| File | Purpose |
|------|---------|
| `Logo.png` | Replaces symbol and name in the header |
| `favicon.png` | Browser tab icon |

## Configuration reference

| Variable | Default | Description |
|----------|---------|-------------|
| `BASE_URL` | — | Public URL of the app (required) |
| `SECRET_KEY` | — | Flask session secret (required) |
| `FERNET_KEY` | — | Key that encrypts IMAP passwords at rest (required) |
| `DATABASE_URL` | `sqlite:////data/newskill.db` | SQLAlchemy database URL (the default keeps the database in the data volume) |
| `OIDC_CLIENT_ID` | — | OIDC client ID. OIDC login needs this and `OIDC_DISCOVERY_URL`; without them Newskill runs with local accounts only |
| `OIDC_CLIENT_SECRET` | — | OIDC client secret (empty for a public client) |
| `OIDC_DISCOVERY_URL` | — | OIDC discovery endpoint |
| `OIDC_ISSUER` | — | Only needed if the provider names another issuer than the address in `OIDC_DISCOVERY_URL`, e.g. because you use an internal host name there: the `issuer` value from the discovery document |
| `LOCAL_LOGIN` | — | `1` or `0` switches local accounts on or off and locks the switch under Admin › Security |
| `OIDC_LOGIN` | — | The same for OIDC login |
| `OIDC_ADMIN_GROUP` | `admin` | OIDC group that grants admin access |
| `ADMIN_EMAILS` | — | Comma-separated addresses that are always admin, even without the OIDC group (protects against locking yourself out). Ignored if the provider reports `email_verified: false` |
| `OIDC_GROUP_PREFIX` | — | Only take OIDC groups with this prefix as Newskill groups (shown without the prefix). Empty = all groups from the `groups` claim |
| `OIDC_LOGOUT_URL` | — | Logout endpoint of the provider; if set, logging out redirects there |
| `DEFAULT_LANGUAGE` | `en` | Interface language (`en` or `de`) when neither profile nor browser decide; admins can change it under Admin › General |
| `FETCH_INTERVAL` | `900` | Default IMAP fetch interval in seconds |
| `ALLOWED_ORIGINS` | `BASE_URL` | Allowed CORS origins |
| `TZ` | `Europe/Berlin` | Time zone of the interface |
| `HTTPS` | from `BASE_URL` | Secure cookies: on unless `BASE_URL` starts with `http://`; `1` or `0` overrides it |
| `REPO_URL` | this repository | Link target of the version in the footer; set it empty for no link |
| `BRANDING_DIR` | `/data/branding` | Branding files inside the container |
| `UPLOADS_DIR` | `/data/uploads` | Uploaded feed images inside the container |

## Architecture

The container runs two processes via supervisord:

- **gunicorn** serves the Flask web app on port 8000
- **worker** checks every 60 seconds which mailbox folders are due and imports new mails as articles

Articles are stored as sanitized HTML in SQLite. IMAP passwords are encrypted with Fernet.

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

English is the source language. After changing texts run `python scripts/i18n.py update`, translate the new entries in `translations/de/LC_MESSAGES/messages.po`, then `python scripts/i18n.py check`.

## Inspiration

Newskill started from the idea behind [Kill the Newsletter!](https://github.com/leafac/kill-the-newsletter) by Leandro Facchinetti, which turns newsletters into Atom feeds through its own email addresses. Newskill takes a different route: it reads the mailbox you already have, over IMAP.

## Support

Enjoying the app? A ⭐ on GitHub helps others find it, or [buy me a coffee on Ko-fi](https://ko-fi.com/kindofnerdy) ☕

Found a bug? Open an [issue](https://github.com/KindOfNerdy/newskill/issues). Questions, ideas or want to show your setup? Head over to [Discussions](https://github.com/KindOfNerdy/newskill/discussions).

## License

[GNU Affero General Public License v3.0](LICENSE)
