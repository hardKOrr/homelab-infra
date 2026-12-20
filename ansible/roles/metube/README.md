# metube

MeTube (yt-dlp behind a paste-a-URL page) on a Docker stack host, with its PO token
provider and an optional scheduled channel sync. Defaults: [`vars/app-defaults/metube.yml`](../../vars/app-defaults/metube.yml);
settings you may change: [`config.example/apps/metube.example.yml`](../../../config.example/apps/metube.example.yml).

- **Storage.** Downloads go to `media_storage.library/<app.library_subpath>` (or
  `app.download_path`), written as `media_storage.owner`. Deploy fails naming the missing
  `media_storage` setting. State and the sync's yt-dlp archive share `app.config_path`;
  partial downloads use `app.temp_path` on the guest.
- **PO token provider.** The `pot` service publishes no port. MeTube's image already carries
  the bgutil yt-dlp plugin, and `YTDL_OPTIONS` points it at `http://pot:4416`.
- **Channel sync.** With `app.sync.channels`, a systemd timer on the host runs
  `files/channel-sync.py`, which runs the Compose `sync` service (yt-dlp with the archive
  `yt-dlp-archive.txt`, so a known video is skipped). When it downloaded something and
  `app.sync.media_server_instance` names a Jellyfin, Emby or Plex, it refreshes that
  server's library for the media path. With no channels, Deploy removes the timer.
- **Recovery.** Backup archives `app.config_path` (state and archive) and leaves the media
  out; Migrate copies a source's state directory, including a download archive, into it.
