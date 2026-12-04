# Project instructions

- Develop on `dev`. Keep `main` as the reviewed baseline; do not force-push either branch.
- Development happens on the Windows checkout; the Linux checkout is for deployment and verification. Do not edit tracked application sources directly on the server.
- Deployment target: `/home/lhj/Work/LLM/CBLIP`. Manage only resources bearing this project's names and labels.
- UI prototypes are unapproved discussion drafts. Do not treat them as approved product designs.
- Current priority is the headless script runtime platform. Defer visual authoring, embedded editors, custom UI and real-time editing collaboration; keep future integration possible. UI approval and collaboration are not current runtime acceptance gates. Retain execution authorization, runtime isolation, durability, recovery and operational observability.
- Secrets, virtual environments, Jupyter session databases and live workspaces must not be committed.
- Report real evidence separately from mocks, local probes, deployment smoke tests and production acceptance.
- Run checks relevant to changes. A deployment or single-node test does not establish high availability, production capacity, SSO or authorization correctness.
- Postman CLI is installed and available for HTTP API engineering work.
