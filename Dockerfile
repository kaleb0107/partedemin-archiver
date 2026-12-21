FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl xz-utils libarchive-tools qpdf qpdf \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://github.com/ip7z/7zip/releases/download/24.09/7z2409-linux-x64.tar.xz -o /tmp/7z.tar.xz \
    && tar -xJf /tmp/7z.tar.xz -C /usr/local/bin 7zz \
    && curl -fsSL https://www.rarlab.com/rar/rarlinux-x64-712.tar.gz -o /tmp/rar.tar.gz \
    && tar -xzf /tmp/rar.tar.gz -C /tmp \
    && cp /tmp/rar/unrar /usr/local/bin/unrar \
    && rm -rf /tmp/7z.tar.xz /tmp/rar.tar.gz /tmp/rar \
    && pip install --no-cache-dir pillow pymupdf
WORKDIR /app
COPY . /app
ENV DATA_DIR=/data PORT=8000
EXPOSE 8000
CMD ["python3", "app.py"]
