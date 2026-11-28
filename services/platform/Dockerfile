# syntax=docker/dockerfile:1
# VisionFaaS platform image: REST API (+ built dashboard) and event gateway.
# Build from the repository root:  docker build -f services/platform/Dockerfile -t <tag> .
# The same image runs both services: the API by default, the gateway with
# `node src/main-gateway.js`.

FROM node:22-bookworm-slim AS dashboard
WORKDIR /src/services/dashboard
COPY services/dashboard/package.json services/dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY services/dashboard/ ./
COPY examples/ /src/examples/
RUN npm run build

FROM node:22-alpine
ENV NODE_ENV=production
WORKDIR /app
COPY services/platform/package.json services/platform/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY services/platform/src ./src
COPY --from=dashboard /src/services/dashboard/dist ./dashboard
ENV DASHBOARD_DIR=/app/dashboard PORT=8080
USER node
EXPOSE 8080
CMD ["node", "src/main-api.js"]
