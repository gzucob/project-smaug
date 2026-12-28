# Linux environment for snapshot certification on any Docker host.
FROM docker:29-cli AS docker-cli
FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'
COPY certify.sh /usr/local/bin/certify
ENTRYPOINT ["bash", "/usr/local/bin/certify"]
