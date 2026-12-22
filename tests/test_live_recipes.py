"""Tests for the live sheet link, the Gemini model order and run logging."""

from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace
from unittest import mock

import openpyxl
import pandas as pd
from google.genai import errors
import httpx

from src import genai_client, run_logging
from src.alchemy_cleaner import CleanerError
from src.inventory_tracking import highlight_changes, track_inventory_from_formatted_combos
from src.live_recipes import build_live_recipes

KEYS = ["Currency", "Eggs"]
NAMES = ["Leaf", "Sand", "Water", "Flame", "Steel", "Power", "Egg", "Petal"]


def add_tab(book, title, names=NAMES, cells=None, fill="5 Currency", hidden=False):
    sheet = book.create_sheet(title)
    for i, name in enumerate(names):
        sheet.cell(3, 3 + i, name)
        sheet.cell(5 + i, 1, name)
        for j in range(len(names)):
            value = (cells or {}).get((name, names[j]), fill)
            if value:
                sheet.cell(5 + i, 3 + j, value)
    if hidden:
        sheet.sheet_state = "hidden"


def build(*tabs):
    book = openpyxl.Workbook()
    book.remove(book.active)
    for title, options in tabs:
        add_tab(book, title, **options)
    buffer = io.BytesIO()
    book.save(buffer)
    return build_live_recipes(buffer.getvalue(), KEYS)


class LiveRecipeTests(unittest.TestCase):
    def test_new_partly_filled_event_takes_over_with_its_own_order(self):
        order = NAMES[::-1]
        live = build(
            ("8.9 Recipe Matrix", {}),
            ("8.10 Recipe Matrix", {"names": order, "fill": None, "cells": {("Leaf", "Sand"): "3 Pet Eggs"}}),
        )
        self.assertEqual((live.sheet, live.known, live.total), ("8.10 Recipe Matrix", 1, 36))
        self.assertEqual(list(live.frame.index), order)
        self.assertEqual(live.frame.loc["Sand", "Leaf"], "3 Eggs")

    def test_hidden_copy_missing_and_empty_tabs_are_ignored(self):
        live = build(
            ("8.2 Recipe Matrix", {}),
            ("9.1 Recipe Matrix", {"hidden": True}),
            ("Copy of 9.2", {}),
            ("9.3 Missing Recipes", {}),
            ("9.4 Recipe Matrix", {"fill": None}),
        )
        self.assertEqual(live.sheet, "8.2 Recipe Matrix")

    def test_bad_cells_are_left_out_and_reported(self):
        live = build(("8.2", {"cells": {
            ("Leaf", "Leaf"): "4 Moon Rocks",
            ("Leaf", "Sand"): "1 Currency",
            ("Sand", "Leaf"): "2 Currency",
        }}))
        self.assertEqual(live.known, 34)
        self.assertEqual(live.skipped, ["Leaf + Leaf: 4 Moon Rocks", "Leaf + Sand: 1 Currency or 2 Currency"])
        self.assertEqual(live.frame.loc["Sand", "Leaf"], "")

    def test_spelling_corrections_are_listed(self):
        live = build(("8.2", {"cells": {("Leaf", "Leaf"): "7 Curency", ("Sand", "Sand"): "Watr"}}))
        self.assertEqual((live.known, live.frame.loc["Sand", "Sand"]), (36, "Water"))
        self.assertEqual(live.corrected, ["7 Curency -> 7 Currency", "Watr -> Water"])

    def test_markup_in_ingredient_names_is_refused(self):
        with self.assertRaisesRegex(CleanerError, "unexpected ingredient names"):
            build(("8.2", {"names": ["<img src=x>", *NAMES[1:]]}))

    def test_no_usable_tab_fails(self):
        with self.assertRaises(CleanerError):
            build(("8.2", {"hidden": True}), ("Notes", {"fill": None}))


class GeminiTests(unittest.TestCase):
    def read(self, responses, names=("Sand", "Leaf")):
        calls = []

        def stream(model, contents, config):
            calls.append((model, contents[0].parts[1].text))
            reply = responses[len(calls) - 1]
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, int):
                raise errors.ClientError(reply, {"error": {"message": "x"}})
            return [SimpleNamespace(text=reply)]

        client = SimpleNamespace(models=SimpleNamespace(generate_content_stream=stream))
        with mock.patch("google.genai.Client", return_value=client):
            try:
                return genai_client.extract_counts_from_image(b"x", "image/png", list(names), "key"), calls
            except genai_client.ScreenshotReadError as exc:
                return exc, calls

    def test_newest_model_first_and_prompt_follows_order(self):
        (model, counts), calls = self.read([json.dumps({"Sand": 3, "Leaf": 4})])
        self.assertEqual((model, counts), ("gemini-helium", {"Sand": 3, "Leaf": 4}))
        self.assertIn("exact order:\nSand, Leaf\n", calls[0][1])
        self.assertIn("exact order:\nLeaf, Sand\n", self.read(['{"Leaf": 1}'], ("Leaf", "Sand"))[1][0][1])

    def test_retired_model_falls_back(self):
        with mock.patch("builtins.print") as log:
            (model, _counts), calls = self.read([404, "not json", '{"Sand": 1}'])
        logged = [call.args[0] for call in log.call_args_list]
        self.assertRegex(logged[0], "gemini-helium failed: 404 .*x")
        self.assertIn("gemini-4-hydrogen failed: no counts", logged[1])
        self.assertIn("read by gemini-3.8-flash", logged[2])
        self.assertEqual(model, "gemini-3.8-flash")
        self.assertEqual(len(calls), 3)

    def test_bad_key_stops_and_total_failure_is_an_error(self):
        result, calls = self.read([401])
        self.assertIsInstance(result, genai_client.ScreenshotReadError)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(self.read([httpx.ConnectError("down")])[0], genai_client.ScreenshotReadError)
        self.assertIsInstance(self.read([404] * 4)[0], genai_client.ScreenshotReadError)


class ChangingIngredientTests(unittest.TestCase):
    def test_inventory_view_without_scale(self):
        combos = [{"input1": "Leaf", "input2": "Sand", "count": 1, "result": "5 Currency", "is_ingredient": False}]
        view = highlight_changes(track_inventory_from_formatted_combos({"Leaf": 2, "Sand": 2}, combos), ["Leaf", "Sand"])
        self.assertEqual(list(view.data.columns), ["Step", "Action", "Currency", "Leaf", "Sand"])

    def test_run_log_matches_columns_by_name(self):
        sheet = mock.Mock(col_count=4)
        sheet.row_values.return_value = ["timestamp", "Leaf", "Sand", "Currency"]
        with mock.patch.object(run_logging, "is_logging_configured", return_value=True), \
                mock.patch.object(run_logging, "_get_worksheet", return_value=sheet):
            self.assertTrue(run_logging.log_run({"Sand": 1, "Egg": 2}, {"Currency": 9}, ["Sand", "Egg"], ["Currency"]))
        sheet.add_cols.assert_called_once_with(1)
        sheet.update.assert_called_once_with(
            range_name="A1", values=[["timestamp", "Leaf", "Sand", "Currency", "Egg"]])
        self.assertEqual(sheet.append_row.call_args[0][0][1:], ["", 1, 9, 2])


if __name__ == "__main__":
    unittest.main()
