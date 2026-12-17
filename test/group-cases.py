"""Tab groups: what a snapshot records, and the Lua that builds them again."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import groups  # noqa: E402
import history  # noqa: E402
import layout  # noqa: E402
import replay  # noqa: E402


def client(addr, grouped, ws=1, visible=False):
    return {"address": addr, "grouped": grouped, "visible": visible,
            "workspace": {"id": ws}, "class": addr}


class MembershipCases(unittest.TestCase):
    def test_tab_order_and_the_front_tab_are_saved(self) -> None:
        clients = [
            client("0xb", ["0xa", "0xb", "0xc"]),
            client("0xa", ["0xa", "0xb", "0xc"], visible=True),
            client("0xc", ["0xa", "0xb", "0xc"]),
            client("0xd", []),
        ]
        state = {addr: ("0xb", False) for addr in ("0xa", "0xb", "0xc")}
        saved = groups.membership(clients, state)
        self.assertNotIn("0xd", saved)
        self.assertEqual(saved["0xa"]["group_index"], 1)
        self.assertEqual(saved["0xb"]["group_index"], 2)
        self.assertEqual(saved["0xc"]["group_index"], 3)
        self.assertEqual([addr for addr, fields in saved.items() if fields.get("group_active")], ["0xb"])
        self.assertNotIn("group_locked", saved["0xa"])

    def test_a_locked_group_is_recorded_on_every_member(self) -> None:
        clients = [client("0xa", ["0xa", "0xb"]), client("0xb", ["0xa", "0xb"], visible=True)]
        state = {"0xa": ("0xb", True), "0xb": ("0xb", True)}
        saved = groups.membership(clients, state)
        self.assertTrue(saved["0xa"]["group_locked"])
        self.assertTrue(saved["0xb"]["group_locked"])

    def test_the_group_bar_inset_is_saved_on_every_member(self) -> None:
        clients = [client("0xa", ["0xa", "0xb"], visible=True), client("0xb", ["0xa", "0xb"])]
        saved = groups.membership(clients, {}, bar_top=lambda count: 21 if count == 2 else 0)
        self.assertEqual(saved["0xa"]["group_bar"], 21)
        self.assertEqual(saved["0xb"]["group_bar"], 21)

    def test_without_a_compositor_answer_the_visible_tab_is_in_front(self) -> None:
        clients = [client("0xa", ["0xa", "0xb"]), client("0xb", ["0xa", "0xb"], visible=True)]
        saved = groups.membership(clients, {})
        self.assertTrue(saved["0xb"].get("group_active"))
        self.assertNotIn("group_active", saved["0xa"])

    def test_two_groups_keep_separate_ids_in_workspace_order(self) -> None:
        clients = [
            client("0xc", ["0xc", "0xd"], ws=10, visible=True),
            client("0xd", ["0xc", "0xd"], ws=10),
            client("0xa", ["0xa", "0xb"], ws=2, visible=True),
            client("0xb", ["0xa", "0xb"], ws=2),
        ]
        saved = groups.membership(clients, {})
        self.assertEqual(saved["0xa"]["group"], 1)
        self.assertEqual(saved["0xc"]["group"], 2)

    def test_same_workspace_groups_order_stably_across_address_changes(self) -> None:
        def make(left_addrs, right_addrs):
            return [
                {**client(left_addrs[0], left_addrs, ws=1, visible=True), "class": "slack", "at": [10, 10]},
                {**client(left_addrs[1], left_addrs, ws=1), "class": "chrome", "at": [10, 10]},
                {**client(right_addrs[0], right_addrs, ws=1, visible=True), "class": "foot", "at": [500, 10]},
                {**client(right_addrs[1], right_addrs, ws=1), "class": "ghostty", "at": [500, 10]},
            ]
        first = groups.membership(make(["0x1", "0x2"], ["0x8", "0x9"]), {})
        swapped = groups.membership(make(["0x9", "0xa"], ["0x1", "0x2"]), {})
        self.assertEqual(first["0x1"]["group"], swapped["0x9"]["group"])
        self.assertEqual(first["0x8"]["group"], swapped["0x1"]["group"])

    def test_a_single_address_is_not_a_saved_group(self) -> None:
        # A one-address grouped list is still grouped live, so Dwindle leaves
        # that workspace alone. It is not a tab group worth saving.
        self.assertEqual(groups.live_group(["0xa"]), frozenset({"0xa"}))
        self.assertEqual(groups.membership([client("0xa", ["0xa"])], {}), {})


class PlanCases(unittest.TestCase):
    def test_restored_members_come_back_in_tab_order(self) -> None:
        specs = [
            {"workspace": "1", "group": 1, "group_index": 2, "group_active": True,
             "_restored_address": "0xb"},
            {"workspace": "1", "group": 1, "group_index": 1, "_restored_address": "0xa"},
            {"workspace": "1", "_restored_address": "0xc"},
            {"workspace": "1", "group": 1, "group_index": 3},
        ]
        planned = groups.plans(specs[:-1])
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0].addresses, ("0xa", "0xb"))
        self.assertEqual(planned[0].active_index, 2)
        self.assertEqual(groups.plans(specs), [])

    def test_one_survivor_is_not_forced_into_a_group(self) -> None:
        specs = [{"workspace": "1", "group": 1, "group_index": 1, "group_active": True,
                  "_restored_address": "0xa"}]
        self.assertEqual(groups.plans(specs), [])

    def test_filtered_restore_skips_mixed_app_groups(self) -> None:
        foot1 = {"workspace": "1", "app_id": "foot", "group": 1, "group_index": 1,
                 "group_active": True, "_restored_address": "0xa"}
        chrome = {"workspace": "1", "app_id": "chrome", "group": 1, "group_index": 2}
        foot2 = {"workspace": "1", "app_id": "foot", "group": 1, "group_index": 3,
                 "_restored_address": "0xb"}
        foot3 = {"workspace": "2", "app_id": "foot", "group": 2, "group_index": 1,
                 "group_active": True, "_restored_address": "0xc"}
        foot4 = {"workspace": "2", "app_id": "foot", "group": 2, "group_index": 2,
                 "_restored_address": "0xd"}
        all_specs = [foot1, chrome, foot2, foot3, foot4]
        filtered = [foot1, foot2, foot3, foot4]
        planned = groups.plans(filtered, all_specs=all_specs)
        self.assertEqual([p.addresses for p in planned], [("0xc", "0xd")])

    def test_the_front_tab_stands_for_the_tile(self) -> None:
        specs = [
            {"workspace": "1", "group": 1, "group_index": 1, "_restored_address": "0xa",
             "position": [0, 0], "size": [10, 10]},
            {"workspace": "1", "group": 1, "group_index": 2, "group_active": True,
             "_restored_address": "0xb", "position": [0, 0], "size": [10, 10]},
            {"workspace": "1", "_restored_address": "0xc", "position": [10, 0], "size": [10, 10]},
        ]
        reps, members = groups.tiles(specs)
        self.assertEqual({spec["_restored_address"] for spec in reps}, {"0xb", "0xc"})
        self.assertEqual(members["0xa"], frozenset({"0xa", "0xb"}))
        self.assertEqual(members["0xb"], frozenset({"0xa", "0xb"}))
        self.assertNotIn("0xc", members)


class ScriptCases(unittest.TestCase):
    def test_the_script_names_every_member_and_the_front_tab(self) -> None:
        plan = groups.GroupPlan(("0xa", "0xb"), 2, True, False)
        text = groups.script([plan], replay.lua)
        self.assertIn(replay.lua("address:0xa"), text)
        self.assertIn(replay.lua("address:0xb"), text)
        self.assertIn("apply(", text)
        self.assertIn(", 2, true, false)", text)
        self.assertIn(groups.SUCCESS, text)
        self.assertIn("group:remove(window)", text)
        self.assertIn("could not remove a tab; left its group together", text)
        self.assertIn("live group has a window outside the restore plan", text)
        self.assertIn("saved group member is missing", text)
        self.assertIn("target.group.current", text)

    def test_a_matching_group_is_updated_without_removing_tabs(self) -> None:
        plan = groups.GroupPlan(("0xa", "0xb"), 2, False, False)
        text = groups.script([plan], replay.lua)
        apply = text.split("local function apply(", 1)[1]
        self.assertLess(apply.index("if members_match"), apply.index("ungroup"))
        self.assertLess(apply.index("select_tab"), apply.index("ungroup"))
        self.assertIn("hl.dsp.group.lock_active", text)
        self.assertIn("hl.dsp.group.move_window", text)
        self.assertIn("out_of_group = true", text)
        self.assertIn("Hyprland rejected the group change; left its group together", text)
        self.assertIn("could not update the active tab or group lock; left the group together", text)
        self.assertNotIn("hl.dsp.group.lock(", text)

    def test_a_confirmed_script_is_a_restored_group(self) -> None:
        specs = [
            {"group": 1, "group_index": 1, "_restored_address": "0xa"},
            {"group": 1, "group_index": 2, "group_active": True, "_restored_address": "0xb"},
        ]
        hypr = Mock(return_value=groups.SUCCESS + "\n")
        self.assertEqual(groups.restore(specs, hypr, replay.lua), groups.GroupResult(1, 1))
        hypr.return_value = "omasession-groups-error: nope"
        self.assertEqual(groups.restore(specs, hypr, replay.lua), groups.GroupResult(1, 0))

    def test_partial_script_confirmation_returns_confirmed_count(self) -> None:
        specs = [
            {"workspace": "1", "group": 1, "group_index": 1, "_restored_address": "0xa"},
            {"workspace": "1", "group": 1, "group_index": 2, "_restored_address": "0xb"},
            {"workspace": "2", "group": 2, "group_index": 1, "_restored_address": "0xc"},
            {"workspace": "2", "group": 2, "group_index": 2, "_restored_address": "0xd"},
        ]
        hypr = Mock(return_value=f"{groups.PARTIAL}:1: missing group window\n")
        self.assertEqual(groups.restore(specs, hypr, replay.lua), groups.GroupResult(2, 1))
        self.assertEqual(hypr.call_args.args[0].count("step(function() apply("), 2)


class PreviewCases(unittest.TestCase):
    def test_a_group_is_one_tile_named_for_its_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "s.toml").write_text(
                '[[window]]\napp_id = "slack"\ngroup = 1\ngroup_index = 1\ngroup_active = true\n'
                'workspace = "1"\nposition = [0, 0]\nsize = [20, 10]\n'
                '[[window]]\napp_id = "chrome"\ngroup = 1\ngroup_index = 2\n'
                'workspace = "1"\nposition = [0, 0]\nsize = [20, 10]\n'
                '[[window]]\napp_id = "foot"\nworkspace = "1"\nposition = [20, 0]\nsize = [10, 10]\n')
            (d / "s.titles.json").write_text(json.dumps({"monitors": [
                {"name": "DP-1", "x": 0, "y": 0, "width": 100, "height": 50, "scale": 1}]}))
            data = layout.load(d, "s")
        self.assertEqual([w["label"] for w in data["windows"]], ["Slack / Chrome", "Foot"])
        self.assertEqual(data["windows"][0]["box"], {"x": 0, "y": 0, "w": 20, "h": 10})


class HistoryCases(unittest.TestCase):
    def test_bringing_another_tab_forward_changes_the_desktop(self) -> None:
        def windows(front: str) -> list[dict]:
            return [
                {"workspace": "1", "order": 0, "app_id": "slack", "launch_cmd": "slack",
                 "group": 1, "group_index": 1, "group_active": front == "slack"},
                {"workspace": "1", "order": 1, "app_id": "chrome", "launch_cmd": "chrome",
                 "group": 1, "group_index": 2, "group_active": front == "chrome"},
            ]
        self.assertNotEqual(history.shape(windows("slack")), history.shape(windows("chrome")))
        same = windows("slack")
        same[0]["title"] = "other"
        self.assertEqual(history.shape(windows("slack")), history.shape(same))

    def test_renumbering_groups_does_not_change_history_shape(self) -> None:
        def desktop(first_gid: int, second_gid: int) -> list[dict]:
            return [
                {"workspace": "1", "order": 0, "app_id": "slack", "launch_cmd": "slack",
                 "group": first_gid, "group_index": 1, "group_active": True},
                {"workspace": "1", "order": 1, "app_id": "chrome", "launch_cmd": "chrome",
                 "group": first_gid, "group_index": 2},
                {"workspace": "1", "order": 2, "app_id": "foot", "launch_cmd": "foot",
                 "group": second_gid, "group_index": 1, "group_active": True},
                {"workspace": "1", "order": 3, "app_id": "ghostty", "launch_cmd": "ghostty",
                 "group": second_gid, "group_index": 2},
            ]
        self.assertEqual(history.shape(desktop(1, 2)), history.shape(desktop(2, 1)))


if __name__ == "__main__":
    unittest.main()
