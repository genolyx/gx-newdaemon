import unittest
from unittest.mock import patch

from app.models import Job
from app.services.nipt import NIPTPlugin


class NiptLabcodeTests(unittest.TestCase):
    def job(self, params):
        return Job(
            order_id="DGNPR26120002",
            service_code="nipt",
            sample_name="DGNPR26120002",
            work_dir="2612",
            params=params,
        )

    def test_explicit_job_labcode_is_used(self):
        job = self.job({"labcode": "cordlife", "patient_age": 30})
        parts = NIPTPlugin()._cli_parts(job)
        self.assertEqual(parts[parts.index("--labcode") + 1], "cordlife")

    def test_explicit_labcode_wins_over_config_default(self):
        with patch("app.services.nipt.settings") as config:
            config.nipt_root_dir = "/data/nipt"
            config.nipt_default_labcode = "default"
            config.nipt_no_resume = False
            config.nipt_run_gxcnv = True
            config.nipt_run_wcx = True
            config.nipt_run_wc = True
            config.nextflow_executable = "nextflow"
            parts = NIPTPlugin()._cli_parts(
                self.job({"labcode": "ucl", "patient_age": 30})
            )
        self.assertEqual(parts[parts.index("--labcode") + 1], "ucl")

    def test_config_default_is_used_when_job_labcode_is_missing(self):
        with patch("app.services.nipt.settings.nipt_default_labcode", "default"):
            parts = NIPTPlugin()._cli_parts(self.job({"patient_age": 30}))
        self.assertEqual(parts[parts.index("--labcode") + 1], "default")

    def test_pipeline_command_rejects_missing_labcode(self):
        async def run():
            with patch("app.services.nipt.settings.nipt_default_labcode", ""):
                await NIPTPlugin().get_pipeline_command(self.job({"patient_age": 30}))

        with self.assertRaisesRegex(RuntimeError, "labcode not set"):
            import asyncio
            asyncio.run(run())

    def test_pipeline_command_rejects_missing_age_after_labcode_validation(self):
        async def run():
            await NIPTPlugin().get_pipeline_command(self.job({"labcode": "cordlife"}))

        with self.assertRaisesRegex(RuntimeError, "--age not set"):
            import asyncio
            asyncio.run(run())
