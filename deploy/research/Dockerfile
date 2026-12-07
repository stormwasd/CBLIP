ARG RESEARCH_BASE=cblip-tasks-jupyter-base:verified
FROM ${RESEARCH_BASE}
USER root
COPY deploy/research/requirements-linux.lock.txt /opt/research/requirements-linux.lock.txt
RUN python -m pip install --no-cache-dir -r /opt/research/requirements-linux.lock.txt
COPY deploy/research/auth.py deploy/research/hub_config.py deploy/research/singleuser_config.py /opt/research/
ENV PYTHONPATH=/opt/research
USER lab
CMD ["jupyterhub", "-f", "/opt/research/hub_config.py"]
