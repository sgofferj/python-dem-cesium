# monitor_tiler.py from https://github.com/sgofferj/python-dem-cesium
#
# Copyright Stefan Gofferje
#
# Licensed under the Gnu General Public License Version 3 or higher (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at https://www.gnu.org/licenses/gpl-3.0.en.html

import re
import sys
import time
from collections import deque

# ANSI Colors
RED = "\033[91m"
GREEN = "\033[92m"
CYAN = "\033[96m"
YELLOW = "\033[93m"
RESET = "\033[0m"
BOLD = "\033[1m"


def monitor_log(log_path):
    # Regex patterns
    proc_re = re.compile(r"Worker\[(\d+)\]: Processing tile (\d+/\d+/\d+)")
    fin_re = re.compile(r"Worker\[(\d+)\]: Finished tile (\d+/\d+/\d+)")
    init_re = re.compile(r"Worker\[(\d+)\]: Initializing GDAL")

    workers = (
        {}
    )  # pid -> { "current": tile, "history": [tiles], "last_seen": timestamp, "status": "active|init|idle" }

    try:
        while True:
            try:
                with open(log_path, "r") as f:
                    lines = f.readlines()
            except FileNotFoundError:
                print(f"Waiting for {log_path}...")
                time.sleep(2)
                continue

            # Process all lines to build current state
            # Note: We rebuild state every refresh to handle the file being truncated or overwritten
            current_workers = {}

            for line in lines:
                # Handle Initialization (Respawn)
                m = init_re.search(line)
                if m:
                    pid = m.group(1)
                    current_workers[pid] = {
                        "current": None,
                        "done": set(),
                        "status": "initializing",
                    }
                    continue

                # Handle Processing
                m = proc_re.search(line)
                if m:
                    pid = m.group(1)
                    tile = m.group(2)
                    if pid not in current_workers:
                        current_workers[pid] = {"current": None, "done": set(), "status": "active"}
                    current_workers[pid]["current"] = tile
                    current_workers[pid]["status"] = "working"
                    continue

                # Handle Finished
                m = fin_re.search(line)
                if m:
                    pid = m.group(1)
                    tile = m.group(2)
                    if pid in current_workers:
                        current_workers[pid]["done"].add(tile)
                        if current_workers[pid]["current"] == tile:
                            current_workers[pid]["current"] = None
                            current_workers[pid]["status"] = "idle"

            # Render Table
            sys.stdout.write("\033[H\033[J")  # Clear screen
            print(f"{BOLD}{CYAN}=== Cesium Tiler Monitor ==={RESET}")
            print(f"Log: {log_path} | Workers: {len(current_workers)}")
            print("-" * (len(current_workers) * 15 + 1))

            # Header
            header = "|"
            pids = sorted(current_workers.keys(), key=int)
            for pid in pids:
                header += f" PID {pid: <8} |"
            print(header)
            print("-" * (len(current_workers) * 15 + 1))

            # Current Task Row
            row = "|"
            for pid in pids:
                w = current_workers[pid]
                if w["status"] == "working":
                    row += f" {RED}{w['current']: <12}{RESET} |"
                elif w["status"] == "initializing":
                    row += f" {YELLOW}{'STARTING...': <12}{RESET} |"
                else:
                    row += f" {GREEN}{'IDLE': <12}{RESET} |"
            print(row)

            # History Rows (Last 10 finished tiles)
            for i in range(10):
                row = "|"
                has_data = False
                for pid in pids:
                    done_list = sorted(list(current_workers[pid]["done"]))
                    if len(done_list) > i:
                        tile = done_list[-(i + 1)]
                        row += f" {GREEN}{tile: <12}{RESET} |"
                        has_data = True
                    else:
                        row += " " * 13 + " |"
                if has_data:
                    print(row)
                else:
                    break

            print("-" * (len(current_workers) * 15 + 1))
            print(f"Total tiles processed: {sum(len(w['done']) for w in current_workers.values())}")

            sys.stdout.flush()
            time.sleep(2)

    except KeyboardInterrupt:
        print("\nExiting monitor.")


if __name__ == "__main__":
    log_file = "run.log"
    if len(sys.argv) > 1:
        log_file = sys.argv[1]
    monitor_log(log_file)
