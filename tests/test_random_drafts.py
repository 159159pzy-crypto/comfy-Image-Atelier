"""Random draft operations share local storage but never an edit clock with single drafts."""
import unittest
from copy import deepcopy

from tests import test_single_drafts as single


def random_draft(*, extra="Anima", ids=None, motif="Old", count=7):
    return {"settings": {
        "workbench": "random", "version": 1,
        "profiles": {"anima": {"settings": {"model_profile": "anima", "workbench": "random",
                                              "count": count, "extra_prompt": extra}},
                     "moss_image": {"settings": {"model_profile": "moss_image", "workbench": "random",
                                                   "count": 3, "extra_prompt": "MOSS", "prompt_source": "krea_cards"}}},
        "five": {"character": {"mode": "off", "count": 2, "fixed": "  wait  \n  quiet  ",
                               "pool": {"mode": "include", "ids": ["gone"] if ids is None else ids, "excluded_ids": []}}},
        "cards": {"people_count": 1, "character_mode": "off", "motif_mode": "fixed",
                  "motif_fixed": motif, "motif_composition_fixed": "{{cast}}\n  Aligned  ",
                  "strip_character_clothing": False},
    }}


class RandomDraftTests(unittest.IsolatedAsyncioTestCase):
    stop = single.SingleDraftTests.stop
    read = single.SingleDraftTests.read
    apply = single.SingleDraftTests.apply
    asyncSetUp = single.SingleDraftTests.asyncSetUp

    async def start(self):
        await single.SingleDraftTests.start(self)
        self.location = "/api/drafts/random"

    async def test_atomic_draft_keeps_missing_ids_empty_ranges_verbatim_inactive_text_and_profile_settings(self):
        initial = random_draft()
        current = random_draft(ids=[], extra="  Exact   text\n")
        await self.apply("one", 1, 0, before=initial, draft=current)
        self.assertIsNone((await self.read("/api/drafts/single/anima"))["draft"])
        await self.stop()
        await self.start()
        self.assertEqual((await self.read())["draft"], current)
        self.assertEqual((await self.apply("one", 2, 1, before=current, draft=initial))["draft"], initial)
        self.assertEqual((await self.read())["revision"], 2)

    async def test_independent_windows_merge_and_ambiguous_overlapping_edits_recover_only_their_own_group(self):
        initial = random_draft()
        left = random_draft(ids=["north"], extra="Left")
        right = random_draft(ids=["east"], motif="New", count=22)
        await self.apply("left", 1, 0, before=initial, draft=left)
        merged = await self.apply("right", 1, 0, before=initial, draft=right)
        self.assertEqual(merged["draft"], random_draft(ids=["north"], extra="Left", motif="New", count=22))
        self.assertEqual(merged["receipt"]["outcome"], "conflict")
        self.assertEqual(len(merged["candidates"]), 1)
        candidate = merged["candidates"][0]
        self.assertEqual(candidate["draft"], right)
        self.assertEqual(len(candidate["groups"]), 1)
        self.assertIn("人物", candidate["groups"][0])
        result = await self.apply("review", 1, 2, action="restore", candidate=candidate["operation"])
        self.assertEqual(result["draft"], random_draft(ids=["east"], extra="Left", motif="New", count=22))
        self.assertEqual(result["candidates"][0]["draft"], merged["draft"])
        await self.apply("review", 2, 3, action="dismiss", candidate=result["candidates"][0]["operation"])
        self.assertEqual((await self.read())["candidates"], [])

    async def test_old_switch_and_new_wardrobe_are_a_single_edit_through_conflict_and_reopen(self):
        old = random_draft()
        local = deepcopy(old)
        del local["settings"]["cards"]["strip_character_clothing"]
        local["settings"]["cards"]["wardrobe_mode"] = "partial"
        saved = await self.apply("left", 1, 0, before=old, draft=local)
        self.assertEqual(saved["draft"], local)
        right = random_draft(motif="Only the motif can merge")
        right["settings"]["cards"]["strip_character_clothing"] = True
        merged = await self.apply("right", 1, 0, before=old, draft=right)
        self.assertEqual(merged["candidates"][0]["groups"], ["三卡 · 换装"])
        self.assertEqual(merged["draft"]["settings"]["cards"], {
            **local["settings"]["cards"], "motif_fixed": "Only the motif can merge",
        })
        await self.stop()
        await self.start()
        state = await self.read()
        restored = await self.apply("review", 1, state["revision"], action="restore",
                                    candidate=state["candidates"][0]["operation"])
        self.assertEqual(restored["draft"], right)

    async def test_late_legacy_chooses_neither_by_timestamp_nor_by_current_browser_and_is_idempotent(self):
        origin = {"key": "anima-studio:workbenches:v1", "version": 1, "source": "anima", "savedAt": "2024-01-01"}
        original = random_draft()
        await self.apply("first", 1, 0, action="import", origin=origin, draft=original)
        alternate = random_draft(ids=[], motif="")
        later = {**origin, "source": "moss_image", "savedAt": "2034-01-01"}
        result = await self.apply("late", 1, 0, action="import", origin=later, draft=alternate)
        self.assertEqual(result["draft"], original)
        self.assertEqual(result["candidates"][0]["origin"], later)
        self.assertEqual(result["candidates"][0]["draft"], alternate)
        retry = await self.apply("another", 1, 0, action="import", origin=later, draft=alternate)
        self.assertEqual(retry["revision"], result["revision"])
        self.assertEqual(retry["candidates"], result["candidates"])

    async def test_edit_validation_blocks_misfiled_data_but_allows_temporary_generation_conflicts(self):
        original = random_draft()
        value = random_draft(ids=["first", "second"])
        value["settings"]["five"]["character"].update(mode="pool")
        value["settings"]["profiles"]["anima"]["settings"].update(female_count=1, male_count=0)
        await self.apply("good", 1, 0, before=original, draft=value)
        for index, patch in enumerate([
            {"profiles": {"anima": {"settings": {"model_profile": "moss_image", "workbench": "random"}}}},
            {"profiles": {"unknown": {"settings": {"model_profile": "unknown", "workbench": "random"}}}},
            {"profiles": {"anima": {"settings": {"model_profile": "anima", "workbench": "random", "pools": {}}}}},
            {"five": {"character": {"pool": {"ids": "lost"}}}},
            {"cards": {"motif_pool": {"mode": "other", "ids": []}}},
            {"cards": {"wardrobe_mode": "future"}},
            {"cards": {"wardrobe_mode": "partial", "strip_character_clothing": False}},
            {"cards": {"version": 3}},
            {"cards": {"clothing_count": 2}}, {"version": 2}, {"workbench": "single"},
        ]):
            broken = deepcopy(value)
            broken["settings"].update(patch)
            await self.apply("broken", index + 1, 1, before=value, draft=broken, status=400)
        self.assertEqual((await self.read())["draft"], value)

    async def test_history_load_is_atomic_for_only_its_profile_and_mode_including_seeds(self):
        initial = random_draft(extra="old")
        current = random_draft(extra="latest", ids=["north"])
        await self.apply("main", 1, 0, before=initial, draft=current)
        imported = random_draft(extra="old", motif="reused")
        imported["settings"]["profiles"]["moss_image"].update(seedMode="fixed", seed="0", promptSeed=123)
        result = await self.apply("history", 1, 0, action="replace", before=initial, draft=imported, target="moss_image")
        merged = deepcopy(current)
        merged["settings"]["profiles"]["moss_image"] = imported["settings"]["profiles"]["moss_image"]
        merged["settings"]["cards"] = imported["settings"]["cards"]
        self.assertEqual(result["draft"], merged)
        self.assertEqual(result["candidates"], [])
        stale = random_draft(extra="ignored", ids=["south"])
        stale["settings"]["profiles"]["anima"].update(seedMode="fixed", seed="15", promptSeed=0)
        conflict = await self.apply("old", 1, 0, action="replace", before=initial, draft=stale, target="anima")
        self.assertEqual(conflict["draft"], merged)
        self.assertEqual(len(conflict["candidates"]), 1)
        self.assertEqual(conflict["candidates"][0]["draft"], stale)
        await self.apply("invalid", 1, 3, action="replace", before=merged, draft=stale, target="krea2", status=400)
        self.assertEqual((await self.read())["revision"], 3)

    async def test_first_edits_of_an_unseen_model_merge_without_owning_unchanged_default_values(self):
        initial = random_draft()
        del initial["settings"]["profiles"]["moss_image"]
        del initial["settings"]["cards"]
        await self.apply("first", 1, 0, action="import", draft=initial,
                         origin={"key": "anima-random-studio:draft:v4", "version": 4})
        defaults = random_draft()
        first = deepcopy(defaults)
        first["settings"]["profiles"]["moss_image"]["settings"]["count"] = 9
        first["settings"]["cards"]["people_count"] = 2
        result = await self.apply("left", 1, 1, before=defaults, draft=first)
        self.assertEqual(result["draft"], first)
        second = random_draft(motif="东")
        second["settings"]["profiles"]["moss_image"]["settings"]["extra_prompt"] = "west"
        result = await self.apply("right", 1, 1, before=defaults, draft=second)
        first["settings"]["cards"]["motif_fixed"] = "东"
        first["settings"]["profiles"]["moss_image"]["settings"]["extra_prompt"] = "west"
        self.assertEqual(result["draft"], first)
        self.assertEqual(result["candidates"], [])
        await self.apply("erase", 1, 3, action="clear")
        old = await self.apply("right", 2, 2, before=second, draft=defaults)
        self.assertIsNone(old["draft"])
        self.assertEqual(old["candidates"][0]["draft"], defaults)

    async def test_malformed_seed_or_editor_payload_is_rejected_before_advancing_clock(self):
        initial = random_draft()
        for index, patch in enumerate([{"seedMode":"other"}, {"seed":[]}, {"promptSeed":False},
                                       {"settings_patch":{"loras":["missing"]}},
                                       {"settings_patch":{"negative_prompt":{}}}, {"promptPreviews":[]},
                                       {"settings_patch":{"generation_mode":"img2img"}}]):
            broken = deepcopy(initial)
            entry = broken["settings"]["profiles"]["anima"]
            entry["settings"].update(patch.pop("settings_patch", {}))
            entry.update(patch)
            await self.apply("broken", index + 1, 0, before=initial, draft=broken, status=400)
        self.assertEqual((await self.read())["revision"], 0)

    async def test_a_valid_large_range_can_be_edited_twice_without_truncation(self):
        # The catalog supports 50,000 IDs. An ordinary 64-character identity
        # at that scale exceeds the size of a single-workbench form.
        ids = [f"{number:064x}" for number in range(50000)]
        value = random_draft(ids=ids)
        await self.apply("many", 1, 0, before=random_draft(), draft=value)
        next_value = random_draft(ids=ids[:-1])
        await self.apply("many", 2, 1, before=value, draft=next_value)
        saved = await self.read()
        self.assertEqual(saved["draft"]["settings"]["five"]["character"]["pool"]["ids"], ids[:-1])
