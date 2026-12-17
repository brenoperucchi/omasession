"""Hyprland tab groups: one tile, several windows, one of them in front.

A group's window addresses die with the process, so a snapshot stores a
group number that means something only inside that file, plus each member's
tab index and which member is in front. Restore builds the group again with
the windows it actually got back.

`group.toggle` on a member destroys the whole group. Creating one is a
toggle on an ungrouped window, then `HL.Group:add` at a 1-based index.
`hl.dsp.group.lock` is Hyprland's global group lock. The lock stored on a
tab is the per-group one, set with `group.lock_active` on the focused window.

When the live tabs are already in the saved order, restore selects the front
tab and sets that per-group lock without removing anyone. A rebuild Hyprland
rejects leaves the existing group together: the global lock allows
`group:remove` and then refuses `group:add`.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import subprocess


SUCCESS = "omasession-groups-ok"
PARTIAL = "omasession-groups-partial"


@dataclass(frozen=True)
class GroupPlan:
    addresses: tuple[str, ...]
    active_index: int
    locked: bool
    fullscreen: bool


@dataclass(frozen=True)
class GroupResult:
    """How many groups were requested, and how many the compositor confirmed."""

    planned: int = 0
    restored: int = 0


def _group_id(spec: dict) -> int | None:
    gid = spec.get("group")
    if isinstance(gid, bool) or not isinstance(gid, int) or gid <= 0:
        return None
    return gid


def _tab_index(spec: dict) -> int:
    index = spec.get("group_index")
    if isinstance(index, bool) or not isinstance(index, int):
        return 1 << 30
    return index


def live_group(value: object) -> frozenset[str] | None:
    """Addresses sharing a live group, or None when the window is not grouped.

    A non-empty list counts even when it names one window. Hyprland's own
    groups name every member, and a stray one-address list is still not an
    ungrouped window.
    """
    if not isinstance(value, list) or not value:
        return None
    if any(not isinstance(item, str) or not item for item in value):
        return frozenset({"?"})
    return frozenset(value)


def read_state(addresses: list[str], encode) -> dict[str, tuple[str, bool]]:
    """Which tab is in front, and whether the group is locked, per address.

    Empty when the compositor does not answer. Callers then keep the tab
    Hyprland reports as visible, which is the front tab on a shown workspace.
    """
    if not addresses:
        return {}
    selectors = ",".join(encode(f"address:{addr}") for addr in addresses)
    lua = (
        "local lines = {} "
        f"for _, sel in ipairs({{{selectors}}}) do "
        "local w = hl.get_window(sel) "
        "if w ~= nil and w.group ~= nil and w.group.current ~= nil then "
        "lines[#lines+1] = tostring(w.address) .. '\\t' .. tostring(w.group.current.address) "
        ".. '\\t' .. tostring(w.group.locked) end end "
        "return table.concat(lines, '\\n')"
    )
    try:
        out = subprocess.run(["hyprctl", "repl", lua], capture_output=True,
                             text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return {}
    found: dict[str, tuple[str, bool]] = {}
    for line in (out.stdout or "").splitlines():
        addr, current, locked = (line.split("\t") + ["", ""])[:3]
        if addr and current:
            found[addr] = (current, locked == "true")
    return found


def membership(clients: list[dict], state: dict[str, tuple[str, bool]], bar_top=None) -> dict[str, dict]:
    """Saved fields per window address. Ungrouped windows are absent."""
    clusters: dict[tuple[str, ...], list[dict]] = {}
    for client in clients:
        addr = client.get("address")
        raw = client.get("grouped")
        if not isinstance(addr, str) or not addr or not isinstance(raw, list) or len(raw) < 2:
            continue
        if any(not isinstance(item, str) or not item for item in raw):
            continue
        if addr not in raw or len(set(raw)) != len(raw):
            continue
        clusters.setdefault(tuple(raw), []).append(client)

    def ws_sort_key(ws_id: object) -> tuple[int, int, str]:
        if isinstance(ws_id, int) and not isinstance(ws_id, bool):
            return (0, ws_id, "")
        text = str(ws_id)
        if text.lstrip("-").isdigit():
            return (0, int(text), "")
        return (1, 0, text)

    def sort_key(item: tuple[tuple[str, ...], list[dict]]):
        key, wins = item
        workspace = wins[0].get("workspace")
        ws_id = workspace.get("id") if isinstance(workspace, dict) else ""
        by_addr = {c["address"]: c for c in wins}
        classes = tuple(str(by_addr[a].get("class", "")) for a in key if a in by_addr)
        at = wins[0].get("at")
        pos = (
            (int(at[0]), int(at[1]))
            if isinstance(at, list) and len(at) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in at)
            else (0, 0)
        )
        return (ws_sort_key(ws_id), pos, classes, key)

    fields: dict[str, dict] = {}
    visible = {c.get("address"): bool(c.get("visible")) for c in clients}
    for gid, (key, wins) in enumerate(sorted(clusters.items(), key=sort_key), start=1):
        present = []
        for client in wins:
            addr = client["address"]
            if addr in fields or addr not in key:
                continue
            fields[addr] = {"group": gid, "group_index": key.index(addr) + 1}
            present.append(addr)
        if len(present) < 2:
            for addr in present:
                fields.pop(addr, None)
            continue
        fronts = [addr for addr in present if state.get(addr, ("", False))[0] == addr]
        if len(fronts) != 1:
            shown = [addr for addr in present if visible.get(addr)]
            fronts = shown if len(shown) == 1 else []
        front = fronts[0] if fronts else min(present, key=lambda addr: fields[addr]["group_index"])
        locked = any(state.get(addr, ("", False))[1] for addr in present)
        inset = bar_top(len(present)) if bar_top is not None else 0
        pixels = int(round(inset)) if isinstance(inset, (int, float)) and not isinstance(inset, bool) else 0
        for addr in present:
            if addr == front:
                fields[addr]["group_active"] = True
            if locked:
                fields[addr]["group_locked"] = True
            if pixels > 0:
                fields[addr]["group_bar"] = pixels
    return fields


def _restored(spec: dict) -> str | None:
    addr = spec.get("_restored_address")
    if isinstance(addr, str) and addr:
        return addr
    return None


def plans(specs: list[dict], all_specs: list[dict] | None = None) -> list[GroupPlan]:
    """Groups whose every saved member came back.

    A member that was not restored, or that an app-only restore left out, blocks
    the whole group. Moving the members that did come back would pull them out
    of whatever live group still holds the one that did not.
    """
    blocked: set[tuple[str, int]] = set()
    known = all_specs if all_specs is not None else specs
    included_ids = {id(spec) for spec in specs} if all_specs is not None else None
    for spec in known:
        gid = _group_id(spec)
        if gid is None:
            continue
        key = (str(spec.get("workspace", "1")), gid)
        if included_ids is not None and id(spec) not in included_ids:
            blocked.add(key)
        elif _restored(spec) is None:
            blocked.add(key)

    buckets: dict[tuple[str, int], dict[str, dict]] = defaultdict(dict)
    for spec in specs:
        gid = _group_id(spec)
        addr = _restored(spec)
        if gid is None or addr is None:
            continue
        key = (str(spec.get("workspace", "1")), gid)
        if key in blocked:
            continue
        buckets[key].setdefault(addr, spec)

    planned = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        ordered = sorted(members.values(), key=lambda spec: (_tab_index(spec), spec["_restored_address"]))
        actives = [index for index, spec in enumerate(ordered, start=1) if spec.get("group_active")]
        active = actives[0] if actives else 1
        planned.append(GroupPlan(
            addresses=tuple(spec["_restored_address"] for spec in ordered),
            active_index=active,
            locked=any(bool(spec.get("group_locked")) for spec in ordered),
            fullscreen=bool(ordered[active - 1].get("fullscreen")),
        ))
    return planned


def tiles(specs: list[dict]) -> tuple[list[dict], dict[str, frozenset[str]]]:
    """One saved window per tile, and the member set of each restored address.

    A group with fewer than two restored windows stays as separate tiles.
    The front tab stands for the group; its rectangle is the group's tile.
    """
    buckets: dict[tuple[str, int], dict[str, dict]] = defaultdict(dict)
    alone = []
    for spec in specs:
        gid = _group_id(spec)
        addr = spec.get("_restored_address")
        if gid is None or not isinstance(addr, str) or not addr:
            alone.append(spec)
            continue
        buckets[(str(spec.get("workspace", "1")), gid)].setdefault(addr, spec)

    reps = list(alone)
    members: dict[str, frozenset[str]] = {}
    for grouped in buckets.values():
        if len(grouped) < 2:
            reps.extend(grouped.values())
            continue
        ordered = sorted(grouped.values(), key=lambda spec: (_tab_index(spec), spec["_restored_address"]))
        active = next((spec for spec in ordered if spec.get("group_active")), ordered[0])
        reps.append(active)
        addrs = frozenset(grouped)
        for addr in addrs:
            members[addr] = addrs
    return reps, members


def drawn_windows(windows: list[dict]) -> list[tuple[dict, list[dict]]]:
    """Tiles to draw. A group contributes its front tab and every tab, in order."""
    buckets: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for window in windows:
        gid = _group_id(window)
        if gid is not None:
            buckets[(str(window.get("workspace", "")), gid)].append(window)

    seen: set[tuple[str, int]] = set()
    drawn = []
    for window in windows:
        gid = _group_id(window)
        if gid is None:
            drawn.append((window, [window]))
            continue
        key = (str(window.get("workspace", "")), gid)
        if key in seen:
            continue
        seen.add(key)
        members = sorted(buckets[key], key=lambda spec: (_tab_index(spec), str(spec.get("app_id", ""))))
        if len(members) < 2:
            drawn.extend((member, [member]) for member in members)
            continue
        front = next((member for member in members if member.get("group_active")), members[0])
        drawn.append((front, members))
    return drawn


def script(planned: list[GroupPlan], encode) -> str:
    """One Lua call that rebuilds every group and then returns focus.

    A live group is only taken apart when every one of its windows is in the
    restore plan. Tabs already in the saved order are not taken apart: the
    front tab and the per-group lock are updated in place. `group.toggle` on
    a grouped window dissolves the whole group, so a tab that cannot be
    removed is left where it is, and a rebuild Hyprland will reject is not
    started.
    """
    calls = []
    allowed_selectors = []
    seen: set[str] = set()
    for plan in planned:
        for addr in plan.addresses:
            if addr not in seen:
                seen.add(addr)
                allowed_selectors.append(encode(f"address:{addr}"))
        want = "{" + ",".join(encode(f"address:{addr}") for addr in plan.addresses) + "}"
        calls.append(
            "step(function() apply("
            f"{want}, {plan.active_index}, "
            f"{'true' if plan.locked else 'false'}, "
            f"{'true' if plan.fullscreen else 'false'}) end)"
        )
    body = " ".join(calls)
    allowed = "{" + ",".join(allowed_selectors) + "}"
    return f"""
