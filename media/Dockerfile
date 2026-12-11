# Base Cobalt fornece Node 24 e dependências nativas; os auxiliares ficam internos
# ao mesmo container do Flask, sem uma segunda URL pública para abusos.
FROM ghcr.io/imputnet/cobalt:11
USER root
RUN apk add --no-cache python3 py3-pip ffmpeg git curl \
    && python3 -m venv /opt/venv
COPY requirements.txt /tmp/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt
RUN git clone --depth 1 --branch main https://github.com/milancodess/universalDownloader.git /opt/universalDownloader \
    && cd /opt/universalDownloader && npm install --omit=dev
WORKDIR /opt/nebuly-media
COPY . .
COPY run-services.sh /usr/local/bin/run-nebuly-services
RUN chmod 755 /usr/local/bin/run-nebuly-services && chown -R node:node /opt/nebuly-media /opt/universalDownloader
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PORT=10000 \
    API_PORT=9001 API_LISTEN_ADDRESS=127.0.0.1 \
    COBALT_API_URL=http://127.0.0.1:9001 \
    UNIVERSAL_DOWNLOADER_API_URL=http://127.0.0.1:3000
USER node
ENTRYPOINT ["/usr/local/bin/run-nebuly-services"]
