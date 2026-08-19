#!/usr/bin/env python3
"""
Parse WLC show-running-config 2.4 GHz RF profiles and create them in Catalyst Center.

WLC stanza example:
    ap dot11 24ghz rf-profile Garage-RF-802.11bg
     channel add 1
     channel add 6
     coverage voice rssi threshold -70
     high-density rx-sop threshold custom -79
     rate RATE_12M mandatory
     rate RATE_11M supported
     trap threshold clients 70
     no shutdown

Catalyst Center API:
    POST /dna/intent/api/v1/wirelessSettings/rfProfiles
    https://developer.cisco.com/docs/catalyst-center/2-3-7-10/create-rf-profile/
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import requests
import urllib3

# WLC rate token -> Catalyst Center API numeric string
WLC_RATE_MAP: dict[str, str] = {
    "RATE_1M": "1",
    "RATE_2M": "2",
    "RATE_5_5M": "5.5",
    "RATE_6M": "6",
    "RATE_9M": "9",
    "RATE_11M": "11",
    "RATE_12M": "12",
    "RATE_18M": "18",
    "RATE_24M": "24",
    "RATE_36M": "36",
    "RATE_48M": "48",
    "RATE_54M": "54",
}

RX_SOP_MAP = {
    "high": "HIGH",
    "medium": "MEDIUM",
    "low": "LOW",
    "auto": "AUTO",
}

PROFILE_HEADER = re.compile(r"^ap dot11 24ghz rf-profile (?P<name>\S+)\s*$")


@dataclass
class WlcRfProfile24:
    name: str
    channels: list[int] = field(default_factory=list)
    description: str | None = None
    rates_supported: set[str] = field(default_factory=set)
    rates_mandatory: set[str] = field(default_factory=set)
    coverage_data_rssi: int | None = None
    coverage_voice_rssi: int | None = None
    coverage_exception: int | None = None
    coverage_client_level: int | None = None
    rx_sop: str | None = None
    rx_sop_custom: int | None = None
    max_clients: int | None = None
    min_power_level: int | None = None
    power_threshold_v1: int | None = None
    shutdown: bool = False


def _sort_rates(rate_tokens: set[str]) -> list[str]:
    """Return API rate strings sorted numerically."""

    def key(token: str) -> float:
        return float(WLC_RATE_MAP[token])

    return [WLC_RATE_MAP[t] for t in sorted(rate_tokens, key=key)]


def parse_wlc_rf_profiles_24ghz(config_text: str) -> list[WlcRfProfile24]:
    """Extract all ap dot11 24ghz rf-profile blocks from WLC show run output."""
    profiles: list[WlcRfProfile24] = []
    current: WlcRfProfile24 | None = None

    for raw_line in config_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("!"):
            continue

        header = PROFILE_HEADER.match(line)
        if header:
            if current is not None:
                profiles.append(current)
            current = WlcRfProfile24(name=header.group("name"))
            continue

        if current is None:
            continue

        # Stop collecting when another top-level ap/rf stanza begins.
        if line.startswith("ap dot11 ") and " rf-profile " in line:
            profiles.append(current)
            current = WlcRfProfile24(name=line.split()[-1])
            continue

        if line.startswith("ap ") and " rf-profile " not in line:
            profiles.append(current)
            current = None
            continue

        if m := re.match(r"^channel add (\d+)$", line):
            current.channels.append(int(m.group(1)))
        elif m := re.match(r'^description "(.*)"$', line):
            current.description = m.group(1)
        elif m := re.match(r"^description (.*)$", line):
            current.description = m.group(1).strip('"')
        elif m := re.match(r"^rate (\S+) (supported|mandatory|disable)$", line):
            token, action = m.group(1), m.group(2)
            if token not in WLC_RATE_MAP:
                continue
            if action == "supported":
                current.rates_supported.add(token)
            elif action == "mandatory":
                current.rates_mandatory.add(token)
                current.rates_supported.add(token)
            else:
                current.rates_supported.discard(token)
                current.rates_mandatory.discard(token)
        elif m := re.match(r"^coverage data rssi threshold (-?\d+)$", line):
            current.coverage_data_rssi = int(m.group(1))
        elif m := re.match(r"^coverage voice rssi threshold (-?\d+)$", line):
            current.coverage_voice_rssi = int(m.group(1))
        elif m := re.match(r"^coverage exception (\d+)$", line):
            current.coverage_exception = int(m.group(1))
        elif m := re.match(r"^coverage level (\d+)$", line):
            current.coverage_client_level = int(m.group(1))
        elif m := re.match(r"^high-density rx-sop threshold custom (-?\d+)$", line):
            current.rx_sop = "CUSTOM"
            current.rx_sop_custom = int(m.group(1))
        elif m := re.match(r"^high-density rx-sop threshold (\S+)$", line):
            level = m.group(1).lower()
            current.rx_sop = RX_SOP_MAP.get(level, level.upper())
        elif m := re.match(r"^trap threshold clients (\d+)$", line):
            current.max_clients = int(m.group(1))
        elif m := re.match(r"^tx-power min (\d+)$", line):
            current.min_power_level = int(m.group(1))
        elif m := re.match(r"^tx-power v1 threshold (-?\d+)$", line):
            current.power_threshold_v1 = int(m.group(1))
        elif line == "shutdown":
            current.shutdown = True
        elif line == "no shutdown":
            current.shutdown = False

    if current is not None:
        profiles.append(current)

    return profiles


def wlc_profile_to_catalyst_payload(profile: WlcRfProfile24) -> dict[str, Any]:
    """Map a parsed WLC 2.4 GHz RF profile to Catalyst Center createRFProfile JSON."""
    data_rates = _sort_rates(profile.rates_supported)
    mandatory_rates = _sort_rates(profile.rates_mandatory)

    if not data_rates:
        # Safe fallback when WLC only inherits defaults without explicit rates.
        data_rates = ["6", "12", "24"]
    if not mandatory_rates:
        # API allows up to 2 mandatory rates that must be a subset of dataRates.
        mandatory_rates = [r for r in ("6", "12") if r in data_rates][:2]
        if not mandatory_rates:
            mandatory_rates = data_rates[:2]

    radio_b: dict[str, Any] = {
        "parentProfile": "CUSTOM",
        "dataRates": ",".join(data_rates),
        "mandatoryDataRates": ",".join(mandatory_rates),
    }

    if profile.channels:
        radio_b["radioChannels"] = ",".join(str(c) for c in sorted(set(profile.channels)))

    if profile.rx_sop:
        radio_b["rxSopThreshold"] = profile.rx_sop
    if profile.rx_sop_custom is not None:
        radio_b["customRxSopThreshold"] = profile.rx_sop_custom

    if profile.min_power_level is not None:
        radio_b["minPowerLevel"] = profile.min_power_level
    if profile.power_threshold_v1 is not None:
        radio_b["powerThresholdV1"] = profile.power_threshold_v1
    if profile.max_clients is not None:
        radio_b["maxRadioClients"] = profile.max_clients

    chd: dict[str, int] = {}
    if profile.coverage_client_level is not None:
        chd["chdClientLevel"] = profile.coverage_client_level
    if profile.coverage_data_rssi is not None:
        chd["chdDataRssiThreshold"] = profile.coverage_data_rssi
    if profile.coverage_voice_rssi is not None:
        chd["chdVoiceRssiThreshold"] = profile.coverage_voice_rssi
    if profile.coverage_exception is not None:
        chd["chdExceptionLevel"] = profile.coverage_exception
    if chd:
        radio_b["coverageHoleDetectionProperties"] = chd

    return {
        "rfProfileName": profile.name,
        "defaultRfProfile": False,
        "enableRadioTypeA": False,
        "enableRadioTypeB": True,
        "enableRadioType6GHz": False,
        "radioTypeBProperties": radio_b,
    }


class CatalystCenterClient:
    """Minimal Catalyst Center client for RF profile creation."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        verify_ssl: bool = True,
        timeout: int = 30,
    ) -> None:
        self.base_url = host if host.startswith("http") else f"https://{host}"
        self.base_url = self.base_url.rstrip("/")
        self.username = username
        self.password = password
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = verify_ssl
        self._token: str | None = None

        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def authenticate(self) -> str:
        url = urljoin(self.base_url + "/", "dna/system/api/v1/auth/token")
        response = self.session.post(
            url,
            auth=(self.username, self.password),
            headers={"Content-Type": "application/json"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        token = payload.get("Token") or payload.get("token")
        if not token:
            raise RuntimeError(f"Authentication succeeded but no token returned: {payload}")
        self._token = token
        return token

    @property
    def token(self) -> str:
        if not self._token:
            return self.authenticate()
        return self._token

    def create_rf_profile(self, body: dict[str, Any]) -> dict[str, Any]:
        url = urljoin(
            self.base_url + "/",
            "dna/intent/api/v1/wirelessSettings/rfProfiles",
        )
        response = self.session.post(
            url,
            headers={
                "Content-Type": "application/json",
                "X-Auth-Token": self.token,
            },
            json=body,
            timeout=self.timeout,
        )
        if response.status_code == 401:
            self._token = None
            response = self.session.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "X-Auth-Token": self.token,
                },
                json=body,
                timeout=self.timeout,
            )
        try:
            data = response.json()
        except requests.JSONDecodeError:
            data = {"raw": response.text}
        return {
            "status_code": response.status_code,
            "body": data,
            "profile": body.get("rfProfileName"),
        }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create Catalyst Center RF profiles from WLC 2.4 GHz RF profile config.",
    )
    parser.add_argument(
        "config_file",
        help="Path to WLC show running-config export",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("CATALYST_CENTER_HOST"),
        help="Catalyst Center hostname or URL (or set CATALYST_CENTER_HOST)",
    )
    parser.add_argument(
        "--username",
        default=os.environ.get("CATALYST_CENTER_USERNAME"),
        help="API username (or set CATALYST_CENTER_USERNAME)",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("CATALYST_CENTER_PASSWORD"),
        help="API password (or set CATALYST_CENTER_PASSWORD)",
    )
    parser.add_argument(
        "--profile",
        action="append",
        dest="profiles",
        help="Only process matching RF profile name(s); repeatable",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print Catalyst Center JSON payloads without calling the API",
    )
    parser.add_argument(
        "--output",
        help="Write generated payloads to a JSON file",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Disable TLS certificate verification",
    )
    parser.add_argument(
        "--skip-shutdown",
        action="store_true",
        help="Skip WLC profiles marked with shutdown",
    )
    return parser