local function run(d)
  local r = hl.dispatch(d)
  if not r or not r.ok then error(r and r.error or 'dispatcher failed') end
end
local function address(w)
  return w and tostring(w.address) or ''
end
local allowed = {{}}
for _, sel in ipairs({allowed}) do
  local window = hl.get_window(sel)
  if window ~= nil then allowed[address(window)] = true end
end
local function flag(value)
  return value and true or false
end
local function members_match(group, want)
  if group == nil or group.size ~= #want then return false end
  for i, sel in ipairs(want) do
    local member = group.members[i]
    local window = hl.get_window(sel)
    if address(member) == '' or address(member) ~= address(window) then return false end
  end
  return true
end
local function matches(group, want, active, locked)
  return members_match(group, want) and group.current_index == active and flag(group.locked) == locked
end
local function member_index(group, sel)
  local window = hl.get_window(sel)
  if group == nil or window == nil or group.members == nil then return nil end
  local want_addr = address(window)
  for i = 1, group.size do
    if address(group.members[i]) == want_addr then return i end
  end
  return nil
end
local function same_members(group, want)
  if group == nil or group.size ~= #want then return false end
  local seen = {{}}
  for _, sel in ipairs(want) do
    local at = member_index(group, sel)
    if at == nil or seen[at] then return false end
    seen[at] = true
  end
  return true
