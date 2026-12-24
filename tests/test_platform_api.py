"""Contract regressions for https://new-api.genolyx.com/api/docs/openapi.json."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import auth_client, http_trace, platform_client
from app.auth_client import AuthClient
from app.config import Settings, settings
from app.models import NotificationStatus, OrderDetailSubmit, SubmitOrderDto


class _Unread(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        yield self.content


def _stored(content, **headers):
    """A storage reply whose body has not been read yet, as on a real connection."""
    return httpx.Response(
        200, headers={k.replace("_", "-"): v for k, v in headers.items()}, stream=_Unread(content)
    )


class PlatformApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.reply = lambda request: httpx.Response(200, json={"body": {}})
        self.real_client = httpx.AsyncClient

        def handle(request):
            self.requests.append(request)
            return self.reply(request)

        self.transport = httpx.MockTransport(handle)
        self.client_patch = patch.object(httpx, "AsyncClient", side_effect=lambda **kw: self.real_client(transport=self.transport, **kw))
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        for key, value in {
            "platform_api_base": "https://new-api.genolyx.com/api",
            "auth_url": "https://new-api.genolyx.com/api/auth/login",
            "platform_api_enabled": True,
            "api_access_key": None,
        }.items():
            original = getattr(settings, key)
            setattr(settings, key, value)
            self.addCleanup(setattr, settings, key, original)
        self.token_patch = patch.object(auth_client._auth_client, "get_token", return_value="platform-token")
        self.token_patch.start()
        self.addCleanup(self.token_patch.stop)
        self.client = platform_client.PlatformClient()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "report.pdf"
        self.file.write_bytes(b"test-output")

    def paths(self):
        return [(r.method, r.url.path) for r in self.requests]

    async def test_default_and_custom_base_login(self):
        config = Settings(_env_file=None, platform_api_base="https://example.test/api/", auth_url=None)
        self.assertEqual(config.platform_api_base, "https://example.test/api")
        self.assertEqual(config.auth_url, "https://example.test/api/auth/login")
        self.assertEqual(Settings(_env_file=None).platform_api_base, "https://new-api.genolyx.com/api")

    async def test_auth_body_and_refresh_logout_contract(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {"accessToken": "new-token", "refreshToken": "refresh"}})
        client = AuthClient()
        self.assertEqual(await client._perform_login(), "new-token")
        self.assertTrue(await client._refresh_access_token())
        await client.logout()
        self.assertEqual(self.paths(), [("POST", "/api/auth/login"), ("POST", "/api/auth/refresh"), ("POST", "/api/auth/logout")])
        self.assertEqual(json.loads(self.requests[-1].content), {"refreshToken": "refresh"})
        self.assertTrue(all(request.headers.get("User-Agent") == "GX-Daemon/1.0" for request in self.requests))
        self.assertFalse(client.has_valid_token)

    async def test_order_service_data(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {"id": "ORDER", "hospitalName": "Hospital", "serviceData": {"patientName": "Patient", "templateKey": "NIPT"}}})
        order = await platform_client.get_order_detail("ORDER")
        self.assertEqual(order.patientName, "Patient")
        self.assertEqual(order.hospital, {"name": "Hospital"})
        self.assertEqual(self.paths(), [("GET", "/api/orders/ORDER")])

    async def test_sequencing_list_and_download(self):
        def reply(r):
            if r.url.host == "storage.test":
                self.assertNotIn("authorization", r.headers)
                return _stored(b"FASTQ", content_length="5")
            if r.url.path.endswith("/orders/ORDER"):
                return httpx.Response(200, json={"body": [{"id": "SEQ", "orderId": None, "filename": "R1.fastq.gz"}]})
            return httpx.Response(
                200,
                json={
                    "body": {
                        "url": "https://storage.test/fastq?X-Amz-Signature=secret-signature"
                    }
                },
            )
        self.reply = reply
        records = await platform_client.get_order_sequencing_data("ORDER")
        self.assertEqual(records[0].asset.path, "R1.fastq.gz")
        with self.assertLogs("app.platform_client", level="INFO") as captured:
            path = await platform_client._download_single_fastq(
                "SEQ", records[0].asset.path, self.temp.name
            )
        self.assertNotIn("secret-signature", "\n".join(captured.output))
        self.assertEqual(Path(path).read_bytes(), b"FASTQ")
        self.assertEqual(self.paths()[:2], [("GET", "/api/sequencing-data/orders/ORDER"), ("GET", "/api/sequencing-data/SEQ")])

    async def test_failed_download_leaves_no_fastq_and_hides_the_signed_url(self):
        replies = {
            "truncated": (_stored(b"FASTQ", content_length="10"), "incomplete"),
            "empty": (_stored(b""), "incomplete"),
            "denied": (httpx.Response(403), "failed \\(403\\)"),
        }
        for name, (storage, message) in replies.items():
            with self.subTest(name):
                self.reply = lambda r: storage if r.url.host == "storage.test" else httpx.Response(
                    200, json={"body": {"url": "https://storage.test/fastq?sig=secret-signature"}}
                )
                with self.assertRaisesRegex(RuntimeError, message) as raised:
                    await platform_client._download_single_fastq("SEQ", "R1.fastq.gz", self.temp.name)
                self.assertNotIn("secret-signature", str(raised.exception))
                self.assertEqual([p.name for p in Path(self.temp.name).iterdir()], ["report.pdf"])

    async def test_download_keeps_the_stored_gzip_bytes(self):
        stored = gzip.compress(b"@read")
        self.reply = lambda r: _stored(stored, content_encoding="gzip") if r.url.host == "storage.test" else httpx.Response(
            200, json={"body": {"url": "https://storage.test/fastq"}}
        )
        with patch.object(settings, "verbose", True):
            path = await platform_client._download_single_fastq("SEQ", "R1.fastq.gz", self.temp.name)
        self.assertEqual(Path(path).read_bytes(), stored)

    async def test_started_path_and_failure(self):
        result = await self.client.notify_analysis_started("ORDER", "carrier_screening")
        self.assertEqual(result.status, NotificationStatus.SUCCESS)
        self.assertEqual(self.paths(), [("PATCH", "/api/orders/ORDER/in-analysis")])
        self.reply = lambda r: httpx.Response(400, json={"message": "no"})
        result = await self.client.notify_analysis_started("ORDER", "carrier_screening")
        self.assertEqual(result.status, NotificationStatus.FAILED)

    async def test_remote_fastq_is_downloaded_and_paired_by_name(self):
        original_fastq_dir = settings.fastq_base_dir
        self.addCleanup(setattr, settings, "fastq_base_dir", original_fastq_dir)
        settings.fastq_base_dir = self.temp.name
        def reply(request):
            if request.url.host == "storage.test":
                content = b"R1" if request.url.path.endswith("/r1") else b"R2"
                return _stored(content)
            if request.url.path.endswith("/orders/DGNPR26120002"):
                return httpx.Response(200, json={"body": [
                    {"id": "S2", "filename": "DGNPR26120002_A260429_R2.fastq.gz"},
                    {"id": "S1", "filename": "DGNPR26120002_A260429_R1.fastq.gz"},
                ]})
            if request.url.path.endswith("/S1"):
                return httpx.Response(200, json={"body": {"url": "https://storage.test/r1"}})
            return httpx.Response(200, json={"body": {"url": "https://storage.test/r2"}})
        self.reply = reply
        dto = SubmitOrderDto(
            patientBirthDate="1990-01-01", sequencingDataMethod="REMOTE",
            labIdentifier=["lab"], type="NIPT",
        )
        order = await platform_client.fetch_full_order(
            "DGNPR26120002",
            OrderDetailSubmit(id="DGNPR26120002", clientId="", age=30, labIdentifier=["lab"]),
            dto,
        )
        self.assertTrue(order.r1_path.endswith("DGNPR26120002_A260429_R1.fastq.gz"))
        self.assertTrue(order.r2_path.endswith("DGNPR26120002_A260429_R2.fastq.gz"))
        self.assertEqual(Path(order.r1_path).read_bytes(), b"R1")
        self.assertEqual(Path(order.r2_path).read_bytes(), b"R2")
        self.assertEqual(self.paths(), [
            ("GET", "/api/sequencing-data/orders/DGNPR26120002"),
            ("GET", "/api/sequencing-data/S1"),
            ("GET", "/r1"),
            ("GET", "/api/sequencing-data/S2"),
            ("GET", "/r2"),
        ])

    async def test_organization_paths_and_prefix(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {"id": "CLIENT", "name": "Client", "prefix": "GX"}})
        self.assertEqual((await platform_client.get_client_detail("CLIENT")).identifier, "GX")
        self.assertEqual((await platform_client.get_client_by_partner("PARTNER")).identifier, "GX")
        self.assertEqual(self.paths(), [("GET", "/api/organization/clients/CLIENT"), ("GET", "/api/organization/partners/PARTNER/client")])

    async def test_results_and_failed_paths(self):
        self.reply = lambda r: httpx.Response(201 if r.method == "POST" else 200, json={"body": {}})
        result_data = {"NIPT": {"final_results": {"QC_result": "PASS"}}}
        self.assertEqual(
            (
                await self.client.notify_analysis_result(
                    "ORDER", "nipt", result_data=result_data
                )
            ).status,
            NotificationStatus.SUCCESS,
        )
        self.assertEqual(
            json.loads(self.requests[-1].content),
            {**result_data, "success": True, "log": ""},
        )
        await self.client.notify_analysis_failed("ORDER", "nipt", "analysis failed")
        self.assertEqual(self.paths(), [("POST", "/api/analysis-results/ORDER"), ("PATCH", "/api/orders/ORDER/failed")])
        self.assertEqual(json.loads(self.requests[-1].content), {"failedReason": "analysis failed"})

    async def test_progress_has_no_documented_endpoint(self):
        result = await self.client.update_order_status("ORDER", "nipt", "RUNNING", 50)
        self.assertEqual(result.status, NotificationStatus.SKIPPED)
        self.assertEqual(self.requests, [])

    async def test_tar_presigned_upload_and_complete(self):
        def reply(r):
            if r.method == "PUT":
                self.assertNotIn("authorization", r.headers)
                self.assertEqual(r.content, self.file.read_bytes())
                return httpx.Response(200)
            return httpx.Response(202 if r.url.path.endswith("/complete") else 201, json={"body": {"key": "tar-key", "url": "https://storage.test/tar"}})
        self.reply = reply
        result = await self.client.upload_analysis_file("ORDER", str(self.file))
        self.assertEqual(result.status, NotificationStatus.SUCCESS)
        self.assertEqual(result.response_code, 202)
        self.assertEqual(self.paths(), [("POST", "/api/analysis-results/ORDER/tar"), ("PUT", "/tar"), ("POST", "/api/analysis-results/ORDER/tar/complete")])

    async def test_pdf_presigned_upload_for_normal_and_signed(self):
        for signed in (False, True):
            self.requests.clear()
            def reply(r):
                if r.method == "PUT":
                    self.assertNotIn("authorization", r.headers)
                    self.assertEqual(r.headers["content-type"], "application/pdf")
                    self.assertEqual(r.content, self.file.read_bytes())
                    return httpx.Response(200)
                return httpx.Response(201, json={"body": {"assetId": "asset", "uploadUrl": "https://storage.test/pdf", "contentType": "application/pdf"}})
            self.reply = reply
            result = await self.client.upload_pdf_report("ORDER", str(self.file), signed=signed)
            self.assertEqual(result.status, NotificationStatus.SUCCESS)
            self.assertEqual(result.response_code, 201)
            self.assertEqual(self.paths(), [("POST", "/api/orders/ORDER/report-upload"), ("PUT", "/pdf"), ("POST", "/api/orders/ORDER/report")])
            metadata = json.loads(self.requests[0].content)
            self.assertEqual(metadata["signed"], signed)
            self.assertEqual(json.loads(self.requests[-1].content), {**metadata, "assetId": "asset"})

    async def test_failed_storage_upload_does_not_store_report(self):
        self.reply = lambda r: httpx.Response(403) if r.method == "PUT" else httpx.Response(201, json={"body": {"uploadUrl": "https://storage.test/pdf", "contentType": "application/pdf", "assetId": "asset"}})
        result = await self.client.upload_pdf_report("ORDER", str(self.file))
        self.assertEqual(result.status, NotificationStatus.FAILED)
        self.assertEqual(len(self.requests), 2)

    async def test_disabled_and_missing_file_do_not_call_api(self):
        settings.platform_api_enabled = False
        self.assertEqual((await self.client.upload_analysis_file("ORDER", str(self.file))).status, NotificationStatus.SKIPPED)
        settings.platform_api_enabled = True
        self.assertEqual((await self.client.upload_pdf_report("ORDER", "/missing.pdf")).status, NotificationStatus.NOT_FOUND)
        self.assertEqual(self.requests, [])

    async def test_resolver_returns_baseline_submit_dto_without_clinical_data(self):
        with patch.object(settings, 'api_username', 'test-user'), patch.object(settings, 'api_password', 'test-password'):
            def reply(request):
                if request.url.path == '/api/orders/ORDER':
                    body = {
                        'id':'ORDER',
                        'clientId':'CLIENT',
                        'sampleId':'sample',
                        'serviceData':{'patientBirthDate':'1990-01-01'},
                    }
                elif request.url.path.endswith('/labs'):
                    body = [{'identifier':'lab'}, {'identifier':None}]
                else:
                    body = {'id':'CLIENT','sequencingDataMethod':'REMOTE'}
                return httpx.Response(200, json={'body':body})
            self.reply = reply
            dto = await platform_client.resolve_portal_submit('ORDER','NIPT',{})
        self.assertEqual(dto.type,'NIPT')
        self.assertEqual(dto.sequencingDataMethod,'REMOTE')
        self.assertEqual(dto.labIdentifier,['lab'])
        self.assertEqual(
            set(dto.model_dump()),
            {'sequencingDataMethod', 'labIdentifier', 'type', 'analysisMode'},
        )
        self.assertEqual(self.paths(), [('GET','/api/orders/ORDER'),('GET','/api/organization/clients/CLIENT'),('GET','/api/organization/clients/CLIENT/labs')])

    async def test_partner_metadata_and_birth_alias(self):
        with patch.object(settings, 'api_username', 'test-user'), patch.object(settings, 'api_password', 'test-password'):
            def reply(request):
                if request.url.path == '/api/orders/ORDER':
                    body = {'partnerId':'PARTNER', 'serviceData':{'patientBirth':'1990-01-01','labIdentifier':['lab']}}
                else:
                    body = {'id':'CLIENT','sequencingDataMethod':'LOCAL'}
                return httpx.Response(200,json={'body':body})
            self.reply = reply
            dto = await platform_client.resolve_portal_submit('ORDER','NIPT',{})
        self.assertEqual(dto.sequencingDataMethod,'LOCAL')
        self.assertEqual(self.paths()[-1],('GET','/api/organization/partners/PARTNER/client'))

    async def test_submit_missing_credentials_does_not_call_platform(self):
        with patch.object(settings, 'api_username', None), patch.object(settings, 'api_password', None):
            with self.assertRaisesRegex(RuntimeError,'API_USERNAME'):
                await platform_client.resolve_portal_submit('ORDER','NIPT',{})
        self.assertEqual(self.requests,[])

    async def test_complete_submit_needs_no_metadata_lookup(self):
        data = {'patientBirthDate':'1990-01-01','sequencingDataMethod':'REMOTE','labIdentifier':['lab']}
        dto = await platform_client.resolve_portal_submit('ORDER','NIPT',data)
        self.assertEqual(dto.type,'NIPT')
        self.assertEqual(dto.sequencingDataMethod, 'REMOTE')
        self.assertEqual(dto.labIdentifier, ['lab'])
        self.assertEqual(self.requests,[])

    async def test_callback_base_is_used_for_result_failed_tar_and_pdf(self):
        callback = 'https://callback.test/custom/api/'

        def reply(request):
            if request.method == 'PUT':
                return httpx.Response(200)
            if request.url.path.endswith('/tar'):
                return httpx.Response(
                    201,
                    json={'body': {'key': 'tar-key', 'url': 'https://storage.test/tar'}},
                )
            if request.url.path.endswith('/report-upload'):
                return httpx.Response(
                    201,
                    json={'body': {
                        'assetId': 'asset',
                        'uploadUrl': 'https://storage.test/pdf',
                        'contentType': 'application/pdf',
                    }},
                )
            return httpx.Response(201, json={'body': {}})

        self.reply = reply
        await self.client.notify_analysis_result('ORDER', 'nipt', callback_url=callback)
        await self.client.notify_analysis_failed('ORDER', 'nipt', 'failed', callback_url=callback)
        await self.client.upload_analysis_file('ORDER', str(self.file), callback_url=callback)
        await self.client.upload_pdf_report('ORDER', str(self.file), callback_url=callback)
        callback_paths = [
            request.url.path for request in self.requests
            if request.url.host == 'callback.test'
        ]
        self.assertEqual(callback_paths, [
            '/custom/api/analysis-results/ORDER',
            '/custom/api/orders/ORDER/failed',
            '/custom/api/analysis-results/ORDER/tar',
            '/custom/api/analysis-results/ORDER/tar/complete',
            '/custom/api/orders/ORDER/report-upload',
            '/custom/api/orders/ORDER/report',
        ])

    async def test_daemon_key_is_only_used_for_analysis_result_post(self):
        with patch.object(settings, 'api_access_key', 'test-daemon-key'):
            client = AuthClient()
            with patch.object(client, 'get_token', return_value='platform-token') as get_token:
                await client.auth_request('POST','https://new-api.genolyx.com/api/analysis-results/ORDER')
                await client.auth_request('GET','https://new-api.genolyx.com/api/orders/ORDER')
                await client.auth_request('GET','https://new-api.genolyx.com/api/sequencing-data/orders/ORDER')
                await client.auth_request('PATCH','https://new-api.genolyx.com/api/orders/ORDER/failed')
                await client.auth_request('POST','https://new-api.genolyx.com/api/analysis-results/ORDER/tar')
        self.assertEqual(self.requests[0].headers['X-API-KEY'],'test-daemon-key')
        self.assertNotIn('Authorization',self.requests[0].headers)
        self.assertEqual(get_token.call_count, 4)
        for request in self.requests[1:]:
            self.assertEqual(request.headers['Authorization'],'Bearer platform-token')
            self.assertNotIn('X-API-KEY', request.headers)

    async def test_bearer_401_refreshes_when_daemon_key_is_configured(self):
        self.reply = lambda r: httpx.Response(401,json={'message':'Unauthorized'})
        with patch.object(settings, 'api_access_key', 'test-daemon-key'):
            client = AuthClient()
            with patch.object(client, 'get_token', return_value='platform-token') as get_token:
                with self.assertRaises(httpx.HTTPStatusError):
                    await client.auth_request('GET','https://new-api.genolyx.com/api/sequencing-data/orders/ORDER')
        self.assertGreaterEqual(get_token.call_count, 2)
        self.assertEqual(len(self.requests), 2)

    async def test_verbose_logs_request_headers_and_body(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {"ok": True}})
        with patch.object(settings, "verbose", True), patch.object(settings, "debug_http", False):
            with self.assertLogs("app.http_trace", level="INFO") as captured:
                await auth_client._auth_client.auth_request(
                    "GET", "https://new-api.genolyx.com/api/orders/ORDER",
                )
        text = "\n".join(captured.output)
        self.assertIn("[Daemon ---------> Portal]", text)
        self.assertIn("request headers:", text)
        self.assertNotIn("Bearer platform-token", text)
        self.assertIn("Authorization: [REDACTED]", text)
        self.assertIn('"ok": true', text)
        self.assertIn("\n    \"body\":", text)

    async def test_verbose_trace_redacts_credentials_tokens_and_signed_urls(self):
        self.reply = lambda r: httpx.Response(
            200,
            json={
                "body": {
                    "accessToken": "response-access-token",
                    "refreshToken": "response-refresh-token",
                    "url": "https://storage.test/file?X-Amz-Signature=secret-signature",
                }
            },
        )
        with patch.object(settings, "verbose", True), patch.object(settings, "debug_http", False):
            with self.assertLogs("app.http_trace", level="INFO") as captured:
                await auth_client._auth_client.auth_request(
                    "POST",
                    "https://new-api.genolyx.com/api/orders/ORDER?key=secret-query",
                    json={
                        "username": "daemon",
                        "password": "login-password",
                        "refreshToken": "request-refresh-token",
                    },
                )
        text = "\n".join(captured.output)
        for secret in (
            "platform-token",
            "secret-query",
            "login-password",
            "request-refresh-token",
            "response-access-token",
            "response-refresh-token",
            "secret-signature",
        ):
            self.assertNotIn(secret, text)
        self.assertIn("[REDACTED]", text)

    async def test_inbound_json_bytes_are_redacted(self):
        rendered = http_trace._format_body(
            b'{"password":"secret-password","accessToken":"secret-token"}'
        )
        self.assertNotIn("secret-password", rendered)
        self.assertNotIn("secret-token", rendered)
        self.assertIn("[REDACTED]", rendered)

    async def test_api_trace_is_silent_without_verbose(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {}})
        with patch.object(settings, "verbose", False), patch.object(settings, "debug_http", False):
            with self.assertNoLogs("app.http_trace", level="INFO"):
                await auth_client._auth_client.auth_request(
                    "GET", "https://new-api.genolyx.com/api/orders/ORDER",
                )

    async def test_daemon_key_401_does_not_attempt_jwt_refresh(self):
        self.reply = lambda r: httpx.Response(401,json={'message':'Unauthorized'})
        with patch.object(settings, 'api_access_key', 'test-daemon-key'):
            client = AuthClient()
            with patch.object(client, 'get_token', side_effect=AssertionError('must not request JWT')):
                with self.assertRaises(httpx.HTTPStatusError):
                    await client.auth_request('POST','https://new-api.genolyx.com/api/analysis-results/ORDER')
        self.assertEqual(len(self.requests),1)


if __name__ == "__main__":
    unittest.main()
