# syntax=docker/dockerfile:1
#
# Agent microVM image.
#
# Build context is `src/`, not `src/agent/`, so the image can carry `shared/`
# too — the agent reuses the same mapping, secret and channel code as the ingest
# and router functions rather than a drifting copy.
#
# Why a container image Lambda rather than a zip: pi is an npm CLI with native-ish
# deps and needs `git`/`ripgrep` on PATH. That does not fit a zip bundle, and a
# 10 GB image limit is far more room than a 250 MB unzipped layer budget.

# ---------------------------------------------------------------------------
# Stage 1 — bundle the handler.
# ---------------------------------------------------------------------------
FROM public.ecr.aws/docker/library/node:22-bookworm-slim AS build
WORKDIR /build

# Dependency install is its own layer so editing handler source does not
# re-download the world on every build.
COPY agent/package.json agent/package-lock.json* ./
RUN npm install --ignore-scripts --no-audit --no-fund

COPY shared/ ./shared/
COPY agent/src/ ./agent/src/
COPY agent/config/ ./agent/config/
COPY agent/tsconfig.json ./agent/tsconfig.json

# Type-check separately from bundling: esbuild strips types without checking them,
# so without this step a type error would ship.
RUN npx tsc --project agent/tsconfig.json --noEmit

# One bundled ESM file. `--packages=bundle` pulls the AWS SDK and @line/bot-sdk in
# rather than relying on what the base image happens to provide.
RUN npx esbuild agent/src/index.ts \
      --bundle \
      --platform=node \
      --target=node22 \
      --format=esm \
      --loader:.json=json \
      --banner:js="import{createRequire}from'node:module';const require=createRequire(import.meta.url);" \
      --outfile=/build/out/index.mjs

# ---------------------------------------------------------------------------
# Stage 2 — runtime.
# ---------------------------------------------------------------------------
FROM public.ecr.aws/lambda/nodejs:22

# pi's `bash` tool is only useful with real tools behind it.
RUN dnf install -y git tar gzip findutils shadow-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf

# ripgrep from the upstream release, not dnf: it is not in the AL2023 repos, and an
# earlier `dnf install ripgrep || true` silently produced an image with no `rg`.
# No `|| true` here — a missing search tool should fail the build, not the agent.
ARG RIPGREP_VERSION=14.1.1
ARG TARGETARCH=arm64
RUN set -eux; \
    case "${TARGETARCH}" in \
      arm64) RG_TARGET=aarch64-unknown-linux-gnu ;; \
      amd64) RG_TARGET=x86_64-unknown-linux-musl ;; \
      *) echo "unsupported arch ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/rg.tar.gz \
      "https://github.com/BurntSushi/ripgrep/releases/download/${RIPGREP_VERSION}/ripgrep-${RIPGREP_VERSION}-${RG_TARGET}.tar.gz"; \
    tar -xzf /tmp/rg.tar.gz -C /tmp; \
    install -m 0755 "/tmp/ripgrep-${RIPGREP_VERSION}-${RG_TARGET}/rg" /usr/local/bin/rg; \
    rm -rf /tmp/rg.tar.gz "/tmp/ripgrep-${RIPGREP_VERSION}-${RG_TARGET}"; \
    rg --version

ARG PI_VERSION=0.85.1
# --ignore-scripts per pi's own install guidance (supply-chain hardening: pi needs
# no lifecycle scripts, and skipping them removes an install-time code path).
RUN npm install -g --ignore-scripts @earendil-works/pi-coding-agent@${PI_VERSION} \
 && npm cache clean --force \
 && pi --version

# Read-only template copied into /tmp on first invocation in each microVM, because
# the image filesystem is read-only and pi must write config and sessions.
#
# Two things learned the hard way here:
#  - Lambda does not run the handler as root, so every file in the template must be
#    world-readable or the copy dies with EACCES. pi creates its own files 0600.
#  - No `auth.json` is baked. pi resolves credentials from auth.json *before*
#    environment variables, so even an empty one risks shadowing the execution
#    role's ambient AWS credentials. Credentials only ever arrive via env.
#
# There is also no `pi --list-models` warm-up: with no credentials at build time it
# only wrote an empty `{}` stub, and pi ships built-in provider catalogs anyway.
ENV PI_TEMPLATE_DIR=/opt/pi/agent
RUN mkdir -p /opt/pi/agent /opt/pi/extensions \
 && rm -f /opt/pi/agent/auth.json \
 && chmod -R a+rX /opt/pi

# The web-search extension ships in the image but is only copied into the live pi
# directory when the active profile enables search — so a profile with
# `backend: "none"` genuinely has no web-access tool, rather than one that refuses.
COPY agent/pi/extensions/ /opt/pi/extensions/
RUN chmod -R a+rX /opt/pi

# No `npm install` here: the extension's only imports are `typebox` and
# `@earendil-works/pi-coding-agent`, both of which pi provides to extensions from
# its own install. Dropping the third-party search backends removed the only
# dependencies that needed resolving next to the extension.

COPY --from=build /build/out/index.mjs ${LAMBDA_TASK_ROOT}/index.mjs

CMD [ "index.handler" ]
