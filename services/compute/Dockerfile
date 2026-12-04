FROM python:3.11-slim-bookworm@sha256:a83ba18aef0f865b1a4a611c2cf460fe446f2795673bbb9fe43be570439e3b39
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY services/compute/requirements-linux.lock.txt /build/requirements.txt
RUN pip install --no-cache-dir -r /build/requirements.txt && pip check \
    && groupadd --gid 1000 compute && useradd --uid 1000 --gid 1000 -m compute
COPY services/compute/compute /app/compute
COPY postman/specs/compute.openapi.json /app/openapi.json
USER compute
WORKDIR /app
CMD ["uvicorn", "compute.api:app", "--host=0.0.0.0", "--port=8080", "--no-access-log"]
