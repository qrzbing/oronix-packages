#!/usr/bin/env python3
"""Generate or verify prebuilt store/index.json from Nix evaluation of this flake."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "store" / "index.json"
TARGET_SYSTEMS = ("aarch64-linux", "x86_64-linux")
MAX_INDEX_BYTES = 15 * 1024


def eval_flake_packages(repo_root: Path = REPO_ROOT) -> dict[str, dict[str, Any]]:
    """Evaluate self.packages.{aarch64-linux,x86_64-linux} directly via Nix."""
    resolved = repo_root.resolve()
    flake_uri = f"path:{resolved}"
    systems_nix = " ".join(f'"{s}"' for s in TARGET_SYSTEMS)
    expr = f"""
let
  flake = builtins.getFlake {json.dumps(flake_uri)};
  systems = [ {systems_nix} ];
  isUnfree = drv:
    let
      raw = drv.meta.license or [ ];
      lics = if builtins.isList raw then raw else [ raw ];
    in
    builtins.any (l: (builtins.isAttrs l) && !(l.free or true)) lics;
  evalSystem = sys:
    let
      ps = flake.packages.${{sys}} or {{ }};
    in
    builtins.listToAttrs (map (attr:
      let
        v = ps.${{attr}};
        parsed = builtins.parseDrvName (v.name or attr);
        pname = v.pname or parsed.name;
        version = v.version or parsed.version;
        desc = v.meta.description or "";
      in {{
        name = attr;
        value = {{
          inherit pname version;
          description = desc;
          unfree = isUnfree v;
          broken = v.meta.broken or false;
        }};
      }}
    ) (builtins.attrNames ps));
in
builtins.listToAttrs (map (s: {{ name = s; value = evalSystem s; }}) systems)
"""
    proc = subprocess.run(
        ["nix", "eval", "--impure", "--json", "--expr", expr],
        cwd=resolved,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"nix eval failed:\n{proc.stderr.strip()}")
    return json.loads(proc.stdout)


def build_store_index(packages_by_sys: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Convert per-system evaluated package maps into Oronix trimPackagesJson flat-root format."""
    platforms_by_attr: dict[str, list[str]] = {}
    for sys_name in TARGET_SYSTEMS:
        for attr in packages_by_sys.get(sys_name, {}):
            platforms_by_attr.setdefault(attr, []).append(sys_name)

    index: dict[str, dict[str, Any]] = {}
    for sys_name in TARGET_SYSTEMS:
        sys_pkgs = packages_by_sys.get(sys_name, {})
        for attr in sorted(sys_pkgs.keys()):
            info = sys_pkgs[attr]
            desc = str(info.get("description") or "")
            platforms = platforms_by_attr.get(attr) or [sys_name]
            index[f"packages.{sys_name}.{attr}"] = {
                "pname": str(info.get("pname") or attr),
                "version": str(info.get("version") or ""),
                "description": desc,
                "meta": {
                    "description": desc,
                    "unfree": bool(info.get("unfree", False)),
                    "broken": bool(info.get("broken", False)),
                    "platforms": platforms,
                },
            }
    return index


def format_index_json(index: dict[str, dict[str, Any]]) -> str:
    if not index:
        return "{}\n"
    lines = [
        f"  {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, separators=(',', ':'), ensure_ascii=False)}"
        for k, v in index.items()
    ]
    return "{\n" + ",\n".join(lines) + "\n}\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate or verify store/index.json from Nix evaluation of oronix-packages."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output JSON path (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify that the existing output file is up to date without writing it.",
    )
    args = parser.parse_args(argv)

    try:
        evaluated = eval_flake_packages(REPO_ROOT)
        index = build_store_index(evaluated)
        rendered = format_index_json(index)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    encoded = rendered.encode("utf-8")
    if len(encoded) >= MAX_INDEX_BYTES:
        print(
            f"ERROR: Generated store/index.json is {len(encoded)} bytes (limit: {MAX_INDEX_BYTES}).",
            file=sys.stderr,
        )
        return 1

    if args.check:
        if not args.output.is_file():
            print(f"ERROR: Missing {args.output}. Run scripts/generate_store_index.py.", file=sys.stderr)
            return 1
        existing = args.output.read_text(encoding="utf-8")
        if existing != rendered:
            print(
                f"ERROR: {args.output} is out of date. Run scripts/generate_store_index.py.",
                file=sys.stderr,
            )
            return 1
        print(f"store/index.json is up to date ({len(index)} entries, {len(encoded)} bytes).")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    print(f"Wrote {args.output} ({len(index)} entries, {len(encoded)} bytes).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