def main() -> int:
    args = build_arg_parser().parse_args()

    config_path = args.config_file
    with open(config_path, encoding="utf-8", errors="replace") as handle:
        config_text = handle.read()

    profiles = parse_wlc_rf_profiles_24ghz(config_text)
    if args.profiles:
        wanted = set(args.profiles)
        profiles = [p for p in profiles if p.name in wanted]
        missing = wanted - {p.name for p in profiles}
        if missing:
            print(
                f"Warning: profile(s) not found in config: {', '.join(sorted(missing))}",
                file=sys.stderr,
            )

    if args.skip_shutdown:
        profiles = [p for p in profiles if not p.shutdown]

    payloads = [wlc_profile_to_catalyst_payload(p) for p in profiles]
    print(f"Parsed {len(profiles)} WLC 2.4 GHz RF profile(s).")

    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(payloads, handle, indent=2)
        print(f"Wrote payloads to {args.output}")

    if args.dry_run:
        print(json.dumps(payloads, indent=2))
        return 0

    if not args.host or not args.username or not args.password:
        print(
            "Error: --host, --username, and --password are required unless --dry-run is used.",
            file=sys.stderr,
        )
        return 2

    client = CatalystCenterClient(
        args.host,
        args.username,
        args.password,
        verify_ssl=not args.insecure,
    )

    results: list[dict[str, Any]] = []
    for payload in payloads:
        result = client.create_rf_profile(payload)
        results.append(result)
        status = result["status_code"]
        name = result["profile"]
        if status in (200, 202):
            print(f"[OK] {name}: HTTP {status}")
        else:
            print(f"[FAIL] {name}: HTTP {status} -> {result['body']}", file=sys.stderr)

    failed = [r for r in results if r["status_code"] not in (200, 202)]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
