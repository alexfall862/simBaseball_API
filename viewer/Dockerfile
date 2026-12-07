# The clip service: the replay renderer on a server canvas, piped to ffmpeg.
# Built by docker-compose.yaml at the repository root (context: ./viewer).
FROM node:22-slim
ENV NODE_ENV=production
WORKDIR /app
RUN chown node:node /app
USER node

# @napi-rs/canvas and ffmpeg-static ship prebuilt binaries; tsx runs the TypeScript.
COPY --chown=node:node package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund && npm cache clean --force

COPY --chown=node:node tsconfig.json ./
COPY --chown=node:node src ./src
COPY --chown=node:node scripts/node-assets.ts ./scripts/node-assets.ts
COPY --chown=node:node service ./service
COPY --chown=node:node fonts ./fonts

# Logos are cached here between renders (a volume in docker-compose.yaml).
RUN mkdir -p reference/assets

EXPOSE 4100
HEALTHCHECK --interval=15s --timeout=5s --retries=10 --start-period=20s \
  CMD node -e "fetch('http://127.0.0.1:'+(process.env.PORT||4100)+'/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"
CMD ["node", "--import", "tsx", "service/server.ts"]
