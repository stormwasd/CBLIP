FROM python:3.11-slim-bookworm@sha256:a83ba18aef0f865b1a4a611c2cf460fe446f2795673bbb9fe43be570439e3b39
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HOME=/home/kernel
COPY requirements-gateway.txt /build/requirements.txt
RUN pip install --no-cache-dir -r /build/requirements.txt && pip check \
    && mkdir -p /workspace /home/kernel && chown 1000:1000 /workspace /home/kernel
RUN groupadd --gid 1000 kernel \
    && useradd --uid 1000 --gid 1000 --home-dir /home/kernel --no-create-home kernel
COPY .runtime/vendor/etc/kernel-launchers/kubernetes/scripts/ /opt/kubernetes-launcher/
COPY .runtime/vendor/etc/kernel-launchers/python/scripts/ /opt/python-launcher/
COPY runtime/launch_project.py /opt/kubernetes-launcher/launch_project.py
COPY runtime/kernel-pod.yaml.j2 /opt/kubernetes-launcher/kernel-pod.yaml.j2
COPY runtime/kernels/ /usr/local/share/jupyter/kernels/
COPY runtime/gateway_config.py /etc/cblip/gateway_config.py
WORKDIR /workspace
CMD ["jupyter", "enterprisegateway", "--config=/etc/cblip/gateway_config.py"]
