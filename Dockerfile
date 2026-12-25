FROM node:24-slim

WORKDIR /app
COPY store/package.json store/server.ts ./
COPY store/lib ./lib
COPY store/scripts ./scripts
RUN mkdir -p /app/public /app/data && chown -R node:node /app

USER node
ENV NODE_ENV=production \
    HOST=0.0.0.0 \
    PORT=4380 \
    BASE_PATH=/store/epub \
    STORE_DATA_PATH=/app/data/store.json \
    STORE_PUBLIC_DIR=/app/public

EXPOSE 4380
CMD ["node", "server.ts"]
