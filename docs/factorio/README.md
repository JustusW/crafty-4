# Factorio servers in Crafty

This module runs the Factorio headless server the way Crafty runs Minecraft
servers: you get the web console, logs, start/stop/restart, autostart, crash
detection, backups, schedules and the Update Center. On top of that it has
Factorio-specific features:

- **Install and update.** The headless server is downloaded from factorio.com.
  The headless build needs no login. You can pin the version.
- **Mods.** Mods can come from the mod portal or as zip files. Every zip is
  validated before it is used.
- **Weekly map reset.** The old map is archived and every archive is kept.
- **Public listing.** The server can be listed in the in-game server browser.

## Creating a server

Open *Create New Server* and choose the **Factorio** tab. The wizard asks for:

| Field | Meaning |
|---|---|
| Factorio version | `stable` (factorio.com's stable channel), `experimental`, a series such as `2.0` (the newest 2.0.x), or an exact version such as `2.0.77` |
| Game port (UDP) | default `34197` |
| Name in the server browser, description, max players, game password | written to `config/server-settings.json` |
| List in the public server browser | needs the factorio.com credentials (Panel Config > Factorio, see below) |
| Mods | names of mods to fetch from the portal, one per line. Pin a version with `name==1.2.3` |
| Expansion | enables or disables `space-age`, `quality` and `elevated-rails` |
| Weekly map reset | day and time (in Crafty's timezone), and whether every new map gets a new random seed |

When you create the server, Crafty downloads the pinned version, checks its
SHA-256 against factorio.com's published sums, and unpacks it. Crafty also
creates a **"Weekly map reset" schedule**. This is an ordinary Crafty schedule,
so you can see it, edit it, disable it or run it from the *Schedules* tab.

The first start creates the map.

## Files in the server directory

```
factorio/                  headless build; replaced on update, nothing else is
config/server-settings.json  name, description, visibility, password, ...
config/map-gen-settings.json optional: map generation for new maps
config/map-settings.json     optional: map settings for new maps
config/examples/           the installed version's example configs (refreshed
                           on every install). Copy one to config/ to customise
config/config.ini          generated on every start (write-data = this folder)
crafty-factorio.json       module settings (below)
saves/                     the current map and its autosaves
mods/                      mod zips + mod-list.json
mods-incoming/             drop folder for mod zips (see Mods)
map-archive/<timestamp>/   every map that a reset replaced, kept forever
factorio-current.log       Factorio's log (Crafty's "Logs" tab)
```

`crafty-factorio.json`:

```json
{
  "factorio_version": "2.0",
  "mods": [{"name": "Hive_Mind_Reworked", "version": null, "enabled": true}],
  "mod_update_policy": "on_reset",
  "expansion_enabled": true,
  "reset": {"new_seed": true}
}
```

- `factorio_version` is the version pin. To change versions, edit it and run
  *Update Center → Update*. Saves, mods and configs are kept.
- `mods` lists the portal mods. Each entry is either `{"name", "version",
  "enabled"}` or a bare name. Setting `"enabled": false` also disables a mod
  that was uploaded as a zip.
- `mod_update_policy` controls when portal mods are updated:
  - `on_reset` (default): portal mods are updated at each map reset and when
    you click *Update mods*.
  - `on_start`: also at every start.
  - `manual`: only when you click *Update mods*.

  In every mode, a start fetches configured mods that are missing, but it
  never updates mods in the middle of a map.

## Mods

There are two ways to add mods. Both go through the same checks.

1. **Mod portal.** Configure the mod by name in the wizard or in
   `crafty-factorio.json`. Crafty fetches the newest release built for the
   installed Factorio version, or the pinned version, together with its
   required dependencies. Crafty verifies the portal's SHA-1 checksum. This
   needs the factorio.com credentials.
2. **Zip upload.** Upload `name_version.zip` with Crafty's *Files* tab into
   `mods/`. Or, as the admin on the host, copy it into `mods-incoming/`. On
   the next start, map reset or *Update mods*:
   - A valid drop is moved to `mods/`. If an older version of the same mod is
     there, it is moved to `mods-incoming/replaced/`.
   - An invalid drop is moved to `mods-incoming/rejected/`.

   Nothing is deleted.

A zip is valid when all of the following hold:

- it contains exactly one top folder;
- that folder has an `info.json` with a name, an `x.y.z` version and a
  `factorio_version`;
- the file is named `<name>_<version>.zip`;
- it has no unsafe paths.

A newly found valid zip is enabled in `mod-list.json` unless
`crafty-factorio.json` disables it. `base` is always enabled. The expansion
mods follow the `expansion_enabled` setting.

**Before every start**, Crafty checks each enabled mod's `factorio_version`
and dependencies against the installed server. If anything is wrong, the start
is refused and the terminal says why. For example:

> Cannot start: Mod Hive_Mind_Reworked 0.12.0 is made for Factorio 2.0, but
> the server runs 2.1.25. Pin Factorio to 2.0, use a mod version made for this
> Factorio, or disable the mod.

Because of this check, Factorio does not crash in a loop under crash detection.

## The factorio.com credentials (secret)

Only two features need a factorio.com account: downloading mods from the
portal, and listing the server publicly. Without the credentials,
everything else works, the server starts unlisted, and players join by
address.

1. Enter them in the panel. As a superuser, open **Panel Config > Factorio**,
   enter the factorio.com username and token, and click **Save**. You find
   the token on factorio.com under your profile. Use the token, not the
   password.

   - The page shows the username and only whether a token is set. The token
     field is never pre-filled; **Replace token** opens an empty field for a
     new one. Saving with an empty token field keeps the stored token, so the
     username can be changed alone.
   - **Clear credentials** deletes the stored credentials.
   - Only superusers (including a superuser's full-access API key) can see,
     save or clear them. The route is
     `/api/v2/crafty/config/factorio_credentials/` (`GET`, `PATCH`
     `{"username", "token"}`, `DELETE`). From the browser it requires
     Crafty's XSRF token, like the other panel forms.
   - Saves and clears go to the audit log with the username, never the
     token.

2. Storage. The panel writes a JSON file, which stays the storage format:

   ```json
   {"username": "<factorio.com username>", "token": "<factorio.com token>"}
   ```

   It is written atomically (temporary file in the same folder, then one
   rename) and has mode 0600 from the moment it exists. Writing the file by
   hand still works, but is no longer needed.

3. Where the file lives. Crafty reads and writes it in this order:
   - the `CRAFTY_FACTORIO_CREDENTIALS` environment variable;
   - `"factorio_credentials_file"` in `app/config/config.json`;
   - `app/config/factorio-credentials.json`.

   The panel shows the path it uses. Crafty never reads the location from
   the server directory, because anyone with file permissions for the server
   can edit that directory.

4. If group or others can read the file (for example after it was edited by
   hand), Crafty tightens it to 0600 itself and logs one INFO line,
   `tightened <path> to 0600`. If Crafty may not change the mode because
   another user owns the file, it shows a WARNING with the reason in the
   server terminal and still uses the file. A loose file mode never switches
   a feature off. A file that cannot work is reported in the terminal and on
   the panel page with the exact reason, and the listing stays off:
   unreadable, invalid JSON, or a missing or empty username or token.

How the token is protected:

- It is never written into the server directory. That also keeps it out of
  backups and the file manager. Factorio reads a runtime copy of
  `server-settings.json` that Crafty renders before every start into
  `app/config/factorio/<server id>/server-settings.json`, with mode 600 in a
  700 folder. Only the path of that copy is on the command line.
- If the start command is edited to point `--server-settings` inside the
  server directory, Crafty does not inject the credentials and turns the
  public listing off.
- No response, page, audit entry or error message contains the token.
  Invalid input is rejected with fixed messages that do not quote it.
- Every Crafty log handler masks the token as `***`. This includes urllib3's
  debug lines for portal downloads. Errors from portal requests are reported
  without the URL.
- `username`, `password` and `token` keys in the editable
  `config/server-settings.json` are ignored.

## Weekly map reset

The reset runs as the schedule action **"Factorio: map reset"**. It also runs
when you click **Reset map** on the terminal page, which asks for confirmation.
It works like this:

1. If the server is running, Crafty stops it with `/quit`, which saves the map.
   If the server does not stop, the reset is aborted and nothing is moved.
2. Every save in `saves/` (the map and its autosaves) is moved to
   `map-archive/<timestamp>/`. Archives are never deleted.
3. Portal mods are updated, depending on `mod_update_policy`. Dropped zips are
   taken in.
4. Crafty runs the mod check. If it finds a problem, the reset stops here: the
   map is archived, but no new map is created and the server stays stopped.
   The terminal says why.
5. A new map is created with `--create`, using `config/map-gen-settings.json`
   and `config/map-settings.json` if they exist. If `reset.new_seed` is set,
   the map gets a new random seed.
6. If the server was running before, it starts again.

There is also a schedule action **"Factorio: update mods"**, which matches the
*Update mods* button.

## Networking

Open the game port (UDP 34197 by default) in the firewall. Crafty's web UI
needs nothing new. To bind a specific address, append `--bind <ip>` to the
start command in *Config*.

## Not covered (yet)

- The player list in the stats panel. Factorio has no query protocol that
  Crafty could ping. The header shows the installed version and the
  name/description from `config/server-settings.json` instead. The console
  command `/players` works.
- Importing an existing Factorio server from a zip. Instead, create a server
  and copy the save into `saves/`.
- The `[Crafty]` messages from a reset scroll out of the terminal when the
  server restarts, because Crafty clears the terminal on start. They stay in
  Crafty's log.
