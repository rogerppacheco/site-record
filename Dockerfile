# Dockerfile para Django + Playwright (Chromium headless-shell) + Railway
FROM python:3.11-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Cache de layers: instala dependências Python + Chromium headless-shell antes de copiar o código
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps --only-shell chromium

# CACHEBUST invalida camadas seguintes (collectstatic) quando só JS/CSS mudam
# Bump quando static/ mudar e o cache do Railway mantiver camada velha
ARG CACHEBUST=20261016-menu-v6
COPY . /app/

# Arquivos estáticos (CSS/JS) — obrigatório para WhiteNoise em produção
ENV DJANGO_SETTINGS_MODULE=gestao_equipes.settings
ENV SECRET_KEY=build-collectstatic-only
ENV DEBUG=False
ENV EMAIL_HOST_USER=build@localhost
ENV EMAIL_HOST_PASSWORD=build
RUN python manage.py collectstatic --noinput --clear --skip-checks

# NÃO usar --max-requests: recycle de worker mata threads daemon (Playwright).
# Remove CRLF (Windows) para o shebang funcionar no Linux.
RUN sed -i 's/\r$//' /app/scripts/*.sh && chmod +x /app/scripts/start_web.sh /app/scripts/migrate_unpooled.sh

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/app/scripts/start_web.sh"]
