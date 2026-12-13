# Digest épinglé (index multi-architecture) : Dependabot (ecosystem docker) propose les mises à jour
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# === CORRECTION DES VULNÉRABILITÉS TRIVY ===
# La CI passe la date du jour : sans elle, le cache rejouait un vieil upgrade (OpenSSL 3.5.9 alors que la 3.5.10 corrigeait 2 CVE).
ARG APT_UPGRADE_DATE=local
# hadolint ignore=DL3005
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*
# ===========================================

# Définir le fuseau horaire pour les logs
ENV TZ=Europe/Paris

WORKDIR /app

# 1. Copier uniquement les requirements pour optimiser le cache Docker
COPY requirements.txt .

# 2. Installer les dépendances et préparer l'arborescence avec les bonnes permissions (UID/GID 1001)
RUN pip install --no-cache-dir --require-hashes -r requirements.txt && \
    mkdir -p data/server_scans data/alliance_scans data/player_details data/events_scans logs assets/emojis && \
    chown -R 1001:1001 /app

# 3. Copier le reste des scripts en attribuant directement la propriété à l'utilisateur 1001
COPY --chown=1001:1001 . .

# 4. Basculer sur l'utilisateur sécurisé (doit correspondre au docker-compose)
USER 1001

# 5. Lancer le bot Discord
CMD ["python3", "discord_bot.py"]