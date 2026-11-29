import base64
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import oci
import snatch


class SnatchTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.env = self.directory / "config.env"
        self.env.write_text(
            "SUBNET_ID=ocid1.subnet.test\nA1_PLAN=payg\nBARK_DEVICE_KEY=test-bark-secret\n"
            f"OCI_CONFIG_FILE={self.directory / 'oci-config'}\n"
            f"SSH_PUBLIC_KEY_FILE={self.directory / 'key'}\n",
            encoding="utf-8",
        )
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.cfg = snatch.load_settings(self.env)
        self.cfg.update(state_file=self.directory / "snatched.json", compartment_id="compartment")
        self.job = ["tenancy", "region", "compartment", "subnet", "snatch-arm"]
        self.state = snatch.load_state(self.cfg["state_file"], self.job)
        self.compute = Mock()
        self.compute.list_instances.__name__ = "list_instances"
        self.compute.list_instances.return_value = oci.response.Response(
            200, {}, [], None,
        )
        self.oci_cfg = {"tenancy": "tenancy", "region": "region"}
        self.ads = [SimpleNamespace(name="AD-1")]
        self.subscriptions = [SimpleNamespace(status="READY", is_home_region=True, region_name="region")]
        self.image = SimpleNamespace(id="image", display_name="Ubuntu")
        self.metered = snatch.MeteredA1Usage((0, 0), (0, 0), 48, 100)
        wire_key = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
        self.public_key = "ssh-ed25519 " + base64.b64encode(wire_key).decode("ascii")

    def instance(self, token=None):
        return oci.core.models.Instance(
            id="instance", display_name="snatch-arm", availability_domain="AD-1",
            shape=snatch.SHAPE, lifecycle_state="PROVISIONING",
            freeform_tags={snatch.LAUNCH_TAG: token} if token else {},
        )

    def launch(self):
        return snatch.launch_instance(self.compute, self.cfg, self.state, "AD-1",
                                      self.image.id, self.public_key)

    def run_job(self, *, dry_run=False):
        with patch.object(snatch, "read_metered_month", return_value=self.metered):
            return snatch.run(self.compute, self.cfg, self.state, self.oci_cfg, self.subscriptions,
                              self.ads, self.public_key, dry_run=dry_run, launch_ads=self.ads)

    def test_ssh_key_validation_rejects_private_and_strips_comments(self):
        path = self.directory / "key"
        path.write_bytes(b"-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n")
        with self.assertRaisesRegex(ValueError, "OpenSSH public"):
            snatch.read_ssh_public_keys(path)
        path.write_text(self.public_key + " computer-name\n", encoding="utf-8")
        self.assertEqual(snatch.read_ssh_public_keys(path), self.public_key)

    def test_bark_endpoint_must_use_https_without_userinfo(self):
        for url in ["http://example.test", "https://user:password@example.test"]:
            with self.subTest(url=url):
                with patch.dict(os.environ, {"BARK_SERVER_URL": url}):
                    with self.assertRaisesRegex(ValueError, "HTTPS base URL"):
                        snatch.load_settings(self.env)

    def test_bark_push_uses_json_and_suppresses_secrets_on_failure(self):
        self.state["instances"] = [{
            "instance_id": "instance", "display_name": "snatch-arm", "availability_domain": "AD-1",
            "lifecycle_state": "PROVISIONING", "bark_pending": True,
        }]
        output = io.StringIO()
        with patch.object(snatch.urllib.request, "build_opener") as build_opener:
            opener = build_opener.return_value
            opener.open.side_effect = OSError("raw error contains test-bark-secret")
            with contextlib.redirect_stdout(output), patch.object(snatch.time, "sleep") as sleep:
                snatch.deliver_bark(self.cfg, self.state)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 15, 30])
            self.assertEqual(opener.open.call_count, 4)
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.day.app/push")
            payload = json.loads(request.data)
            self.assertEqual(payload["device_key"], "test-bark-secret")
            self.assertIn("PROVISIONING", payload["body"])
            self.assertTrue(self.state["instances"][0]["bark_pending"])
            self.assertNotIn("test-bark-secret", output.getvalue())
            opener.open.side_effect = None
            opener.open.return_value.__enter__.return_value.read.return_value = b'{"code":200}'
            snatch.deliver_bark(self.cfg, self.state)
            self.assertFalse(self.state["instances"][0]["bark_pending"])

    def test_bark_retries_transient_failure_and_clears_pending_on_success(self):
        result = {
            "instance_id": "instance", "display_name": "snatch-arm", "availability_domain": "AD-1",
            "lifecycle_state": "PROVISIONING", "bark_pending": True,
        }
        self.state["instances"] = [result]
        with patch.object(snatch.urllib.request, "build_opener") as build_opener:
            opener = build_opener.return_value
            response = opener.open.return_value
            response.__enter__.return_value.read.return_value = b'{"code":200}'
            opener.open.side_effect = [TimeoutError(), response]
            with patch.object(snatch.time, "sleep") as sleep:
                snatch.deliver_bark(self.cfg, self.state)
            sleep.assert_called_once_with(5)
            self.assertEqual(opener.open.call_count, 2)
        self.assertFalse(snatch.load_state(self.cfg["state_file"], self.job)["instances"][0]["bark_pending"])

    def test_completed_job_with_pending_bark_returns_distinct_failure(self):
        self.state["instances"] = [{"instance_id": "instance", "bark_pending": True}]
        with patch.object(snatch, "deliver_bark"):
            self.assertEqual(self.run_job(), snatch.BARK_UNDELIVERED)
        self.compute.launch_instance.assert_not_called()

    def test_oci_reads_back_off_on_rate_limit_and_transient_server_errors(self):
        operation = Mock()
        operation.__name__ = "list_instances"
        operation.side_effect = [
            oci.exceptions.ServiceError(429, "TooManyRequests", {}, "rate limit"),
            oci.exceptions.ServiceError(503, "Unavailable", {}, "transient"),
            "response",
        ]
        with patch.object(snatch.time, "sleep") as sleep:
            self.assertEqual(snatch.read_oci(self.cfg, operation, "compartment"), "response")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [300, 30])
        self.assertEqual(operation.call_count, 3)

    def test_oci_permission_failure_is_not_retried(self):
        operation = Mock()
        operation.side_effect = oci.exceptions.ServiceError(403, "NotAuthorized", {}, "missing permission")
        with patch.object(snatch.time, "sleep") as sleep:
            with self.assertRaises(oci.exceptions.ServiceError):
                snatch.read_oci(self.cfg, operation)
        sleep.assert_not_called()
        operation.assert_called_once()

    def test_oci_read_retries_are_bounded(self):
        operation = Mock()
        operation.__name__ = "get_resource_availability"
        operation.side_effect = oci.exceptions.RequestException("temporary network failure")
        with patch.object(snatch.time, "sleep") as sleep:
            with self.assertRaisesRegex(snatch.OCIReadUnavailable, "get_resource_availability still failed"):
                snatch.read_oci(self.cfg, operation)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [15, 30, 60])
        self.assertEqual(operation.call_count, 4)

    def test_launch_persists_token_and_success_before_notification(self):
        def accepted(details, **kwargs):
            pending = snatch.load_state(self.cfg["state_file"], self.job)["pending"]
            self.assertEqual(pending["token"], kwargs["opc_retry_token"])
            self.assertEqual(details.freeform_tags[snatch.LAUNCH_TAG], pending["token"])
            self.assertEqual(details.metadata["ssh_authorized_keys"], self.public_key)
            self.assertEqual(details.source_details.boot_volume_vpus_per_gb, 10)
            return SimpleNamespace(data=self.instance(pending["token"]))

        def notify(cfg, _state):
            saved = snatch.load_state(cfg["state_file"], self.job)
            self.assertIsNone(saved["pending"])
            self.assertEqual(saved["instances"][0]["instance_id"], "instance")
            self.assertNotIn("public_ip", saved["instances"][0])

        self.compute.launch_instance.side_effect = accepted
        with patch.object(snatch, "deliver_bark", side_effect=notify) as bark:
            self.assertEqual(self.launch(), "created")
            bark.assert_called_once()
        self.compute.get_instance.assert_not_called()
        self.compute.list_vnic_attachments.assert_not_called()

    def test_ambiguous_response_blocks_relaunch_until_matching_instance_is_seen(self):
        self.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            503, "ServiceUnavailable", {}, "Unknown outcome",
        )
        with self.assertRaises(oci.exceptions.ServiceError):
            self.launch()
        self.state = snatch.load_state(self.cfg["state_file"], self.job)
        with self.assertRaisesRegex(ValueError, "uncertain outcome"):
            self.run_job()
        self.compute.launch_instance.assert_called_once()
        instance = self.instance(self.state["pending"]["token"])
        self.compute.list_instances.return_value = oci.response.Response(200, {}, [instance], None)
        with patch.object(snatch, "deliver_bark"):
            self.run_job()
        self.compute.launch_instance.assert_called_once()
        self.assertEqual(snatch.load_state(self.cfg["state_file"], self.job)["snatched"], 1)

    def test_capacity_and_rate_limit_clear_the_pending_request(self):
        for status, message, result in [
            (500, "Out of host capacity", "no_capacity"),
            (429, "Too Many Requests", "rate_limited"),
        ]:
            with self.subTest(status=status):
                self.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
                    status, "Test", {}, message,
                )
                self.assertEqual(self.launch(), result)
                self.assertIsNone(snatch.load_state(self.cfg["state_file"], self.job)["pending"])

    def test_quota_failure_stops_without_a_bark_notification(self):
        self.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            400, "LimitExceeded", {}, "Service limit exceeded",
        )
        with patch.object(snatch, "deliver_bark") as bark:
            with self.assertRaisesRegex(ValueError, "service limit or quota"):
                self.launch()
            bark.assert_not_called()
        self.assertIsNone(snatch.load_state(self.cfg["state_file"], self.job)["pending"])

    def test_allowance_preflight_includes_existing_allocations(self):
        with patch.object(snatch, "read_allocations", return_value=(1, 6, 0)):
            with self.assertRaisesRegex(ValueError, "allowance exceeded"):
                self.run_job(dry_run=True)
        self.compute.launch_instance.assert_not_called()

    def test_monthly_preflight_blocks_even_with_no_current_a1_allocations(self):
        self.metered = snatch.MeteredA1Usage((2800, 10000), (0, 0), 48, 100)
        with patch.object(snatch, "read_allocations", return_value=(0, 0, 0)):
            with self.assertRaisesRegex(ValueError, "Projected monthly A1 usage exceeds"):
                self.run_job()
        self.compute.launch_instance.assert_not_called()

    def test_monthly_forecast_handles_full_month_and_unreported_recent_use(self):
        empty = snatch.MeteredA1Usage((0, 0), (0, 0), 0, 744)
        self.assertEqual(snatch.check_monthly_allowance(self.cfg, 1, (0, 0, 0), empty), [2976, 17856])
        recent = snatch.MeteredA1Usage((0, 0), (4, 20), 48, 20)
        self.cfg.update(ocpus=2, memory_gb=12)
        self.assertEqual(
            snatch.check_monthly_allowance(self.cfg, 1, (2, 12, 100), recent),
            [176, 1056],
        )

    def test_metered_usage_aggregates_skus_across_periods_and_pages(self):
        report_hour = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        older_end = datetime(2026, 12, 2, tzinfo=timezone.utc)

        def row(sku, quantity, end):
            return oci.usage_api.models.UsageSummary(
                sku_part_number=sku, computed_quantity=quantity, time_usage_ended=end,
            )

        def response(rows, page=None):
            return oci.response.Response(
                200, {"opc-next-page": page} if page else {},
                oci.usage_api.models.UsageAggregation(items=rows), None,
            )

        with patch.object(oci.usage_api, "UsageapiClient") as client:
            usage = client.return_value.request_summarized_usages
            usage.side_effect = [
                response([row("B93297", 8, older_end)], "next"),
                response([row("B93298", 60, older_end)]),
                response([row("B93297", 2, report_hour), row("B93298", 12, report_hour)]),
            ]
            snapshot = snatch.read_metered_month(self.cfg, self.oci_cfg, report_hour)
        self.assertEqual(snapshot.older, (8, 60))
        self.assertEqual(snapshot.recent, (2, 12))
        self.assertEqual(snapshot.recent_hours, 60)
        self.assertEqual(snapshot.remaining_hours, 636)
        daily_query = usage.call_args_list[0].args[0]
        self.assertEqual(daily_query.granularity, "DAILY")
        self.assertEqual(daily_query.time_usage_started, datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertEqual(daily_query.group_by, ["skuPartNumber", "unit"])
        self.assertEqual(usage.call_args_list[1].kwargs["page"], "next")
        self.assertEqual(usage.call_args_list[2].args[0].granularity, "HOURLY")

    def test_allocation_snapshot_counts_a1_across_regions_and_home_storage(self):
        remote = SimpleNamespace(status="READY", is_home_region=False, region_name="remote")
        self.subscriptions.append(remote)
        limit_data = {
            "standard-a1-core-count": (0.5, None),
            "standard-a1-memory-count": (None, 3),
            "total-storage-gb": (None, 50),
        }

        def availability(_service, limit, tenancy, *, availability_domain, retry_strategy):
            self.assertEqual(tenancy, "tenancy")
            self.assertEqual(availability_domain, "AD-1")
            fractional_usage, used = limit_data[limit]
            return SimpleNamespace(data=SimpleNamespace(fractional_usage=fractional_usage, used=used))

        with patch.object(oci.limits, "LimitsClient") as client:
            with patch.object(oci.identity, "IdentityClient") as identity:
                identity.return_value.list_availability_domains.return_value.data = self.ads
                client.return_value.get_resource_availability.side_effect = availability
                used = snatch.read_allocations(self.cfg, self.oci_cfg, self.subscriptions, self.ads)
        self.assertEqual(used, [1, 6, 50])

    def test_dry_run_never_launches(self):
        with patch.object(snatch, "read_allocations", return_value=(0, 0, 0)):
            with patch.object(snatch, "resolve_image", return_value=self.image):
                with patch.object(snatch, "deliver_bark") as bark:
                    self.run_job(dry_run=True)
        bark.assert_not_called()
        self.compute.launch_instance.assert_not_called()
        self.assertFalse(self.cfg["state_file"].exists())

    def test_capacity_retries_reuse_metered_usage_within_an_hour(self):
        self.compute.launch_instance.side_effect = [
            oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity"),
            SimpleNamespace(data=self.instance()),
        ]
        with contextlib.ExitStack() as stack:
            clock = stack.enter_context(patch.object(snatch, "datetime", wraps=datetime))
            clock.now.return_value = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
            stack.enter_context(patch.object(snatch.time, "sleep"))
            stack.enter_context(patch.object(snatch, "read_allocations", return_value=(0, 0, 0)))
            stack.enter_context(patch.object(snatch, "resolve_image", return_value=self.image))
            self.cfg["bark_key"] = None
            report = stack.enter_context(patch.object(
                snatch, "read_metered_month", return_value=self.metered,
            ))
            status = snatch.run(self.compute, self.cfg, self.state, self.oci_cfg,
                                self.subscriptions, self.ads, self.public_key,
                                dry_run=False, launch_ads=self.ads)
        self.assertEqual(status, 0)
        self.assertEqual(self.compute.launch_instance.call_count, 2)
        report.assert_called_once()

    def test_cli_creates_once_and_reuses_saved_state(self):
        self.cfg["ssh_key_file"].write_text(self.public_key, encoding="utf-8")
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"STATE_FILE": str(self.cfg["state_file"])}))
            stack.enter_context(patch.object(snatch.sys, "argv", ["snatch.py", "--config", str(self.env)]))
            stack.enter_context(patch.object(oci.config, "from_file", return_value=self.oci_cfg))
            stack.enter_context(patch.object(oci.config, "validate_config"))
            identity = stack.enter_context(patch.object(oci.identity, "IdentityClient")).return_value
            identity.list_region_subscriptions.return_value.data = self.subscriptions
            identity.list_availability_domains.return_value.data = self.ads
            stack.enter_context(patch.object(oci.core, "ComputeClient", return_value=self.compute))
            network = stack.enter_context(patch.object(oci.core, "VirtualNetworkClient")).return_value
            network.get_subnet.return_value.data = SimpleNamespace(
                prohibit_public_ip_on_vnic=False, availability_domain=None, compartment_id="compartment",
            )
            stack.enter_context(patch.object(snatch, "read_allocations", return_value=(0, 0, 0)))
            stack.enter_context(patch.object(snatch, "read_metered_month", return_value=self.metered))
            stack.enter_context(patch.object(snatch, "resolve_image", return_value=self.image))
            stack.enter_context(patch.dict(os.environ, {"BARK_DEVICE_KEY": ""}))
            self.env.write_text(self.env.read_text(encoding="utf-8").replace("BARK_DEVICE_KEY=test-bark-secret\n", ""),
                                encoding="utf-8")
            self.compute.launch_instance.return_value.data = self.instance()
            self.assertEqual(snatch.main(), 0)
            self.assertEqual(snatch.main(), 0)
            self.compute.launch_instance.assert_called_once()
            launch_details = self.compute.launch_instance.call_args.args[0]
            self.assertEqual(launch_details.compartment_id, "compartment")
            self.assertTrue(launch_details.create_vnic_details.assign_public_ip)
            network.get_vnic.assert_not_called()

    def test_existing_instance_name_blocks_creation_without_state(self):
        self.compute.list_instances.return_value = oci.response.Response(
            200, {}, [self.instance()], None,
        )
        with self.assertRaisesRegex(ValueError, "existing instance"):
            self.run_job()
        self.compute.launch_instance.assert_not_called()

    def test_existing_legacy_record_counts_toward_the_target(self):
        self.cfg["state_file"].write_text(
            '{"target_count":1,"snatched":1,"instances":[{"instance_id":"legacy","public_ip":"test"}]}',
            encoding="utf-8",
        )
        self.state = snatch.load_state(self.cfg["state_file"], self.job)
        self.run_job()
        self.compute.launch_instance.assert_not_called()

    def test_local_state_lock_rejects_a_second_runner(self):
        with snatch.lock_state(self.cfg["state_file"]):
            with self.assertRaisesRegex(ValueError, "holds the state lock"):
                with snatch.lock_state(self.cfg["state_file"]):
                    self.fail("Second runner acquired the state lock.")


if __name__ == "__main__":
    unittest.main()
