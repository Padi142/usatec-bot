# Two images: `agent`, the /ask agent (see src/server.ts), and `browser`, the Chromium it uses (see
# src/browser/server.ts). They're separate so that Chromium never runs next to the agent's keys.
FROM node:22-slim AS build
WORKDIR /app
RUN corepack enable
COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY tsconfig.json tsconfig.build.json ./
COPY src ./src
RUN pnpm build && pnpm install --frozen-lockfile --prod

FROM node:22-slim AS browser
WORKDIR /app
ENV NODE_ENV=production PLAYWRIGHT_BROWSERS_PATH=/opt/browser
# Installed by playwright-core itself, because their versions have to match. It comes before the app, so
# that a normal deployment doesn't download it again.
COPY --from=build /app/node_modules/playwright-core /tmp/playwright-core
RUN apt-get update \
  && apt-get install -y --no-install-recommends tini \
  && node /tmp/playwright-core/cli.js install --with-deps --only-shell chromium \
  && rm -rf /tmp/playwright-core /var/lib/apt/lists/*
COPY --from=build /app/package.json ./
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/dist ./dist
USER node
# Chromium leaves zombie processes behind, which Node as the first process wouldn't reap.
ENTRYPOINT ["tini", "--"]
CMD ["node", "dist/browser/server.js"]

# Last, so it's also what a build without a target makes.
FROM node:22-slim AS agent
WORKDIR /app
ENV NODE_ENV=production
# A new volume mounted here takes over the owner.
RUN mkdir /data && chown node:node /data
COPY --from=build /app/package.json ./
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/dist ./dist
USER node
CMD ["node", "dist/server.js"]
