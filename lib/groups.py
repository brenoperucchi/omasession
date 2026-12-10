"""Hyprland tab groups: one tile, several windows, one of them in front.

A group's window addresses die with the process, so a snapshot stores a
group number that means something only inside that file, plus each member's
tab index and which member is in front. Restore builds the group again with
the windows it actually got back.

`group.toggle` on a member destroys the whole group. Creating one is a
toggle on an ungrouped window, then `HL.Group:add` at a 1-based index.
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


def membership(clients: list[dict], state: dict[str, tuple[str, bool]]) -> dict[str, dict]:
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
        for addr in present:
            if addr == front:
                fields[addr]["group_active"] = True
            if locked:
                fields[addr]["group_locked"] = True
    return fields


def plans(specs: list[dict], all_specs: list[dict] | None = None) -> list[GroupPlan]:
    """Groups with at least two windows that actually came back.

    When `all_specs` is given (such as an app-only or policy-filtered restore),
    any group that has a saved member omitted from `specs` is skipped so an
    existing mixed-app live group is not torn down.
    """
    excluded_groups: set[tuple[str, int]] = set()
    if all_specs is not None:
        included_ids = {id(spec) for spec in specs}
        for spec in all_specs:
            if id(spec) in included_ids:
                continue
            gid = _group_id(spec)
            if gid is not None:
                excluded_groups.add((str(spec.get("workspace", "1")), gid))

    buckets: dict[tuple[str, int], dict[str, dict]] = defaultdict(dict)
    for spec in specs:
        gid = _group_id(spec)
        addr = spec.get("_restored_address")
        if gid is None or not isinstance(addr, str) or not addr:
            continue
        key = (str(spec.get("workspace", "1")), gid)
        if key in excluded_groups:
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
    """One Lua call that rebuilds every group and then returns focus."""
    calls = []
    for plan in planned:
        want = "{" + ",".join(encode(f"address:{addr}") for addr in plan.addresses) + "}"
        calls.append(
            "step(function() apply("
            f"{want}, {plan.active_index}, "
            f"{'true' if plan.locked else 'false'}, "
            f"{'true' if plan.fullscreen else 'false'}) end)"
        )
    body = " ".join(calls)
    return f"""
local function run(d)
  local r = hl.dispatch(d)
  if not r or not r.ok then error(r and r.error or 'dispatcher failed') end
end
local function address(w)
  return w and tostring(w.address) or ''
end
local function matches(group, want, active, locked)
  if group == nil or group.size ~= #want then return false end
  for i, sel in ipairs(want) do
    local member = group.members[i]
    local window = hl.get_window(sel)
    if address(member) == '' or address(member) ~= address(window) then return false end
  end
  return group.current_index == active and (group.locked and true or false) == locked
end
local function ensure_fullscreen(sel)
  local window = hl.get_window(sel)
  if window ~= nil and window.fullscreen ~= 2 then
    run(hl.dsp.window.fullscreen_state({{window = sel, internal = 2, client = 2}}))
  end
end
local function apply(want, active, locked, fullscreen)
  local function ungroup(sel)
    local window = hl.get_window(sel)
    if window == nil or window.group == nil then return end
    local group = window.group
    if group.size ~= nil and group.size > 1 then
      pcall(function() group:remove(window) end)
    else
      run(hl.dsp.group.toggle({{window = sel}}))
    end
    window = hl.get_window(sel)
    if window ~= nil and window.group ~= nil then
      run(hl.dsp.group.toggle({{window = sel}}))
    end
  end
  local head = hl.get_window(want[1])
  if head ~= nil and matches(head.group, want, active, locked) then
    if fullscreen then ensure_fullscreen(want[active]) end
    return
  end
  for _, sel in ipairs(want) do
    local window = hl.get_window(sel)
    if window ~= nil and window.fullscreen ~= nil and window.fullscreen ~= 0 then
      run(hl.dsp.window.fullscreen_state({{window = sel, internal = 0, client = 0}}))
    end
  end
  for _, sel in ipairs(want) do ungroup(sel) end
  run(hl.dsp.group.toggle({{window = want[1]}}))
  head = hl.get_window(want[1])
  local group = head and head.group
  if group == nil then error('group was not created') end
  for i = 2, #want do
    local window = hl.get_window(want[i])
    if window == nil then error('missing group window') end
    group:add(window, i)
    head = hl.get_window(want[1])
    group = head and head.group
    if group == nil then error('group vanished while adding window') end
  end
  if group.current_index ~= active then
    run(hl.dsp.group.active({{index = active, window = want[1]}}))
  end
  head = hl.get_window(want[1])
  group = head and head.group
  if group == nil then error('group vanished after activating tab') end
  if locked ~= (group.locked and true or false) then
    run(hl.dsp.group.lock({{action = locked and 'on' or 'off', window = want[1]}}))
  end
  if fullscreen then ensure_fullscreen(want[active]) end
  head = hl.get_window(want[1])
  if head == nil or not matches(head.group, want, active, locked) then
    error('group did not match the snapshot')
  end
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


def restore(specs: list[dict], hypr, encode, all_specs: list[dict] | None = None) -> int:
    """Rebuild saved groups. Returns how many were confirmed.

    A compositor failure is printed and otherwise ignored: the windows are
    already placed, and the tiled rebuild will skip a workspace whose groups
    did not come back.
    """
    planned = plans(specs, all_specs=all_specs)
    if not planned:
        return 0
    try:
        response = hypr(script(planned, encode)).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[groups] {exc}")
        return 0
    if response == SUCCESS:
        print(f"[groups] restored {len(planned)} tab group(s)")
        return len(planned)
    if response.startswith(PARTIAL + ":"):
        rest = response[len(PARTIAL) + 1:]
        count_text, _, detail = rest.partition(": ")
        if count_text.isdigit():
            done = int(count_text)
            if done > 0:
                print(f"[groups] restored {done}/{len(planned)} tab group(s): {detail}")
                return done
            print(f"[groups] {detail or 'compositor did not confirm the groups'}")
            return 0
    print(f"[groups] {response or 'compositor did not confirm the groups'}")
    return 0
