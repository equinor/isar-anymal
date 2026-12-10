"""Probe how the robot identifies Environment API missions, tasks and targets.

Creates a small labelled mission, waits for it to reach the robot and, with
--start, runs it while recording the raw mission-progress and inspection events.
The tasks do not navigate, but the robot must be supervised when using --start.

Stages:
  task-ids    One Sleep task. Compares event taskIds with the task ID and label.
  asset-name  One visual InspectFromHere task whose config name differs from its
              label. Compares the inspection assetId with both.
  cleanup     Delete leftover probe resources.

Configuration is read from the environment or .env (ANYMAL_SERVER_URL,
ANYMAL_ROBOT_NAME, ANYMAL_ENVIRONMENT_MAP_ID, ANYMAL_API_EMAIL,
ANYMAL_API_PASSWORD).

Examples:
  python scripts/probe_environment_api.py task-ids
  python scripts/probe_environment_api.py task-ids --start
  python scripts/probe_environment_api.py task-ids --start --no-wait-sync
  python scripts/probe_environment_api.py asset-name --target 1.0,2.0,0.5 --start
"""

import argparse
import json
import os
import threading
import time
from pathlib import Path
from uuid import uuid4

import requests

LABEL_PREFIX = "ISAR-PROBE-"
RESOURCE_TYPES = (
    "missions",
    "points-of-interest/actions",
    "points-of-interest/environment-items",
)


