FROM debian:trixie-slim AS blood-toolchain
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates clang curl git lld libsqlite3-dev nodejs pkg-config python3 \
    && rm -rf /var/lib/apt/lists/*
ARG BLOOD_VERSION=0.0.28
ARG BLOOD_ARCHIVE_SHA256=6722f48ec0407017595c0539682077132385607710f1657e3766884a6483365b
RUN curl --fail --location --retry 3 \
      "https://github.com/anomalyco/blood/releases/download/v${BLOOD_VERSION}/blood-${BLOOD_VERSION}-linux-x86_64.tar.gz" \
      --output /tmp/blood.tar.gz \
    && echo "${BLOOD_ARCHIVE_SHA256}  /tmp/blood.tar.gz" | sha256sum --check --strict \
    && mkdir -p /opt/blood \
    && tar -xzf /tmp/blood.tar.gz -C /opt/blood \
    && rm /tmp/blood.tar.gz
ENV PATH="/opt/blood:${PATH}"
ENV BLOOD_STD_STORE=/opt/blood/std-store
WORKDIR /app/backend/blood
COPY backend/blood/ ./
COPY frontend/web/ /app/frontend/web/
COPY Dockerfile .dockerignore /app/
COPY .github/workflows/ /app/.github/workflows/
COPY config.umbrel.json docker-compose.yml docker-compose.umbrel.yml docker-compose.server.yml .env.example /app/
COPY scripts/ /app/scripts/
COPY tests/ /app/tests/
RUN mkdir -p /artifacts \
    && blood --db /tmp/noncetake-build-db check \
    && blood --db /tmp/noncetake-build-db lint \
    && blood --db /tmp/noncetake-native-db test --engine native \
    && blood --db /tmp/noncetake-build-db build --release -o /artifacts/noncetake \
    && BLOOD_EXE=/artifacts/noncetake python3 /app/scripts/test-repository-layout.py \
    && python3 /app/tests/blood-regtest.test.py \
    && python3 /app/tests/independent-miner.test.py \
    && node --test /app/tests/web.test.mjs \
    && python3 /app/scripts/smoke-test.py --gateway /artifacts/noncetake --cwd /app --output /tmp/noncetake-smoke

FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates libgcc-s1 libsqlite3-0 libstdc++6 python3 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home noncetake \
    && mkdir -p /app/DB \
    && chown -R noncetake:noncetake /app
WORKDIR /app
COPY --from=blood-toolchain --chown=noncetake:noncetake /artifacts/noncetake /usr/local/bin/noncetake
COPY --chown=noncetake:noncetake frontend/web/ ./frontend/web/
COPY --chown=noncetake:noncetake scripts/healthcheck.py /app/scripts/healthcheck.py
ENV DATABASE_PATH=/app/DB/noncetake.sqlite
EXPOSE 3333 3334
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python3", "/app/scripts/healthcheck.py"]
USER noncetake
CMD ["/usr/local/bin/noncetake"]
