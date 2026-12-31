FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS runtime

# Python runtime configuration
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CAS_SCHEDULER_ENABLED=false

# Set working directory
WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip python -m pip install --no-compile --require-hashes --only-binary=:all: -r requirements.txt && python -m pip check

# Create non-root user
RUN groupadd --system appgroup && \
    useradd --system --gid appgroup appuser && \
    install -d -m 0700 -o appuser -g appgroup /run/ownbooks/scraping

# Copy application files
COPY app/ app/
COPY scripts/ scripts/
COPY migrations/ migrations/
COPY migrations_scraping/ migrations_scraping/
COPY alembic.ini alembic_scraping.ini ./
COPY data/sample/arbitrage.csv data/sample/

# Run as non-root user
USER appuser

# Application port
EXPOSE 8000 8001

# Container health check
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

# Start FastAPI
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM runtime AS test
USER root
COPY requirements-dev.txt .
RUN --mount=type=cache,target=/root/.cache/pip python -m pip install --no-compile --require-hashes --only-binary=:all: -r requirements-dev.txt && python -m pip check && python -m pip uninstall -y pip
USER appuser

# pip vendors a subset of setuptools. Neither final image installs packages.
FROM runtime AS production
USER root
RUN python -m pip uninstall -y pip
USER appuser
