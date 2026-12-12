import unittest

from app.models import Job
from app.services.nipt import NIPTPlugin, resolve_nipt_labcode


class NiptLabcodeTests(unittest.TestCase):
    def test_submit_lab_identifier_is_the_pipeline_labcode(self):
        self.assertEqual(resolve_nipt_labcode({"lab_identifier": ["cordlife"]}), "cordlife")
        job = Job(
            order_id="DGNPR26120002",
            service_code="nipt",
            sample_name="DGNPR26120002",
            work_dir="2612",
            params={"lab_identifier": ["cordlife"], "patient_age": 0},
        )
        parts = NIPTPlugin()._cli_parts(job)
        self.assertEqual(parts[parts.index("--labcode") + 1], "cordlife")

    def test_explicit_labcode_wins_over_identifier(self):
        self.assertEqual(
            resolve_nipt_labcode({"labcode": "ucl", "lab_identifier": ["cordlife"]}),
            "ucl",
        )

    def test_missing_identifier_stays_empty_without_default(self):
        self.assertEqual(resolve_nipt_labcode({}), "")
