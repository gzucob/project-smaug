FROM node:26.15.1-bookworm-slim

WORKDIR /opt/smaug/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci && npx playwright install --with-deps chromium

WORKDIR /opt/smaug/website
COPY website/package.json website/package-lock.json ./
RUN npm ci

WORKDIR /opt/smaug/scripts/quality
COPY scripts/quality/package.json scripts/quality/package-lock.json ./
RUN npm ci

ENV NEXT_TELEMETRY_DISABLED=1
