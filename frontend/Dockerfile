# Stage 1: Build static React bundle with Vite
FROM node:20-alpine AS builder
WORKDIR /app

# Install dependencies first (cached layer)
COPY package.json package-lock.json* ./
RUN npm ci --prefer-offline --no-audit --no-fund

# Copy source
COPY . .

# Cap V8 heap to prevent silent OOM during concurrent or low-RAM container builds
# (works on both ~2.8 GiB Docker Desktop WSL2 VMs and Oracle Cloud nodes).
ARG NODE_MAX_OLD_SPACE_SIZE=1280
RUN NODE_OPTIONS="--max-old-space-size=${NODE_MAX_OLD_SPACE_SIZE}" npm run build

# Stage 2: Serve production chunks via Nginx with GZip & immutable caching
FROM nginx:1.27-alpine
RUN rm -f /etc/nginx/conf.d/default.conf
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 5173
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -q --spider http://127.0.0.1:5173/ || exit 1

CMD ["nginx", "-g", "daemon off;"]
