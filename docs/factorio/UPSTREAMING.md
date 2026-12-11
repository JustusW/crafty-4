# Offering the Factorio module upstream

This branch follows the Hytale module's shape. Its merge request was accepted
upstream. Before the Factorio module can go upstream, these points need
work:

1. **Big Bucket.** Hytale's download URLs come from Crafty's Big Bucket
   (`jars.arcadiatech.org/hytale.json`, `big_bucket/hytale.py`). This module
   calls factorio.com directly (`/api/latest-releases`,
   `/download/sha256sums/`, `/get-download/...`) and the mod portal. The
   maintainers may want these endpoints served from a `factorio.json` in Big
   Bucket, so that they can be changed without a release.
2. **Translations.** Only `en_EN.json` has the new keys (`factorioWizard`,
   `serverTerm.factorio*`, `serverScheduleConfig.map_reset/update_mods`).
   Other languages fall back to English, which is accepted upstream, but
   translators should be pinged.
3. **Schedule actions.** `map_reset` and `update_mods` are added to the
   schedule editor only for `factorio` servers. The commands
   `map_reset_server` and `update_mods_server` are handled in
   `TasksManager.command_watcher`. Upstream may prefer a generic per-type
   action registry over two more `case` arms.
4. **Server start hook.** `ServerInstance.start_server` calls
   `factorio_prepare_start()` for `factorio` servers. A generic "pre-start
   hook per server type" would be cleaner if more game types follow.
5. **Ping mode `none`.** It is added to `remote_stats/ping.py` for types that
   have no query protocol. Upstream might want it to be user-selectable in
   `PING_MODES`.
6. **Credentials setting.** The new `factorio_credentials_file` key in
   `config.json` is read directly, because `Helpers.get_setting` logs an error
   for a missing key. Upstream would add it to `config.json`'s defaults and to
   the Panel Config page, which should show a path and never a value.
7. **Docker.** The image and `docker-compose.yml.example` do not expose UDP
   34197. Add `- "34197:34197/udp"` next to the Hytale range.
8. **Windows / ARM.** The installer downloads `linux64` only. factorio.com
   also publishes `linux-arm64` headless builds, but has no Windows headless
   build. Upstream should hide the wizard tab on Windows hosts, and pick the
   arm64 build on aarch64.
9. **Import from zip.** Other server types have this. Factorio does not yet.
10. **Changelog.** Add an entry to `CHANGELOG.md`, and follow the MR template
    in `.gitlab/merge_request_templates`.

Things that should stay as they are:

- The token never goes into the server directory, a command line or a log.
- Map archives are kept forever.
- The start is refused with a reason instead of crash-looping on a mod
  mismatch.
