FROM python:3.12-alpine
WORKDIR /srv
RUN echo "from-the-sidecar" > secret.txt
CMD ["python", "-m", "http.server", "8000"]
