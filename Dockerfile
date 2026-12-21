FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends p7zip-full libarchive-tools unrar-free \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir pillow
WORKDIR /app
COPY . /app
ENV DATA_DIR=/data PORT=8000
EXPOSE 8000
CMD ["python3", "app.py"]
