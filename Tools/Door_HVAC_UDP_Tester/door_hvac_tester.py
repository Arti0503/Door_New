#!/usr/bin/env python3
"""DS3D Door vs HVAC Side-by-Side UDP Telemetry Tester.

Zero-dependency (standard library + tkinter) tool for monitoring, triggering,
and comparing real-time UDP responses between DS3D_Door and DS3D_HVAC on
ports 9000 (TX -> Unity) and 5005 (RX <- Unity).
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk
from typing import Any, Callable

from excel_bridge import (
    DEFAULT_DOOR_EXCEL,
    DEFAULT_HVAC_EXCEL,
    ExcelRow,
    ExcelSyncWorker,
    ExcelWorkbookSnapshot,
    build_excel_output_payload,
    coerce_typed_value,
    compute_excel_input_updates,
    openpyxl_available,
    read_excel_tables,
)

DEFAULT_DOOR_EXE = r"C:\Github_Projects\Door_New\Builds\Door_Windows\DS3D_Door.exe"
DEFAULT_HVAC_EXE = r"C:\Github_Projects\DS3D_HVAC_new\Builds_new\Windows Build V6\DS3D_HVAC.exe"
DEFAULT_IP = "127.0.0.1"
DEFAULT_TX_PORT = 9000
DEFAULT_RX_PORT = 5005

PALETTE = {
    "bg": "#11161d",
    "panel": "#18202a",
    "card": "#202a37",
    "border": "#2f3c4f",
    "fg": "#e6edf3",
    "muted": "#8b9bb0",
    "door": "#58a6ff",
    "hvac": "#f0883e",
    "param": "#e3b341",
    "event": "#3fb950",
    "tx": "#a371f7",
    "error": "#f85149",
}


@dataclass
class CaptureRecord:
    """Represents a single captured TX or RX UDP packet."""

    direction: str  # "RX" or "TX"
    target: str     # "Door" or "HVAC"
    timestamp: str
    dt_ms: float | None
    kind: str       # "PARAM", "EVENT", "RAW", "TX"
    size: int
    summary: str
    raw_text: str
    pretty_text: str
    param_items: list[tuple[int, str, Any, str, str]] = field(default_factory=list)
    param_map: dict[str, Any] = field(default_factory=dict)
    event_keys: list[str] = field(default_factory=list)
    snapshot: dict[str, Any] = field(default_factory=dict)


def build_labview_payload(
    fault_code: int,
    action: int,
    cause: int = 0,
    skip: int = 0,
    app_quit: int = 0,
) -> dict[str, Any]:
    """Construct a LabVIEW-format Parameters JSON packet for Unity port 9000."""
    return {
        "Parameters": [
            {"Name": "Fault_Code_Trigger", "Value": int(fault_code)},
            {"Name": "Fault_Cause_Trigger", "Value": int(cause)},
            {"Name": "Fault_Command_Action", "Value": int(action)},
            {"Name": "Fault_Skip_Trigger", "Value": int(skip)},
            {"Name": "Application Quit", "Value": int(app_quit)},
        ]
    }


def parse_telemetry_packet(raw_bytes: bytes) -> dict[str, Any]:
    """Decode and classify an incoming Unity UDP packet into structured fields."""
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    size = len(raw_bytes)
    try:
        obj = json.loads(text)
    except Exception:
        return {
            "kind": "RAW",
            "size": size,
            "raw_text": text,
            "pretty_text": text,
            "summary": f"RAW ({size}B): {text[:120]}",
            "param_items": [],
            "param_map": {},
            "event_keys": [],
            "snapshot": {"raw_text": text} if text else {},
        }

    pretty = json.dumps(obj, indent=2, ensure_ascii=False)
    if isinstance(obj, dict) and isinstance(obj.get("Parameters"), list):
        items: list[tuple[int, str, Any, str, str]] = []
        pmap: dict[str, Any] = {}
        for idx, item in enumerate(obj["Parameters"], 1):
            if not isinstance(item, dict):
                continue
            name = str(item.get("Name", ""))
            val = item.get("Value", "")
            dtype = str(item.get("DataType", ""))
            remark = str(item.get("Remark", ""))
            items.append((idx, name, val, dtype, remark))
            pmap[name] = val

        snapshot = {
            "fault": pmap.get("Active_Fault_Code", "-"),
            "step": pmap.get("Current_Step_Number", "-"),
            "total_steps": pmap.get("Total_Steps", "-"),
            "wrong": pmap.get("Wrong_Attempts", "-"),
            "step_done": pmap.get("Step_Accomplished_Status", pmap.get("Step_Accomplished", "-")),
            "fault_done": pmap.get("Fault_Completed_Status", pmap.get("Fault_Completed", "-")),
            "event_name": pmap.get("Telemetry_Event", pmap.get("Telemetry_Send", "-")),
        }
        summary = (
            f"PARAM ({size}B, {len(items)} items) "
            f"Fault={snapshot['fault']} Step={snapshot['step']}/{snapshot['total_steps']} "
            f"Wrong={snapshot['wrong']} Event={snapshot['event_name']}"
        )
        return {
            "kind": "PARAM",
            "size": size,
            "raw_text": text,
            "pretty_text": pretty,
            "summary": summary,
            "param_items": items,
            "param_map": pmap,
            "event_keys": [],
            "snapshot": snapshot,
        }

    if isinstance(obj, dict):
        evt = obj.get("event", "json")
        keys = sorted(obj.keys())
        mistakes = obj.get("wrong_attempts", obj.get("total_mistakes", "-"))
        step = obj.get("step_number", "-")
        total = obj.get("total_steps", "-")
        fault = obj.get("fault_code", "-")
        snapshot = {
            "event_name": evt,
            "fault": fault,
            "step": step,
            "total_steps": total,
            "wrong": mistakes,
        }
        summary = (
            f"EVENT ({size}B) {evt} "
            f"Fault={fault} Step={step}/{total} Mistakes={mistakes}"
        )
        return {
            "kind": "EVENT",
            "size": size,
            "raw_text": text,
            "pretty_text": pretty,
            "summary": summary,
            "param_items": [],
            "param_map": {},
            "event_keys": keys,
            "snapshot": snapshot,
        }

    return {
        "kind": "RAW",
        "size": size,
        "raw_text": text,
        "pretty_text": pretty,
        "summary": f"JSON ({size}B): {text[:120]}",
        "param_items": [],
        "param_map": {},
        "event_keys": [],
        "snapshot": {},
    }


def compare_captures(door_records: list[CaptureRecord], hvac_records: list[CaptureRecord]) -> str:
    """Produce a human-readable parity diff between Door and HVAC RX captures."""
    door_rx = [r for r in door_records if r.direction == "RX"]
    hvac_rx = [r for r in hvac_records if r.direction == "RX"]

    def latest_by_kind(records: list[CaptureRecord], kind: str) -> CaptureRecord | None:
        for rec in reversed(records):
            if rec.kind == kind:
                return rec
        return None

    door_order = [r.kind for r in door_rx[-4:]]
    hvac_order = [r.kind for r in hvac_rx[-4:]]

    d_param = latest_by_kind(door_rx, "PARAM")
    h_param = latest_by_kind(hvac_rx, "PARAM")
    d_event = latest_by_kind(door_rx, "EVENT")
    h_event = latest_by_kind(hvac_rx, "EVENT")

    lines = [
        "=== DOOR vs HVAC LIVE TELEMETRY COMPARISON ===",
        f"RX Packet Count       : Door={len(door_rx)} | HVAC={len(hvac_rx)}",
        f"Recent Packet Sequence: Door={door_order} | HVAC={hvac_order}",
        "",
    ]

    if d_param and h_param:
        d_keys = set(d_param.param_map.keys())
        h_keys = set(h_param.param_map.keys())
        lines.extend([
            f"Parameters Size/Count : Door={d_param.size}B ({len(d_param.param_items)} items) | "
            f"HVAC={h_param.size}B ({len(h_param.param_items)} items)",
            f"Parameters Door-only  : {sorted(d_keys - h_keys)}",
            f"Parameters HVAC-only  : {sorted(h_keys - d_keys)}",
            "",
        ])
    else:
        lines.append(
            f"Parameters Comparison : Pending (Door PARAM={'yes' if d_param else 'no'}, "
            f"HVAC PARAM={'yes' if h_param else 'no'})"
        )
        lines.append("")

    if d_event and h_event:
        d_ek = set(d_event.event_keys)
        h_ek = set(h_event.event_keys)
        lines.extend([
            f"Event JSON Last Event : Door={d_event.snapshot.get('event_name')} ({d_event.size}B) | "
            f"HVAC={h_event.snapshot.get('event_name')} ({h_event.size}B)",
            f"Event Keys Door-only  : {sorted(d_ek - h_ek)}",
            f"Event Keys HVAC-only  : {sorted(h_ek - d_ek)}",
        ])
    else:
        lines.append(
            f"Event JSON Comparison : Pending (Door EVENT={'yes' if d_event else 'no'}, "
            f"HVAC EVENT={'yes' if h_event else 'no'})"
        )

    return "\n".join(lines)


class UdpBridge:
    """Background UDP listener (port 5005) and sender (port 9000)."""

    def __init__(self) -> None:
        self._rx_sock: socket.socket | None = None
        self._tx_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self.rx_queue: queue.Queue[tuple[str, float, bytes, tuple[str, int]]] = queue.Queue()
        self.last_tx_perf: float | None = None
        self.rx_port: int = DEFAULT_RX_PORT

    def start(self, rx_port: int) -> None:
        self.stop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", int(rx_port)))
        sock.settimeout(0.25)
        self._rx_sock = sock
        self._tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx_port = int(rx_port)
        self._running = True
        self._thread = threading.Thread(target=self._receive_loop, daemon=True, name="UdpRxThread")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._rx_sock is not None:
            try:
                self._rx_sock.close()
            except OSError:
                pass
            self._rx_sock = None
        if self._tx_sock is not None:
            try:
                self._tx_sock.close()
            except OSError:
                pass
            self._tx_sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.6)
        self._thread = None

    def send_bytes(self, payload: bytes, ip: str, port: int) -> None:
        if self._tx_sock is None:
            self._tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.last_tx_perf = time.perf_counter()
        self._tx_sock.sendto(payload, (ip.strip(), int(port)))

    def _receive_loop(self) -> None:
        while self._running and self._rx_sock is not None:
            try:
                data, addr = self._rx_sock.recvfrom(65535)
                now = time.perf_counter()
                ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                self.rx_queue.put((ts, now, data, addr))
            except socket.timeout:
                continue
            except OSError:
                break


class SimulatorResponsePane(ttk.Frame):
    """Reusable side-by-side pane showing live state, packet feed, JSON, table, and Excel sync."""

    def __init__(
        self,
        parent: tk.Misc,
        pane_key: str,
        title: str,
        accent_color: str,
        default_excel_path: str = "",
        send_excel_payload_cb: Callable[[str, dict[str, Any], str], None] | None = None,
        excel_worker: ExcelSyncWorker | None = None,
    ) -> None:
        super().__init__(parent)
        self.pane_key = pane_key
        self.title = title
        self.accent_color = accent_color
        self._send_excel_payload_cb = send_excel_payload_cb
        self._excel_worker = excel_worker
        self.records: list[CaptureRecord] = []
        self._auto_follow = tk.BooleanVar(value=True)
        self._badge_var = tk.StringVar(value="STANDBY")
        self._stats_var = tk.StringVar(value="RX: 0  |  PARAM: 0  |  EVENT: 0")

        self._excel_path_var = tk.StringVar(value=default_excel_path)
        has_excel = bool(default_excel_path and os.path.isfile(default_excel_path))
        self._watch_excel_var = tk.BooleanVar(value=has_excel)
        self._autowrite_excel_var = tk.BooleanVar(value=has_excel)
        self._excel_status_var = tk.StringVar(
            value="Ready (click Load or Save Excel to sync)" if has_excel else "Select workbook (.xlsx)"
        )
        self.excel_snapshot: ExcelWorkbookSnapshot | None = None
        self._excel_mtime: float = 0.0
        self._pending_in_cells: dict[tuple[int, int], Any] = {}

        self._metric_vars = {
            "Fault": tk.StringVar(value="-"),
            "Step": tk.StringVar(value="-"),
            "Wrong": tk.StringVar(value="-"),
            "StepDone": tk.StringVar(value="-"),
            "FaultDone": tk.StringVar(value="-"),
            "Event": tk.StringVar(value="-"),
        }
        self._build_ui()
        if has_excel and openpyxl_available():
            self.load_excel(silent=True)

    def _build_ui(self) -> None:
        container = tk.Frame(self, bg=PALETTE["panel"], highlightbackground=PALETTE["border"], highlightthickness=1)
        container.pack(fill=tk.BOTH, expand=True)

        # Header
        header = tk.Frame(container, bg=PALETTE["card"], padx=10, pady=6)
        header.pack(fill=tk.X)

        tk.Label(
            header, text=self.title, bg=PALETTE["card"], fg=self.accent_color,
            font=("Segoe UI", 11, "bold"),
        ).pack(side=tk.LEFT)

        self._badge_lbl = tk.Label(
            header, textvariable=self._badge_var, bg=PALETTE["border"], fg=PALETTE["fg"],
            font=("Segoe UI", 8, "bold"), padx=6, pady=2,
        )
        self._badge_lbl.pack(side=tk.LEFT, padx=(8, 0))

        tk.Button(
            header, text="Clear", command=self.clear, bg=PALETTE["panel"], fg=PALETTE["fg"],
            relief=tk.FLAT, padx=8, pady=1, cursor="hand2",
        ).pack(side=tk.RIGHT)

        tk.Label(
            header, textvariable=self._stats_var, bg=PALETTE["card"], fg=PALETTE["muted"],
            font=("Consolas", 9),
        ).pack(side=tk.RIGHT, padx=(0, 10))

        # Live Summary Cards
        cards = tk.Frame(container, bg=PALETTE["panel"], padx=8, pady=6)
        cards.pack(fill=tk.X)
        for col, (label, var) in enumerate(self._metric_vars.items()):
            cards.columnconfigure(col, weight=1)
            card = tk.Frame(cards, bg=PALETTE["card"], padx=6, pady=4,
                            highlightbackground=PALETTE["border"], highlightthickness=1)
            card.grid(row=0, column=col, sticky="nsew", padx=2)
            tk.Label(card, text=label, bg=PALETTE["card"], fg=PALETTE["muted"], font=("Segoe UI", 8)).pack(anchor="w")
            tk.Label(card, textvariable=var, bg=PALETTE["card"], fg=PALETTE["fg"], font=("Consolas", 10, "bold")).pack(anchor="w")

        # Sub-tabs: Feed+JSON | Parameters Table | Excel Sync | Raw Log
        nb = ttk.Notebook(container)
        nb.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))

        feed_tab = tk.Frame(nb, bg=PALETTE["panel"])
        table_tab = tk.Frame(nb, bg=PALETTE["panel"])
        excel_tab = tk.Frame(nb, bg=PALETTE["panel"])
        raw_tab = tk.Frame(nb, bg=PALETTE["panel"])
        nb.add(feed_tab, text="Feed & JSON")
        nb.add(table_tab, text="Parameters Table")
        nb.add(excel_tab, text="Excel Sync")
        nb.add(raw_tab, text="Raw Log")

        # Feed Tab
        feed_top = tk.Frame(feed_tab, bg=PALETTE["panel"], pady=4)
        feed_top.pack(fill=tk.X, padx=4)
        tk.Checkbutton(
            feed_top, text="Auto-follow latest", variable=self._auto_follow,
            bg=PALETTE["panel"], fg=PALETTE["fg"], selectcolor=PALETTE["card"],
            activebackground=PALETTE["panel"], activeforeground=PALETTE["fg"],
        ).pack(side=tk.LEFT)
        tk.Button(
            feed_top, text="Copy Selected JSON", command=self._copy_selected_json,
            bg=PALETTE["card"], fg=PALETTE["fg"], relief=tk.FLAT, padx=8, cursor="hand2",
        ).pack(side=tk.RIGHT)

        vsplit = ttk.PanedWindow(feed_tab, orient=tk.VERTICAL)
        vsplit.pack(fill=tk.BOTH, expand=True, padx=4, pady=(0, 4))

        list_frame = tk.Frame(vsplit, bg=PALETTE["bg"])
        self._listbox = tk.Listbox(
            list_frame, bg=PALETTE["bg"], fg=PALETTE["fg"],
            selectbackground=self.accent_color, selectforeground="#000000",
            font=("Consolas", 9), activestyle="none", borderwidth=0, highlightthickness=0, height=8,
        )
        lb_scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self._listbox.yview)
        self._listbox.configure(yscrollcommand=lb_scroll.set)
        self._listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        lb_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._listbox.bind("<<ListboxSelect>>", self._on_select_packet)

        json_frame = tk.Frame(vsplit, bg=PALETTE["bg"])
        self._json_view = scrolledtext.ScrolledText(
            json_frame, bg=PALETTE["bg"], fg=PALETTE["fg"], insertbackground=PALETTE["fg"],
            font=("Consolas", 9), wrap=tk.NONE, borderwidth=0, height=12,
        )
        self._json_view.pack(fill=tk.BOTH, expand=True)
        self._json_view.configure(state=tk.DISABLED)

        vsplit.add(list_frame, weight=2)
        vsplit.add(json_frame, weight=3)

        # Parameters Table Tab
        cols = ("idx", "name", "value", "datatype", "remark")
        self._tree = ttk.Treeview(table_tab, columns=cols, show="headings")
        for col, heading, width in [
            ("idx", "#", 36),
            ("name", "Parameter Name", 190),
            ("value", "Value", 95),
            ("datatype", "Type", 65),
            ("remark", "Remark", 180),
        ]:
            self._tree.heading(col, text=heading)
            self._tree.column(col, width=width, anchor="w" if col != "idx" else "center")
        tree_scroll = ttk.Scrollbar(table_tab, orient=tk.VERTICAL, command=self._tree.yview)
        self._tree.configure(yscrollcommand=tree_scroll.set)
        self._tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0), pady=4)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y, padx=(0, 4), pady=4)
        self._tree.tag_configure("active", background="#1f3a2e", foreground="#a6f3b8")

        # Excel Sync Tab
        self._build_excel_tab(excel_tab)

        # Raw Log Tab
        self._raw_log = scrolledtext.ScrolledText(
            raw_tab, bg=PALETTE["bg"], fg=PALETTE["fg"], font=("Consolas", 8), wrap=tk.WORD, borderwidth=0,
        )
        self._raw_log.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self._raw_log.configure(state=tk.DISABLED)

    def set_active_capture(self, is_active: bool) -> None:
        if is_active:
            self._badge_var.set("ACTIVE TARGET")
            self._badge_lbl.configure(bg=self.accent_color, fg="#000000")
        else:
            self._badge_var.set("STANDBY")
            self._badge_lbl.configure(bg=PALETTE["border"], fg=PALETTE["fg"])

    def add_record(self, rec: CaptureRecord) -> None:
        self.records.append(rec)
        dt_part = f"+{rec.dt_ms:6.1f}ms" if rec.dt_ms is not None else "   async "
        line = f"[{rec.timestamp}] {dt_part} | {rec.direction} | {rec.summary}"
        self._listbox.insert(tk.END, line)

        idx = len(self.records) - 1
        color_key = {"PARAM": "param", "EVENT": "event", "TX": "tx"}.get(rec.kind, "fg")
        self._listbox.itemconfig(idx, fg=PALETTE[color_key])

        if self._auto_follow.get():
            self._listbox.selection_clear(0, tk.END)
            self._listbox.selection_set(idx)
            self._listbox.see(idx)
            self._show_json(rec.pretty_text)

        self._raw_log.configure(state=tk.NORMAL)
        self._raw_log.insert(tk.END, f"{line}\n{rec.raw_text}\n\n")
        self._raw_log.see(tk.END)
        self._raw_log.configure(state=tk.DISABLED)

        if rec.direction == "RX":
            self._update_metrics(rec)
            if rec.param_items:
                self._update_table(rec.param_items)

        rx_count = sum(1 for r in self.records if r.direction == "RX")
        p_count = sum(1 for r in self.records if r.kind == "PARAM")
        e_count = sum(1 for r in self.records if r.kind == "EVENT")
        self._stats_var.set(f"RX: {rx_count}  |  PARAM: {p_count}  |  EVENT: {e_count}")

    def _update_metrics(self, rec: CaptureRecord) -> None:
        s = rec.snapshot
        if not s:
            return
        if "fault" in s:
            self._metric_vars["Fault"].set(str(s["fault"]))
        if "step" in s:
            self._metric_vars["Step"].set(f"{s['step']}/{s.get('total_steps', '-')}")
        if "wrong" in s:
            self._metric_vars["Wrong"].set(str(s["wrong"]))
        if "step_done" in s:
            self._metric_vars["StepDone"].set(str(s["step_done"]))
        if "fault_done" in s:
            self._metric_vars["FaultDone"].set(str(s["fault_done"]))
        if "event_name" in s:
            self._metric_vars["Event"].set(str(s["event_name"]))

    def _update_table(self, items: list[tuple[int, str, Any, str, str]]) -> None:
        self._tree.delete(*self._tree.get_children())
        for idx, name, val, dtype, remark in items:
            is_active = str(val) not in ("0", "0.0", "False", "false", "", "idle", "fault_reset")
            tags = ("active",) if is_active else ()
            self._tree.insert("", tk.END, values=(idx, name, val, dtype, remark), tags=tags)

    def _build_excel_tab(self, parent: tk.Frame) -> None:
        path_row = tk.Frame(parent, bg=PALETTE["panel"], padx=4, pady=4)
        path_row.pack(fill=tk.X)
        tk.Label(path_row, text="Excel:", bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side=tk.LEFT, padx=(0, 4))
        tk.Entry(
            path_row, textvariable=self._excel_path_var, bg=PALETTE["bg"], fg=PALETTE["fg"],
            font=("Consolas", 8), relief=tk.FLAT,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        for lbl, cmd in [
            ("...", self._browse_excel),
            ("Load", lambda: self.load_excel(silent=False)),
            ("Open File", self._open_excel_file),
        ]:
            tk.Button(
                path_row, text=lbl, command=cmd, bg=PALETTE["card"], fg=PALETTE["fg"],
                relief=tk.FLAT, padx=6, cursor="hand2",
            ).pack(side=tk.LEFT, padx=2)

        ctl_row = tk.Frame(parent, bg=PALETTE["panel"], padx=4, pady=2)
        ctl_row.pack(fill=tk.X)
        for text, var in [
            ("Watch Save -> Send :9000", self._watch_excel_var),
            ("Auto-Write :5005 -> Excel", self._autowrite_excel_var),
        ]:
            tk.Checkbutton(
                ctl_row, text=text, variable=var, bg=PALETTE["panel"], fg=PALETTE["fg"],
                selectcolor=PALETTE["card"], activebackground=PALETTE["panel"], activeforeground=PALETTE["fg"],
            ).pack(side=tk.LEFT, padx=(0, 8))

        act_row = tk.Frame(parent, bg=PALETTE["panel"], padx=4, pady=2)
        act_row.pack(fill=tk.X)
        for text, cmd, bg in [
            ("Send Excel -> :9000", self.send_excel_output_now, "#1f4d2e"),
            ("Save Out Edits -> .xlsx & Send", self.save_output_edits_to_excel, "#1f375c"),
            ("Write RX -> .xlsx", self.flush_rx_to_excel, PALETTE["card"]),
        ]:
            tk.Button(
                act_row, text=text, command=cmd, bg=bg, fg=PALETTE["fg"],
                relief=tk.FLAT, padx=8, pady=2, cursor="hand2",
            ).pack(side=tk.LEFT, padx=(0, 4))

        tk.Label(
            parent, textvariable=self._excel_status_var, bg=PALETTE["panel"], fg=PALETTE["param"],
            font=("Consolas", 8), anchor="w", padx=6,
        ).pack(fill=tk.X, pady=(2, 2))

        ex_split = ttk.PanedWindow(parent, orient=tk.HORIZONTAL)
        ex_split.pack(fill=tk.BOTH, expand=True, padx=4, pady=(0, 4))

        out_frame = tk.Frame(ex_split, bg=PALETTE["panel"])
        tk.Label(
            out_frame, text="OUTPUT TO DS3D (Double-click Value to edit)",
            bg=PALETTE["card"], fg=self.accent_color, font=("Segoe UI", 8, "bold"), anchor="w", padx=6, pady=3,
        ).pack(fill=tk.X)
        self._ex_out_tree = ttk.Treeview(out_frame, columns=("row", "var", "unit", "val"), show="headings")
        for col, h, w in [("row", "Row", 40), ("var", "Variable", 145), ("unit", "Unit", 70), ("val", "Value", 60)]:
            self._ex_out_tree.heading(col, text=h)
            self._ex_out_tree.column(col, width=w, anchor="w" if col in ("var", "unit") else "center")
        out_sc = ttk.Scrollbar(out_frame, orient=tk.VERTICAL, command=self._ex_out_tree.yview)
        self._ex_out_tree.configure(yscrollcommand=out_sc.set)
        self._ex_out_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        out_sc.pack(side=tk.RIGHT, fill=tk.Y)
        self._ex_out_tree.bind("<Double-1>", self._on_edit_output_cell)

        in_frame = tk.Frame(ex_split, bg=PALETTE["panel"])
        tk.Label(
            in_frame, text="Unity INPUTS from DS3D (Live <- :5005)",
            bg=PALETTE["card"], fg=PALETTE["event"], font=("Segoe UI", 8, "bold"), anchor="w", padx=6, pady=3,
        ).pack(fill=tk.X)
        self._ex_in_tree = ttk.Treeview(in_frame, columns=("row", "var", "val"), show="headings")
        for col, h, w in [("row", "Row", 40), ("var", "Variable", 165), ("val", "Value", 95)]:
            self._ex_in_tree.heading(col, text=h)
            self._ex_in_tree.column(col, width=w, anchor="w" if col == "var" else "center")
        in_sc = ttk.Scrollbar(in_frame, orient=tk.VERTICAL, command=self._ex_in_tree.yview)
        self._ex_in_tree.configure(yscrollcommand=in_sc.set)
        self._ex_in_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        in_sc.pack(side=tk.RIGHT, fill=tk.Y)
        self._ex_in_tree.tag_configure("active", background="#1f3a2e", foreground="#a6f3b8")

        ex_split.add(out_frame, weight=1)
        ex_split.add(in_frame, weight=1)

    def _browse_excel(self) -> None:
        path = filedialog.askopenfilename(
            title=f"Select {self.pane_key} Excel Workbook",
            filetypes=[("Excel Workbook", "*.xlsx"), ("All Files", "*.*")],
        )
        if path:
            self._excel_path_var.set(path)
            self.load_excel(silent=False)

    def _open_excel_file(self) -> None:
        path = self._excel_path_var.get().strip()
        if not os.path.isfile(path):
            messagebox.showerror("Excel Not Found", f"File does not exist:\n{path}")
            return
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]

    def load_excel(self, silent: bool = False) -> bool:
        path = self._excel_path_var.get().strip()
        if not openpyxl_available():
            self._excel_status_var.set("openpyxl not installed (pip install openpyxl)")
            return False
        if not os.path.isfile(path):
            self._excel_status_var.set(f"Excel not found: {os.path.basename(path)}")
            if not silent:
                messagebox.showerror("Excel Not Found", f"File does not exist:\n{path}")
            return False
        try:
            snap = read_excel_tables(path)
            self.excel_snapshot = snap
            self._excel_mtime = snap.mtime
            self._refresh_excel_trees()
            self._excel_status_var.set(
                f"Loaded {os.path.basename(path)} [{snap.sheet_name}]: "
                f"{len(snap.output_rows)} OUT rows, {len(snap.input_rows)} IN rows"
            )
            return True
        except Exception as exc:
            self._excel_status_var.set(f"Excel read error: {exc}")
            if not silent:
                messagebox.showerror("Excel Load Error", str(exc))
            return False

    def _refresh_excel_trees(self) -> None:
        if self.excel_snapshot is None:
            return
        self._ex_out_tree.delete(*self._ex_out_tree.get_children())
        for row in self.excel_snapshot.output_rows:
            self._ex_out_tree.insert("", tk.END, iid=f"out_{row.row}", values=(row.row, row.name, row.unit, row.value))

        self._ex_in_tree.delete(*self._ex_in_tree.get_children())
        for row in self.excel_snapshot.input_rows:
            val_disp = "0" if row.value is None else row.value
            active = str(val_disp) not in ("0", "0.0", "", "idle", "fault_reset")
            tags = ("active",) if active else ()
            self._ex_in_tree.insert("", tk.END, iid=f"in_{row.row}", values=(row.row, row.name, val_disp), tags=tags)

    def _on_edit_output_cell(self, _event: tk.Event[Any] | None = None) -> None:
        if self.excel_snapshot is None:
            return
        sel = self._ex_out_tree.selection()
        if not sel:
            return
        row_num = int(sel[0].replace("out_", ""))
        target_row = next((r for r in self.excel_snapshot.output_rows if r.row == row_num), None)
        if target_row is None:
            return
        new_str = simpledialog.askstring(
            f"Edit {self.pane_key} OUTPUT TO DS3D",
            f"Row {target_row.row}: {target_row.name} ({target_row.datatype})\n{target_row.remark}\n\nNew Value:",
            initialvalue=str(target_row.value),
            parent=self,
        )
        if new_str is None:
            return
        target_row.value = coerce_typed_value(new_str, target_row.datatype)
        self._refresh_excel_trees()
        self._excel_status_var.set(f"Edited {target_row.name}={target_row.value} (click 'Send Excel' or 'Save Out Edits')")

    def send_excel_output_now(self) -> None:
        if self.excel_snapshot is None and not self.load_excel(silent=False):
            return
        if self.excel_snapshot is None or self._send_excel_payload_cb is None:
            return
        payload = build_excel_output_payload(self.excel_snapshot.output_rows)
        name = os.path.basename(self.excel_snapshot.filepath)
        self._send_excel_payload_cb(self.pane_key, payload, f"Excel {name} ({len(payload['Parameters'])} vars)")

    def save_output_edits_to_excel(self) -> None:
        if self.excel_snapshot is None or self._excel_worker is None:
            return
        updates = {
            (r.row, self.excel_snapshot.output_value_col): coerce_typed_value(r.value, r.datatype)
            for r in self.excel_snapshot.output_rows
        }
        self._excel_worker.enqueue(self.excel_snapshot.filepath, self.excel_snapshot.sheet_name, updates)
        self._excel_status_var.set(f"Saving {len(updates)} OUTPUT values to {os.path.basename(self.excel_snapshot.filepath)}...")
        self.send_excel_output_now()

    def apply_rx_to_excel(self, rec: CaptureRecord) -> None:
        if self.excel_snapshot is None:
            return
        updates = compute_excel_input_updates(self.excel_snapshot.input_rows, rec.kind, rec.param_map, rec.snapshot)
        if not updates:
            return
        for row in self.excel_snapshot.input_rows:
            if row.name in updates:
                row.value = updates[row.name]
                self._pending_in_cells[(row.row, self.excel_snapshot.input_value_col)] = row.value
        self._refresh_excel_trees()
        if self._autowrite_excel_var.get() and self._excel_worker is not None:
            self.flush_rx_to_excel()

    def flush_rx_to_excel(self) -> None:
        if self.excel_snapshot is None or self._excel_worker is None:
            return
        if not self._pending_in_cells:
            for row in self.excel_snapshot.input_rows:
                self._pending_in_cells[(row.row, self.excel_snapshot.input_value_col)] = (
                    0 if row.value is None else row.value
                )
        self._excel_worker.enqueue(
            self.excel_snapshot.filepath,
            self.excel_snapshot.sheet_name,
            dict(self._pending_in_cells),
        )
        self._excel_status_var.set(f"Writing telemetry to {os.path.basename(self.excel_snapshot.filepath)}...")

    def check_excel_file_changed(self) -> None:
        if not self._watch_excel_var.get() or self._excel_worker is None:
            return
        path = self._excel_path_var.get().strip()
        if not os.path.isfile(path):
            return
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return
        if mtime <= self._excel_mtime + 1e-4:
            return
        written = self._excel_worker.get_last_written_mtime(path)
        if written is not None and abs(mtime - written) < 0.05:
            self._excel_mtime = mtime
            return
        if self.load_excel(silent=True):
            self._excel_status_var.set(f"Excel save detected ({os.path.basename(path)}) -> Sending to :9000")
            self.send_excel_output_now()

    def handle_excel_write_done(self, filepath: str, new_mtime: float | None, error: str | None) -> None:
        cur = self._excel_path_var.get().strip()
        if not cur or os.path.abspath(cur) != os.path.abspath(filepath):
            return
        if error == "LOCKED":
            self._excel_status_var.set(
                f"{os.path.basename(filepath)} is open in MS Excel (pending write; close Excel & click Write RX)"
            )
            return
        if error:
            self._excel_status_var.set(f"Excel write error: {error}")
            return
        if new_mtime is not None:
            self._excel_mtime = new_mtime
            self._pending_in_cells.clear()
            ts = datetime.now().strftime("%H:%M:%S")
            self._excel_status_var.set(f"Synced to {os.path.basename(filepath)} @ {ts}")

    def _on_select_packet(self, _event: tk.Event[Any] | None = None) -> None:
        sel = self._listbox.curselection()
        if not sel:
            return
        rec = self.records[sel[0]]
        self._show_json(rec.pretty_text)

    def _show_json(self, text: str) -> None:
        self._json_view.configure(state=tk.NORMAL)
        self._json_view.delete("1.0", tk.END)
        self._json_view.insert("1.0", text)
        self._json_view.configure(state=tk.DISABLED)

    def _copy_selected_json(self) -> None:
        text = self._json_view.get("1.0", tk.END).strip()
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(text)

    def clear(self) -> None:
        self.records.clear()
        self._listbox.delete(0, tk.END)
        self._tree.delete(*self._tree.get_children())
        self._show_json("")
        self._raw_log.configure(state=tk.NORMAL)
        self._raw_log.delete("1.0", tk.END)
        self._raw_log.configure(state=tk.DISABLED)
        for var in self._metric_vars.values():
            var.set("-")
        self._stats_var.set("RX: 0  |  PARAM: 0  |  EVENT: 0")


class DoorHvacTesterApp:
    """Main Tkinter desktop controller for side-by-side Door & HVAC UDP testing."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("DS3D Door vs HVAC UDP Telemetry Tester (Port 9000 -> 5005)")
        self.root.geometry("1420x860")
        self.root.configure(bg=PALETTE["bg"])

        self.bridge = UdpBridge()
        self.excel_worker = ExcelSyncWorker()
        self.active_proc: subprocess.Popen[bytes] | None = None
        self.active_proc_target: str | None = None

        self.ip_var = tk.StringVar(value=DEFAULT_IP)
        self.tx_port_var = tk.StringVar(value=str(DEFAULT_TX_PORT))
        self.rx_port_var = tk.StringVar(value=str(DEFAULT_RX_PORT))
        self.target_var = tk.StringVar(value="Door")
        self.fault_code_var = tk.StringVar(value="105")
        self.cause_var = tk.StringVar(value="0")
        self.door_exe_var = tk.StringVar(value=DEFAULT_DOOR_EXE)
        self.hvac_exe_var = tk.StringVar(value=DEFAULT_HVAC_EXE)
        self.status_var = tk.StringVar(value="Starting UDP listener...")
        self.custom_json_var = tk.StringVar(
            value='{"Parameters":[{"Name":"Fault_Code_Trigger","Value":105},{"Name":"Fault_Command_Action","Value":1}]}'
        )
        self._last_sent_bytes: bytes | None = None

        self._configure_styles()
        self._build_layout()
        self._on_target_changed()
        self._connect_udp()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(40, self._poll_rx_queue)
        self.root.after(400, self._poll_excel_watchers)

    def _configure_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=PALETTE["bg"])
        style.configure("TNotebook", background=PALETTE["panel"], borderwidth=0)
        style.configure("TNotebook.Tab", background=PALETTE["card"], foreground=PALETTE["fg"], padding=[10, 4])
        style.map("TNotebook.Tab", background=[("selected", PALETTE["border"])])
        style.configure(
            "Treeview", background=PALETTE["bg"], foreground=PALETTE["fg"],
            fieldbackground=PALETTE["bg"], rowheight=22, font=("Consolas", 9),
        )
        style.configure(
            "Treeview.Heading", background=PALETTE["card"], foreground=PALETTE["fg"],
            font=("Segoe UI", 9, "bold"),
        )

    def _build_layout(self) -> None:
        # Row 1: Network & Executable Launcher Bar
        top_bar = tk.Frame(self.root, bg=PALETTE["panel"], padx=10, pady=6,
                           highlightbackground=PALETTE["border"], highlightthickness=1)
        top_bar.pack(fill=tk.X, padx=8, pady=(8, 4))

        net_row = tk.Frame(top_bar, bg=PALETTE["panel"])
        net_row.pack(fill=tk.X)

        for lbl, var, w in [("IP:", self.ip_var, 13), ("TX Port:", self.tx_port_var, 6), ("RX Port:", self.rx_port_var, 6)]:
            tk.Label(net_row, text=lbl, bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side=tk.LEFT, padx=(0, 3))
            tk.Entry(net_row, textvariable=var, width=w, bg=PALETTE["bg"], fg=PALETTE["fg"],
                     insertbackground=PALETTE["fg"], relief=tk.FLAT).pack(side=tk.LEFT, padx=(0, 10))

        tk.Button(
            net_row, text="Bind / Reconnect", command=self._connect_udp,
            bg=PALETTE["card"], fg=PALETTE["fg"], relief=tk.FLAT, padx=8, cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 14))

        tk.Label(net_row, text="Capture To:", bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side=tk.LEFT, padx=(0, 4))
        for name, color in [("Door", PALETTE["door"]), ("HVAC", PALETTE["hvac"])]:
            tk.Radiobutton(
                net_row, text=name, variable=self.target_var, value=name, command=self._on_target_changed,
                bg=PALETTE["panel"], fg=color, selectcolor=PALETTE["card"],
                activebackground=PALETTE["panel"], font=("Segoe UI", 9, "bold"),
            ).pack(side=tk.LEFT, padx=4)

        tk.Button(
            net_row, text="Compare Door vs HVAC", command=self._show_comparison_dialog,
            bg=PALETTE["card"], fg=PALETTE["event"], relief=tk.FLAT, padx=10, cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(6, 0))

        tk.Button(
            net_row, text="Save Session JSON", command=self._save_session,
            bg=PALETTE["card"], fg=PALETTE["fg"], relief=tk.FLAT, padx=8, cursor="hand2",
        ).pack(side=tk.RIGHT, padx=4)

        tk.Button(
            net_row, text="Clear Both", command=self._clear_both,
            bg=PALETTE["card"], fg=PALETTE["fg"], relief=tk.FLAT, padx=8, cursor="hand2",
        ).pack(side=tk.RIGHT, padx=4)

        # Executable Launcher Sub-row
        exe_row = tk.Frame(top_bar, bg=PALETTE["panel"], pady=4)
        exe_row.pack(fill=tk.X, pady=(4, 0))
        self._build_exe_selector(exe_row, "Door.exe:", self.door_exe_var, "Door", PALETTE["door"])
        self._build_exe_selector(exe_row, "HVAC.exe:", self.hvac_exe_var, "HVAC", PALETTE["hvac"])
        tk.Button(
            exe_row, text="Stop Running App", command=self._stop_running_app,
            bg="#442726", fg=PALETTE["fg"], relief=tk.FLAT, padx=8, cursor="hand2",
        ).pack(side=tk.RIGHT)

        # Row 2: Command Controls Bar
        cmd_bar = tk.Frame(self.root, bg=PALETTE["panel"], padx=10, pady=6,
                           highlightbackground=PALETTE["border"], highlightthickness=1)
        cmd_bar.pack(fill=tk.X, padx=8, pady=4)

        btn_row = tk.Frame(cmd_bar, bg=PALETTE["panel"])
        btn_row.pack(fill=tk.X)

        tk.Label(btn_row, text="Fault:", bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side=tk.LEFT)
        tk.Entry(btn_row, textvariable=self.fault_code_var, width=5, bg=PALETTE["bg"], fg=PALETTE["fg"],
                 insertbackground=PALETTE["fg"], relief=tk.FLAT).pack(side=tk.LEFT, padx=(3, 6))
        for preset in (101, 104, 105):
            tk.Button(
                btn_row, text=str(preset), width=3,
                command=lambda c=preset: self.fault_code_var.set(str(c)),
                bg=PALETTE["card"], fg=PALETTE["fg"], relief=tk.FLAT, cursor="hand2",
            ).pack(side=tk.LEFT, padx=1)

        tk.Label(btn_row, text="  Cause:", bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side=tk.LEFT)
        tk.Entry(btn_row, textvariable=self.cause_var, width=3, bg=PALETTE["bg"], fg=PALETTE["fg"],
                 insertbackground=PALETTE["fg"], relief=tk.FLAT).pack(side=tk.LEFT, padx=(3, 10))

        actions: list[tuple[str, Callable[[], None], str]] = [
            ("Trigger Fault (Cmd=1)", self._send_trigger, "#1f4d2e"),
            ("Poll Active (Cmd=0)", self._send_poll_active, PALETTE["card"]),
            ("Poll Idle (0/0)", self._send_poll_idle, PALETTE["card"]),
            ("Send Duplicate Poll", self._send_duplicate, PALETTE["card"]),
            ("Skip Step (Skip=1)", self._send_skip_step, "#3d3316"),
            ("Reset Fault (Cmd=2)", self._send_reset, "#522525"),
            ("Auto Parity Sequence", self._run_auto_sequence, "#1f375c"),
            ("Send Active Excel", lambda: self._active_pane().send_excel_output_now(), "#2e4b3c"),
        ]
        for text, cmd, bg in actions:
            tk.Button(
                btn_row, text=text, command=cmd, bg=bg, fg=PALETTE["fg"],
                relief=tk.FLAT, padx=8, pady=3, cursor="hand2",
            ).pack(side=tk.LEFT, padx=3)

        # Custom JSON Sender Sub-row
        raw_row = tk.Frame(cmd_bar, bg=PALETTE["panel"])
        raw_row.pack(fill=tk.X, pady=(6, 0))
        tk.Label(raw_row, text="Custom JSON -> :9000:", bg=PALETTE["panel"], fg=PALETTE["muted"]).pack(side=tk.LEFT, padx=(0, 6))
        tk.Entry(raw_row, textvariable=self.custom_json_var, bg=PALETTE["bg"], fg=PALETTE["fg"],
                 insertbackground=PALETTE["fg"], font=("Consolas", 9), relief=tk.FLAT).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        tk.Button(
            raw_row, text="Send Custom JSON", command=self._send_custom_json,
            bg=PALETTE["card"], fg=PALETTE["tx"], relief=tk.FLAT, padx=10, cursor="hand2",
        ).pack(side=tk.RIGHT)

        # Row 3: Side-by-Side Door & HVAC Response Panes
        panes = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        panes.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)

        self.door_pane = SimulatorResponsePane(
            panes,
            pane_key="Door",
            title="DOOR (DS3D_Door)",
            accent_color=PALETTE["door"],
            default_excel_path=DEFAULT_DOOR_EXCEL,
            send_excel_payload_cb=self._send_excel_payload,
            excel_worker=self.excel_worker,
        )
        self.hvac_pane = SimulatorResponsePane(
            panes,
            pane_key="HVAC",
            title="HVAC (DS3D_HVAC)",
            accent_color=PALETTE["hvac"],
            default_excel_path=DEFAULT_HVAC_EXCEL,
            send_excel_payload_cb=self._send_excel_payload,
            excel_worker=self.excel_worker,
        )
        panes.add(self.door_pane, weight=1)
        panes.add(self.hvac_pane, weight=1)

        # Status Bar
        status_bar = tk.Frame(self.root, bg=PALETTE["card"], padx=10, pady=4)
        status_bar.pack(fill=tk.X, padx=8, pady=(0, 6))
        tk.Label(status_bar, textvariable=self.status_var, bg=PALETTE["card"], fg=PALETTE["muted"],
                 font=("Consolas", 9), anchor="w").pack(fill=tk.X)

    def _build_exe_selector(
        self, parent: tk.Frame, label: str, var: tk.StringVar, target: str, color: str
    ) -> None:
        tk.Label(parent, text=label, bg=PALETTE["panel"], fg=color, font=("Segoe UI", 8, "bold")).pack(side=tk.LEFT, padx=(0, 3))
        tk.Entry(parent, textvariable=var, width=38, bg=PALETTE["bg"], fg=PALETTE["fg"],
                 font=("Consolas", 8), relief=tk.FLAT).pack(side=tk.LEFT, padx=(0, 2))
        tk.Button(
            parent, text="...", width=2, command=lambda v=var: self._browse_exe(v),
            bg=PALETTE["card"], fg=PALETTE["fg"], relief=tk.FLAT, cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 2))
        tk.Button(
            parent, text=f"Launch {target}",
            command=lambda t=target, v=var: self._launch_app(t, v.get()),
            bg=PALETTE["card"], fg=color, relief=tk.FLAT, padx=6, cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 12))

    def _browse_exe(self, var: tk.StringVar) -> None:
        path = filedialog.askopenfilename(title="Select Simulator Executable", filetypes=[("Executable", "*.exe"), ("All Files", "*.*")])
        if path:
            var.set(path)

    def _launch_app(self, target: str, exe_path: str) -> None:
        exe_path = exe_path.strip()
        if not os.path.isfile(exe_path):
            messagebox.showerror("Executable Not Found", f"File does not exist:\n{exe_path}")
            return

        # Prevent port 9000 conflicts from an already-running Door/HVAC exe
        self._stop_running_app()
        if sys.platform == "win32":
            for img in ("DS3D_Door.exe", "DS3D_HVAC.exe", "DS3D_HVAC_SRD.exe"):
                subprocess.run(["taskkill", "/F", "/IM", img], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        self.target_var.set(target)
        self._on_target_changed()
        try:
            self.active_proc = subprocess.Popen([exe_path], cwd=os.path.dirname(exe_path))
            self.active_proc_target = target
            self.status_var.set(f"Launched {target} ({os.path.basename(exe_path)}) — wait ~5-9s for Unity UDP port 9000 startup")
        except OSError as exc:
            messagebox.showerror("Launch Failed", str(exc))

    def _stop_running_app(self) -> None:
        if self.active_proc is not None:
            proc = self.active_proc
            self.active_proc = None
            target = self.active_proc_target
            self.active_proc_target = None
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self.status_var.set(f"Stopped {target} process cleanly.")

    def _connect_udp(self) -> None:
        try:
            rx_port = int(self.rx_port_var.get())
            self.bridge.start(rx_port)
            self.status_var.set(
                f"Listening on UDP 0.0.0.0:{rx_port}  |  TX Target -> {self.ip_var.get().strip()}:{self.tx_port_var.get().strip()}"
            )
        except OSError as exc:
            self.status_var.set(f"UDP RX bind failed on port {self.rx_port_var.get()}: {exc} (Close LabVIEW or change RX port)")

    def _active_pane(self) -> SimulatorResponsePane:
        return self.door_pane if self.target_var.get() == "Door" else self.hvac_pane

    def _on_target_changed(self) -> None:
        is_door = self.target_var.get() == "Door"
        self.door_pane.set_active_capture(is_door)
        self.hvac_pane.set_active_capture(not is_door)

    def _parse_int(self, var: tk.StringVar, default: int) -> int:
        try:
            return int(var.get().strip())
        except ValueError:
            var.set(str(default))
            return default

    def _send_json_dict(self, payload_obj: dict[str, Any], label: str) -> None:
        raw_text = json.dumps(payload_obj, separators=(",", ":"))
        self._send_raw_bytes(raw_text.encode("utf-8"), label, json.dumps(payload_obj, indent=2))

    def _send_raw_bytes(self, data: bytes, label: str, pretty_text: str | None = None) -> None:
        ip = self.ip_var.get().strip()
        port = self._parse_int(self.tx_port_var, DEFAULT_TX_PORT)
        try:
            self.bridge.send_bytes(data, ip, port)
            self._last_sent_bytes = data
        except OSError as exc:
            self.status_var.set(f"TX Failed: {exc}")
            return

        text = data.decode("utf-8", errors="replace")
        target = self.target_var.get()
        rec = CaptureRecord(
            direction="TX",
            target=target,
            timestamp=datetime.now().strftime("%H:%M:%S.%f")[:-3],
            dt_ms=0.0,
            kind="TX",
            size=len(data),
            summary=f"{label} -> {ip}:{port} ({len(data)}B)",
            raw_text=text,
            pretty_text=pretty_text if pretty_text is not None else text,
        )
        self._active_pane().add_record(rec)
        self.status_var.set(f"Sent {label} ({len(data)}B) to {target} ({ip}:{port})")

    def _send_trigger(self) -> None:
        code = self._parse_int(self.fault_code_var, 105)
        cause = self._parse_int(self.cause_var, 0)
        self._send_json_dict(build_labview_payload(code, action=1, cause=cause), f"Trigger Fault {code}")

    def _send_poll_active(self) -> None:
        code = self._parse_int(self.fault_code_var, 105)
        cause = self._parse_int(self.cause_var, 0)
        self._send_json_dict(build_labview_payload(code, action=0, cause=cause), f"Poll Active (Code={code}, Cmd=0)")

    def _send_poll_idle(self) -> None:
        self._send_json_dict(build_labview_payload(0, action=0, cause=0), "Poll Idle (0/0)")

    def _send_duplicate(self) -> None:
        if not self._last_sent_bytes:
            self._send_poll_active()
            return
        self._send_raw_bytes(self._last_sent_bytes, "Duplicate Poll (exact last packet)")

    def _send_skip_step(self) -> None:
        code = self._parse_int(self.fault_code_var, 105)
        cause = self._parse_int(self.cause_var, 0)
        self._send_json_dict(build_labview_payload(code, action=0, cause=cause, skip=1), "Skip Step (Skip=1)")
        # Reset Skip flag back to 0 cleanly like LabVIEW
        self.root.after(
            300,
            lambda: self._send_json_dict(
                build_labview_payload(code, action=0, cause=cause, skip=0), "Clear Skip Flag (Skip=0)"
            ),
        )

    def _send_reset(self) -> None:
        self._send_json_dict(build_labview_payload(0, action=2, cause=0), "Reset Fault (Cmd=2)")

    def _send_custom_json(self) -> None:
        text = self.custom_json_var.get().strip()
        if not text:
            return
        try:
            pretty = json.dumps(json.loads(text), indent=2)
        except json.JSONDecodeError:
            pretty = text
        self._send_raw_bytes(text.encode("utf-8"), "Custom JSON", pretty)

    def _run_auto_sequence(self) -> None:
        code = self._parse_int(self.fault_code_var, 105)
        target = self.target_var.get()
        self.status_var.set(f"Running Auto Parity Sequence against {target} (Fault {code})...")
        steps: list[tuple[int, Callable[[], None]]] = [
            (0, self._send_poll_idle),
            (500, lambda: self._send_json_dict(build_labview_payload(code, action=1), f"Auto: Trigger Fault {code}")),
            (1300, self._send_duplicate),
            (1800, lambda: self._send_json_dict(build_labview_payload(code, action=0), f"Auto: Poll Active ({code}/0)")),
            (2400, self._send_reset),
            (3100, self._send_poll_idle),
            (3600, lambda: self.status_var.set(f"Auto Parity Sequence completed for {target}. Check Capture pane & Compare!")),
        ]
        for delay_ms, fn in steps:
            self.root.after(delay_ms, fn)

    def _send_excel_payload(self, pane_key: str, payload_obj: dict[str, Any], label: str) -> None:
        if self.target_var.get() != pane_key:
            self.target_var.set(pane_key)
            self._on_target_changed()
        self._send_json_dict(payload_obj, label)

    def _poll_excel_watchers(self) -> None:
        self.door_pane.check_excel_file_changed()
        self.hvac_pane.check_excel_file_changed()
        try:
            while True:
                fp, new_mtime, err = self.excel_worker.done_queue.get_nowait()
                self.door_pane.handle_excel_write_done(fp, new_mtime, err)
                self.hvac_pane.handle_excel_write_done(fp, new_mtime, err)
        except queue.Empty:
            pass
        self.root.after(400, self._poll_excel_watchers)

    def _poll_rx_queue(self) -> None:
        try:
            while True:
                ts, rx_perf, raw_bytes, addr = self.bridge.rx_queue.get_nowait()
                dt_ms: float | None = None
                if self.bridge.last_tx_perf is not None:
                    delta = (rx_perf - self.bridge.last_tx_perf) * 1000.0
                    if delta <= 10000.0:
                        dt_ms = delta

                parsed = parse_telemetry_packet(raw_bytes)
                target = self.target_var.get()
                rec = CaptureRecord(
                    direction="RX",
                    target=target,
                    timestamp=ts,
                    dt_ms=dt_ms,
                    kind=parsed["kind"],
                    size=parsed["size"],
                    summary=parsed["summary"],
                    raw_text=parsed["raw_text"],
                    pretty_text=parsed["pretty_text"],
                    param_items=parsed["param_items"],
                    param_map=parsed["param_map"],
                    event_keys=parsed["event_keys"],
                    snapshot=parsed["snapshot"],
                )
                pane = self._active_pane()
                pane.add_record(rec)
                pane.apply_rx_to_excel(rec)
                self.status_var.set(f"RX from {addr[0]}:{addr[1]} [{target}] -> {parsed['summary']}")
        except queue.Empty:
            pass
        self.root.after(40, self._poll_rx_queue)

    def _show_comparison_dialog(self) -> None:
        report = compare_captures(self.door_pane.records, self.hvac_pane.records)
        win = tk.Toplevel(self.root)
        win.title("Door vs HVAC Live Telemetry Diff")
        win.geometry("760x420")
        win.configure(bg=PALETTE["panel"])
        txt = scrolledtext.ScrolledText(win, bg=PALETTE["bg"], fg=PALETTE["fg"], font=("Consolas", 10), wrap=tk.WORD)
        txt.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        txt.insert("1.0", report)
        txt.configure(state=tk.DISABLED)

    def _clear_both(self) -> None:
        self.door_pane.clear()
        self.hvac_pane.clear()

    def _save_session(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save Captured UDP Session",
            defaultextension=".json",
            filetypes=[("JSON Log", "*.json"), ("Text Log", "*.txt")],
        )
        if not path:
            return
        export = {
            "saved_at": datetime.now().isoformat(),
            "comparison": compare_captures(self.door_pane.records, self.hvac_pane.records),
            "door": [
                {"time": r.timestamp, "dir": r.direction, "kind": r.kind, "dt_ms": r.dt_ms, "raw": r.raw_text}
                for r in self.door_pane.records
            ],
            "hvac": [
                {"time": r.timestamp, "dir": r.direction, "kind": r.kind, "dt_ms": r.dt_ms, "raw": r.raw_text}
                for r in self.hvac_pane.records
            ],
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(export, fh, indent=2)
        self.status_var.set(f"Saved session log -> {path}")

    def on_close(self) -> None:
        self._stop_running_app()
        self.excel_worker.stop()
        self.bridge.stop()
        self.root.destroy()


def run_self_test() -> int:
    """Verify packet parsing, diff logic, UDP bridge loopback, and GUI widget instantiation."""
    door_param_bytes = json.dumps({
        "Parameters": [
            {"Name": "Active_Fault_Code", "Value": 105, "DataType": "Integer", "Remark": "Active"},
            {"Name": "Current_Step_Number", "Value": 1, "DataType": "Integer", "Remark": "Step"},
            {"Name": "Total_Steps", "Value": 13, "DataType": "Integer", "Remark": "Steps"},
            {"Name": "Wrong_Attempts", "Value": 0, "DataType": "Integer", "Remark": "Mistakes"},
            {"Name": "Fault_105_Status", "Value": 1, "DataType": "Boolean", "Remark": "Active"},
            {"Name": "Telemetry_Event", "Value": "step_accomplished", "DataType": "String", "Remark": "Event"},
        ]
    }).encode("utf-8")
    hvac_param_bytes = json.dumps({
        "Parameters": [
            {"Name": "Active_Fault_Code", "Value": 104, "DataType": "Integer", "Remark": "Active"},
            {"Name": "Fault_118_Status", "Value": 0, "DataType": "Boolean", "Remark": "Inactive"},
            {"Name": "Telemetry_Event", "Value": "fault_started", "DataType": "String", "Remark": "Event"},
        ]
    }).encode("utf-8")
    door_event_bytes = json.dumps({
        "event": "step_completed",
        "fault_code": 105,
        "step_number": 1,
        "total_steps": 13,
        "total_mistakes": 0,
        "wrong_attempts": 0,
    }).encode("utf-8")
    hvac_event_bytes = json.dumps({
        "event": "fault_started",
        "fault_code": 104,
        "total_steps": 20,
        "total_mistakes": 0,
    }).encode("utf-8")

    p_dp = parse_telemetry_packet(door_param_bytes)
    p_de = parse_telemetry_packet(door_event_bytes)
    assert p_dp["kind"] == "PARAM" and p_dp["snapshot"]["fault"] == 105
    assert p_de["kind"] == "EVENT" and p_de["snapshot"]["event_name"] == "step_completed"

    # Loopback UDP socket test on ephemeral free port
    bridge = UdpBridge()
    bridge.start(0)
    assert bridge._rx_sock is not None
    bound_port = bridge._rx_sock.getsockname()[1]
    bridge.send_bytes(door_param_bytes, "127.0.0.1", bound_port)
    ts, rx_perf, data, _ = bridge.rx_queue.get(timeout=2.0)
    assert data == door_param_bytes and bridge.last_tx_perf is not None and rx_perf >= bridge.last_tx_perf
    bridge.stop()

    # Diff report verification
    def make_rec(target: str, parsed: dict[str, Any]) -> CaptureRecord:
        return CaptureRecord(
            direction="RX", target=target, timestamp="12:00:00.000", dt_ms=5.0,
            kind=parsed["kind"], size=parsed["size"], summary=parsed["summary"],
            raw_text=parsed["raw_text"], pretty_text=parsed["pretty_text"],
            param_items=parsed["param_items"], param_map=parsed["param_map"],
            event_keys=parsed["event_keys"], snapshot=parsed["snapshot"],
        )

    diff = compare_captures(
        [make_rec("Door", p_dp), make_rec("Door", p_de)],
        [make_rec("HVAC", parse_telemetry_packet(hvac_param_bytes)), make_rec("HVAC", parse_telemetry_packet(hvac_event_bytes))],
    )
    assert "Fault_118_Status" in diff and "wrong_attempts" in diff

    # Excel read/write verification on temporary copies of DoorNew.xlsx & HVACNew.xlsx
    import shutil
    import tempfile
    from excel_bridge import write_excel_cells

    for name, src_xl, min_out, fault_code_exp in [
        ("Door", DEFAULT_DOOR_EXCEL, 15, 105),
        ("HVAC", DEFAULT_HVAC_EXCEL, 40, 104),
    ]:
        if os.path.isfile(src_xl):
            fd, tmp_xl = tempfile.mkstemp(prefix=f"selftest_{name}_", suffix=".xlsx")
            os.close(fd)
            try:
                shutil.copyfile(src_xl, tmp_xl)
                snap = read_excel_tables(tmp_xl)
                assert len(snap.output_rows) >= min_out, f"{name} OUT rows={len(snap.output_rows)}"
                assert len(snap.input_rows) >= 20, f"{name} IN rows={len(snap.input_rows)}"
                payload = build_excel_output_payload(snap.output_rows)
                assert any(p["Name"] == "Fault_Code_Trigger" for p in payload["Parameters"])

                sim_param = parse_telemetry_packet(json.dumps({
                    "Parameters": [
                        {"Name": "Active_Fault_Code", "Value": fault_code_exp},
                        {"Name": "Current_Step_Number", "Value": 2},
                        {"Name": "Total_Steps", "Value": 13},
                        {"Name": "Wrong_Attempts", "Value": 1},
                        {"Name": "Step_Accomplished_Status", "Value": 1},
                        {"Name": f"Fault_{fault_code_exp}_Status", "Value": 1},
                        {"Name": "Telemetry_Event", "Value": "step_accomplished"},
                    ]
                }).encode("utf-8"))
                updates = compute_excel_input_updates(snap.input_rows, "PARAM", sim_param["param_map"], sim_param["snapshot"])
                cell_map = {
                    (r.row, snap.input_value_col): updates[r.name]
                    for r in snap.input_rows if r.name in updates
                }
                write_excel_cells(tmp_xl, snap.sheet_name, cell_map)
                re_snap = read_excel_tables(tmp_xl)
                by_name = {r.name: r.value for r in re_snap.input_rows}
                assert by_name["Active_Fault_Code"] == fault_code_exp
                assert by_name["Current_Step_Number"] == 2
                assert by_name["Wrong_Attempts"] == 1
                assert by_name["Telemetry_Event"] == "step_accomplished"

                # Compact EVENT-only flow (Option A: Door single-packet telemetry)
                for pkt in (
                    json.dumps({"event": "fault_started", "fault_code": fault_code_exp, "total_steps": 7, "total_mistakes": 0, "wrong_attempts": 0}).encode("utf-8"),
                    json.dumps({"event": "step_completed", "fault_code": fault_code_exp, "step_number": 3, "total_steps": 7, "total_mistakes": 1, "wrong_attempts": 1}).encode("utf-8"),
                    json.dumps({"event": "fault_completed", "fault_code": fault_code_exp, "total_steps": 7, "total_mistakes": 1, "wrong_attempts": 1}).encode("utf-8"),
                    b"0,1,0,0,0,0,0",
                ):
                    parsed_ev = parse_telemetry_packet(pkt)
                    ev_updates = compute_excel_input_updates(snap.input_rows, parsed_ev["kind"], parsed_ev["param_map"], parsed_ev["snapshot"])
                    ev_cells = {(r.row, snap.input_value_col): ev_updates[r.name] for r in snap.input_rows if r.name in ev_updates}
                    write_excel_cells(tmp_xl, snap.sheet_name, ev_cells)
                ev_snap = {r.name: r.value for r in read_excel_tables(tmp_xl).input_rows}
                assert ev_snap["Active_Fault_Code"] == fault_code_exp
                assert ev_snap["Current_Step_Number"] == 7
                assert ev_snap["Fault_Completed"] == 1
                assert ev_snap["Fault_Submit_Status"] == 1
                assert ev_snap["Steps_Attempts_Summary"] == "0,1,0,0,0,0,0"
                assert ev_snap["Telemetry_Event"] == "fault_submitted"
            finally:
                if os.path.exists(tmp_xl):
                    os.remove(tmp_xl)

    # GUI smoke instantiation with safe teardown
    root = tk.Tk()
    root.withdraw()
    app = DoorHvacTesterApp(root)
    app.bridge.stop()
    app.door_pane.add_record(make_rec("Door", p_dp))
    app.hvac_pane.add_record(make_rec("HVAC", parse_telemetry_packet(hvac_param_bytes)))
    assert len(app.door_pane.records) == 1 and len(app.hvac_pane.records) == 1
    if os.path.isfile(DEFAULT_DOOR_EXCEL):
        assert app.door_pane.excel_snapshot is not None
    if os.path.isfile(DEFAULT_HVAC_EXCEL):
        assert app.hvac_pane.excel_snapshot is not None
    app.on_close()
    print("SELF_TEST_PASS=True")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return run_self_test()
    root = tk.Tk()
    DoorHvacTesterApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
