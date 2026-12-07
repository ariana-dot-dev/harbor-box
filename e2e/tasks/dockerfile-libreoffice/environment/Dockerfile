FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
# The task needs a tool that only the Dockerfile installs.
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice \
    && rm -rf /var/lib/apt/lists/*
ENV BUILT_BY_DOCKERFILE=yes
WORKDIR /app
COPY input.txt /app/input.txt
