ARG CBLIP_LAB_BASE
FROM ${CBLIP_LAB_BASE}
USER root
# The shared lab base contains RTC. Disable both its frontend providers and
# server extension for this REST-driven fixture, and restore native plugins.
RUN jupyter labextension disable --level=sys-prefix @jupyter/collaboration-extension @jupyter/docprovider-extension \
    && jupyter labextension enable --level=sys-prefix @jupyterlab/filebrowser-extension:defaultFileBrowser @jupyterlab/notebook-extension:cell-executor
USER lab
