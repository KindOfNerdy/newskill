FROM python:3.15-slim
ARG APP_VERSION=dev
ENV APP_VERSION=$APP_VERSION \
    DATABASE_URL=sqlite:////data/newskill.db
LABEL org.opencontainers.image.version=$APP_VERSION \
      org.opencontainers.image.source=https://github.com/KindOfNerdy/newskill \
      org.opencontainers.image.description="Turns newsletters from an IMAP mailbox into RSS feeds" \
      org.opencontainers.image.licenses=AGPL-3.0-only
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends supervisor \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN pybabel compile -d translations
RUN mkdir -p /var/log/supervisor /data && chmod +x /app/docker-entrypoint.sh
EXPOSE 8000
CMD ["/app/docker-entrypoint.sh"]
