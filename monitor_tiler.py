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
import os

# ANSI Colors
RED = "\033[91m"
GREEN = "\033[92m"
CYAN = "\033[96m"
YELLOW = "\033[93m"
BLUE = "\033[94m"  # Bright blue
WHITE = "\033[97m"
RESET = "\033[0m"
BOLD = "\033[1m"

# Configuration
NUM_SLOTS = 8
COL_WIDTH = 15


def monitor_log(log_path):
    proc_re = re.compile(r"Worker\[(\d+)\]: Processing tile (\d+/\d+/\d+)")
    fin_re = re.compile(r"Worker\[(\d+)\]: Finished tile (\d+/\d+/\d+)(.*)")
    pad_re = re.compile(r"Worker\[(\d+)\]: Padding tile (\d+/\d+/\d+)(.*)")
    init_re = re.compile(r"Worker\[(\d+)\]: Initializing GDAL")
    reverify_re = re.compile(r"Worker\[(\d+)\]: Found flat tile (\d+/\d+/\d+) - Re-verifying")

    # slot_id -> {"pid": str, "current": str, "done": [], "status": str, "is_repair": bool}
    slots = {
        i: {"pid": None, "current": None, "done": [], "status": "idle", "is_repair": False}
        for i in range(NUM_SLOTS)
    }
    pid_to_slot = {}
    total_done = 0

    if os.path.exists(log_path):
        file_pos = os.path.getsize(log_path)
        # Scan the last 100,000 bytes to ensure we catch current PIDs and repair flags
        with open(log_path, "r") as f:
            if file_pos > 100000:
                f.seek(file_pos - 100000)
            lines = f.readlines()
            for line in lines:
                # Catch repair intent in history scan
                m = reverify_re.search(line)
                if m:
                    pid = m.group(1)
                    if pid in pid_to_slot:
                        slots[pid_to_slot[pid]]["is_repair"] = True
                    continue

                m = proc_re.search(line) or fin_re.search(line) or init_re.search(line)
                if m:
                    pid = m.group(1)
                    if pid not in pid_to_slot:
                        for i in range(NUM_SLOTS):
                            if slots[i]["pid"] is None:
                                pid_to_slot[pid] = i
                                slots[i]["pid"] = pid
                                break
            # Reset file_pos to the START of this 100k block so the main loop processes them
            if file_pos > 100000:
                file_pos = file_pos - 100000
            else:
                file_pos = 0
    else:
        file_pos = 0

    try:
        while True:
            if not os.path.exists(log_path):
                print(f"Waiting for {log_path}...")
                time.sleep(2)
                continue

            curr_size = os.path.getsize(log_path)
            if curr_size < file_pos:
                file_pos = 0

            with open(log_path, "r") as f:
                f.seek(file_pos)
                lines = f.readlines()
                file_pos = f.tell()

            for line in lines:
                # Catch repair intent
                m = reverify_re.search(line)
                if m:
                    pid = m.group(1)
                    if pid in pid_to_slot:
                        slots[pid_to_slot[pid]]["is_repair"] = True
                    continue

                m = init_re.search(line)
                if m:
                    pid = m.group(1)
                    if pid not in pid_to_slot:
                        for i in range(NUM_SLOTS):
                            if slots[i]["status"] == "idle" or slots[i]["pid"] is None:
                                old_pid = slots[i]["pid"]
                                if old_pid in pid_to_slot:
                                    del pid_to_slot[old_pid]
                                pid_to_slot[pid] = i
                                slots[i]["pid"] = pid
                                slots[i]["status"] = "booting"
                                slots[i]["current"] = None
                                slots[i]["done"] = []
                                slots[i]["is_repair"] = False
                                break
                    continue

                m = proc_re.search(line)
                if m:
                    pid, tile = m.group(1), m.group(2)
                    if pid not in pid_to_slot:
                        for i in range(NUM_SLOTS):
                            if slots[i]["pid"] is None:
                                pid_to_slot[pid] = i
                                slots[i]["pid"] = pid
                                break
                    if pid in pid_to_slot:
                        idx = pid_to_slot[pid]
                        slots[idx]["current"] = tile
                        slots[idx]["status"] = "working"
                    continue

                m = fin_re.search(line) or pad_re.search(line)
                if m:
                    pid, tile, suffix = m.group(1), m.group(2), m.group(3)
                    total_done += 1
                    if pid in pid_to_slot:
                        idx = pid_to_slot[pid]
                        slots[idx]["status"] = "idle"
                        slots[idx]["current"] = None
                        label = tile
                        if "Padding" in line:
                            label = f"P:{tile}"
                        elif "Skipped" in suffix:
                            label = f"S:{tile}"
                        elif "No data" in suffix or "[0.0, 0.0]" in suffix:
                            label = f"E:{tile}"
                        slots[idx]["done"].append(label)
                        if len(slots[idx]["done"]) > 10:
                            slots[idx]["done"].pop(0)
                        slots[idx]["is_repair"] = False

            # --- Render ---
            sys.stdout.write("\033[H\033[J")
            print(f"{BOLD}{CYAN}=== Cesium Tiler Mission Control (Surgical Repair Mode) ==={RESET}")
            print(f"Log: {log_path} | Workers: {NUM_SLOTS}")
            print(
                f"Legend: {RED}WORKING (NEW){RESET} | {BOLD}{BLUE}WORKING (REPAIR){RESET} | {GREEN}S: Skip{RESET} | {GREEN}E: Empty{RESET} | {GREEN}P: Padding{RESET}"
            )

            cell_width = COL_WIDTH + 2
            line_width = NUM_SLOTS * (cell_width + 1) + 1
            print("-" * line_width)

            header = "|"
            for i in range(NUM_SLOTS):
                pid = slots[i]["pid"] or "----"
                text = f"S{i+1}({pid})"
                header += f" {WHITE}{BOLD}{text: ^{COL_WIDTH}}{RESET} |"
            print(header)
            print("-" * line_width)

            row = "|"
            for i in range(NUM_SLOTS):
                s = slots[i]
                if s["status"] == "working":
                    color = f"{BOLD}{BLUE}" if s["is_repair"] else RED
                    row += f" {color}{s['current']: <{COL_WIDTH}}{RESET} |"
                elif s["status"] == "booting":
                    row += f" {YELLOW}{'BOOTING...': <{COL_WIDTH}}{RESET} |"
                else:
                    row += f" {GREEN}{'READY': <{COL_WIDTH}}{RESET} |"
            print(row)

            for j in range(10):
                row = "|"
                has_data = False
                for i in range(NUM_SLOTS):
                    done_list = slots[i]["done"]
                    if len(done_list) > j:
                        tile = done_list[-(j + 1)]
                        row += f" {GREEN}{tile: <{COL_WIDTH}}{RESET} |"
                        has_data = True
                    else:
                        row += " " * (cell_width) + "|"
                if has_data:
                    print(row)
                else:
                    break
            print("-" * line_width)
            sys.stdout.flush()
            time.sleep(1)

    except KeyboardInterrupt:
        print("\nExiting.")


if __name__ == "__main__":
    log_file = "run.log"
    if len(sys.argv) > 1:
        log_file = sys.argv[1]
    monitor_log(log_file)
