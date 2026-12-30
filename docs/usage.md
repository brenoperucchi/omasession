# Using OmaSession

## Panel

Open OmaSession from the Omarchy bar. **Save now** captures the desktop immediately. **Restore session** brings back the last snapshot.

| Tab | What you can do |
| --- | --- |
| **Windows** | See what was saved, grouped by monitor and workspace. Check each window's working directory, program, or restore warning. |
| **Layout** | Preview the saved arrangement to scale, including portrait and ultrawide monitors. |
| **Saved** | Preview or restore a named session or a history snapshot. Choose **Save as** to name the current layout. |
| **Apps** | Restore Google Chrome or Ghostty on its own. The cards also control Chrome's workspace repair and whether Ghostty comes back at login. |
| **Log** | See how many windows came back, open the restore log, or prepare a bug report. |

| Layout | Saved |
| --- | --- |
| ![Layout tab](../screenshots/panel-layout.png) | ![Saved tab](../screenshots/panel-saved.png) |

| Apps | Log |
| --- | --- |
| ![Apps tab](../screenshots/panel-apps.png) | ![Log tab after a partial restore](../screenshots/panel-log.png) |

![Six windows on three monitors](../screenshots/panel-multimonitor.png)

[Panel design and implementation](PANEL.md)

## CLI

```sh
OMASESSION="$HOME/.config/omarchy/plugins/brenoperucchi.omasession/bin/omasession"
"$OMASESSION" save                          # Capture now
"$OMASESSION" save work                     # Name the current arrangement
"$OMASESSION" list                          # List named sessions and history
"$OMASESSION" restore                       # Replay the last capture
"$OMASESSION" restore work                  # Replay a named capture
"$OMASESSION" restore-app google-chrome     # Reopen Chrome windows and tabs
"$OMASESSION" restore-app ghostty           # Reopen Ghostty windows (any app id listed under Settings works)
"$OMASESSION" restore-browser google-chrome # Place Chrome windows that are already open
"$OMASESSION" status --json                  # Read the panel's session status
"$OMASESSION" layout work                    # Read saved window geometry as JSON
"$OMASESSION" resolve                        # Show the launch commands for open windows
"$OMASESSION" restores                       # List restore logs and their results
"$OMASESSION" report                         # Gather diagnostics for the latest restore
"$OMASESSION" report --restore 20261201-090000-login --issue # Prepare a report for that restore
```

Login restore uses `last`. When the desktop arrangement changes, OmaSession also keeps a `history-<time>` snapshot. It keeps each change for 15 minutes, then one per 15 minutes for two hours, one per hour for a day, and one per day for a week. Restore a history entry by using its name in the same `restore` command.

## Settings

Change settings in the panel where available, or use `"$OMASESSION" config set <key> <value>`.

| Key | Example | Effect |
| --- | --- | --- |
| `saveIntervalSec` | `30` | How often OmaSession takes a snapshot, in seconds. |
| `restoreOnLogin` | `true` | Restore the last snapshot after login. |
| `browserRepair` | `true` | Move reopened browser windows back to their saved workspaces. |
| `browserRepairChrome` | `true` | Include Chrome in workspace repair after a browser restart. |
| `restoreExcludedApps` | `"ghostty,zed"` | Apps left out of the full restore and of browser workspace repair. Comma-separated ids: `google-chrome`, `chromium`, `brave-browser`, `vivaldi-stable`, `helium`, `ghostty`, `zed`. Empty (the default) restores everything; unknown ids are rejected. If `config.json` exists but cannot be read, restore stops instead of guessing. |
| `appRestoreGhostty` | `true` | Legacy. Only read when `restoreExcludedApps` is not set; `false` excludes Ghostty. |
| `terminalPrograms` | `"nvim,btop"` | Restart these foreground terminal programs when possible. |
| `restoreOrder` | `auto` | Restore windows in slot order when the layout exposes it. Use `true` or `false` to force the setting. |
| `ghosttyAutoFolders` | `true` | Match directories to Ghostty windows that share a process on every save, only while no tab or split is open in that process, and without moving focus. Off by default. [How it works](restore-details.md#terminals) |
| `windowTimeoutSec` | `30` | Give each app launch more time to map a window. The default is 15 seconds, with a range of 5 to 120. |

Browser window and tab recovery currently uses native browser restore regardless of the `browserRestore` value.

## Troubleshooting

The **Log** tab shows each restore and the windows it placed. A browser window counts as placed once OmaSession positions it, even if the browser came back with empty tabs.

The last 20 logs live under `~/.local/state/omasession/restores/`, each with a copy of the session it replayed. The name includes the time and trigger, such as login or manual restore. Login logs also include the available journal records about the previous boot. `last-restore.log` is a copy of the latest log.

Choose **Report a problem** in the panel or run `report` in the CLI to gather a log, its session, state files, and matching journal lines. The report folder may contain window titles and local paths. **Open folder** shows that full local report. To share it, review its contents first.

The panel shows a GitHub issue draft with the restore outcome and flagged lines. The draft omits window titles and local paths. **Report on GitHub** opens the draft on GitHub so you can submit it. In the CLI, `--issue` writes the draft to `issue.md` and prints the GitHub link.