def load_env(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


class Client:
    def __init__(self) -> None:
        self.server = os.environ["ANYMAL_SERVER_URL"].rstrip("/")
        self.robot = os.environ["ANYMAL_ROBOT_NAME"]
        self.map_id = os.environ["ANYMAL_ENVIRONMENT_MAP_ID"]
        response = requests.post(
            f"{self.server}/authentication-service/auth/login",
            json={
                "email": os.environ["ANYMAL_API_EMAIL"],
                "password": os.environ["ANYMAL_API_PASSWORD"],
            },
            timeout=30,
        )
        response.raise_for_status()
        self.headers = {"Authorization": f"Bearer {response.json()['accessToken']}"}

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        response = requests.request(
            method, f"{self.server}{path}", headers=self.headers, timeout=60, **kwargs
        )
        if not response.ok:
            print(f"{method} {path} -> {response.status_code}: {response.text}")
            response.raise_for_status()
        return response

    def env(self, method: str, path: str, **kwargs) -> requests.Response:
        return self.request(
            method, f"/environment-api/maps/{self.map_id}/{path}", **kwargs
        )


def cleanup(client: Client) -> None:
    for resource_type in RESOURCE_TYPES:
        items = client.env(
            "GET", resource_type, params={"label": LABEL_PREFIX, "size": 1000}
        ).json()["items"]
        for item in items:
            if (item.get("label") or "").startswith(LABEL_PREFIX):
                client.env("DELETE", f"{resource_type}/{item['id']}")
                print(f"Deleted {resource_type} {item['id']} ({item['label']})")


def create_mission(client: Client, args: argparse.Namespace) -> dict:
    run = f"{LABEL_PREFIX}{uuid4().hex[:8]}"
    expected: dict = {"run": run}
    if args.stage == "task-ids":
        task = {
            "label": f"{run}-sleep",
            "missionTaskPlugin": "basic_behavior_plugins::Sleep",
        }
    else:
        x, y, z = (float(value) for value in args.target.split(","))
        action = client.env(
            "POST",
            "points-of-interest/actions",
            json={
                "label": f"{run}-action",
                "actionType": "visual_inspection_simple",
                "config": {
                    "name": f"{run}-target",
                    "camera_type": "normal",
                    "camera_mode": "full_auto",
                    "size": {"width": 0.5, "height": 0.5},
                },
                "environmentItem": {
                    "label": f"{run}-item",
                    "pose": {
                        "frameId": "map",
                        "positionX": x,
                        "positionY": y,
                        "positionZ": z,
                    },
                },
            },
        ).json()
        expected.update(
            action_id=action["id"],
            action_label=action["label"],
            config_name=(action.get("config") or {}).get("name"),
        )
        task = {
            "label": f"{run}-inspect",
            "missionTaskPlugin": "visual_inspection_simple_behavior_plugins::InspectFromHere",
            "actionId": action["id"],
        }
    mission = client.env("POST", "missions", json={"label": run}).json()
    tasks = client.env("POST", f"missions/{mission['id']}/tasks", json=[task]).json()
    expected.update(
        mission_id=mission["id"], task_id=tasks[0]["id"], task_label=tasks[0]["label"]
    )
    print("Created:", json.dumps(expected, indent=2))
    return expected


def wait_for_sync(client: Client, mission_id: str, timeout: float) -> None:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        response = client.request(
            "GET", "/anymal-api/mission/predefined", params={"anymal": client.robot}
        ).json()
        uids = [m.get("missionUid") for m in response.get("missionsMetadata") or []]
        if mission_id in uids:
            print(f"Mission visible on robot after {time.monotonic() - started:.1f}s")
            return
        time.sleep(1)
    print(f"Mission not listed on robot after {timeout}s; robot lists: {uids}")


def record(client: Client, endpoint: str, events: list) -> None:
    try:
        with requests.get(
            f"{client.server}/anymal-api/events/{endpoint}",
            params={"anymal": client.robot},
            headers=client.headers,
            stream=True,
            timeout=(30, None),
        ) as response:
            for line in response.iter_lines(decode_unicode=True):
                if line and line.startswith("data:"):
                    events.append(json.loads(line[5:]))
    except Exception as e:
        print(f"Stream {endpoint} failed: {e}")


def run_mission(client: Client, expected: dict, args: argparse.Namespace) -> None:
    lease = client.request(
        "POST",
        "/anymal-api/control-authority/lease",
        params={"anymal": client.robot},
        json={"clientName": "opc", "clientType": "CLCT_REMOTE"},
    ).json()
    print("Lease:", lease)
    progress: list = []
    inspections: list = []
    for name, events in (("mission-progress", progress), ("inspection", inspections)):
        threading.Thread(
            target=record, args=(client, name, events), daemon=True
        ).start()
    try:
        start = client.request(
            "POST",
            "/anymal-api/mission/start-predefined",
            params={"anymal": client.robot, "leaseId": lease["leaseId"]},
            json={"missionDescription": {"missionUid": expected["mission_id"]}},
        ).json()
        print("start-predefined:", start)
        time.sleep(args.listen)
    finally:
        client.request(
            "POST",
            "/anymal-api/control-authority/release",
            params={"anymal": client.robot, "leaseId": lease["leaseId"]},
        )
    out_path = Path(f"{expected['run']}-events.json")
    out_path.write_text(
        json.dumps({"mission-progress": progress, "inspection": inspections}, indent=2)
    )
    print(f"Raw events written to {out_path}")

    task_ids = {
        summary.get("taskId")
        for event in progress
        if (event.get("metadata") or {}).get("missionId") == expected["mission_id"]
        for summary in (event.get("missionSummary") or {}).get("taskSummaries") or []
    }
    mission_ids = {(event.get("metadata") or {}).get("missionId") for event in progress}
    print("\nProgress missionIds:", mission_ids)
    print("Progress taskIds:  ", task_ids)
    print(
        f"  matches task ID    ({expected['task_id']}):",
        expected["task_id"] in task_ids,
    )
    print(
        f"  matches task label ({expected['task_label']}):",
        expected["task_label"] in task_ids,
    )
    if args.stage == "asset-name":
        assets = {event.get("assetId") for event in inspections}
        print("Inspection assetIds:", assets)
        for key in ("config_name", "action_label", "action_id"):
            print(f"  matches {key} ({expected[key]}):", expected[key] in assets)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("stage", choices=("task-ids", "asset-name", "cleanup"))
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument(
        "--target", help="x,y,z of the inspected object in map coordinates"
    )
    parser.add_argument(
        "--start", action="store_true", help="start the mission (robot executes it)"
    )
    parser.add_argument(
        "--no-wait-sync",
        action="store_true",
        help="start immediately to exercise CMS_ERROR_MISSION_UNKNOWN",
    )
    parser.add_argument("--sync-timeout", type=float, default=120)
    parser.add_argument("--listen", type=float, default=60, help="seconds to record")
    parser.add_argument(
        "--keep", action="store_true", help="keep created resources afterwards"
    )
    args = parser.parse_args()
    if args.stage == "asset-name" and not args.target:
        parser.error("asset-name requires --target")

    load_env(args.env_file)
    client = Client()
    if args.stage == "cleanup":
        cleanup(client)
        return

    expected = create_mission(client, args)
    try:
        if not args.no_wait_sync:
            wait_for_sync(client, expected["mission_id"], args.sync_timeout)
        if args.start:
            run_mission(client, expected, args)
    finally:
        if not args.keep:
            cleanup(client)


if __name__ == "__main__":
    main()
