"""Excel (.xlsx) DATA TRANSFER reader, payload builder, and coalesced writer.

Reads 'OUTPUT TO DS3D' (sent to Unity port 9000) and updates 'Unity INPUTS
from DS3D' (received from Unity port 5005) dynamically by column headers so
both DoorNew.xlsx and HVACNew.xlsx work without brittle row hardcoding.
"""

from __future__ import annotations

import os
import queue
import shutil
import tempfile
import threading
from dataclasses import dataclass
from typing import Any

try:
    import openpyxl
except ImportError:
    openpyxl = None  # type: ignore[assignment]

DEFAULT_DOOR_EXCEL = r"C:\Users\user\Downloads\DoorNew.xlsx"
DEFAULT_HVAC_EXCEL = r"C:\Users\user\Downloads\HVACNew.xlsx"


@dataclass
class ExcelRow:
    """Single row from either 'Unity INPUTS from DS3D' or 'OUTPUT TO DS3D'."""

    row: int
    sr: Any
    name: str
    label: str
    unit: str
    datatype: str
    value: Any
    remark: str


@dataclass
class ExcelWorkbookSnapshot:
    """Parsed input and output parameter tables from a project's workbook."""

    filepath: str
    sheet_name: str
    mtime: float
    input_value_col: int
    output_value_col: int
    input_rows: list[ExcelRow]
    output_rows: list[ExcelRow]


def openpyxl_available() -> bool:
    """Return True when openpyxl is installed and importable."""
    return openpyxl is not None


def _clean_str(val: Any) -> str:
    return "" if val is None else str(val).strip()


def coerce_typed_value(raw_val: Any, datatype: str) -> Any:
    """Convert cell values to clean JSON types matching LabVIEW expectations."""
    dt = datatype.strip().lower()
    if dt in ("string", "telemetry"):
        return "0" if raw_val is None else str(raw_val)
    if raw_val is None or raw_val == "":
        return 0
    if isinstance(raw_val, bool):
        return 1 if raw_val else 0
    if isinstance(raw_val, (int, float)):
        if dt in ("integer", "boolean"):
            return int(round(float(raw_val)))
        return float(raw_val) if dt == "float" else int(round(float(raw_val))) if float(raw_val).is_integer() else float(raw_val)
    text = str(raw_val).strip()
    try:
        num = float(text)
        if dt in ("integer", "boolean"):
            return int(round(num))
        return int(num) if (dt != "float" and num.is_integer()) else num
    except ValueError:
        return text


def _find_sheet_name(wb: Any) -> str:
    if "DATA TRANSFER" in wb.sheetnames:
        return "DATA TRANSFER"
    for name in wb.sheetnames:
        ws = wb[name]
        for row in ws.iter_rows(min_row=1, max_row=900, max_col=16, values_only=True):
            joined = " ".join(_clean_str(c) for c in row if c is not None)
            if "OUTPUT TO DS3D" in joined or "Unity INPUTS from DS3D" in joined:
                return name
    return wb.sheetnames[0]


def _find_table_headers(ws: Any) -> tuple[int, int, int]:
    """Locate 'Unity INPUTS from DS3D' and 'OUTPUT TO DS3D' headers accurately."""
    titled_in = -1
    titled_out = -1
    fallback_in = -1
    fallback_out = -1
    recent_titles: list[str] = []

    for idx, row in enumerate(ws.iter_rows(min_row=1, max_row=1200, max_col=16, values_only=True), 1):
        cols = [_clean_str(row[i] if i < len(row) else None).lower() for i in range(16)]
        title_context = " | ".join(recent_titles[-3:])

        if cols[1] == "variable" and cols[5] == "value":
            fallback_in = idx
            if "unity inputs from ds3d" in title_context:
                titled_in = idx
        if cols[9] == "variable" and cols[13] == "value":
            fallback_out = idx
            if "output to ds3d" in title_context:
                titled_out = idx

        joined_row = " ".join(c for c in cols if c)
        recent_titles.append(joined_row)
        if len(recent_titles) > 4:
            recent_titles.pop(0)

    in_hdr = titled_in if titled_in > 0 else fallback_in
    out_hdr = titled_out if titled_out > 0 else fallback_out
    return max(in_hdr, out_hdr), in_hdr, out_hdr


