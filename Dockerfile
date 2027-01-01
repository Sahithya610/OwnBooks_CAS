FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS pillow-build

ENV SOURCE_DATE_EPOCH=0
WORKDIR /build
ADD --checksum=sha256:cdcd1ba258178f7356d74170c9a81ba4eab6a5d55748bc402a5a2a6fe6be3510 https://files.pythonhosted.org/packages/ce/a4/9cc30690a394a8305e8be4c9036aa16d0dfddadd09079860b582f562496d/pillow-13.0.0.tar.gz /build/pillow.tar.gz
COPY vendor/pillow-13.0.0-cve-2026-137940.patch /build/
RUN apt-get update && apt-get install -y --no-install-recommends build-essential patch libjpeg62-turbo-dev zlib1g-dev libtiff-dev libfreetype6-dev libwebp-dev libopenjp2-7-dev liblcms2-dev libimagequant-dev libraqm-dev libxcb1-dev && rm -rf /var/lib/apt/lists/* && root=$(tar -tzf pillow.tar.gz | head -1 | cut -d/ -f1) && tar -xzf pillow.tar.gz && mv "$root" source && cd source && patch -p1 < /build/pillow-13.0.0-cve-2026-137940.patch && sed -i 's/__version__ = "13.0.0"/__version__ = "13.0.0.post1"/' src/PIL/_version.py && printf '%s\n' 'pybind11==3.1.0 --hash=sha256:b8488090f8acffbcb6b5d6a85571a6827a0a2981ffb75e5a0b27b87c4a6b7dd0' > /tmp/build-requirements.txt && python -m pip install --no-cache-dir --disable-pip-version-check --require-hashes --only-binary=:all: -r /tmp/build-requirements.txt && python -m pip wheel --no-deps --no-build-isolation --wheel-dir /build/wheels .

FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CAS_SCHEDULER_ENABLED=false
WORKDIR /app
COPY requirements.txt .
COPY --from=pillow-build /build/wheels/pillow-13.0.0.post1-*.whl /tmp/pillow-wheel/
RUN --mount=type=cache,target=/root/.cache/pip awk 'BEGIN { skip=0 } tolower($0) ~ /^pillow==/ { skip=1; next } skip && $0 ~ /^    --hash=/ { next } { skip=0; print }' requirements.txt > /tmp/requirements-base.txt && python -m pip install --no-compile --no-deps --require-hashes --only-binary=:all: -r /tmp/requirements-base.txt && python -m pip install --no-compile --no-deps --no-index /tmp/pillow-wheel/pillow-13.0.0.post1-*.whl && python -m pip check
RUN apt-get update && apt-get install -y --no-install-recommends libtiff6 libjpeg62-turbo libopenjp2-7 libimagequant0 libxcb1 liblcms2-2 libfreetype6 libwebp7 libraqm0 libharfbuzz0b libfribidi0 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system appgroup && useradd --system --gid appgroup appuser && install -d -m 0700 -o appuser -g appgroup /run/ownbooks/scraping
COPY app/ app/
COPY scripts/ scripts/
COPY migrations/ migrations/
COPY migrations_scraping/ migrations_scraping/
COPY alembic.ini alembic_scraping.ini ./
COPY data/sample/arbitrage.csv data/sample/
USER appuser
EXPOSE 8000 8001
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM runtime AS test
USER root
COPY requirements-dev.txt .
RUN --mount=type=cache,target=/root/.cache/pip awk 'BEGIN { skip=0 } tolower($0) ~ /^pillow==/ { skip=1; next } skip && $0 ~ /^    --hash=/ { next } { skip=0; print }' requirements-dev.txt > /tmp/requirements-dev-base.txt && python -m pip install --no-compile --no-deps --require-hashes --only-binary=:all: -r /tmp/requirements-dev-base.txt && python -m pip check && python -m pip uninstall -y pip
USER appuser

FROM runtime AS production
USER root
RUN python -m pip uninstall -y pip
USER appuser
