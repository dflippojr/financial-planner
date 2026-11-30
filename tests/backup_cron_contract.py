"""One real-dependency contract, run inside the built backup image by Docker smoke.

BusyBox crond's debug output exposes its five parsed field bitmaps. Feed every
case to that parser, separated by a known sentinel schedule, and compare EVERY
accepted case with masks from the production parse_five_field_cron function.
The app image generates that reference JSON; no Django is needed here.
Rejected forms must be refused instead of normalized.
No clock changes, backup commands, database or third-party test tools needed.
"""

import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import tempfile
import time
import unittest

from backup_cron_cases import CASES, SENTINEL, SENTINEL_MASKS
from backup_cron_day_model import busybox_dates

sys.path.insert(0, "/opt/financial-planner")
from validate_cron import validate_cron  # noqa: E402 - installed backup-image module


def parsed_blocks(log):
    masks = re.findall(r"(?m)^(?:crond: )?([01]{7,60})\r?$", log)
    blocks = []
    start = index = 0
    while index + 5 <= len(masks):
        if tuple(masks[index:index + 5]) == SENTINEL_MASKS:
            blocks.append(tuple(masks[start:index]))
            index += 5
            start = index
        else:
            index += 1
    return blocks


def busybox_parses_cases():
    with tempfile.TemporaryDirectory(prefix="backup-cron-contract-") as directory:
        # One process parses the entire grid. A sentinel after each line lets
        # even malformed lines contribute zero/partial masks without losing
        # alignment. ':' is harmless if a minute boundary occurs during startup.
        contents = "".join(f"{case.expression} :\n{SENTINEL} :\n" for case in CASES)
        Path(directory, "root").write_text(contents, encoding="utf-8")
        process = subprocess.Popen(
            ["/bin/busybox", "crond", "-f", "-d", "0", "-c", directory],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        log = b""
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stderr, selectors.EVENT_READ)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    for key, _ in selector.select(timeout=0.1):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            raise AssertionError(f"crond exited before parsing the grid: {log.decode(errors='replace')}")
                        log += chunk
                    blocks = parsed_blocks(log.decode(errors="replace"))
                    if len(blocks) == len(CASES):
                        return blocks
                raise AssertionError(f"crond did not expose all field bitmaps: {log.decode(errors='replace')}")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            if process.stderr:
                process.stderr.close()


class BackupCronContract(unittest.TestCase):
    def test_validator_and_busybox_share_the_allowed_grid(self):
        self.assertEqual(os.geteuid(), 0, "run this contract as root in the backup image")
        reference = json.loads(Path(os.environ["STANDARD_CRON_MASKS_PATH"]).read_text(encoding="utf-8"))
        standard = reference["cases"]
        self.assertEqual(set(standard), {case.name for case in CASES if case.accepted})
        blocks = busybox_parses_cases()
        for case, actual in zip(CASES, blocks, strict=True):
            with self.subTest(case=case.name, expression=case.expression):
                try:
                    validate_cron(case.expression)
                except ValueError as error:
                    self.assertFalse(case.accepted, str(error))
                    self.assertIn("BACKUP_CRON", str(error))
                    if case.field:
                        self.assertIn(case.field, str(error))
                else:
                    self.assertTrue(case.accepted, "validator accepted an unsupported form")
                if case.accepted:
                    # BusyBox's DOM array includes unused bit 0; calendar days
                    # are 1-31. No real day, month or weekday bit is normalized.
                    comparable = (*actual[:2], actual[2][1:], *actual[3:])
                    self.assertEqual(comparable, tuple(standard[case.name]["masks"]),
                                     "BusyBox disagrees with parse_five_field_cron")
                    fields = re.split(r"[ \t]+", case.expression.strip(" \t"))
                    self.assertTrue(fields[2] == "*" or fields[4] == "*", "accepted day fields need a literal '*'")
                    # Keep raw DOM bit 0 for FixDayDow; mask equivalence alone
                    # cannot establish equality of the combined day selection.
                    self.assertEqual(busybox_dates(actual, reference["year"]), standard[case.name]["dates"],
                                     "BusyBox combined-day model disagrees with parse_five_field_cron over full year")


if __name__ == "__main__":
    unittest.main()
