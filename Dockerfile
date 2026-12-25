# bambu-mcp as a streamable HTTP container. The image build needs a second build context named
# bpm that holds bambu-printer-manager, so the image carries exactly the library tree you name.
FROM python:3.12-slim-trixie
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates fonts-dejavu-core tzdata \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=bpm pyproject.toml README.md LICENSE /bpm/
COPY --from=bpm src /bpm/src
COPY pyproject.toml ./
# Every declared package but bpm, which comes from the context above. matplotlib draws the
# dashboard and is not declared in pyproject.toml (README, Dependencies).
RUN python -c "import tomllib; print('\n'.join(d for d in tomllib.load(open('pyproject.toml','rb'))['project']['dependencies'] if not d.startswith('bambu-printer-manager')))" > /tmp/requirements.txt \
 && pip install --no-cache-dir -r /tmp/requirements.txt matplotlib /bpm \
 && rm -rf /bpm /tmp/requirements.txt
COPY *.py ./
COPY camera ./camera
COPY photo ./photo
COPY prompts ./prompts
COPY resources ./resources
COPY skills ./skills
COPY tools ./tools
# One folder holds all state: credentials, preferences, job files, log and uploads.
RUN useradd --uid 1000 --create-home bambu && mkdir /data && chown 1000:1000 /data \
 && ln -s /data /home/bambu/.bambu-mcp \
 && python -m compileall -q . && python -c "import matplotlib.pyplot, av, tools._registry"
USER 1000:1000
ENV HOME=/home/bambu MPLCONFIGDIR=/tmp/matplotlib PYTHONUNBUFFERED=1 \
    BAMBU_MCP_LOG_FILE=/data/bambu-mcp.log BAMBU_MCP_UPLOADS_DIR=/data/uploads \
    BAMBU_MCP_OPEN_BROWSER=0
VOLUME /data
HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=60s \
  CMD ["python", "-c", "import os, urllib.request as r; r.urlopen('http://127.0.0.1:' + os.environ.get('BAMBU_MCP_PORT', '25099') + '/healthz', timeout=4)"]
CMD ["python", "server.py", "--transport", "streamable-http"]
