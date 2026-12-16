# Install and remove OmaSession

## Install

```sh
omarchy plugin add https://github.com/brenoperucchi/omasession --enable
```

When the Omarchy shell loads the plugin, OmaSession enables the user snapshot timer and adds a marked restore command to `~/.config/hypr/autostart.lua`. Setup runs again at shell startup and updates what is missing or out of date. It honors a deliberately disabled timer, a removed login command, or an earlier uninstall. To set it up again after uninstalling, run `omasession install` using the CLI path below.

The timer and login command run only while the plugin is enabled. OmaSession uses `python3`, `jq`, and `hyprctl`, which ship with Omarchy. It uses `tmux` when a saved terminal runs a tmux client.

The plugin directory holds the CLI. To run it from a shell, set this variable first.

```sh
OMASESSION="$HOME/.config/omarchy/plugins/brenoperucchi.omasession/bin/omasession"
```

[Panel and CLI guide](usage.md)

## Chrome setup

Chrome can open its welcome or update pages before it restores the previous session. To set the startup policy, run this one-time command as a user with `sudo` access.

```sh
printf '%s\n' '{"RestoreOnStartup": 1, "PromotionalTabsEnabled": false, "DefaultBrowserSettingEnabled": false}' \
  | sudo install -D -T -m 644 /dev/stdin /etc/opt/chrome/policies/managed/omasession-no-promo.json
```

The file applies machine-wide. This command creates its directory if needed and replaces an existing file at that name. The `-T` option treats the destination as a file. Chromium can restore its session without this Chrome setup.

For another Chromium-based browser, use the same content and name in its managed policy directory. The CLI can list the paths it checks.

```sh
"$HOME/.config/omarchy/plugins/brenoperucchi.omasession/bin/browser-setup" --list-paths
```

| Browser | Directory |
| --- | --- |
| Chromium | `/etc/chromium/policies/managed/` |
| Brave | `/etc/brave/policies/managed/` |
| Vivaldi | `/etc/vivaldi/policies/managed/` |
| Microsoft Edge | `/etc/opt/edge/policies/managed/` |

[Browser restore behavior](restore-details.md#browsers)

## Remove

Run the CLI uninstall command while the plugin directory is still available.

```sh
OMASESSION="$HOME/.config/omarchy/plugins/brenoperucchi.omasession/bin/omasession"
"$OMASESSION" uninstall
omarchy plugin remove brenoperucchi.omasession
```

The CLI disables the snapshot timer, removes its systemd units, and removes the login command it added. It also prints the removal command for any browser policy file it finds. Run that command if you installed the policy and want to remove it. Your saved sessions remain under `~/.local/share/omasession/`.
