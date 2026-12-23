FROM python:3.12-slim AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev git \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "setuptools>=77" wheel

# Build komapress with its native C11 accelerator required
ARG KOMAPRESS_REF=v2.0.0
RUN KOMAPRESS_REQUIRE_NATIVE=1 pip wheel --no-build-isolation --no-deps \
    --wheel-dir /wheels "git+https://github.com/LWZearfoss/komapress.git@${KOMAPRESS_REF}"

WORKDIR /build
COPY pyproject.toml LICENSE README.md /build/
COPY src /build/src
RUN pip wheel --no-build-isolation --no-deps --wheel-dir /wheels /build

FROM python:3.12-slim

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir \
        pillow numpy fastapi "uvicorn[standard]" httpx \
        /wheels/komapress-*.whl /wheels/crosspoint_manga_sync-*.whl \
    && rm -rf /wheels \
    && python3 -c "import komapress; assert komapress.is_native_available(), 'Native C11 accelerator missing!'"

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"

CMD ["uvicorn", "--factory", "crosspoint_manga_sync.app:create_app", "--host", "0.0.0.0", "--port", "8090"]
