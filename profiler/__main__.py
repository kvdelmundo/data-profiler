"""Command line entry point.

  python -m profiler check    -c config/profiling.yaml
  python -m profiler queries  -c config/profiling.yaml [-s salesforce]
  python -m profiler profile  -c config/profiling.yaml [-s salesforce] [-o Account -o Contact]
  python -m profiler combine  -c config/profiling.yaml [-s salesforce]
"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import __version__, config, inputs, results, runner, safety, workbook
from .model import ObjectResult
from .config import ConfigError, resolve_path


def _systems(cfg, only):
    items = cfg["systems"].items()
    if only:
        missing = set(only) - set(cfg["systems"])
        if missing:
            raise ConfigError(f"Unknown system(s): {', '.join(sorted(missing))}")
        items = [(k, v) for k, v in items if k in only]
    return items


def _out_root(cfg) -> Path:
    return resolve_path(cfg, cfg["workspace"].get("output_dir", "output"))


def _select_objects(s: dict, sname: str, wanted) -> list[dict]:
    """Objects of a system filtered by -o (case-insensitive). Unknown names are an error."""
    if not wanted:
        return list(s["objects"])
    names = {o["name"].lower(): o for o in s["objects"]}
    return [names[w.lower()] for w in wanted if w.lower() in names]


def _check_object_names(cfg, args) -> None:
    if not args.object:
        return
    known = {o["name"].lower() for _, s in _systems(cfg, args.system) for o in s["objects"]}
    unknown = [w for w in args.object if w.lower() not in known]
    if unknown:
        raise ConfigError(f"Unknown object(s): {', '.join(unknown)}. Names must match 'name:' in the config.")


def cmd_check(cfg, args) -> int:
    problems = 0
    for sname, s in _systems(cfg, args.system):
        print(f"\n[{sname}] type={s['type']} query_language={s.get('query_language', '-')}")
        done = results.latest(_out_root(cfg) / sname, sname)
        for o in s["objects"]:
            tag = "core" if o.get("core") else "    "
            if o.get("deferred"):
                print(f"  {tag} {o['name']:<32} DEFERRED: {o['deferred']}")
                continue
            notes = []
            try:
                files = inputs.data_files(cfg, o)
                notes.append(f"{len(files)} export file(s)")
            except ConfigError as e:
                prev = done.get(o["name"].lower())
                if prev and prev.status == "Profiled":
                    notes.append(f"profiled earlier ({prev.started[:16]}); export no longer present")
                else:
                    notes.append(f"NO EXPORT ({e})")
                    if o.get("core"):
                        problems += 1
            if o.get("metadata"):
                notes.append("metadata ok" if resolve_path(cfg, o["metadata"]).exists() else "METADATA MISSING")
            if o.get("ui_count") is None:
                notes.append("ui_count not set")
            print(f"  {tag} {o['name']:<32} " + "; ".join(notes))
    print()
    if problems:
        print(f"{problems} core object(s) have no export, no earlier profile, and no deferral reason.")
        return 1
    print("Every core object has an export, an earlier profile, or a deferral reason.")
    return 0


def cmd_queries(cfg, args) -> int:
    for sname, s in _systems(cfg, args.system):
        print(f"\n[{sname}]")
        for obj, msg in runner.generate_queries(cfg, sname, s):
            print(f"  {obj:<32} {msg}")
    return 0


def _git_commit(base: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(base), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=5).stdout.strip() or "(not a git repo)"
    except Exception:  # noqa: BLE001
        return "(git unavailable)"


def cmd_profile(cfg, args) -> int:
    safety.check_workspace(cfg)
    _check_object_names(cfg, args)
    now = datetime.now(timezone.utc)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    out_root = _out_root(cfg)
    failed = 0
    for sname, s in _systems(cfg, args.system):
        objs = _select_objects(s, sname, args.object)
        if not objs:
            continue
        print(f"\n[{sname}]")
        results = []
        for o in objs:
            r = runner.profile_object(cfg, sname, s, o, now)
            results.append(r)
            if r.status == "Failed":
                failed += 1
            detail = (f"{r.profiled_rows:,} rows, {len(r.fields)} fields, {len(r.excluded)} excluded, "
                      f"{r.seconds}s") if r.status == "Profiled" else r.reason
            print(f"  {r.object:<32} {r.status:<9} {detail}")

        base = Path(cfg["_base_dir"])
        file_lines = [f"{r.object}: {h}" for r in results for h in r.file_hashes]
        run_info = _run_info(cfg, args, sname, now, base) + [("Input files", "\n".join(file_lines))]
        out_dir = out_root / sname
        name = _unique_name(out_dir, f"{sname}_data_profile_{stamp}")
        xlsx = out_dir / f"{name}.xlsx"
        workbook.write(xlsx, sname, results, run_info)
        (out_dir / f"{name}.json").write_text(
            json.dumps([asdict(r) for r in results], indent=1, default=str), encoding="utf-8")
        print(f"  -> {xlsx}")
    if args.object:
        print("\nOnly some objects were profiled. When all are done, run 'combine' for one workbook per system.")
    return 1 if failed else 0


def _unique_name(out_dir: Path, stem: str) -> str:
    """Never overwrite an earlier run: add _02, _03... if a run in the same second exists.
    ('_' sorts after '.', so names stay in run order.)"""
    name, n = stem, 1
    while (out_dir / f"{name}.json").exists() or (out_dir / f"{name}.xlsx").exists():
        n += 1
        name = f"{stem}_{n:02d}"
    return name


def _run_info(cfg, args, sname, now, base) -> list[tuple[str, str]]:
    return [
            ("System", sname),
            ("Run at (local)", now.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")),
            ("Run at (UTC)", now.strftime("%Y-%m-%d %H:%M:%S")),
            ("Config", str(Path(args.config))),
            ("Repo commit", _git_commit(base)),
            ("Profiler version", __version__),
            ("Python / pandas", f"{platform.python_version()} / {pd.__version__}"),
            ("Host", platform.node()),
            ("Settings", json.dumps(cfg["settings"])),
            ("Sensitive name patterns", ", ".join(cfg["sensitive"].get("exclude_name_patterns") or []) or "(none)"),
            ("Excluded security classifications",
             ", ".join(cfg["sensitive"].get("exclude_security_classifications") or []) or "(none)"),
            ("Value detectors", ", ".join(cfg["sensitive"].get("value_detectors") or []) or "(none)"),
        ]


def cmd_combine(cfg, args) -> int:
    """One workbook per system from the latest result of each object across earlier runs."""
    now = datetime.now(timezone.utc)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    base = Path(cfg["_base_dir"])
    for sname, s in _systems(cfg, args.system):
        out_dir = _out_root(cfg) / sname
        done = results.latest(out_dir, sname)
        print(f"\n[{sname}]  {len(results.run_files(out_dir, sname))} earlier run(s) found")
        combined: list[ObjectResult] = []
        for o in s["objects"]:
            key = o["name"].lower()
            if o.get("deferred"):
                r = runner._deferred(sname, o)
            elif key in done:
                r = done.pop(key)
                r.object, r.core = o["name"], bool(o.get("core"))
            else:
                r = ObjectResult(system=sname, object=o["name"], core=bool(o.get("core")),
                                 status="Not run", reason="Not profiled yet")
            # counts typed into the config after the run still count
            if o.get("count_query_result") is not None:
                r.source_count = o["count_query_result"]
            if o.get("ui_count") is not None:
                r.ui_count = o["ui_count"]
            combined.append(r)
            when = f" (run {r.started[:16]})" if r.started else ""
            print(f"  {r.object:<32} {r.status:<9}{when} {r.reason if r.status != 'Profiled' else ''}")
        for r in done.values():
            print(f"  {r.object:<32} ignored: no longer in the config")
        run_info = _run_info(cfg, args, sname, now, base)
        run_info[1:3] = [("Combined at (local)", now.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")),
                         ("Combined from", "Latest successful run of each object (see 'Object runs')")]
        run_info.append(("Object runs", "\n".join(
            f"{r.object}: {r.started or '-'}  " + ("; ".join(r.file_hashes) or r.status)
            for r in combined)))
        xlsx = out_dir / f"{_unique_name(out_dir, f'{sname}_data_profile_combined_{stamp}')}.xlsx"
        workbook.write(xlsx, sname, combined, run_info)
        missing = [r.object for r in combined if r.core and r.status in ("Not run", "Failed")]
        print(f"  -> {xlsx}")
        if missing:
            print(f"  Core objects still to do: {', '.join(missing)}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="profiler", description="Offline data profiling from exports.")
    ap.add_argument("command", choices=["check", "queries", "profile", "combine"])
    ap.add_argument("-c", "--config", default="config/profiling.yaml")
    ap.add_argument("-s", "--system", action="append", help="Limit to a system (repeatable)")
    ap.add_argument("-o", "--object", action="append", help="Limit to an object (repeatable)")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        cfg = config.load(args.config)
        inputs.ENCODINGS[:] = cfg["settings"]["csv_encodings"]
        cmds = {"check": cmd_check, "queries": cmd_queries, "profile": cmd_profile, "combine": cmd_combine}
        return cmds[args.command](cfg, args)
    except ConfigError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
