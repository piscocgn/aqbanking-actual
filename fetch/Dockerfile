# Fetch job: AqBanking (Debian testing ships 6.9.x), actualpy for Actual, pytr for Trade Republic (optional)
FROM debian:forky-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends aqbanking-tools ca-certificates python3 python3-venv \
 && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir actualpy==0.23.0 pytr==0.4.10 \
 && useradd -u 1000 -m -s /bin/bash aq
ENV PATH=/opt/venv/bin:$PATH
USER aq
WORKDIR /home/aq
