# [261130][cc] Tiny stdlib-only image: no pip deps, runs as an unprivileged user.
FROM python:3.12-alpine
WORKDIR /app
COPY garmin_meta_sync.py /app/
USER 65534:65534
ENV PYTHONUNBUFFERED=1
# Healthy if the last successful cycle is less than 3 intervals old (or the container just started).
HEALTHCHECK --interval=5m --start-period=10m CMD python3 -c "import os,sys,time; p='/state/heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p) < 3*int(os.environ.get('META_INTERVAL','3600')) else 1)"
ENTRYPOINT ["python3", "/app/garmin_meta_sync.py"]
