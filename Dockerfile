# One image for the API, the workers, the scheduler and the migrations: only the command differs.
# For reproducible production builds, pin the base image by digest:
#   docker buildx imagetools inspect python:3.12-slim
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

FROM base AS deps
# scikit-learn is large and optional: docker build --build-arg INSTALL_ML=true .
ARG INSTALL_ML=false
COPY requirements.txt requirements-ml.txt /tmp/
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install -r /tmp/requirements.txt \
    && if [ "$INSTALL_ML" = "true" ]; then /opt/venv/bin/pip install -r /tmp/requirements-ml.txt; fi \
    && /opt/venv/bin/pip uninstall -y pip

FROM base AS runtime
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home app
COPY --from=deps /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /app
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
# Numeric, so Kubernetes can verify runAsNonRoot.
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health/live', timeout=2)"]
CMD ["uvicorn", "--factory", "app.main:create_app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--timeout-graceful-shutdown", "20"]
