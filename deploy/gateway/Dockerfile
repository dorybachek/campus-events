# На первом шаге xcaddy собирает Caddy с Coraza и модулем rate limit.
# Версии модулей закреплены, а кэш компиляции ускоряет повторную сборку.
FROM caddy:2.11.9-builder-alpine AS build
ENV GOMAXPROCS=4 GOFLAGS=-p=3
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    xcaddy build v2.11.9 --output /usr/bin/caddy \
    --with github.com/corazawaf/coraza-caddy/v2@v2.6.2 \
    --with github.com/mholt/caddy-ratelimit@v0.1.1-0.20260612195517-5625512f24f6

# В конечный образ переносим только собранный бинарник Caddy,
# оставляя компилятор и зависимости сборки в первом слое.
FROM caddy:2.11.9-alpine
COPY --from=build /usr/bin/caddy /usr/bin/caddy
