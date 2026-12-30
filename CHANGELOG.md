# Changelog

User-visible changes to OmaSession are recorded here. Marketplace verification
is a separate process tied to the exact repository commit in its verification
request.

## 0.6.11 (2026-12-30)

- Restore checks more carefully that a browser is closed before it rewrites the profile. It used to look for the profile's path in the running browser's command line, so a browser started on the same profile through a link or another spelling of the path was missed. It now compares the folders themselves, and skips the repair when it cannot tell whether the profile is in use. In that case some windows may not come back. A browser running on a separate data directory still does not block the repair. Thanks to HANCORE-linux for the report in the marketplace review.

## 0.6.10 (2026-12-30)

- Restore no longer rewrites browser state through a link. If a profile folder, its `Preferences`, its `Sessions` folder or the newest session file is a symbolic link, it is left as it is and the restore log says so, because the link could point into another profile. Tabs and windows of a linked profile may not come back. A browser data directory that is itself a link still works. Thanks to HANCORE-linux for the report in the marketplace review.

## 0.6.9 (2026-12-22)

- Restore no longer guesses when `config.json` exists but cannot be read. A broken or oversized file used to count as an empty exclusion list, so an app you had switched off could reopen, and a browser's closed profile could be edited by the replay. Now the restore stops with an error before it starts, and a login restore is not used up, so you can fix the file and run `omasession restore`. A missing config still means first run defaults, `restore-app <id>` still works because you asked for that app, and saving keeps going but skips browser repair until the file is readable. An empty file and a JSON value that is not an object count as unreadable too. The Apps tab says when this happens and pauses its switches, since the list it would show is unknown. Thanks to HANCORE-linux for the report in the marketplace review.

## 0.6.8 (2026-12-21)

- The Apps tab lists every installed app OmaSession can restore (Chrome, Chromium, Brave, Vivaldi, Helium, Ghostty, and Zed). Each one has a switch, on by default. Turn one off and it stays out of the session restore, and a browser stays out of workspace repair. Each app also has its own button to reopen only its windows. The choice is saved as `restoreExcludedApps`, a comma separated list, and `appRestoreGhostty=false` still counts until you set that key. The separate Chrome repair switch is gone from the panel. `browserRepairChrome` still works from the config file.

- The panel qualifies its colors as `Commons.Color`, which Omarchy 4.5 and later need now that Qt 6.12 has its own `Color` type.

- If `config.json` cannot be read, restore now says so and brings back every app. `restoreExcludedApps` can also be written by hand as a JSON list of ids.

## 0.6.7 (2026-12-17)

- Hyprland tab groups come back as one tile. A snapshot records each group's tab order, the front tab, and whether the group is locked. Restore rebuilds the group before the Dwindle splits, so the group counts as a single tile. When the live tabs already match, restore only selects the saved tab and sets the lock, and tabs in a different order are put back in the saved order. If a live group holds a window outside the restore, the group stays together and the restore reports a partial result. Thanks to [Eric Eilebrecht](https://github.com/ericeil). [PR #24](https://github.com/brenoperucchi/omasession/pull/24)

- The README is shorter and leads with the support table. Install, usage, and restore details have their own guides under `docs/`.

