ARG CBLIP_LAB_BASE=cblip-bridge-base:local
FROM ${CBLIP_LAB_BASE}
USER root
# The shared lab base contains RTC. Disable both its frontend providers and
# server extension for this REST-driven fixture, and restore native plugins.
RUN jupyter labextension disable --level=sys_prefix @jupyter/collaboration-extension @jupyter/docprovider-extension \
    && jupyter labextension enable --level=sys_prefix @jupyterlab/filebrowser-extension:defaultFileBrowser @jupyterlab/notebook-extension:cell-executor
USER lab
