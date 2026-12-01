FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=3000 \
    DB_PATH=/app/data/applications.sqlite3

WORKDIR /app
RUN mkdir data && chown 10001:10001 data
COPY --chmod=0644 requirements.txt ./
RUN --mount=type=secret,id=build_ca \
    if [ -r /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \
    python3 -m pip install --no-cache-dir --no-deps -r requirements.txt
COPY --chmod=0644 app.py solapi.py roster.py style.css ./
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/ticket-entrypoint
EXPOSE 3000
ENTRYPOINT ["/usr/local/bin/ticket-entrypoint"]
CMD ["python3", "app.py"]
