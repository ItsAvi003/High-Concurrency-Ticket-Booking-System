# Two images from one file. Build with --target:
#   app    Django, gunicorn and Celery (web, worker, beat, migrate)
#   nginx  Nginx plus the static files collected by the app stage
# Sharing the stages means static files are collected once, and Nginx serves exactly the
# files of the app version it was built with.

FROM python:3.12-slim AS app

# Don't write .pyc files into the bind mount; flush stdout immediately so logs appear in `docker logs`.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies before copying source, so code edits don't invalidate this cached layer.
ARG REQUIREMENTS=requirements/prod.txt
COPY requirements/ requirements/
RUN pip install -r ${REQUIREMENTS}

# Never run the app as root inside the container.
RUN useradd --create-home --uid 1000 appuser
COPY --chown=appuser:appuser . .

# Static files (admin CSS/JS, Swagger UI assets) are collected into the image at build time,
# so every container of this version serves identical files. The values below exist only to
# let settings load during the build; real ones come from the environment at run time.
RUN DJANGO_SETTINGS_MODULE=config.settings.prod \
    DJANGO_SECRET_KEY=collectstatic-only-not-a-real-key-0123456789abcdefghijkl \
    DATABASE_URL=postgres://build:build@localhost:5432/build \
    REDIS_URL=redis://localhost:6379/0 \
    python manage.py collectstatic --noinput --verbosity 0 \
    && mkdir -p /app/media && chown -R appuser:appuser /app/staticfiles /app/media

USER appuser

EXPOSE 8000
CMD ["gunicorn", "-c", "config/gunicorn.conf.py", "config.wsgi:application"]


FROM nginx:1.27-alpine AS nginx

COPY docker/nginx/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=app /app/staticfiles /srv/static
