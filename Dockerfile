FROM python:3.12-slim

# git für die Arbeit an Repos, Node.js für die Laufzeit des Agent SDK, tzdata für NIGHTSHIFT_RUN_AT in Ortszeit
RUN apt-get update && apt-get install -y --no-install-recommends git nodejs ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Berlin \
    NIGHTSHIFT_COMPANIES_DIR=/data/companies \
    HOME=/home/nightshift \
    GIT_AUTHOR_NAME=Nightshift GIT_AUTHOR_EMAIL=nightshift@localhost \
    GIT_COMMITTER_NAME=Nightshift GIT_COMMITTER_EMAIL=nightshift@localhost

# Eigener Nutzer: das Agent SDK verweigert die Arbeit ohne Rückfragen (bypassPermissions) als root
RUN useradd --create-home --uid 1000 nightshift \
    && mkdir -p /data/companies /app/logs && chown -R nightshift:nightshift /data /app

WORKDIR /app
COPY --chown=nightshift:nightshift . .
# editierbar installiert: Prompts, Skills und Vorlage werden relativ zum Repo gefunden
RUN pip install --no-cache-dir -e . && chmod +x scripts/docker-start.sh

USER nightshift
# Projekte (Zustand, Gedächtnis, Journal, Kassenbuch): in Coolify als persistenten Speicher einhängen
VOLUME ["/data"]

CMD ["scripts/docker-start.sh"]
