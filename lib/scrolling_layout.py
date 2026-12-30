"""Put scrolling columns back in their saved order, then verify the result.

Hyprland's scrolling layout opens a column next to the focused one, and its
client list keeps creation order, so neither the restore nor the saved `order`
says where a column was. The saved positions do. Columns are swapped once every
window is open: nothing is hidden, and an order that is already right is left
alone. Widths and stacked windows are not rebuilt.
"""
from collections import defaultdict
import time

from groups import read_state
from tiled_layout import IPC_ERRORS, LayoutResult, checked_script, confirmed, option, query


# scrolling:direction -> (axis, sign) of the way columns are added.
DIRECTIONS = {"right": (0, 1), "left": (0, -1), "down": (1, 1), "up": (1, -1)}


def columns(clients, ws, axis, sign):
    """The live columns of a workspace, first to last, as sets of addresses.

    A tab group is one tile. Two tiles at the same place along the tape are
    stacked in one column, which a swap would move together.
    """
    found = {}
    for c in clients:
        if not c.get("mapped") or c.get("floating") or str(c.get("workspace", {}).get("id")) != ws:
            continue
        if c.get("fullscreen"):
            raise ValueError("a window is fullscreen")
        found[frozenset(c.get("grouped") or [c["address"]])] = sign * c["at"][axis]
    if len(set(found.values())) != len(found):
        raise ValueError("windows are stacked in a column, or a workspace rule sets its own direction")
    return sorted(found, key=found.get)


def saved_order(live, places):
    """`live` with the saved columns sorted among the slots they hold now.

    A column the snapshot does not know, such as a window opened during the
    restore, keeps its slot.
    """
    place = {column: min(places[a] for a in column if a in places)
             for column in live if any(a in places for a in column)}
    ordered = iter(sorted(place, key=place.get))
    return [next(ordered) if column in place else column for column in live]


def swaps(live, target):
    """[(column, steps towards the start)] that turn `live` into `target`."""
    current, moves = list(live), []
    for slot, column in enumerate(target):
        if steps := current.index(column) - slot:
            current.insert(slot, current.pop(slot + steps))
            moves.append((column, steps))
    return moves


def selector(workspace):
    """What focuses a workspace. A named one has no id, or a negative one
    before Hyprland 0.57, which would mean a relative workspace."""
    return workspace["id"] if workspace.get("id", 0) > 0 else f"name:{workspace['name']}"


def restore_scrolling(specs, hypr, encode):
    """Reorder scrolling workspaces. Returns the result and their IDs."""
    result = LayoutResult()
    handled = set()
    groups = defaultdict(list)
    for spec in specs:
        if not spec.get("floating"):
            groups[str(spec.get("workspace", "1"))].append(spec)
    groups = {ws: windows for ws, windows in groups.items() if len(windows) > 1}
    if not groups:
        return result, handled
    try:
        # A special workspace has no id.
        on_monitor = {str(w.get("id")): w.get("monitor") for w in query("workspaces")
                      if w.get("tiledLayout") == "scrolling"}
        handled = on_monitor.keys() & groups.keys()
        if not handled:
            return result, handled
        axis, sign = DIRECTIONS[option("scrolling:direction")["str"]]
        focused = query("activewindow").get("address")
        active_ws = query("activeworkspace")
        shown = {m["name"]: m["activeWorkspace"] for m in query("monitors")}
        cursor = query("cursorpos")
    except IPC_ERRORS as exc:
        print(f"[layout] scrolling: unavailable: {exc}; column order skipped")
        result.skipped += len(handled)
        return result, handled

    for ws in sorted(handled):
        windows = groups[ws]
        try:
            if any(w.get("fullscreen") for w in windows):
                raise ValueError("the snapshot has a fullscreen window")
            # Windows stacked in one saved column come back as columns of
            # their own, next to each other, in the order they were stacked.
            places = {w["_restored_address"]: (sign * w["position"][axis], w["position"][1 - axis])
                      for w in windows if w.get("_restored_address") and w.get("position")}
            live = columns(query("clients"), ws, axis, sign)
            target = saved_order(live, places)
            moves = swaps(live, target)
            # Focusing a tab group's front tab leaves that tab in front.
            grouped = sorted(a for column, _ in moves if len(column) > 1 for a in column)
            front = {address: tab for address, (tab, _) in read_state(grouped, encode).items()}
            if front.keys() != set(grouped):
                raise ValueError("the front tab of a group could not be read")
        except IPC_ERRORS as exc:
            print(f"[layout] ws{ws}: {exc}; column order left unchanged")
            result.skipped += 1
            continue
        if not moves:
            print(f"[layout] ws{ws}: {len(live)} columns already in order")
            continue

        def shift(column, steps, way="l"):
            # "l" is towards the first column in every direction.
            address = min(column)
            address = front.get(address, address)
            return [f'hl.dsp.focus({{window={encode("address:" + address)}}})',
                    *[f'hl.dsp.layout("swapcol {way}")'] * steps]

        cleanup = []
        # Focusing a window of a hidden workspace shows it on its monitor.
        visible = shown.get(on_monitor[ws], {})
        if visible and str(visible.get("id")) != ws:
            cleanup.append(f'hl.dsp.focus({{workspace={encode(selector(visible))}}})')
        if focused:
            cleanup.append(f'hl.dsp.focus({{window={encode("address:" + focused)}}})')
        elif active_ws:
            cleanup.append(f'hl.dsp.focus({{workspace={encode(selector(active_ws))}}})')
        cleanup.append(f'hl.dsp.cursor.move({{x={encode(cursor["x"])},y={encode(cursor["y"])}}})')
        try:
            # A workspace rule can set its own direction, and hyprctl does not
            # report it. One swap shows whether this one runs the usual way.
            (column, steps), rest = moves[0], moves[1:]
            confirmed(hypr(checked_script(shift(column, 1), cleanup)))
            slot, tried = live.index(column), list(live)
            tried[slot - 1], tried[slot] = tried[slot], tried[slot - 1]
            now = columns(query("clients"), ws, axis, sign)
            if now != tried:
                if now != live:
                    confirmed(hypr(checked_script(shift(column, 1, "r"), cleanup)))
                print(f"[layout] ws{ws}: a test swap did not move the column as expected, "
                      "a workspace rule may set its own direction; column order left unchanged")
                result.skipped += 1
                continue
            commands = shift(column, steps - 1)
            for column, steps in rest:
                commands += shift(column, steps)
            warning = confirmed(hypr(checked_script(commands, cleanup)))
            if warning:
                print(f"[layout] ws{ws}: cleanup incomplete:{warning}")
            deadline = time.monotonic() + 1.5
            while columns(query("clients"), ws, axis, sign) != target:
                if time.monotonic() >= deadline:
                    raise ValueError("the columns did not end up in the saved order")
                time.sleep(0.1)
        except IPC_ERRORS as exc:
            print(f"[layout] ws{ws}: failed: {exc}")
            result.failed += 1
            continue
        print(f"[layout] ws{ws}: {len(live)} columns put back in order")
        result.restored += len(windows)
    return result, handled