def read_excel_tables(filepath: str) -> ExcelWorkbookSnapshot:
    """Safely read both 'Unity INPUTS' and 'OUTPUT TO DS3D' tables via temp copy."""
    if openpyxl is None:
        raise RuntimeError("openpyxl is not installed. Run: pip install openpyxl")
    if not os.path.isfile(filepath):
        raise FileNotFoundError(f"Excel file not found: {filepath}")

    mtime = os.path.getmtime(filepath)
    fd, tmp_path = tempfile.mkstemp(prefix="udp_tester_read_", suffix=".xlsx")
    os.close(fd)
    try:
        shutil.copyfile(filepath, tmp_path)
        wb = openpyxl.load_workbook(tmp_path, data_only=True, read_only=True)
        try:
            sheet_name = _find_sheet_name(wb)
            ws = wb[sheet_name]
            _, in_hdr, out_hdr = _find_table_headers(ws)
            if in_hdr < 0 and out_hdr < 0:
                raise ValueError(f"Could not find 'Variable'/'Value' DATA TRANSFER headers in '{sheet_name}'.")

            start_row = min(r for r in (in_hdr, out_hdr) if r > 0) + 1
            input_rows: list[ExcelRow] = []
            output_rows: list[ExcelRow] = []
            in_done = in_hdr < 0
            out_done = out_hdr < 0

            for r_idx, row in enumerate(
                ws.iter_rows(min_row=start_row, max_row=start_row + 150, max_col=16, values_only=True),
                start_row,
            ):
                if in_done and out_done:
                    break

                if not in_done and r_idx > in_hdr:
                    sr_l = row[0] if len(row) > 0 else None
                    var_l = _clean_str(row[1] if len(row) > 1 else None)
                    lbl_l = _clean_str(row[2] if len(row) > 2 else None)
                    unit_l = _clean_str(row[3] if len(row) > 3 else None)
                    dt_l = _clean_str(row[4] if len(row) > 4 else None)
                    val_l = row[5] if len(row) > 5 else None
                    rem_l = _clean_str(row[6] if len(row) > 6 else None)
                    if sr_l is None and not var_l and not lbl_l:
                        if input_rows:
                            in_done = True
                    elif var_l:
                        input_rows.append(ExcelRow(r_idx, sr_l, var_l, lbl_l, unit_l, dt_l, val_l, rem_l))

                if not out_done and r_idx > out_hdr:
                    sr_r = row[8] if len(row) > 8 else None
                    var_r = _clean_str(row[9] if len(row) > 9 else None)
                    lbl_r = _clean_str(row[10] if len(row) > 10 else None)
                    unit_r = _clean_str(row[11] if len(row) > 11 else None)
                    dt_r = _clean_str(row[12] if len(row) > 12 else None)
                    val_r = row[13] if len(row) > 13 else None
                    rem_r = _clean_str(row[14] if len(row) > 14 else None)
                    if not var_r:
                        if output_rows:
                            out_done = True
                    else:
                        output_rows.append(
                            ExcelRow(r_idx, sr_r, var_r, lbl_r, unit_r, dt_r, coerce_typed_value(val_r, dt_r), rem_r)
                        )

            return ExcelWorkbookSnapshot(
                filepath=filepath,
                sheet_name=sheet_name,
                mtime=mtime,
                input_value_col=6,   # Column F
                output_value_col=14, # Column N
                input_rows=input_rows,
                output_rows=output_rows,
            )
        finally:
            wb.close()
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def build_excel_output_payload(output_rows: list[ExcelRow]) -> dict[str, Any]:
    """Convert 'OUTPUT TO DS3D' Excel rows into Unity-ready LabVIEW Parameters JSON."""
    params = []
    for row in output_rows:
        item: dict[str, Any] = {
            "Name": row.name,
            "Value": coerce_typed_value(row.value, row.datatype),
        }
        if row.label:
            item["Label"] = row.label
        if row.unit:
            item["Unit"] = row.unit
        if row.datatype:
            item["DataType"] = row.datatype
        if row.remark:
            item["Remark"] = row.remark
        params.append(item)
    return {"Parameters": params}


