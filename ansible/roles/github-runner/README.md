# github-runner

Self-hosted GitHub Actions runners on Docker, from the image GitHub publishes. One container
per runner, named `<instance>-<repository>-<n>`, for each repository in `app.repositories`
(`repository: owner/name`, `runners` defaulting to 1, optional `labels`). A runner carries no
default labels: only the instance name and its repository's labels.

- **Token.** `github_token` lives only in Vaultwarden item `homelab-infra/apps/<instance>`:
  a fine-grained token with Administration read and write on every listed repository. Deploy
  fails naming the first repository the token cannot create a registration token for.
- **State.** Each runner keeps its credentials and the labels it registered with in `/opt/<instance>/runners/<name>`. A Deploy
  registers a runner only when those are missing, its labels changed, or GitHub no longer lists it, so a second
  Deploy changes nothing. A runner dropped from the config, or numbered above its count, is
  deleted from GitHub and the host.
- **Ownership.** Only names exactly `<instance>-<repository>-<number>` are ever deleted;
  other runners on the repository are left alone. A repository lists at most 100 runners.
- **Remove App** deletes the instance's runners from GitHub (`remove-unwire.yml`); the shared
  GitHub calls are in [`tasks/app-wiring/github-runner-*.yml`](../../tasks/app-wiring/).
- Jobs run in the runner container with no Docker socket, so workflows needing Docker
  need a different hosting method (they follow later).
