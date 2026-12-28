# Isolated GPL-3.0-or-later TinyASR service; not linked into AIbroker.
FROM rust:1.92.0-bookworm AS native
ARG TINYASR_COMMIT=39021c5372df3d311c9968583c60331e03ab097b
WORKDIR /src
RUN git init && git remote add origin https://github.com/dkaraush/tinyasr.git \
 && git sparse-checkout init --cone && git sparse-checkout set src include \
 && git fetch --depth=1 --filter=blob:none origin "$TINYASR_COMMIT" \
 && git checkout --detach FETCH_HEAD && test "$(git rev-parse HEAD)" = "$TINYASR_COMMIT" \
 && RUSTFLAGS="-C relocation-model=pic" cargo build --offline --release --features c-api \
 && gcc -shared -o /libtinyasr.so -Wl,--whole-archive target/release/libtinyasr.a \
      -Wl,--no-whole-archive -ldl -lpthread -lm -lrt -lutil

FROM debian:bookworm-slim AS models
ARG MODEL_REV=7a22af6ecb5b28aab96afb92be6b528b079a4d7d
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gzip \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /models
COPY models.sha256 .
RUN while read -r sha filename; do \
      curl -fsSL --retry 3 --max-time 180 \
      "https://huggingface.co/TelegramMessenger/TinyASR/resolve/$MODEL_REV/models/$filename" -o "$filename" || exit 1; \
    done < models.sha256 \
 && sha256sum -c models.sha256 && gzip -d *.gz

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/tinyasr
COPY --from=native /libtinyasr.so /opt/tinyasr/libtinyasr.so
COPY --from=native /src/LICENSE /opt/tinyasr/LICENSE
COPY --from=native /src/src /opt/tinyasr/source/src
COPY --from=native /src/include /opt/tinyasr/source/include
COPY --from=native /src/Cargo.toml /opt/tinyasr/source/Cargo.toml
COPY --from=native /src/README.md /opt/tinyasr/source/README.md
COPY --from=models /models /opt/tinyasr/models
COPY fixtures /opt/tinyasr/samples
COPY service.py /opt/tinyasr/service.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
ENTRYPOINT ["python", "-B", "/opt/tinyasr/service.py"]
