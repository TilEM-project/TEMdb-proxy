FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml ./
COPY LICENSE ./
COPY temdb_proxy/ ./temdb_proxy/
RUN pip install . \
    && groupadd --system --gid 10001 temdb \
    && useradd --system --uid 10001 --gid 10001 --no-create-home temdb

USER 10001

EXPOSE 8080

CMD ["python", "-m", "temdb_proxy"]