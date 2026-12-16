# OmaSession

[![Built for Omarchy](https://raw.githubusercontent.com/tcballard/omarchy-badges/85f859029e236e784e7b05ada6dbe73506d07a91/badges/v1/built-for-omarchy.svg)](https://github.com/tcballard/omarchy-badges)

OmaSession reopens your windows after a reboot, logout, or crash and puts them back on their workspaces and monitors in Omarchy 4.

## What comes back

| Apps and tools | Support | What you get |
| --- | --- | --- |
| **Browsers** | Chrome, Chromium, Brave, Vivaldi, Helium | Windows and tabs through each browser's own session restore. |
| **Web apps** | Omarchy web apps and Chromium app windows | A separate app window for the saved site. |
| **Terminals** | Ghostty, Foot, Kitty, Alacritty | Windows reopen in their working directories when OmaSession can identify them. |
| **Terminal sessions** | tmux, Claude Code | Reattach to tmux and resume Claude Code in a supported single-pane session. |
| **Terminal programs** | Neovim, btop, and other opt-in programs | Restart the foreground programs you selected. |
| **Desktop apps** | Zed, Files (Nautilus), and other apps with a launch command | Reopen app windows. OmaSession also places project windows Zed reopens on startup. |
| **Desktop layout** | Multiple monitors, floating windows, Dwindle, and ordered layouts | Return windows to their workspaces and rebuild supported tiling layouts. |

![OmaSession panel showing saved Zed, Ghostty, Foot, and Chrome windows](screenshots/panel-windows.png)

Use the panel to see what was saved, preview the layout, or restore a named session from history. [Using OmaSession](docs/usage.md)

## Install

```sh
omarchy plugin add https://github.com/brenoperucchi/omasession --enable
```

The plugin sets up automatic snapshots and restores at login. [Installation and removal](docs/install.md)

### Browser policy

If Chrome opens welcome pages while restoring, see the [one-time Chrome setup](docs/install.md#chrome-setup).

## What's next

| Feature | Status |
| --- | --- |
| **Hyprland tab groups** | In review. Restore grouped windows as one Dwindle tile. [PR #24](https://github.com/brenoperucchi/omasession/pull/24) |
| **Nautilus folders** | Under consideration. Reopen Files in the folders that were open. |
| **Codex conversations** | Under consideration. Resume a saved Codex conversation from a terminal. |

## Documentation

- [Panel, CLI, settings, and troubleshooting](docs/usage.md)
- [Restore behavior, supported apps, and limits](docs/restore-details.md)
- [Dwindle reconstruction and testing](docs/tiled-layout.md)
- [Architecture and lab results](docs/DESIGN.md)
- [Changelog](CHANGELOG.md) · [Releases](https://github.com/brenoperucchi/omasession/releases)

[OmaBackup](https://github.com/brenoperucchi/omabackup) backs up Omarchy's dotfiles and configuration.

[MIT License](LICENSE)