end
local function ensure_fullscreen(sel)
  local window = hl.get_window(sel)
  if window ~= nil and window.fullscreen ~= 2 then
    run(hl.dsp.window.fullscreen_state({{window = sel, internal = 2, client = 2}}))
  end
end
local function outsiders(window)
  local group = window.group
  if group == nil or group.size == nil or group.size <= 1 then return false end
  if group.members == nil then return true end
  for i = 1, group.size do
    if not allowed[address(group.members[i])] then return true end
  end
  return false
end
local function global_lock_blocks_add()
  -- moveoutofgroup checks the global lock before it looks at a window, and
  -- with no window it changes nothing. binds.ignore_group_lock skips that
  -- check, so a clear result there is not proof that group:add will work.
  local ok, result = pcall(function()
    return hl.dispatch(hl.dsp.window.move({{out_of_group = true}}))
  end)
  if not ok or type(result) ~= 'table' or result.ok then return false end
  return string.find(tostring(result.error or ''), 'Groups locked', 1, true) ~= nil
end
local function ignore_group_lock()
  local ok, value = pcall(hl.get_config, 'binds.ignore_group_lock')
  return ok and (value == true or value == 1)
end
local function select_tab(want, active, locked, fullscreen)
  local head = hl.get_window(want[1])
  local group = head and head.group
  if group == nil or not members_match(group, want) then
    error('group membership changed before the tab could be selected')
  end
  if group.current_index ~= active then
    run(hl.dsp.group.active({{index = active, window = want[1]}}))
  end
  head = hl.get_window(want[1])
  group = head and head.group
  if group == nil or not members_match(group, want) then
    error('could not update the active tab or group lock; left the group together')
  end
  if flag(group.locked) ~= locked then
    -- lock_active follows the focused window and ignores a window field.
    run(hl.dsp.focus({{window = want[active]}}))
    run(hl.dsp.group.lock_active({{action = locked and 'on' or 'off'}}))
  end
  if fullscreen then ensure_fullscreen(want[active]) end
  head = hl.get_window(want[1])
  if head == nil or not matches(head.group, want, active, locked) then
    error('could not update the active tab or group lock; left the group together')
  end
