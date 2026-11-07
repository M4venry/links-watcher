FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DB_PATH=/data/link_watcher.db \
    ARCHIVE_DIR=/app/archive

WORKDIR /app
COPY pyproject.toml ./
COPY link_watcher ./link_watcher
RUN pip install .
# Whatever .dockerignore lets through (i.e. archive/, if present).
# Using "." means the build doesn't fail when there is no archive folder.
COPY . .

CMD ["link-watcher"]
