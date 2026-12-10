# Build: docker build --pull --build-arg PATCHED_AT=$(date +%s) --build-arg REVISION=$(git rev-parse HEAD) -t the-spice-must-flow .
# Run:   docker run -d --name the-spice-must-flow --restart unless-stopped \
#     --env-file agent.env \
#     -v the-spice-must-flow-data:/var/lib/the-spice-must-flow \
#     -p 8765:8765 \
#     the-spice-must-flow
#
# agent.env holds the settings in .env.example (the deploy workflow renders it from repo variables and secrets).

FROM python:3.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
ENV TZ=America/New_York

ARG DEBIAN_FRONTEND=noninteractive
ARG PATCHED_AT=unknown
RUN echo "Patching the base OS ($PATCHED_AT)" \
 && apt-get update \
 && apt-get -y full-upgrade \
 && apt-get install -y --no-install-recommends ca-certificates tzdata \
 && ln -snf "/usr/share/zoneinfo/$TZ" /etc/localtime && echo "$TZ" > /etc/timezone \
 && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN groupadd --system spice \
 && useradd --system --gid spice --home-dir /var/lib/the-spice-must-flow --shell /usr/sbin/nologin spice \
 && install -d -o spice -g spice /var/lib/the-spice-must-flow

WORKDIR /opt/the-spice-must-flow/app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY spice_must_flow/ ./spice_must_flow/
ARG REVISION=unknown
RUN echo "$REVISION" > REVISION

USER spice
VOLUME ["/var/lib/the-spice-must-flow"]
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=15s --start-period=2m --retries=5 \
  CMD ["python", "-m", "spice_must_flow.health"]
CMD ["python", "-m", "spice_must_flow"]
