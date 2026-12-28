"""
node_client.py

Command-line client of the lighting node. Used by trigger.sh and setup_scan.sh.

It needs only the Python standard library (3.8 or newer), so it runs outside the
container and also on the workstation:

    python3 node_client.py capture [--host ADDRESS]
    python3 node_client.py scan [--add] [--sweep] [--host ADDRESS]
    python3 node_client.py status [--host ADDRESS]

The exit code is 0 if the job succeeded, 1 if it failed and 2 if the node was
busy.
"""

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

POLL_S = 0.5
JOB_TIMEOUT_S = 300.0


def request(base, path, method="GET"):
    """Returns the status code and the decoded JSON answer."""
    call = urllib.request.Request(base + path, method=method, data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(call, timeout=15) as reply:
            return reply.status, json.load(reply)
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.load(error)
        except ValueError:
            return error.code, {"error": str(error)}


def wait_for_enter(base):
    """Ends a sweep when Enter is pressed."""
    try:
        input()
    except EOFError:
        return
    request(base, "/scan/stop", "POST")


def run_job(base, path):
    code, answer = request(base, path, "POST")
    if code == 409:
        job = answer.get("job") or {}
        print(f"Busy: a {job.get('kind', 'job')} is already running. Nothing was started.")
        return 2, None
    if code != 202:
        print(f"[ERROR] {answer.get('error', code)}")
        return 1, None

    job_id = answer["job"]["id"]
    sweeping = "sweep=1" in path
    if sweeping:
        print("Move the camera rig slowly past all lights and walls. Press Enter when done.")
        threading.Thread(target=wait_for_enter, args=(base,), daemon=True).start()
    step = None
    deadline = time.monotonic() + JOB_TIMEOUT_S
    while time.monotonic() < deadline:
        job = request(base, "/status")[1]["job"]
        if job is None or job["id"] != job_id:
            print("[ERROR] The node was restarted or runs another job.")
            return 1, None
        if job["state"] == "running" and job["step"] != step:
            step = job["step"]
            # The frame counter of a sweep changes constantly.
            if not step.startswith("scanning"):
                print(f"  {step} ...", flush=True)
        if job["state"] == "failed":
            print(f"[ERROR] {job['error']}")
            return 1, None
        if job["state"] == "done":
            return 0, job["result"]
        time.sleep(POLL_S)
    print("[ERROR] The node did not finish in time.")
    return 1, None


def format_result(document, report):
    """Table of the lights and the warnings of a result."""
    lines = [
        "",
        f"{'id':>3}  {'type':<12}{'position x, y, z (m)':<24}{'from':<9}"
        f"{'size (m)':<14}{'tilt':<9}{'share':>7}  {'colour':>7}",
    ]
    details = {light["id"]: light for light in report["lights"]}
    for light in document["lights"]:
        if not light["on"]:
            lines.append(f"{light['id']:>3}  {light['type']:<12}off")
            continue
        position, size = light["position_m"], light["size_m"]
        kelvin = light["colour_temperature_k"]
        lines.append(
            f"{light['id']:>3}  {light['type']:<12}"
            + (", ".join(f"{v:.2f}" for v in position) if position else "unknown").ljust(24)
            + (light["position_source"] or "-").ljust(9)
            + (f"{size[0]:.2f} x {size[1]:.2f}" if size else "unknown").ljust(14)
            + (details[light["id"]]["tilt_source"] or "-").ljust(9)
            + f"{details[light['id']]['share_percent']:>6.1f}%  "
            + (f"{kelvin} K" if kelvin else "-").rjust(7)
        )
    if not document["lights"]:
        lines.append("  no separate lights found")
    in_sky = [str(light["id"]) for light in report["lights"] if light["type"] == "sky"]
    if in_sky:
        lines.append(f"Left in the sky map: {', '.join(in_sky)}")
    if report["rejected"]:
        lines.append(f"Rejected bright spots: {len(report['rejected'])} (see report.json)")
    for warning in report["warnings"]:
        lines.append(f"[WARN] {warning}")
    lines.append("")
    return "\n".join(lines)


def default_port():
    path = Path(__file__).resolve().parent.parent / "config" / "node.json"
    try:
        return int(json.loads(path.read_text(encoding="utf-8"))["port"])
    except (OSError, ValueError, KeyError):
        return 8080


def main():
    parser = argparse.ArgumentParser(description="Control the lighting node.")
    parser.add_argument("command", choices=["capture", "scan", "status"])
    parser.add_argument("--add", action="store_true", help="scan: add a view to the last scan")
    parser.add_argument("--sweep", action="store_true", help="scan: move the rig until Enter is pressed")
    parser.add_argument("--host", default="127.0.0.1", help="address of the node (default: this computer)")
    parser.add_argument("--port", type=int, default=default_port())
    args = parser.parse_args()
    base = f"http://{args.host}:{args.port}"

    try:
        if args.command == "status":
            print(json.dumps(request(base, "/status")[1], indent=2))
            return 0
        if args.command == "scan":
            code, result = run_job(base, f"/scan?add={int(args.add)}&sweep={int(args.sweep)}")
            if code == 0:
                low, high = result["extent_m"]
                print(f"Scan stored: {result['points']} points from {result['views']} view(s).")
                height = f"height corrected by {100 * result['height_shift_m']:.0f} cm"
                if not result["height_corrected"]:
                    height = "height not corrected, because the ceiling was not visible"
                print(f"Alignment: room turned by {result['room_turn_deg']:.1f} degrees, {height}.")
                print("Extent of the points in the stage frame:")
                for axis, a, b in zip(("forward", "right", "up"), low, high):
                    print(f"  {axis:<8}{a:6.2f} m to {b:6.2f} m")
                print("Now switch on the shooting lights only and run trigger.sh.")
            return code
        code, result = run_job(base, "/capture")
        if code == 0:
            folder = f"/results/{result['sequence']}"
            document = request(base, folder + "/lights.json")[1]
            report = request(base, folder + "/report.json")[1]
            print(format_result(document, report))
            print(
                f"Result {result['sequence']} published after {report['total_seconds']:.1f} s. "
                f"Preview: {base}{folder}/preview.jpg"
            )
        return code
    except OSError as error:
        print(f"[ERROR] No answer from the lighting node at {base} ({error}).")
        print("        Start it with: docker compose up -d")
        return 1


if __name__ == "__main__":
    sys.exit(main())
