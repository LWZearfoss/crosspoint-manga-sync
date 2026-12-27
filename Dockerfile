ARG BASE_IMAGE=openvino/ubuntu24_runtime:latest

FROM ${BASE_IMAGE} AS builder
USER root

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        gcc g++ make git ca-certificates \
        libjpeg-dev libpng-dev libwebp-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "setuptools>=77" wheel

# Build pure C11 komapress (libkomapress.so + OpenVINO Fast-120 NPU/iGPU/CPU libkomapress_ov.so + CLI)
ARG KOMAPRESS_REF=v4.0.0
RUN git clone --depth 1 --branch "${KOMAPRESS_REF}" https://github.com/LWZearfoss/komapress.git /tmp/komapress \
    && make -C /tmp/komapress build openvino install PREFIX=/usr/local \
    && rm -rf /tmp/komapress

WORKDIR /build
COPY pyproject.toml LICENSE README.md /build/
COPY src /build/src
RUN pip wheel --no-build-isolation --no-deps --wheel-dir /wheels /build

FROM ${BASE_IMAGE}
USER root

ARG HYBRID_MODEL_URL=https://huggingface.co/fumetodev/rtmdet-manga-layout-onnx/resolve/main/rtmdet-manga-layout-960.onnx
ARG HYBRID_MODEL_SHA256=5b3135c6b038926d7291629e4dca6fbeeec68e4710537f2a65b20d695942d60e

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl ca-certificates libjpeg-turbo8 libpng16-16t64 libwebp7 zlib1g \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /usr/local/lib/libkomapress*.so /usr/local/lib/
COPY --from=builder /usr/local/bin/komapress /usr/local/bin/komapress
COPY --from=builder /usr/local/include/komapress.h /usr/local/include/komapress.h
COPY --from=builder /wheels /wheels
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN ldconfig \
    && pip install --no-cache-dir \
        fastapi "uvicorn[standard]" httpx \
        /wheels/crosspoint_manga_sync-*.whl \
    && mkdir -p /usr/local/share/komapress/models \
    && curl -fsSL -o /usr/local/share/komapress/models/rtmdet-manga-layout-960.onnx "${HYBRID_MODEL_URL}" \
    && echo "${HYBRID_MODEL_SHA256}  /usr/local/share/komapress/models/rtmdet-manga-layout-960.onnx" | sha256sum -c - \
    && chmod 0644 /usr/local/share/komapress/models/*.onnx \
    && rm -rf /wheels \
    && komapress version \
    && python3 -c "from crosspoint_manga_sync.komapress_native import is_native_available; assert is_native_available(), 'Native libkomapress.so missing!'" \
    && (id -u app >/dev/null 2>&1 || useradd --create-home --uid 10001 --shell /usr/sbin/nologin app) \
    && mkdir -p /data /cache /out /config \
    && chown -R app:app /data /cache /out /config \
    && chmod +x /usr/local/bin/docker-entrypoint.sh

ENV PUID=10001 \
    PGID=10001 \
    KOMAPRESS_LIB_PATH=/usr/local/lib/libkomapress.so \
    KOMAPRESS_OV_LIB=/usr/local/lib/libkomapress_ov.so \
    KOMAPRESS_MODEL_DIR=/usr/local/share/komapress/models \
    KOMAPRESS_OV_CACHE_DIR=/cache/.ov_cache \
    KOMAPRESS_DEVICE=AUTO

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3)"

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["uvicorn", "--factory", "crosspoint_manga_sync.app:create_app", "--host", "0.0.0.0", "--port", "8090"]
