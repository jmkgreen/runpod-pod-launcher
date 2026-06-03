#!/usr/bin/env python3
"""Politely poll Runpod stock and launch a Pod when a matching GPU appears."""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


RUNPOD_GRAPHQL_URL = "https://api.runpod.io/graphql"
DEFAULT_CONFIG = "config.json"
DEFAULT_ENV_FILE = ".local.env"
DEFAULT_LOG = "logs/runpod-launch-attempts.jsonl"
DEFAULT_INTERVAL_SECONDS = 120
DEFAULT_JITTER = 0.15


AVAILABILITY_QUERY = """
query Availability($input: GpuAvailabilityInput) {
  myself {
    datacenters {
      id
      name
      location
      gpuAvailability(input: $input) {
        available
        stockStatus
        gpuTypeId
        gpuTypeDisplayName
        displayName
        id
      }
    }
  }
}
"""


LAUNCH_MUTATION = """
mutation LaunchPod($input: PodFindAndDeployOnDemandInput) {
  podFindAndDeployOnDemand(input: $input) {
    id
    name
    imageName
    machineId
    gpuCount
    networkVolumeId
    machine {
      dataCenterId
      gpuTypeId
      gpuDisplayName
      gpuAvailable
      podHostId
      costPerHr
      currentPricePerGpu
      secureCloud
      supportPublicIp
    }
  }
}
"""


