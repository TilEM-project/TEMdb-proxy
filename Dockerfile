FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml ./
COPY LICENSE ./
COPY temdb_proxy/ ./temdb_proxy/
RUN pip install .

EXPOSE 80

CMD ["python", "-m", "temdb_proxy"]