end
local function reorder(want)
  for target = 1, #want - 1 do
    local spins = 0
    while true do
      local head = hl.get_window(want[1])
      local group = head and head.group
      if group == nil then error('group vanished while reordering') end
      local at = member_index(group, want[target])
      if at == nil then error('tab left the group while reordering') end
      if at == target then break end
      run(hl.dsp.group.active({{index = at, window = want[1]}}))
      run(hl.dsp.focus({{window = want[target]}}))
      -- swap wraps at the ends, so only step toward the saved index.
      if at > target then
        run(hl.dsp.group.move_window({{forward = false}}))
      else
        run(hl.dsp.group.move_window({{forward = true}}))
      end
      spins = spins + 1
      if spins > group.size + 1 then error('could not reorder the group') end
    end
  end
end
local function ungroup(sel)
  local window = hl.get_window(sel)
  if window == nil or window.group == nil then return end
  local group = window.group
  if group.size ~= nil and group.size > 1 then
    local removed = pcall(function() group:remove(window) end)
    window = hl.get_window(sel)
    if not removed or (window ~= nil and window.group ~= nil) then
      error('could not remove a tab; left its group together')
    end
    return
  end
  run(hl.dsp.group.toggle({{window = sel}}))
end
local function destroy_created(sel)
  local window = hl.get_window(sel)
  if window ~= nil and window.group ~= nil then
    run(hl.dsp.group.toggle({{window = sel}}))
  end
end
local function clear_fullscreen(want)
  for _, sel in ipairs(want) do
    local window = hl.get_window(sel)
    if window ~= nil and window.fullscreen ~= nil and window.fullscreen ~= 0 then
      run(hl.dsp.window.fullscreen_state({{window = sel, internal = 0, client = 0}}))
    end
  end
end
local function joined(group, window)
  if group == nil or window == nil then return false end
  for i = 1, group.size do
    if address(group.members[i]) == address(window) then return true end
  end
  return false
end
local function ensure_add_accepted(group, sel)
  if group.locked or group.denied then
    error('Hyprland rejected the group change; left its group together')
  end
  local window = hl.get_window(sel)
  if window == nil then error('missing group window') end
  if window.group == group then return end
  if window.group ~= nil and (window.group.locked or window.group.denied) then
    error('Hyprland rejected the group change; left its group together')
  end
  if global_lock_blocks_add() then
    error('Hyprland rejected the group change; left its group together')
  end
  -- A multi-tab source is pulled in whole by group:add. Probe only when the
  -- global lock is hidden or the window is not already in such a group:
  -- a refused add leaves the live group as it was.
  local source_is_group = window.group ~= nil and window.group.size ~= nil and window.group.size > 1
  if source_is_group and not ignore_group_lock() then return end
  local added = pcall(function() group:add(window) end)
  local again = hl.get_window(sel)
  if not added or not joined(group, again) then
    error('Hyprland rejected the group change; left its group together')
  end
end
local function existing_group(want)
  for _, sel in ipairs(want) do
    local window = hl.get_window(sel)
    if window ~= nil and window.group ~= nil and window.group.size ~= nil and window.group.size > 1 then
      return window.group
    end
  end
  return nil
end
local function contains_all(group, want)
  for _, sel in ipairs(want) do
    if member_index(group, sel) == nil then return false end
  end
  return true
