ARG OBS_BASE
FROM ${OBS_BASE}
COPY services/observability/exporter.py /opt/cblip-ops/exporter.py
COPY deploy/research/gpu_inventory.py /opt/cblip-ops/gpu_inventory.py
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 1000:1000
ENTRYPOINT ["python", "/opt/cblip-ops/exporter.py"]
