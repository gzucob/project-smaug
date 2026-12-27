FROM node:26.15.1-bookworm-slim
WORKDIR /app
RUN chown node:node /app
USER node
COPY package.json package-lock.json ./
RUN npm ci
EXPOSE 5173
CMD ["./node_modules/.bin/vite", "--host", "0.0.0.0", "--strictPort"]