end
local function strip_extras(group, want)
  local keep = {{}}
  for _, sel in ipairs(want) do
    local window = hl.get_window(sel)
    if window ~= nil then keep[address(window)] = true end
  end
  local extras = {{}}
  for i = 1, group.size do
    local member = group.members[i]
    if not keep[address(member)] then extras[#extras + 1] = member end
  end
  for _, member in ipairs(extras) do
    local removed = pcall(function() group:remove(member) end)
    local head = hl.get_window(want[1])
    if not removed or joined(head and head.group, member) then
      error('could not remove a tab; left its group together')
    end
  end
end
local function assemble(want, active, locked, fullscreen)
  run(hl.dsp.group.toggle({{window = want[1]}}))
  local head = hl.get_window(want[1])
  local group = head and head.group
  if group == nil then error('group was not created') end
  for i = 2, #want do
    local window = hl.get_window(want[i])
    if window == nil then
      destroy_created(want[1])
      error('missing group window')
    end
    local added = pcall(function() group:add(window, i) end)
    head = hl.get_window(want[1])
    group = head and head.group
    if not added or not joined(group, window) then
      destroy_created(want[1])
      error('Hyprland rejected the group change; left its group together')
    end
  end
  select_tab(want, active, locked, fullscreen)
end
local function apply(want, active, locked, fullscreen)
  local present = {{}}
  for _, sel in ipairs(want) do
    local window = hl.get_window(sel)
    if window == nil then error('saved group member is missing') end
    present[#present + 1] = window
  end
  local head = present[1]
  if members_match(head.group, want) then
    select_tab(want, active, locked, fullscreen)
    return
  end
  if same_members(head.group, want) then
    reorder(want)
    select_tab(want, active, locked, fullscreen)
    return
  end
  for _, window in ipairs(present) do
    if outsiders(window) then error('live group has a window outside the restore plan') end
  end
  local destination = existing_group(want)
  if destination ~= nil and contains_all(destination, want) then
    clear_fullscreen(want)
    strip_extras(destination, want)
    head = hl.get_window(want[1])
    if head == nil or not same_members(head.group, want) then
      error('could not remove a tab; left its group together')
    end
    if not members_match(head.group, want) then reorder(want) end
    select_tab(want, active, locked, fullscreen)
    return
  end
  if global_lock_blocks_add() then
    error('Hyprland rejected the group change; left its group together')
  end
  if destination ~= nil then
    for _, sel in ipairs(want) do
      local window = hl.get_window(sel)
      if window ~= nil and window.group ~= destination then
        ensure_add_accepted(destination, sel)
        break
      end
    end
  end
  clear_fullscreen(want)
  for _, sel in ipairs(want) do ungroup(sel) end
  assemble(want, active, locked, fullscreen)
end
local succeeded = 0
local errs = {{}}
local function step(fn)
  local ok, err = pcall(fn)
  if ok then
    succeeded = succeeded + 1
  else
    errs[#errs + 1] = tostring(err)
  end
end
local focused = hl.get_active_window()
local focused_addr = address(focused)
{body}
if focused_addr ~= '' then
  pcall(function()
    local target = hl.get_window('address:' .. focused_addr)
    if target ~= nil and target.group ~= nil and target.group.current ~= nil then
      target = target.group.current
    end
    if target ~= nil then run(hl.dsp.focus({{window = target}})) end
  end)
end
if #errs == 0 then return '{SUCCESS}' end
return '{PARTIAL}:' .. tostring(succeeded) .. ': ' .. table.concat(errs, '; ')
"""


def restore(specs: list[dict], hypr, encode, all_specs: list[dict] | None = None) -> GroupResult:
    """Rebuild saved groups.

    A miss is reported and counted. The caller turns any shortfall into a
    partial restore, including when the group was the only tile and there was
    no split left to rebuild.
    """
    planned = plans(specs, all_specs=all_specs)
    if not planned:
        return GroupResult()
    try:
        response = hypr(script(planned, encode)).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"! [groups] {exc}")
        return GroupResult(len(planned), 0)
    if response == SUCCESS:
        print(f"[groups] restored {len(planned)} tab group(s)")
        return GroupResult(len(planned), len(planned))
    detail = response or "compositor did not confirm the groups"
    done = 0
    if response.startswith(PARTIAL + ":"):
        rest = response[len(PARTIAL) + 1:]
        count_text, _, detail = rest.partition(": ")
        if count_text.isdigit():
            done = int(count_text)
        detail = detail or "compositor did not confirm the groups"
    print(f"! [groups] restored {done}/{len(planned)} tab group(s): {detail}")
    return GroupResult(len(planned), done)
