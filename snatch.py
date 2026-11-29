#!/usr/bin/env python3
"""Request A1.Flex capacity through OCI and report accepted launches to Bark."""

import argparse
import base64
import binascii
import json
import math
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import oci
from oci.exceptions import ServiceError

SHAPE = "VM.Standard.A1.Flex"
LAUNCH_TAG = "oracle-snatch-request"
ROOT_DIR = Path(__file__).resolve().parent
ALLOWANCES = {"free": (2, 12), "payg": (4, 24)}
TERMINAL_STATES = {"TERMINATING", "TERMINATED"}
A1_LIMITS = (("compute", "standard-a1-core-count"), ("compute", "standard-a1-memory-count"))


def log(message):
    print(f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}",
          flush=True)


def load_env_file(path):
    if not path.exists():
        return {}
    settings = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip().startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        settings[name.strip()] = value.strip().strip('"').strip("'")
    return settings


def load_settings(path):
    settings = load_env_file(path)

    def setting(name, default=None):
        return os.environ.get(name) or settings.get(name) or default

    plan = setting("A1_PLAN", "free").lower()
    if plan not in ALLOWANCES:
        raise ValueError("A1_PLAN must be free or payg.")
    max_cpu, max_memory = ALLOWANCES[plan]
    cfg = {
        "plan": plan,
        "subnet_id": setting("SUBNET_ID"),
        "compartment_id": setting("COMPARTMENT_ID"),
        "image_id": setting("IMAGE_ID"),
        "display_name": setting("DISPLAY_NAME", "snatch-arm"),
        "ocpus": float(setting("OCPUS", str(max_cpu))),
        "memory_gb": float(setting("MEMORY_GB", str(max_memory))),
        "boot_volume_gb": int(setting("BOOT_VOLUME_GB", "50")),
        "target_count": int(setting("TARGET_COUNT", "1")),
        "interval": int(setting("INTERVAL_SECONDS", "120")),
        "rate_limit_sleep": int(setting("RATE_LIMIT_SLEEP_SECONDS", "300")),
        "oci_config_file": Path(setting("OCI_CONFIG_FILE", "~/.oci/config")).expanduser(),
        "oci_profile": setting("OCI_PROFILE", "DEFAULT"),
        "ssh_key_file": Path(setting("SSH_PUBLIC_KEY_FILE", "~/.ssh/id_ed25519.pub")).expanduser(),
        "state_file": Path(setting("STATE_FILE", str(ROOT_DIR / "snatched.json"))).expanduser().resolve(),
        "bark_key": setting("BARK_DEVICE_KEY"),
        "assign_ipv6_ip": setting("ASSIGN_IPV6_IP", "false").strip().lower() in {
            "1", "true", "yes", "on",
        },
    }
    if not cfg["subnet_id"] or not cfg["subnet_id"].startswith("ocid1.subnet."):
        raise ValueError("Set SUBNET_ID to an OCI subnet OCID.")
    if not 1 <= cfg["target_count"] <= 4:
        raise ValueError("TARGET_COUNT must be between 1 and 4.")
    if not (1 <= cfg["ocpus"] <= max_cpu and 1 <= cfg["memory_gb"] <= max_memory
            and 50 <= cfg["boot_volume_gb"] <= 200):
        raise ValueError("OCPUS, MEMORY_GB or BOOT_VOLUME_GB is outside the selected allowance.")
    check_allowance(cfg, cfg["target_count"], (0, 0, 0))
    if min(cfg["interval"], cfg["rate_limit_sleep"]) <= 0:
        raise ValueError("Retry intervals must be positive.")
    try:
        bark_url = urllib.parse.urlsplit(setting("BARK_SERVER_URL", "https://api.day.app"))
        if (bark_url.scheme != "https" or not bark_url.hostname or bark_url.username is not None
                or bark_url.query or bark_url.fragment or not bark_url.netloc.isascii()
                or bark_url.port == 0
                or any(char.isspace() for char in bark_url.geturl())):
            raise ValueError
    except ValueError:
        raise ValueError("BARK_SERVER_URL must be an HTTPS base URL without credentials, query or fragment.") from None
    cfg["bark_endpoint"] = bark_url.geturl().rstrip("/") + "/push"
    return cfg


def check_allowance(cfg, count, used):
    max_cpu, max_memory = ALLOWANCES[cfg["plan"]]
    limits = (max_cpu, max_memory, 200)
    requested = (cfg["ocpus"], cfg["memory_gb"], cfg["boot_volume_gb"])
    for unit, current, increment, cap in zip(("OCPU", "GB RAM", "GB storage"), used, requested, limits):
        if current + count * increment > cap:
            raise ValueError(f"Configured {cfg['plan']} allowance exceeded for {unit}: "
                             f"{current:g} allocated + {count * increment:g} requested, cap {cap:g}.")


