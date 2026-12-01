FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=3000 \
    DB_PATH=/app/data/applications.sqlite3

WORKDIR /app
RUN mkdir data && chown 10001:10001 data
COPY --chmod=0644 app.py solapi.py style.css ./
USER 10001:10001
EXPOSE 3000
CMD ["python3", "app.py"]