def compute_excel_input_updates(
    input_rows: list[ExcelRow],
    kind: str,
    param_map: dict[str, Any],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Compute Variable -> Value updates matching 'Unity INPUTS from DS3D' rows."""
    names = {r.name for r in input_rows}
    updates: dict[str, Any] = {}

    if kind == "PARAM" and param_map:
        alias_map = {
            "Step_Accomplished": param_map.get("Step_Accomplished", param_map.get("Step_Accomplished_Status")),
            "Fault_Completed": param_map.get("Fault_Completed", param_map.get("Fault_Completed_Status")),
            "Telemetry_Event": param_map.get("Telemetry_Event", param_map.get("Telemetry_Send")),
        }
        for name in names:
            if name in param_map:
                updates[name] = param_map[name]
            elif name in alias_map and alias_map[name] is not None:
                updates[name] = alias_map[name]

        # Clear 101..116 bits when active fault is outside 101..116 or reset
        active_code = param_map.get("Active_Fault_Code", 0)
        for fc in range(101, 117):
            key = f"Fault_{fc}_Status"
            if key in names and key not in param_map:
                updates[key] = 1 if active_code == fc else 0
        return updates

    if kind == "EVENT" and snapshot:
        evt = str(snapshot.get("event_name", "")).strip()
        if evt and "Telemetry_Event" in names:
            updates["Telemetry_Event"] = evt

        if evt == "fault_reset":
            for zero_key in (
                "Active_Fault_Code", "Current_Step_Number", "Total_Steps",
                "Wrong_Attempts", "Step_Accomplished", "Fault_Completed", "Fault_Submit_Status",
            ):
                if zero_key in names:
                    updates[zero_key] = 0
            if "Steps_Attempts_Summary" in names:
                updates["Steps_Attempts_Summary"] = "0"
            for fc in range(101, 117):
                k = f"Fault_{fc}_Status"
                if k in names:
                    updates[k] = 0
            return updates

        fault_code = snapshot.get("fault")
        if isinstance(fault_code, int):
            if "Active_Fault_Code" in names:
                updates["Active_Fault_Code"] = fault_code
            for fc in range(101, 117):
                k = f"Fault_{fc}_Status"
                if k in names:
                    updates[k] = 1 if fc == fault_code else 0

        for src_k, dst_k in (("step", "Current_Step_Number"), ("total_steps", "Total_Steps"), ("wrong", "Wrong_Attempts")):
            val = snapshot.get(src_k)
            if isinstance(val, int) and dst_k in names:
                updates[dst_k] = val

        if evt == "step_completed":
            if "Step_Accomplished" in names:
                updates["Step_Accomplished"] = 1
        elif evt == "mistake_occurred":
            if "Step_Accomplished" in names:
                updates["Step_Accomplished"] = 0
        elif evt == "fault_completed":
            if "Step_Accomplished" in names:
                updates["Step_Accomplished"] = 1
            if "Fault_Completed" in names:
                updates["Fault_Completed"] = 1
            if "Current_Step_Number" in names and "Current_Step_Number" not in updates and isinstance(snapshot.get("total_steps"), int):
                updates["Current_Step_Number"] = snapshot["total_steps"]
        elif evt == "fault_started":
            if "Current_Step_Number" in names:
                updates["Current_Step_Number"] = 0
            if "Step_Accomplished" in names:
                updates["Step_Accomplished"] = 0
            if "Fault_Completed" in names:
                updates["Fault_Completed"] = 0
            if "Fault_Submit_Status" in names:
                updates["Fault_Submit_Status"] = 0
            if "Steps_Attempts_Summary" in names:
                updates["Steps_Attempts_Summary"] = "0"
        return updates

    if kind == "RAW" and snapshot:
        raw_text = str(snapshot.get("raw_text", "")).strip()
        tokens = [t.strip() for t in raw_text.split(",") if t.strip()]
        if tokens and all(t.isdigit() for t in tokens):
            if "Fault_Submit_Status" in names:
                updates["Fault_Submit_Status"] = 1
            if "Steps_Attempts_Summary" in names:
                updates["Steps_Attempts_Summary"] = raw_text
            if "Telemetry_Event" in names:
                updates["Telemetry_Event"] = "fault_submitted"

    return updates


def write_excel_cells(
    filepath: str,
    sheet_name: str,
    cell_updates: dict[tuple[int, int], Any],
) -> float:
    """Atomically write updated cell values to an .xlsx file and return new mtime."""
    if openpyxl is None:
        raise RuntimeError("openpyxl is not installed.")
    if not cell_updates:
        return os.path.getmtime(filepath)

    parent_dir = os.path.dirname(os.path.abspath(filepath))
    fd, tmp_path = tempfile.mkstemp(prefix=".udp_tester_write_", suffix=".xlsx", dir=parent_dir)
    os.close(fd)
    try:
        wb = openpyxl.load_workbook(filepath, data_only=False)
        try:
            ws = wb[sheet_name]
            for (r, c), val in cell_updates.items():
                ws.cell(row=r, column=c, value=val)
            wb.save(tmp_path)
        finally:
            wb.close()
        os.replace(tmp_path, filepath)
        return os.path.getmtime(filepath)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


class ExcelSyncWorker:
    """Coalescing background writer so slow 2.5s .xlsx saves never freeze the UI."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._pending: dict[tuple[str, str], dict[tuple[int, int], Any]] = {}
        self._written_mtime: dict[str, float] = {}
        self._stop = False
        self.done_queue: queue.Queue[tuple[str, float | None, str | None]] = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ExcelSyncWriter")
        self._thread.start()

    def get_last_written_mtime(self, filepath: str) -> float | None:
        with self._cond:
            return self._written_mtime.get(os.path.abspath(filepath))

    def enqueue(self, filepath: str, sheet_name: str, cell_updates: dict[tuple[int, int], Any]) -> None:
        if not cell_updates:
            return
        with self._cond:
            key = (os.path.abspath(filepath), sheet_name)
            existing = self._pending.setdefault(key, {})
            existing.update(cell_updates)
            self._cond.notify()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._stop:
                    self._cond.wait(timeout=0.5)
                if self._stop and not self._pending:
                    return
                key = next(iter(self._pending))
                updates = self._pending.pop(key)

            filepath, sheet_name = key
            try:
                new_mtime = write_excel_cells(filepath, sheet_name, updates)
                with self._cond:
                    self._written_mtime[os.path.abspath(filepath)] = new_mtime
                self.done_queue.put((filepath, new_mtime, None))
            except PermissionError:
                self.done_queue.put((filepath, None, "LOCKED"))
            except Exception as exc:
                self.done_queue.put((filepath, None, str(exc)))