def read_ssh_public_keys(path):
    valid_types = {
        b"ssh-rsa", b"ssh-ed25519", b"ecdsa-sha2-nistp256", b"ecdsa-sha2-nistp384",
        b"ecdsa-sha2-nistp521", b"sk-ssh-ed25519@openssh.com", b"sk-ecdsa-sha2-nistp256@openssh.com",
    }
    message = "SSH_PUBLIC_KEY_FILE must contain OpenSSH public keys, such as id_rsa.pub."
    with path.open("rb") as file:
        contents = file.read(16_385)
    if not contents.strip() or len(contents) > 16_384:
        raise ValueError(message)
    keys = []
    for line in contents.splitlines():
        if not line.strip():
            continue
        fields = line.split(maxsplit=2)
        if len(fields) < 2 or fields[0] not in valid_types:
            raise ValueError(message)
        key_type, encoded = fields[:2]
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except binascii.Error:
            raise ValueError(message) from None
        name_end = 4 + len(key_type)
        if (len(decoded) <= name_end or int.from_bytes(decoded[:4], "big") != len(key_type)
                or decoded[4:name_end] != key_type):
            raise ValueError(message)
        keys.append((key_type + b" " + encoded).decode("ascii"))
    return "\n".join(keys)


class NoBarkRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def deliver_bark(cfg, state):
    if not cfg["bark_key"]:
        return
    for result in state["instances"]:
        if not result.get("bark_pending"):
            continue
        request = urllib.request.Request(
            cfg["bark_endpoint"],
            data=json.dumps({
                "device_key": cfg["bark_key"],
                "title": "Oracle A1 实例已提交创建",
                "body": f"{result['display_name']} · {result['availability_domain']} · "
                        f"{result['lifecycle_state']}",
                "group": "oracle-snatch",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.build_opener(NoBarkRedirect()).open(request, timeout=15) as response:
                accepted = json.loads(response.read(8192)).get("code") == 200
        except (OSError, ValueError, AttributeError):
            accepted = False
        if not accepted:
            log("Bark notification failed. Run again to retry the saved notification.")
            continue
        result["bark_pending"] = False
        save_state(cfg["state_file"], state)


@contextmanager
def lock_state(path):
    lock_path = path.with_name(path.name + ".lock")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Another process holds the state lock, or file locking is unavailable.") from None
        yield


def load_state(path, job):
    if not path.exists():
        return {"job": job, "pending": None, "instances": [], "snatched": 0}
    state = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(state, dict) or not isinstance(state.get("instances"), list)
            or any(not isinstance(item, dict) or not item.get("instance_id")
                   for item in state["instances"])):
        raise ValueError("Invalid state file. Inspect it and OCI before creating anything.")
    if state.get("job", job) != job:
        raise ValueError("State belongs to another OCI job. Configure a separate STATE_FILE.")
    state["job"] = job
    state.setdefault("pending", None)
    pending = state["pending"]
    if pending is not None and (not isinstance(pending, dict) or not pending.get("name")
                                or not pending.get("token")):
        raise ValueError("Invalid pending launch in the state file. Inspect OCI before proceeding.")
    return state


def save_state(path, state):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as file:
            temp_path = Path(file.name)
            json.dump(state, file, indent=2, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_path, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def record_instance(cfg, state, instance, send_bark):
    if not instance or not instance.id:
        raise ValueError("OCI did not return an instance OCID. The pending request was retained.")
    state["instances"].append({
        "instance_id": instance.id,
        "display_name": instance.display_name,
        "availability_domain": instance.availability_domain,
        "shape": instance.shape,
        "ocpus": getattr(instance.shape_config, "ocpus", cfg["ocpus"]),
        "memory_gb": getattr(instance.shape_config, "memory_in_gbs", cfg["memory_gb"]),
        "lifecycle_state": instance.lifecycle_state,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "bark_pending": send_bark and bool(cfg["bark_key"]),
    })
    state["snatched"] = len(state["instances"])
    state["pending"] = None
    save_state(cfg["state_file"], state)
    log(f"OCI accepted {instance.display_name}: {instance.id} ({instance.lifecycle_state}).")


def instance_name(cfg, index):
    return cfg["display_name"] if index == 0 else f"{cfg['display_name']}-{index + 1}"


def reconcile_instances(compute, cfg, state, dry_run):
    pending = state["pending"]
    names = {instance_name(cfg, index) for index in range(cfg["target_count"])}
    if pending:
        names.add(pending["name"])
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances, cfg["compartment_id"],
    ).data
    active = [item for item in instances if item.lifecycle_state not in TERMINAL_STATES]
    if pending:
        matches = [item for item in active
                   if item.shape == SHAPE and item.display_name == pending["name"]
                   and (item.freeform_tags or {}).get(LAUNCH_TAG) == pending["token"]]
        if len(matches) != 1:
            raise ValueError("A previous launch has an uncertain outcome. Inspect OCI Audit and "
                             "Instances before starting a new job. The pending request was retained.")
        if dry_run:
            log(f"Found the pending instance {matches[0].id}. A normal run will record it.")
            return
        record_instance(cfg, state, matches[0], send_bark=True)

    saved = {item["instance_id"] for item in state["instances"]}
    for instance in active:
        if instance.display_name in names and instance.id not in saved:
            raise ValueError(f"An existing instance uses the name {instance.display_name!r}: "
                             f"{instance.id}. Review it before using a different display name.")


def resolve_image(compute, compartment_id, image_id):
    if image_id:
        return compute.get_image(image_id).data
    images = compute.list_images(
        compartment_id, operating_system="Canonical Ubuntu", shape=SHAPE,
        sort_by="TIMECREATED", sort_order="DESC",
    ).data
    if not images:
        raise ValueError("No Canonical Ubuntu image found for " + SHAPE)
    return images[0]


def read_allocations(oci_cfg, subscriptions, home_ads):
    """Read current tenancy-wide A1 allocations and home-region block storage."""
    used = [0, 0, 0]
    for subscription in subscriptions:
        if subscription.status != "READY":
            continue
        regional_config = dict(oci_cfg, region=subscription.region_name)
        client = oci.limits.LimitsClient(regional_config)
        if subscription.is_home_region:
            ads = home_ads
            resources = A1_LIMITS + (("block-storage", "total-storage-gb"),)
        else:
            ads = oci.identity.IdentityClient(regional_config).list_availability_domains(
                oci_cfg["tenancy"],
            ).data
            resources = A1_LIMITS
        for ad in ads:
            for index, (service, limit) in enumerate(resources):
                availability = client.get_resource_availability(
                    service, limit, oci_cfg["tenancy"], availability_domain=ad.name,
                ).data
                amount = availability.fractional_usage
                if amount is None:
                    amount = availability.used
                if amount is None or not math.isfinite(amount) or amount < 0:
                    raise ValueError(f"OCI did not report valid allocation for {limit} in {ad.name}.")
                used[index] += amount
    return used


def build_launch_details(cfg, ad_name, image_id, ssh_key_text, pending):
    return oci.core.models.LaunchInstanceDetails(
        display_name=pending["name"],
        compartment_id=cfg["compartment_id"],
        availability_domain=ad_name,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=cfg["ocpus"], memory_in_gbs=cfg["memory_gb"],
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=cfg["subnet_id"], assign_public_ip=True, assign_ipv6_ip=cfg["assign_ipv6_ip"],
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image_id, boot_volume_size_in_gbs=cfg["boot_volume_gb"], boot_volume_vpus_per_gb=10,
        ),
        metadata={"ssh_authorized_keys": ssh_key_text},
        freeform_tags={LAUNCH_TAG: pending["token"]},
    )


def launch_instance(compute, cfg, state, ad_name, image_id, ssh_key_text):
    pending = {"name": instance_name(cfg, len(state["instances"])), "token": str(uuid.uuid4())}
    details = build_launch_details(cfg, ad_name, image_id, ssh_key_text, pending)
    state["pending"] = pending
    save_state(cfg["state_file"], state)
    try:
        response = compute.launch_instance(details, opc_retry_token=pending["token"],
                                           retry_strategy=oci.retry.NoneRetryStrategy())
    except ServiceError as error:
        message = (error.message or "").lower()
        capacity_error = (error.code == "OutOfHostCapacity" or "out of host capacity" in message
                          or message.startswith("out of capacity for shape"))
        quota_error = error.code in {"LimitExceeded", "QuotaExceeded"}
        if not (capacity_error or quota_error or error.status in {400, 401, 403, 404, 422, 429}):
            raise  # Keep the pending request until it can be reconciled.
        state["pending"] = None
        save_state(cfg["state_file"], state)
        if quota_error:
            raise ValueError(f"OCI refused the request due to a service limit or quota: {error.code}.") from None
        if error.status == 429:
            log(f"[{ad_name}] OCI rate limited the request.")
            return "rate_limited"
        if capacity_error:
            log(f"[{ad_name}] Out of host capacity.")
            return "no_capacity"
        raise
    record_instance(cfg, state, response.data, send_bark=True)
    deliver_bark(cfg, state)
    return "created"


def run(compute, cfg, state, oci_cfg, subscriptions, ads, ssh_key_text, *, dry_run, launch_ads):
    state["target_count"] = cfg["target_count"]
    image = None
    while True:
        reconcile_instances(compute, cfg, state, dry_run)
        remaining = cfg["target_count"] - len(state["instances"]) - bool(state["pending"])
        if not dry_run:
            deliver_bark(cfg, state)
        if remaining <= 0:
            log("Target already reached. No additional instances requested.")
            return
        used = read_allocations(oci_cfg, subscriptions, ads)
        check_allowance(cfg, remaining, used)
        if image is None:
            image = resolve_image(compute, cfg["compartment_id"], cfg["image_id"])
            log(f"Target: {cfg['target_count']} × {SHAPE} {cfg['ocpus']:g} OCPU / "
                f"{cfg['memory_gb']:g} GB, {cfg['boot_volume_gb']} GB boot, image {image.display_name}.")
        if dry_run:
            log(f"Dry run OK. Current allocation: {used[0]:g} OCPU, {used[1]:g} GB RAM, "
                f"{used[2]:g} GB block storage. No instance requested.")
            return
        delay = cfg["interval"]
        for ad in launch_ads:
            result = launch_instance(compute, cfg, state, ad.name, image.id, ssh_key_text)
            if result == "created":
                break
            if result == "rate_limited":
                delay = cfg["rate_limit_sleep"]
                break
            time.sleep(5)
        else:
            log("No capacity in the available domains.")
        if len(state["instances"]) >= cfg["target_count"]:
            return
        time.sleep(delay)


def main():
    parser = argparse.ArgumentParser(description="Request OCI A1.Flex instances and notify Bark.")
    parser.add_argument("--config", type=Path,
                        default=os.environ.get("ORACLE_SNATCH_CONFIG", ROOT_DIR / "config.env"))
    parser.add_argument("--dry-run", action="store_true", help="Check configuration and OCI allocations.")
    args = parser.parse_args()

    try:
        cfg = load_settings(args.config.expanduser())
        ssh_key_text = read_ssh_public_keys(cfg["ssh_key_file"])
        oci_cfg = oci.config.from_file(str(cfg["oci_config_file"]), cfg["oci_profile"])
        oci.config.validate_config(oci_cfg)
        identity = oci.identity.IdentityClient(oci_cfg)
        subscriptions = identity.list_region_subscriptions(oci_cfg["tenancy"]).data
        region = oci.regions.REGIONS_SHORT_NAMES.get(oci_cfg["region"], oci_cfg["region"])
        if not any(item.is_home_region and item.status == "READY" and item.region_name == region
                   for item in subscriptions):
            raise ValueError("Use the OCI home region in the selected profile.")
        ads = identity.list_availability_domains(oci_cfg["tenancy"]).data
        if not ads:
            raise ValueError("OCI returned no availability domains.")
        network = oci.core.VirtualNetworkClient(oci_cfg)
        subnet = network.get_subnet(cfg["subnet_id"]).data
        if subnet.prohibit_public_ip_on_vnic:
            raise ValueError("SUBNET_ID must allow public IPv4 addresses.")
        if subnet.availability_domain:
            launch_ads = [ad for ad in ads if ad.name == subnet.availability_domain]
            if not launch_ads:
                raise ValueError("Subnet availability domain is not in the OCI home region.")
        else:
            launch_ads = ads
        cfg["compartment_id"] = cfg["compartment_id"] or subnet.compartment_id
        job = [oci_cfg["tenancy"], region, cfg["compartment_id"], cfg["subnet_id"], cfg["display_name"]]
        compute = oci.core.ComputeClient(oci_cfg)
        if not cfg["bark_key"]:
            log("Bark is disabled. Set BARK_DEVICE_KEY to receive creation notifications.")
        with lock_state(cfg["state_file"]):
            state = load_state(cfg["state_file"], job)
            run(compute, cfg, state, oci_cfg, subscriptions, ads, ssh_key_text,
                dry_run=args.dry_run, launch_ads=launch_ads)
    except ServiceError as error:
        log(f"OCI request failed: {error.status} {error.code} (request ID: {error.request_id}). "
            "Check IAM permissions and OCI state before retrying.")
        return 1
    except oci.exceptions.RequestException:
        log("OCI connection failed. Any pending launch was retained for reconciliation.")
        return 1
    except (OSError, ValueError, oci.exceptions.ClientError, oci.exceptions.ConfigFileNotFound,
            oci.exceptions.ProfileNotFound, oci.exceptions.InvalidConfig) as error:
        log(f"Stopped: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
