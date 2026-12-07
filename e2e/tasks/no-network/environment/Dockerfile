FROM curlimages/curl:8.11.1
USER root
RUN apk add --no-cache bash
WORKDIR /app
COPY probe.sh /usr/local/bin/probe
RUN chmod +x /usr/local/bin/probe
