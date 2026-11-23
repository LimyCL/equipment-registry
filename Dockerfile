FROM python:3.12-slim

WORKDIR /app

RUN addgroup --system app && adduser --system --ingroup app app \
    && mkdir -p /app/data /app/uploads \
    && chown -R app:app /app

COPY --chown=app:app app.py /app/app.py
COPY --chown=app:app manage_users.py /app/manage_users.py
COPY --chown=app:app static /app/static

ENV PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    APP_DATA_DIR=/app/data \
    APP_UPLOAD_DIR=/app/uploads \
    APP_SEED_SAMPLE_DATA=0 \
    APP_RESET_SAMPLE_DATA=0 \
    APP_COOKIE_SECURE=0

VOLUME ["/app/data", "/app/uploads"]
EXPOSE 8080

USER app

CMD ["python", "/app/app.py"]
