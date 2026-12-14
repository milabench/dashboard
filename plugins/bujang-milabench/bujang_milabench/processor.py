"""The data files of a milabench run: ``runs/<run name>/<bench>.D<n>.data``, one per benchmark and device.

Each line is a voir event, ``{"event": ..., "data": ..., "pipe": ...}``:

* ``data`` events carry one measure each, told apart by their keys: ``rate`` (+ ``units``), ``loss``,
  ``gpudata`` (per GPU: load, memory [used, total], power, temperature), ``progress`` ([current, total]),
  ``torchmem``, ``process``
* ``line`` events are the output of the benchmark (``pipe``: stdout / stderr)
* ``config``, ``meta``, ``start``, ``end``, ``phase``, ``stop``, ``error``: the run itself

They become the events ``rate``, ``loss``, ``gpu`` (a row per GPU), ``progress`` (the fields of the
built-in progress bar), ``torchmem``, ``process`` (plotted), ``log`` (the log view, stderr as warnings) and
the rest under their own name (not plotted). Every row has ``bench`` and ``device`` (``D0`` -> 0), so a
chart or a stats table groups by benchmark.
"""

from __future__ import annotations

import json
import os
import re

from bujang.plugin import LOG, METRIC, OTHER, RecordProcessor

# <bench>.D<n>.data, <bench>.data (multi-node runs: one file per node, <bench>.<node>.data)
_DEVICE = re.compile(r"^(?P<bench>.+?)\.(?:D(?P<device>\d+)|(?P<node>[^.]+))$")

PLOTTED = ("rate", "loss", "gpu", "progress", "torchmem", "process", "data")


def bench_and_device(stem: str) -> tuple[str, int | str | None]:
    """``dinov2-giant-single.D3`` -> (``dinov2-giant-single``, 3)"""
    m = _DEVICE.match(stem)
    if not m:
        return stem, None
    if m.group("device") is not None:
        return m.group("bench"), int(m.group("device"))
    return m.group("bench"), m.group("node")


class MilabenchProcessor(RecordProcessor):
    """The ``.data`` files of milabench (voir events), see the module"""

    name = "milabench"
    suffixes = (".data",)

    def match(self, path):
        # .data is a common suffix: only the files whose first record is a voir event
        return super().match(path) and "event" in (self.first(path, max_records=3) or {})

    def records(self, path):
        with open(path, encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    # the last line of a running benchmark may be half written
                    continue

    def read(self, path):
        bench, device = bench_and_device(self.stem(os.path.basename(path)))
        base = {"bench": bench, "device": device}
        for record in self.records(path):
            if not isinstance(record, dict):
                continue
            for event, row in self.rows(record):
                yield event, {**base, **row}

    def rows(self, record: dict):
        """(event, row) of a voir event: none, one, or one per GPU"""
        event = record.get("event")
        data = record.get("data")
        if event == "line":
            if isinstance(data, str) and data.strip():
                level = "warning" if record.get("pipe") == "stderr" else "info"
                yield "log", {"level": level, "message": data.rstrip("\n")}
            return
        if event != "data" or not isinstance(data, dict):
            row = dict(data) if isinstance(data, dict) else ({} if data is None else {"value": data})
            yield (event if isinstance(event, str) and event else "other"), row
            return

        common = {k: data[k] for k in ("time", "task") if k in data}
        if "rate" in data:
            yield "rate", {**common, "rate": data["rate"], "units": data.get("units")}
        elif "loss" in data:
            yield "loss", {**common, "loss": data["loss"]}
        elif isinstance(data.get("gpudata"), dict):
            for gpu, info in data["gpudata"].items():
                if not isinstance(info, dict):
                    continue
                row = {**common, "gpu": gpu}
                for key in ("load", "power", "temperature"):
                    if key in info:
                        row[key] = info[key]
                memory = info.get("memory")
                if isinstance(memory, list) and len(memory) == 2:
                    row["memory_used"], row["memory_total"] = memory
                yield "gpu", row
        elif isinstance(data.get("progress"), list) and len(data["progress"]) == 2:
            current, total = data["progress"]
            # the fields of the built-in progress bar
            yield "progress", {**common, "global_current_step": current, "global_total_step": total}
        elif isinstance(data.get("torchmem"), dict):
            for gpu, info in data["torchmem"].items():
                if isinstance(info, dict):
                    yield "torchmem", {**common, "gpu": gpu, **info}
        elif isinstance(data.get("process"), dict):
            info = data["process"]
            row = {**common, **{k: v for k, v in info.items() if k != "memory"}}
            memory = info.get("memory")
            if isinstance(memory, list) and len(memory) == 2:
                row["memory_used"], row["memory_total"] = memory
            yield "process", row
        else:
            # a measure of its own (units without a rate: a timer)
            yield "data", dict(data)

    def role(self, event, row):
        if event == "log":
            return LOG
        if event in PLOTTED:
            return METRIC
        return OTHER
