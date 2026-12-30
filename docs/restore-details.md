# What OmaSession restores

OmaSession uses the Hyprland Lua interface on Omarchy 4. See the [architecture and lab measurements](DESIGN.md) for the original Hyprland 0.56.2 comparison and the rationale behind the design.

## Applications

OmaSession resolves a launch command from the app's desktop entry, the systemd scope for a Flatpak, or the running process. The panel shows when it could not find a launch command for a window. [Resolver design and desktop test](plans/003-command-resolver.md)

Some apps reopen their own windows when started. OmaSession matches windows Zed reopens to the saved projects by title and places them on their workspaces. Files (Nautilus) can reopen on its workspace. Restoring the exact folder remains under consideration.

## Terminals

OmaSession restores working directories for Ghostty, Foot, Kitty, and Alacritty when it can identify a window's shell and directory. If Ghostty shares a process across several windows, use a named save to match each shell to its window.

```sh
OMASESSION="$HOME/.config/omarchy/plugins/brenoperucchi.omasession/bin/omasession"
OMASESSION_GHOSTTY_SURFACES=all "$OMASESSION" save ghostty-work
```

That lookup can activate a tab or split and temporarily move focus. It runs for the requested save. When a directory is ambiguous, the saved command leaves out the working directory.

To match them on every save, including the timer's, turn on the automatic lookup.

```sh
"$OMASESSION" config set ghosttyAutoFolders true
```

It asks Ghostty only while the shared process has exactly as many shells as windows, so that no window has a second tab or split to select. While it asks, about a second in total, it switches Hyprland's `misc:focus_on_activate` off and then back on. The answers are kept. When a window closes with its shell, only its entry is dropped; when a new one opens, every shell is asked about again. While a tab or a split is open in that process, or once the quick terminal has been used and its shell is alive, its windows are saved without a directory. A save within two seconds of a new shell can still use the previous answers. If an answer does not fit, all of them are dropped, and after three failed tries OmaSession waits for the set of windows and shells to change.

Some limits remain. When a window's command has exited, a tab elsewhere can make the numbers match, and the lookup may select that tab before it drops the result. If shells trade places between open windows and every temporary tab closes again between two saves, the old places are kept. If the focused window's command has exited while the quick terminal has a shell, that window can be saved with the quick terminal's directory. A window rule that sets `focus_on_activate` for Ghostty overrides the option, so the lookup can move focus. It stops when that happens, and tries at most three times for the same windows and shells. The windows it asks about stay marked urgent until you focus them. If the lookup is killed outright, `misc:focus_on_activate` stays off until Hyprland reloads its config. `OMASESSION_GHOSTTY_SURFACES=all` on a manual save still runs the full lookup.

A Foot or Kitty window running a tmux client can reattach to its saved tmux session. In a supported single-pane session with an available transcript, OmaSession can reopen Claude Code in the same conversation. [tmux recovery design](plans/005-tmux-session-recovery.md)

To restart a foreground program in Ghostty, Foot, or Kitty, opt in to it by name.

```sh
"$OMASESSION" config set terminalPrograms "nvim,btop"
```

The program runs inside your shell. When several Ghostty windows share a process, OmaSession uses window titles to match foreground programs in this mode. The manual Ghostty lookup described above recovers working directories.

## Browsers

Chrome, Chromium, Brave, Vivaldi, and Helium use their own session restore to open saved windows and tabs. OmaSession can request restore for active profiles and place the windows it gets back. Reopening a Chromium web app uses the saved site and launcher information. [Browser recovery experiments](plans/001-RESULTADO.md)

- **Chrome and Chromium.** When Omarchy closes windows one by one during a reboot, the browser can drop all but its last window from the session. OmaSession can repair the saved session before launching, keep the original copy, and log the result. [Session file repair](plans/008-chrome-session-close-all.md)
- **Chrome startup pages.** The [optional managed policy](install.md#chrome-setup) keeps these pages from taking over the first launch after an update.
- **Helium.** Use the native restore for one launch when the launcher or flags leave the default profile uncertain. In that case OmaSession leaves the profile files alone and uses the browser's own profile selection.
- **Restarts during a login.** The snapshot timer can put reopened browser windows back on their saved workspaces. Chrome and Chromium placements were tested in the lab. See [browser repair settings](usage.md#settings).

## Layouts

OmaSession places windows on their saved workspaces and monitors and restores floating geometry. Dwindle reconstruction also rebuilds split directions and proportions. It needs the complete compatible workspace, since an app-only restore cannot reconstruct part of a shared tile layout. [Dwindle requirements and tests](tiled-layout.md)

A Hyprland tab group counts as one Dwindle tile. The snapshot records the tab order, the active tab, and the group bar inset. When the live tabs already match, restore selects the saved tab and sets the group lock in place, and it reorders tabs that match in a different order. If Hyprland refuses a change that would rebuild a live group, restore leaves the group together and reports a partial restore.

Some Lua layouts fill slots in the order windows arrive. OmaSession can stage windows on a hidden workspace and move them back in saved order. For custom Lua layouts, define a global `window_slot_order()` that returns JSON such as `{"3": ["0xaddr", "0xother"]}` from the workspace's `ctx.targets`. In automatic mode, OmaSession uses this when the function is available. `restoreOrder true` can force the order from the client list. If an interrupted restore leaves windows staged, the next restore releases them and the save timer preserves the previous snapshot in the meantime.

## Snapshot checks

OmaSession stages the window list and checks it against the same capture before replacing the last snapshot. It keeps the previous snapshot when a save is refused. The guard tests cover empty or incomplete captures and interruptions during publication.

The lab has exercised full reboots, terminal programs in Ghostty, Foot, and Kitty, and the save and restore CLI. Chrome and Chromium profile and web app recovery were tested in the lab. Brave and Vivaldi have restore integrations. The [0.6.6 release](https://github.com/brenoperucchi/omasession/releases/tag/v0.6.6) includes Helium validation and the related contributions.
