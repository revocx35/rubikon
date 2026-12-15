FROM debian:13-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    EXTENSION_VERSION=1.1.0

# firefox-esr is the ESR channel on purpose: it honours
# xpinstall.signatures.required=false, which is how the bundled extension loads
# without an AMO signature.
RUN apt-get update && apt-get install -y --no-install-recommends \
        firefox-esr \
        xvfb \
        x11vnc \
        novnc \
        python3 \
        python3-venv \
        python3-pip \
        supervisor \
        tini \
        curl \
        procps \
        poppler-utils \
        fonts-liberation \
        fonts-dejavu-core \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt

COPY app /app/app
COPY docker/supervisord.conf /etc/supervisor/conf.d/rubikon.conf
COPY docker/user.js /opt/edpuzzle/user.js
COPY ext/edpuzzle_ai.xpi /opt/edpuzzle/ext/edpuzzle_ai.xpi
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh \
    && mkdir -p /data/firefox/profile /data/firefox/home /data/shots /data/uploads

VOLUME ["/data"]
EXPOSE 8080

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["/usr/bin/supervisord", "-c", "/etc/supervisor/supervisord.conf"]