class RunpodError(RuntimeError):
    """Raised when Runpod returns an API or transport error."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_config(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError as exc:
        raise SystemExit(f"Config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Config file is not valid JSON: {path}: {exc}") from exc

    required = ["gpu_type_ids", "network_volume_id"]
    missing = [key for key in required if not config.get(key)]
    if missing:
        raise SystemExit(f"Missing required config value(s): {', '.join(missing)}")

    if not config.get("template_id") and not config.get("image_name"):
        raise SystemExit("Set either template_id or image_name in the config.")

    return config


def load_env_file(path: Path) -> None:
    if not path.exists():
        return

    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                raise SystemExit(f"Invalid env line in {path}:{line_number}. Expected KEY=value.")

            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def normalize_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise SystemExit(f"Expected a string or list of strings, got: {value!r}")


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "***REDACTED***" if any(token in key.lower() for token in ("key", "token", "secret", "password")) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def append_log(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(redact(entry), sort_keys=True) + "\n")


def graphql(api_key: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    request = urllib.request.Request(
        RUNPOD_GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "runpod-pod-launcher/0.1",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RunpodError(f"HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RunpodError(f"Network error: {exc.reason}") from exc

    try:
        result = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RunpodError(f"Runpod returned non-JSON response: {body[:500]}") from exc

    if result.get("errors"):
        messages = "; ".join(error.get("message", str(error)) for error in result["errors"])
        raise RunpodError(messages)

    return result["data"]


def availability_input(config: dict[str, Any]) -> dict[str, Any]:
    keys = {
        "gpu_count": "gpuCount",
        "min_disk": "minDisk",
        "min_memory_in_gb": "minMemoryInGb",
        "min_vcpu_count": "minVcpuCount",
        "secure_cloud": "secureCloud",
        "allowed_cuda_versions": "allowedCudaVersions",
        "min_cuda_version": "minCudaVersion",
        "include_ai_api": "includeAiApi",
    }
    return {
        api_key: config[key]
        for key, api_key in keys.items()
        if key in config and config[key] is not None and config[key] != []
    }


def launch_input(config: dict[str, Any], gpu_type_id: str, data_center_id: str | None) -> dict[str, Any]:
    mapping = {
        "allowed_cuda_versions": "allowedCudaVersions",
        "cloud_type": "cloudType",
        "container_disk_in_gb": "containerDiskInGb",
        "container_registry_auth_id": "containerRegistryAuthId",
        "country_code": "countryCode",
        "cuda_version": "cudaVersion",
        "docker_args": "dockerArgs",
        "env": "env",
        "global_network": "globalNetwork",
        "gpu_count": "gpuCount",
        "image_name": "imageName",
        "min_cuda_version": "minCudaVersion",
        "min_disk": "minDisk",
        "min_download": "minDownload",
        "min_memory_in_gb": "minMemoryInGb",
        "min_upload": "minUpload",
        "min_vcpu_count": "minVcpuCount",
        "name": "name",
        "network_volume_id": "networkVolumeId",
        "ports": "ports",
        "start_jupyter": "startJupyter",
        "start_ssh": "startSsh",
        "support_public_ip": "supportPublicIp",
        "template_id": "templateId",
        "terminate_after": "terminateAfter",
        "volume_in_gb": "volumeInGb",
        "volume_mount_path": "volumeMountPath",
    }
    pod_input = {
        api_key: config[key]
        for key, api_key in mapping.items()
        if key in config and config[key] is not None and config[key] != []
    }
    pod_input["gpuTypeId"] = gpu_type_id
    if data_center_id:
        pod_input["dataCenterId"] = data_center_id
    return pod_input


def interesting_stock(config: dict[str, Any], data: dict[str, Any]) -> list[dict[str, Any]]:
    wanted_gpus = set(normalize_list(config["gpu_type_ids"]))
    wanted_datacenters = set(normalize_list(config.get("data_center_ids")))
    rows: list[dict[str, Any]] = []

    for dc in data["myself"]["datacenters"]:
        if wanted_datacenters and dc["id"] not in wanted_datacenters:
            continue
        for gpu in dc.get("gpuAvailability") or []:
            if gpu.get("gpuTypeId") not in wanted_gpus:
                continue
            rows.append(
                {
                    "data_center_id": dc["id"],
                    "data_center_name": dc.get("name"),
                    "location": dc.get("location"),
                    "gpu_type_id": gpu.get("gpuTypeId"),
                    "gpu_name": gpu.get("gpuTypeDisplayName") or gpu.get("displayName"),
                    "available": bool(gpu.get("available")),
                    "stock_status": gpu.get("stockStatus"),
                }
            )
    return rows


def choose_candidate(config: dict[str, Any], stock: list[dict[str, Any]]) -> tuple[str, str | None] | None:
    for gpu_type_id in normalize_list(config["gpu_type_ids"]):
        for data_center_id in normalize_list(config.get("data_center_ids")) or [None]:
            for row in stock:
                if row["gpu_type_id"] != gpu_type_id or not row["available"]:
                    continue
                if data_center_id and row["data_center_id"] != data_center_id:
                    continue
                return gpu_type_id, row["data_center_id"]
    return None


def sleep_kindly(base_seconds: int, jitter: float) -> None:
    spread = max(0.0, base_seconds * jitter)
    seconds = max(1.0, base_seconds + random.uniform(-spread, spread))
    print(f"Sleeping {seconds:.0f}s before the next check.", flush=True)
    time.sleep(seconds)


def run(config: dict[str, Any], api_key: str, log_path: Path, dry_run: bool) -> int:
    interval_seconds = int(config.get("interval_seconds", DEFAULT_INTERVAL_SECONDS))
    jitter = float(config.get("jitter", DEFAULT_JITTER))
    max_attempts = config.get("max_attempts")
    attempt = 0

    while True:
        attempt += 1
        started_at = utc_now()
        try:
            data = graphql(api_key, AVAILABILITY_QUERY, {"input": availability_input(config)})
            stock = interesting_stock(config, data)
            candidate = choose_candidate(config, stock)

            entry: dict[str, Any] = {
                "timestamp": started_at,
                "attempt": attempt,
                "event": "stock_check",
                "dry_run": dry_run,
                "stock": stock,
            }

            if candidate is None:
                available_count = sum(1 for row in stock if row["available"])
                entry["result"] = "no_matching_stock"
                append_log(log_path, entry)
                print(f"[{started_at}] attempt {attempt}: no launchable match ({available_count} available rows).", flush=True)
                if dry_run:
                    return 1
            elif dry_run:
                gpu_type_id, data_center_id = candidate
                entry.update({"result": "dry_run_match", "selected_gpu_type_id": gpu_type_id, "selected_data_center_id": data_center_id})
                append_log(log_path, entry)
                print(f"[{started_at}] dry run match: {gpu_type_id} in {data_center_id}.", flush=True)
                return 0
            else:
                gpu_type_id, data_center_id = candidate
                pod_input = launch_input(config, gpu_type_id, data_center_id)
                launch_data = graphql(api_key, LAUNCH_MUTATION, {"input": pod_input})
                pod = launch_data["podFindAndDeployOnDemand"]
                entry.update({"result": "launched", "selected_gpu_type_id": gpu_type_id, "selected_data_center_id": data_center_id, "pod": pod})
                append_log(log_path, entry)
                print(f"[{started_at}] launched pod {pod['id']} on {gpu_type_id} in {data_center_id}.", flush=True)
                return 0
        except RunpodError as exc:
            entry = {
                "timestamp": started_at,
                "attempt": attempt,
                "event": "error",
                "dry_run": dry_run,
                "error": str(exc),
            }
            append_log(log_path, entry)
            print(f"[{started_at}] attempt {attempt}: {exc}", file=sys.stderr, flush=True)

        if max_attempts is not None and attempt >= int(max_attempts):
            print(f"Stopped after {attempt} attempt(s) without launching a pod.", flush=True)
            return 1

        sleep_kindly(interval_seconds, jitter)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG, help=f"Path to config JSON. Default: {DEFAULT_CONFIG}")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help=f"Path to local env file. Default: {DEFAULT_ENV_FILE}")
    parser.add_argument("--log", default=DEFAULT_LOG, help=f"Path to JSONL audit log. Default: {DEFAULT_LOG}")
    parser.add_argument("--dry-run", action="store_true", help="Check stock and selection logic once without launching a pod.")
    args = parser.parse_args()

    load_env_file(Path(args.env_file))
    api_key = os.environ.get("RUNPOD_API_KEY")
    if not api_key:
        raise SystemExit("Set RUNPOD_API_KEY in your environment or .local.env before running this script.")

    config = load_config(Path(args.config))
    return run(config, api_key, Path(args.log), args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
