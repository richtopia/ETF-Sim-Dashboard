# Ult-Hybrid paper trader - cron container
#
# Runs the monthly rebalance daily at 08:30 America/New_York (the wrapper
# self-skips unless it is the first trading day of the month) and a position
# reconciliation at 10:30. The project is mounted read-write at /app (so the
# Alpaca keys in live/.env, the data caches and the logs all live on the NAS).
#
# Build context: live/  (docker build -t ult-hybrid-paper live)

FROM python:3.12-slim

# cron + timezone data
RUN apt-get update && apt-get install -y --no-install-recommends \
        cron tzdata && \
    rm -rf /var/lib/apt/lists/*

# strategy dependencies (backtrader = the validated port; yfinance/requests
# for the refresh; alpaca-py for the paper broker + market data)
RUN pip install --no-cache-dir \
        alpaca-py \
        backtrader \
        lxml \
        numpy \
        pandas \
        pyyaml \
        requests \
        yfinance

ENV TZ=America/New_York
ENV PYTHONUNBUFFERED=1

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
