[中文](README.md) | [繁體中文](README.zh-TW.md) | **English** | [日本語](README.ja.md) | [한국어](README.ko.md)

# oracle-snatch

![GitHub stars](https://img.shields.io/github/stars/lucasforster1108-boop/oracle-snatch) ![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

A small Python loop that keeps asking Oracle Cloud's official API for a free ARM instance (VM.Standard.A1.Flex) until one attempt happens to land when capacity opens up and the API says yes.

## Why I wrote this

A1.Flex often reports “Out of host capacity” in busy regions. This script checks availability through OCI at intervals.

In October 2026 I ran a rough version of this loop in the Tokyo region for several days. The log was just "out of capacity" over and over, plus a few 429 rate limits when I set the interval too aggressively. Eventually it grabbed that 4-core / 24 GB machine. Most of my self-hosted services run on it now, and the bill is still 0 to this day. This repo is that loop, cleaned up, with all config pulled out into a file.

I later posted this story on X — the post got 31,885 views and 470 bookmarks. Turns out I am far from the only one tortured by "out of capacity".

## What it does

- Uses only Oracle's official API (the `oci` Python SDK). No console automation, no browser simulation.
- Polls every Availability Domain (AD) in your region, one attempt per AD per round. Tokyo has a single AD; regions with more ADs give you better odds.
- Treats "out of capacity" as "not yet": waits a bit, moves to the next AD, starts the next round.
- Both OCI reads and launch requests use a 300-second default backoff on HTTP 429. Reads also retry transient network and service errors.
- Stops when OCI reports a service limit or quota error.
- Saves the instance OCID to `snatched.json` as soon as OCI accepts creation, then attempts a Bark push. A new instance can still be `PROVISIONING` when the push arrives. Find the IP in the OCI Console once assigned.
- Set `BARK_DEVICE_KEY` to enable Bark. Use `ASSIGN_IPV6_IP` on an IPv6-enabled subnet if needed.
- `--dry-run` checks configuration, image selection, current allocation, and projected monthly A1 usage.

What it does not do: it will not register an account for you, build a VCN, generate API keys, or conjure capacity that does not exist. It just asks, tirelessly, on your behalf.

## Install and use

You need an Oracle Cloud account and an OCI config file (`~/.oci/config`, with an API key set up). Anyone who has used the OCI CLI or SDK already has this file.

You also need a subnet OCID: in the console, Networking -> Virtual Cloud Networks -> your VCN -> Subnets. Pick a public subnet if you want a public IP (you do).

```bash
git clone https://github.com/bolabola/oracle-snatch.git
cd oracle-snatch
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

cp config.example.env config.env
# Edit config.env: set SUBNET_ID, SSH_PUBLIC_KEY_FILE and BARK_DEVICE_KEY
python3 snatch.py --dry-run
python3 snatch.py
```

## Running it long-term

Use CPython 3.11 to 3.14 and a single runner per job. Keep the same state file across restarts. If a launch outcome is uncertain, inspect OCI Audit and Instances. Rerunning can reconcile a tagged instance and retry a saved Bark notification. Bark retries transient failures after 5, 15, and 30 seconds. Exit status `2` means delivery is still pending, and `75` means OCI read retries were exhausted. The systemd example restarts after 120 seconds for those statuses, with up to four starts in a two-hour window. If OCI confirms that no instance was created, back up the state file and set `pending` to `null`, keeping all completed records.

For systemd, install the code and virtual environment in `/opt/oracle-snatch` under administrator ownership and create the `oracle-snatch` system user. Put the config and credentials in `/etc/oracle-snatch`, with group read access for the service account only (for example, `root:oracle-snatch` and mode `0640` for the files). Use absolute paths in both `config.env` and the OCI configuration's `key_file`.

```bash
sudo install -m 0644 oracle-snatch.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oracle-snatch
sudo journalctl -u oracle-snatch -f
```

## Lessons learned the hard way

- `A1_PLAN=payg` allows 4 OCPU / 24 GB total. `A1_PLAN=free` allows 2 OCPU / 12 GB total. Set `A1_PLAN=payg` in existing PAYG configurations that request 4 OCPU / 24 GB.
- Preflight checks current A1 and storage allocations, then combines month-to-date metered A1 usage with a projection through the end of the UTC month. The PAYG allowance is 3,000 OCPU-hours and 18,000 GB-hours. OCI usage data can lag by up to 48 hours and can miss recently stopped or deleted instances. The check reduces the risk of exceeding the free allowance.
- Use a dedicated OCI API user with launch permissions scoped to the target compartment and the required network, image, and volume resources. Grant its group `Allow group OracleSnatch to read resource-availability in tenancy` and `Allow group OracleSnatch to read usage-report in tenancy` for allocation and metered usage checks. [Oracle Usage API permissions](https://docs.oracle.com/en-us/iaas/Content/Billing/Concepts/costanalysisoverview.htm)
- Boot volumes count toward the 200 GB free block storage total. 50 GB is plenty for a small server; do not max out 200 just because it is free — the leftover allowance is more useful for a second machine.
- Capacity drops are irregular, often in the middle of the night. That is the whole point of the loop: at 4 a.m. it is awake, you do not have to be.
- Do not shorten the retry interval to a few seconds. You will not snatch anything faster; you will just eat 429s and then get nothing for a while.

## Files

- `snatch.py`: all the logic, one file
- `config.example.env`: every config option, commented
- `oracle-snatch.service`: sample systemd service

## License

MIT
