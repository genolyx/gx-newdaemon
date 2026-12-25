"""Portal submit contracts for the shared platform submit flow."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from app import main
from app.models import SubmitOrderDto


class PortalSubmitTests(unittest.TestCase):
    def setUp(self):
        self.qm = MagicMock()
        self.qm.enqueue = AsyncMock()
        self.enqueue_platform = AsyncMock()
        self.patches = [
            patch.object(main, 'get_queue_manager', return_value=self.qm),
            patch.object(main, 'get_plugin', return_value=object()),
            patch.object(main, '_enqueue_platform_order', self.enqueue_platform),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.headers = {'X-API-Key': main.ACCESS_KEY} if main.ACCESS_KEY else {}
        self.payload = {
            'patientBirthDate': '1990-01-01',
            'sequencingDataMethod': 'REMOTE',
            'labIdentifier': ['lab'],
            'sampleBarcode': 'barcode',
        }

    def post(self, path, body):
        return self.client.post(path, json=body, headers=self.headers)

    def test_verbose_inbound_submit_keeps_the_request_body(self):
        from app.config import settings
        with patch.object(settings, "verbose", True), patch.object(settings, "debug_http", False):
            with self.assertLogs("app.http_trace", level="INFO") as captured:
                response = self.post("/orders/NIPT/TEST_ORDER", self.payload)
        self.assertEqual(response.status_code, 200, response.text)
        text = "\n".join(captured.output)
        self.assertIn("[Portal ---------> Daemon]", text)
        self.assertIn("patientBirthDate", text)
        self.assertIn("1990-01-01", text)

    def test_access_log_redacts_query_parameters(self):
        with self.assertLogs("app.logging_config", level="INFO") as captured:
            response = self.post(
                "/orders/NIPT/TEST_ORDER?api_key=secret-query-key",
                self.payload,
            )
        self.assertEqual(response.status_code, 200, response.text)
        text = "\n".join(captured.output)
        self.assertNotIn("secret-query-key", text)
        self.assertIn("?[REDACTED]", text)

    def test_required_order_prefix_refuses_other_orders(self):
        from app.config import settings
        with patch.object(settings, "required_order_prefix", "TEST"):
            refused = self.post("/orders/NIPT/NIPTAA26120001", self.payload)
            self.assertEqual(refused.status_code, 400, refused.text)
            self.enqueue_platform.assert_not_awaited()
            local_order = {"order_id": "CSAA26120001", "service_code": "carrier_screening"}
            for action in ("save", "submit"):
                local = self.post(f"/order/carrier_screening/{action}", local_order)
                self.assertEqual(local.status_code, 400, local.text)
                self.assertIn("start with TEST", local.text)
            accepted = self.post("/orders/NIPT/TEST_ORDER", self.payload)
        self.assertEqual(accepted.status_code, 200, accepted.text)

    def test_nipt_route_without_redundant_body_type(self):
        response = self.post('/orders/NIPT/TEST_ORDER', self.payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['order_id'], 'TEST_ORDER')
        self.enqueue_platform.assert_awaited_once()
        self.assertEqual(self.enqueue_platform.call_args.args[-1].service_code, 'nipt')
        self.assertEqual(self.enqueue_platform.call_args.args[-2].type, 'NIPT')
        self.qm.enqueue.assert_not_awaited()

    def test_new_route_resolves_baseline_dto_and_delegates_to_shared_core(self):
        resolved = SubmitOrderDto(
            sequencingDataMethod='REMOTE', labIdentifier=['lab'], type='NIPT'
        )
        with patch.object(main, 'resolve_portal_submit', return_value=resolved) as resolver:
            with patch.object(main, '_platform_submit_core', new_callable=AsyncMock) as core:
                core.return_value = {'status': 'queued'}
                response = self.post('/orders/NIPT/TEST_ORDER', self.payload)
        self.assertEqual(response.status_code, 200, response.text)
        resolver.assert_awaited_once_with('TEST_ORDER', 'NIPT', self.payload | {'analysisMode': 'full'})
        self.assertEqual(core.await_args.args[0], 'TEST_ORDER')
        self.assertIs(core.await_args.args[1], resolved)
        self.assertEqual(core.await_args.args[3], 'nipt')

    def test_service_routing(self):
        for type_, expected in [('SGNIPT','sgnipt'),('CARRIER_SCREENING','carrier_screening'),('WHOLE_EXOME','whole_exome'),('HEALTH_SCREENING','health_screening')]:
            self.qm.enqueue.reset_mock()
            self.enqueue_platform.reset_mock()
            response = self.post(f'/orders/{type_}/TEST_ORDER', self.payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.enqueue_platform.call_args.args[-1].service_code, expected)
            self.qm.enqueue.assert_not_awaited()

    def test_full_analysis_mode_is_accepted(self):
        response = self.post('/orders/NIPT/TEST_ORDER', {**self.payload, 'analysisMode': 'full'})
        self.assertEqual(response.status_code, 200, response.text)
        job = self.enqueue_platform.call_args.args[-1]
        self.assertEqual(job.params['analysis_mode'], 'full')
        self.assertNotIn('algorithm_only', job.params)
        self.assertNotIn('_pipeline_no_resume', job.params)
        self.assertNotIn('_force', job.params)

    def test_nipt_algorithm_only_schedules_exact_rerun_flags(self):
        response = self.post(
            '/orders/NIPT/TEST_ORDER',
            {**self.payload, 'analysisMode': 'algorithm_only'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        job = self.enqueue_platform.call_args.args[-1]
        self.assertTrue(job.params['algorithm_only'])
        self.assertTrue(job.params['_pipeline_no_resume'])
        self.assertTrue(job.params['_force'])
        self.assertNotIn('_pipeline_fresh', job.params)
        self.qm.enqueue.assert_not_awaited()

    def test_non_nipt_algorithm_only_is_rejected(self):
        response = self.post(
            '/orders/SGNIPT/TEST_ORDER',
            {**self.payload, 'analysisMode': 'algorithm_only'},
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.enqueue_platform.assert_not_awaited()

    def test_unknown_analysis_mode_is_rejected(self):
        response = self.post('/orders/NIPT/TEST_ORDER', {**self.payload, 'analysisMode': 'invalid'})
        self.assertEqual(response.status_code, 422, response.text)
        self.enqueue_platform.assert_not_awaited()

    def test_legacy_route_still_works(self):
        response = self.post('/analysis/order/TEST_ORDER/submit', {**self.payload, 'type':'NIPT'})
        self.assertEqual(response.status_code, 200, response.text)
        self.enqueue_platform.assert_awaited_once()

    def test_unknown_and_mismatching_types_rejected(self):
        for type_,body in [('UNKNOWN',self.payload),('NIPT',{**self.payload,'type':'SGNIPT'})]:
            response = self.post(f'/orders/{type_}/TEST_ORDER', body)
            self.assertEqual(response.status_code, 400, response.text)
        self.enqueue_platform.assert_not_awaited()
        self.qm.enqueue.assert_not_awaited()

    def test_metadata_error_does_not_enqueue(self):
        with patch.object(main, 'resolve_portal_submit', side_effect=ValueError('Order metadata is missing')):
            response = self.post('/orders/NIPT/TEST_ORDER', {})
        self.assertEqual(response.status_code, 422)
        self.enqueue_platform.assert_not_awaited()

    def test_empty_and_omitted_body_resolve_order_metadata(self):
        for omit in (False, True):
            self.enqueue_platform.reset_mock()
            resolved = SubmitOrderDto(**self.payload, type='NIPT')
            with patch.object(main, 'resolve_portal_submit', return_value=resolved) as resolver:
                if omit:
                    response = self.client.post('/orders/NIPT/TEST_ORDER', headers=self.headers)
                else:
                    response = self.post('/orders/NIPT/TEST_ORDER', {})
            self.assertEqual(response.status_code, 200, response.text)
            resolver.assert_awaited_once()
            self.enqueue_platform.assert_awaited_once()

    def test_unconfigured_auth_returns_503_before_enqueue(self):
        with patch.object(main, 'resolve_portal_submit', side_effect=RuntimeError('Configure API_USERNAME and API_PASSWORD')):
            response = self.post('/orders/NIPT/TEST_ORDER', {})
        self.assertEqual(response.status_code, 503)
        self.enqueue_platform.assert_not_awaited()

    def test_unsupported_service_preserves_client_error(self):
        with patch.object(main,'get_plugin',return_value=None):
            response = self.post('/orders/NIPT/TEST_ORDER', self.payload)
        self.assertEqual(response.status_code, 400, response.text)
        self.enqueue_platform.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
