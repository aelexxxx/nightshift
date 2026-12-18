# Node 22 aus dem offiziellen Bild: Laufzeit des Agent SDK und der Kimi Code CLI (braucht Node >= 22.19)
FROM node:22-bookworm-slim AS node

FROM python:3.12-slim

# git für die Arbeit an Repos, tzdata für NIGHTSHIFT_RUN_AT in Ortszeit; libatomic1 braucht das Node, das Playwright
# mitbringt, schon bevor `playwright install --with-deps` den Rest nachinstallieren kann (sonst Exit 127).
# ffmpeg/ffprobe und libass-Schriften gehören zum ressourcenschonenden F6-Videoschnitt.
RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates curl tzdata libatomic1 ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npm install -g --no-audit --no-fund @moonshot-ai/kimi-code \
    && pip install --no-cache-dir openpyxl

# Browser ohne Fenster für die Abnahme der Werkstatt (nightshift/abnahme.py, `werkstatt-pruefen`)
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN pip install --no-cache-dir "playwright>=1.48" \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* && chmod -R a+rX /ms-playwright

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Berlin \
    NIGHTSHIFT_COMPANIES_DIR=/data/companies \
    KIMI_CODE_HOME=/data/kimi-code \
    HOME=/home/nightshift \
    GIT_AUTHOR_NAME=Nightshift GIT_AUTHOR_EMAIL=nightshift@localhost \
    GIT_COMMITTER_NAME=Nightshift GIT_COMMITTER_EMAIL=nightshift@localhost

# Eigener Nutzer: das Agent SDK verweigert die Arbeit ohne Rückfragen (bypassPermissions) als root
RUN useradd --create-home --uid 1000 nightshift \
    && mkdir -p /data/companies /data/kimi-code /app/logs && chown -R nightshift:nightshift /data /app

WORKDIR /app
COPY --chown=nightshift:nightshift . .
# editierbar installiert: Prompts, Skills und Vorlage werden relativ zum Repo gefunden
RUN pip install --no-cache-dir -e . && chmod +x scripts/docker-start.sh

USER nightshift
# Projekte (Zustand, Gedächtnis, Journal, Kassenbuch): in Coolify als persistenten Speicher einhängen
VOLUME ["/data"]

CMD ["scripts/docker-start.sh"]
