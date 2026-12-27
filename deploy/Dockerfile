# One image for all three programs (dashboard, worker, poster). x86-64 only: the renderer's
# headless Chrome has no Linux ARM build.
FROM node:22-bookworm-slim AS node

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg curl ca-certificates tzdata procps \
      fonts-liberation fonts-dejavu-core fonts-noto-core fonts-noto-cjk fonts-noto-color-emoji \
      libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libdbus-1-3 libxkbcommon0 \
      libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2 libpango-1.0-0 libcairo2 libatspi2.0-0 \
    && rm -rf /var/lib/apt/lists/* && useradd -m -u 1000 agent && mkdir /data && chown agent:agent /data
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

COPY --chown=agent:agent vendor/video-edit /opt/video-edit
RUN chown agent:agent /opt/video-edit
WORKDIR /app
COPY pyproject.toml README.md ./
COPY clipagent ./clipagent
RUN pip install --no-cache-dir ".[whisper,llm,submit]" && playwright install-deps chromium

USER agent
ENV VIDEO_EDIT_SKILL=/opt/video-edit DATA_DIR=/data HOME=/home/agent PYTHONUNBUFFERED=1 \
    DRY_RUN=true AUTONOMY_LEVEL=L1 CLIPAGENT_FINISH_INLINE=0
RUN mkdir -p ~/.cache && playwright install chromium \
 && python /opt/video-edit/scripts/setup.py && npx --yes hyperframes@0.8.34 --version
VOLUME /data
EXPOSE 8000
CMD ["agent", "serve", "--host", "0.0.0.0", "--port", "8000"]
