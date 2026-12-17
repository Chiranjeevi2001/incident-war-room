FROM node:22-slim AS build
WORKDIR /ui
COPY package*.json ./
RUN npm ci --no-fund --no-audit
COPY . .
RUN npm run build && rm dist/v1.html dist/v1.js dist/v1.css

FROM nginx:alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /ui/dist /usr/share/nginx/html
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=4s --start-period=5s CMD wget -q -O /dev/null http://127.0.0.1:8080/ && wget -q -O /dev/null http://127.0.0.1:8080/api/v1/rooms