Thanks also to [Rima Sayan](https://github.com/rima-sayan) and [Pier Carlo Cadoppi](https://github.com/cad0p) for their work in 0.6.6.

## 0.6.6 (2026-12-13)

- Omarchy's floating menu terminals are skipped on save and restore, including in older snapshots. An update or installer left open at shutdown no longer runs again during session restore. Thanks to [Pier Carlo Cadoppi](https://github.com/cad0p) for the report. [Issue #22](https://github.com/brenoperucchi/omasession/issues/22) · [PR #23](https://github.com/brenoperucchi/omasession/pull/23)

- Set `windowTimeoutSec` to give slow apps more time to open a window. The default is 15 seconds, and values from 5 to 120 are accepted. Thanks to [Rima Sayan](https://github.com/rima-sayan). [PR #15](https://github.com/brenoperucchi/omasession/pull/15)

- Helium now uses its native session restore for windows and tabs. When OmaSession cannot verify the default profile, it asks Helium to restore once and leaves its profile files alone. Thanks to [Pier Carlo Cadoppi](https://github.com/cad0p). [PR #17](https://github.com/brenoperucchi/omasession/pull/17)

- A manual save can recover directories from multiple Ghostty windows that share a process. The lookup can move focus or select a tab, so scheduled snapshots skip it. Thanks to [Pier Carlo Cadoppi](https://github.com/cad0p). [PR #19](https://github.com/brenoperucchi/omasession/pull/19)

## 0.6.5 (2026-12-10)

- When Zed and other apps reopen their own windows on startup, OmaSession matches those windows by title and returns them to their saved workspaces. This keeps a second Zed launch from opening an empty project window. After the first window appears, OmaSession waits up to 15 seconds for the rest. It moves on once the expected windows are open or three seconds pass without a new window. Thanks to [Pier Carlo Cadoppi](https://github.com/cad0p) for the fix and the reboot test. [PR #21](https://github.com/brenoperucchi/omasession/pull/21)

## 0.6.4 — 2026-12-02

- Saving a session no longer risks stalling on the file where Claude Code keeps a terminal's conversation id. The file is now opened without following symlinks or waiting on a pipe, checked as a plain file of the expected size, and read up to a fixed limit. If it is anything else, the terminal is saved without a conversation, as before. Before, a pipe in its place could block the read until the save timed out. Found in the marketplace review of 0.6.3.

## 0.6.3 — 2026-11-26

- Chrome windows come back with their tabs more often after a reboot from the menu. Omarchy closes the windows one by one at shutdown, and Chrome can leave a record for a tab that has no window between those closes. The repair that undoes the closes took that record for activity after the shutdown and stopped early, so only the last windows were reopened. It now ignores the record. On a saved session where the repair used to bring back two of five windows, it now brings back all five.
- A terminal that runs tmux comes back with the Claude Code conversation it held. The save records which conversation the pane had open, and the restore reopens it with `claude --resume` in the same pane. The command carries only the conversation id and the folder, so a flag such as `--dangerously-skip-permissions` is never copied from the old process. The restore log says which conversation was resumed.
- That only covers a tmux session with a single pane running Claude Code. A session with several panes, a pane under Herdr, and terminals running anything else (ssh, python, a plain shell) reopen at their folder, as before. Codex, kitty and a foot without tmux are not covered yet.
- The button that opens the GitHub issue draft in **Report a problem** now reads **Report on GitHub** instead of **Open on GitHub**.

## 0.6.2 — 2026-11-03

- **Report a problem** no longer opens the GitHub link right away. The panel
  first shows the title and text the issue would start with, and the link
  opens only when you press **Open on GitHub**, since opening it already hands
  that text to GitHub and your browser history.
- The bug report no longer carries a failed terminal's folder or program, the
  error text of a step that failed, the name of a session you named yourself,
  or the free text of a journal line, since any of them can name a project or
  a file. It still says whether the folder and the program were saved, whether
  the folder was gone, and when and how the previous boot was shut down.

## 0.6.1 — 2026-11-03

- A restore on Hyprland 0.57 no longer stops after the browsers. 0.57 leaves
  the workspace number out of a window parked on the restore's staging
  workspace, and the restore crashed on that window, so no terminal or other
  app was opened. Thanks to @dmkenney (#10).
- Saves leave out omasnap's screenshot preview and a nested Hyprland's window.
  Before, a preview open during a save was relaunched at login. Thanks to
  @dmkenney (#11).

## 0.6.0 — 2026-11-02

- Each restore keeps its own log in `~/.local/state/omasession/restores/`
  instead of overwriting `last-restore.log`, so a manual restore no longer
  erases what the login restore did. The log records what started the restore,
  the session it replayed (a copy is kept next to it), the last save, Chrome's
  profile state before the restore touched it, and the folder and program saved
  for each terminal it opened. A login restore also records how the previous
  boot ended. The newest 20 are kept, and `last-restore.log` is now a copy of
  the latest one.
- `omasession report [dir]` gathers the latest restore log, its session, the
  state files and the journal lines from this boot and the previous one into a
  single folder.
- The panel's Chrome and Ghostty cards moved to an **Apps** tab next to
  Windows, Layout and Saved, so the panel is shorter and the tabs sit right
  under the summary.
- A new **Log** tab lists the kept restores with how many windows each one
  placed and the lines worth reading first. When the latest restore had
  problems, the tab gets a dot and the header says so. From there you can open
  the full log or report a problem, which gathers the report and opens a
  GitHub issue with the outcome filled in for you to review and send.
- `omasession restores [--json]` lists the kept restores. Each restore also
  writes a short `result.json` next to its log. `omasession report` takes
  `--restore <name>` to pick one and `--issue` to prepare the bug report.
- `omasession help` lists every command again. `uninstall` and `config` had
  been cut off.

## 0.5.1 — 2026-10-27

- `omarchy plugin add ... --enable` is now the whole install. The plugin
  declares a service that the shell starts once, and it sets up the snapshot
  timer and the login restore line that used to need a separate `omasession
  install`. It runs at every shell start and changes only what is missing or
  out of date. A login line you deleted stays deleted, a timer you disabled
  in systemd stays off, and nothing is set up again after `omasession
  uninstall`, including when those were done under 0.5.0. Requested in the
  Omarchy plugin marketplace review.
- A disabled plugin no longer saves or restores. The timer now runs `save
  --if-enabled`, and the login restore checks the same thing: whether
  omarchy-shell has the plugin enabled. The manual commands still work.
- After `omarchy plugin remove` without `uninstall`, the timer and the login
  line are inert instead of failing. Both units carry
  `ConditionPathExists`, and the login line checks that the CLI exists. A
  line written by an earlier version gets that check in place, keeping the
  path it names.
- The login restore runs once per Hyprland instance. A second login line in
  autostart.lua, such as one for a development checkout next to the
  installed plugin, does nothing.
- The panel says when automatic save is off: the plugin is not enabled, or
  the snapshot timer is not running.

## 0.5.0 — 2026-10-22

- The panel has three tabs. **Windows** is the old list. **Layout** draws the
  screens to scale from the saved monitor geometry (position, size, scale,
  rotation) with each workspace's windows where they sit, so an ultrawide, a
  row of monitors or a portrait screen all look like themselves. **Saved**
  lists named sessions and the history with Preview and Restore, plus Save as.
  New `omasession layout [name]` gives the panel that geometry as JSON.
  Contributed by @dmkenney in #5.
- Browser app windows are named for their desktop entry or site ("X", not
  "Com Profile 4"), and a terminal saved with its program shows "runs btop"
  instead of "directory not recoverable". Contributed by @dmkenney in #5.
- A history of earlier sessions. Each save of `last` is also kept as
  `history-<time>` when the desktop's shape changed (windows, workspaces,
  slots, commands; not titles), thinned to every change for 15 minutes, one
  per 15 minutes for 2 hours, one per hour for a day and one per day for a
  week. `omasession list` shows them with named sessions (`omasession save
  <name>`); `omasession restore <name>` brings any back. Contributed by
  @dmkenney in #5.
- Every browser profile that had a window comes back, not only Default. The
  save records the browser's open profiles (Local State
  `last_active_profiles`); restore marks each as cleanly closed and launches
  each with `--profile-directory`. Before, only Default reopened and the other
  profiles' windows were lost or came back empty. The Chrome and Chromium
  close-all repair runs on each profile's session, and all of them together
  never reopen more windows than the save had. A single profile starts at
  once; with several, the rest are handed over as soon as the browser shows
  its first window. Contributed by @dmkenney in #9.
- Browser app windows (`--app=URL`, including Omarchy's web apps) reopen on
  their own profile and URL, rebuilt from the window class
  (`brave-x.com__-Profile_4`, or `chrome-x.com__-Default` for both Chrome and
  Chromium). The browser to start comes from the window's process. Before,
  they were saved with the browser's shared command line and reopened as a
  normal browser window. Contributed by @dmkenney in #9.
- A terminal can come back running the program it had open instead of a bare
  shell. List programs with `terminalPrograms` (for example `nvim,btop`);
  only listed ones are relaunched, since rerunning whatever was in the
  foreground could repeat a build or a delete. When one Ghostty process
  serves several windows, each program goes to the window whose title names
  it, then by elimination. Works with Ghostty (`-e`), foot and kitty (`--`).
  The program runs inside your shell, so it finds what your shell config puts
  on PATH and quitting it leaves you at a prompt. Contributed by @dmkenney in
  #5.
- Windows come back in their slots on Lua layouts and other layouts that
  place windows by arrival order. Restore opened each window onto its
  workspace in snapshot order, so those layouts put windows in the wrong
  slots, and a swapped window came back unswapped. Each window's position in
  its workspace is now saved; during restore, windows wait on a hidden
  workspace and then move in that order. A Lua config can report the real
  slot order through a global `window_slot_order()` (see the README).
  Ordering runs only when that function exists, so Dwindle and Master users
  see no change; `restoreOrder true` or `false` overrides that. A save taken
  while windows are parked is skipped, so `last` never loses them.
  Contributed by @dmkenney in #8.

## 0.4.1 — 2026-10-21

- The session panel shows window titles, commands and error messages as plain
  text. A saved window title containing markup, such as an image tag, could
  make the panel load a remote image when it was opened. Reported in the
  Omarchy plugin marketplace review.
- Chromium and Electron windows saved through the /proc cmdline fallback now
  restore. Their rewritten process title was saved as one quoted word, and
  uwsm failed with `Path "<whole command line>" does not exist!`.
  Contributed by @paracycle in #4 (#3).

## 0.4.0 — 2026-10-21

- Restores Dwindle tiled layouts from the saved window geometry. After the
  windows come back, OmaSession rebuilds the split tree and checks the result
  against the snapshot. Contributed by @Tech0001 in #2; requirements and limits
  are in `docs/tiled-layout.md`.
- Chrome and Chromium now bring back every window after a reboot, shutdown or
  logout from the Omarchy menu. The menu closes windows one at a time, Chrome
  kept only the last one, and the restore filled the rest with empty windows.
  OmaSession now undoes those closes in the session file before launching the
  browser, keeps the original file aside and logs the decision in
  `last-restore.log`.
- A cleanup step that fails after a tiled layout was rebuilt and verified, such
  as handing focus back to a window that is gone, is reported as a warning
  instead of a failed restore.

## 0.3.1 — 2026-09-20

- Added separate **Restore App Windows** cards for Google Chrome and Ghostty,
  with independent app toggles.
- Added native browser app restoration: the Chrome card can ask Chrome to
  restore its saved windows and tabs, then apply the saved Hyprland workspace
  placement.
- Preserved the separate repair path for Chrome windows that are already open,
  while making exact browser-title matches win before approximate matches.
- Improved restore behavior when a browser title sidecar is unavailable and
  made the panel/status fallback safer when an auxiliary read fails.
- Added the isolated Chrome restart diagnostic and expanded coverage for the
  browser restore and panel commands.

## 0.3.0 — 2026-09-17

- Added the Chrome automatic browser-repair toggle.
- Documented OmaBackup as the companion project for restoring Omarchy's dotfiles
  and configuration.
