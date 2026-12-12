# Audiobookshelf

Docker deployment reads one existing media-library subpath. The container's `/config`
and `/metadata` directories live under `app.data_path`, the sole backup/restore archive.
Deploy retains a generated root login in the instance's Vaultwarden item and creates a
book library only when no library references `/audiobooks`.

Docker on VM and LXC are supported. Native and Kubernetes adapters are outside this
implementation; no hosting form has an established technical impossibility, so
`hosting.impossible` is empty. See [hosting](../../vars/contract/hosting.md).

The [Docker installation](https://audiobookshelf.org/docs/documentation/install/docker/)
and [API reference](https://api.audiobookshelf.org/) describe the runtime and setup API.
Podcast downloads and library edits cannot write through the read-only media mount.
