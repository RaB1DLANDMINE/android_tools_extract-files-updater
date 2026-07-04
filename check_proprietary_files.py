#!/usr/bin/env python3
"""
check_proprietary_files.py

Cross-checks entries in one or more AOSP-style proprietary-files.txt /
proprietary-firmware.txt files against an extracted firmware dump directory.

For every entry:
  - OK               exact path exists in the dump
  - RENAMED          exact basename exists elsewhere in the dump (different path)
  - SIMILAR          no exact basename match, but close-name candidates were found
  - MISSING          no exact, renamed, or similar candidate found anywhere in the dump

Produces a report (printed + saved to a .log file), then asks y/n whether to
apply the suggested fixes to the proprietary-files.txt:
  - RENAMED/SIMILAR  -> rewritten as "new_src_path:original_target_path;FLAGS"
  - MISSING          -> commented out with a note (never hard-deleted, so it's reversible)

Usage:
  python3 check_proprietary_files.py <dump_dir> <proprietary_file.txt> [more_files.txt ...]

Example:
  python3 check_proprietary_files.py ../../../extracted_20260704_095332 \\
      device/oneplus/macanc/proprietary-files.txt \\
      device/oneplus/macanc/proprietary-firmware.txt
"""

import sys
import os
import difflib
import shutil
import datetime

SIMILARITY_CUTOFF = 0.6      # difflib threshold for "similar name"
MAX_CANDIDATES = 5           # max candidates to show/consider per missing file


def parse_line(raw_line):
    """
    Split a proprietary-files.txt line into (src_path, dst_path_or_None, flags_str, comment_stripped_line)
    Returns None for blank lines / comments (nothing to check).
    Format: src[:dst][;FLAG[,FLAG...]]
    """
    line = raw_line.rstrip("\n")
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None

    body = stripped
    flags = ""
    if ";" in body:
        body, flags = body.split(";", 1)

    if ":" in body:
        src, dst = body.split(":", 1)
    else:
        src, dst = body, None

    return src.strip(), (dst.strip() if dst else None), flags.strip(), line


def build_dump_index(dump_dir):
    """Build basename -> list of relative paths, for every file under dump_dir."""
    index = {}
    all_relpaths = []
    for root, _dirs, files in os.walk(dump_dir):
        for f in files:
            full = os.path.join(root, f)
            rel = os.path.relpath(full, dump_dir)
            all_relpaths.append(rel)
            index.setdefault(f.lower(), []).append(rel)
    return index, all_relpaths


def find_candidates(src_path, basename_index, all_relpaths):
    """Return (renamed_exact_basename_matches, similar_name_matches)."""
    basename = os.path.basename(src_path).lower()

    exact_basename_matches = basename_index.get(basename, [])

    similar_matches = []
    if not exact_basename_matches:
        all_basenames = list(basename_index.keys())
        close = difflib.get_close_matches(
            basename, all_basenames, n=MAX_CANDIDATES, cutoff=SIMILARITY_CUTOFF
        )
        for cb in close:
            for rel in basename_index[cb]:
                ratio = difflib.SequenceMatcher(None, basename, cb).ratio()
                similar_matches.append((rel, ratio))
        similar_matches.sort(key=lambda x: x[1], reverse=True)
        similar_matches = similar_matches[:MAX_CANDIDATES]

    return exact_basename_matches[:MAX_CANDIDATES], similar_matches


def check_file(dump_dir, txt_path):
    entries = []
    with open(txt_path, "r", errors="replace") as f:
        raw_lines = f.readlines()

    for idx, raw in enumerate(raw_lines):
        parsed = parse_line(raw)
        if parsed is None:
            entries.append({"line_idx": idx, "raw": raw, "type": "skip"})
            continue
        src, dst, flags, clean_line = parsed
        entries.append({
            "line_idx": idx,
            "raw": raw,
            "type": "entry",
            "src": src,
            "dst": dst,
            "flags": flags,
            "clean_line": clean_line,
        })
    return raw_lines, entries


def evaluate_entries(dump_dir, entries, basename_index, all_relpaths):
    for e in entries:
        if e["type"] != "entry":
            continue
        full_path = os.path.join(dump_dir, e["src"])
        if os.path.isfile(full_path):
            e["status"] = "OK"
            continue

        renamed, similar = find_candidates(e["src"], basename_index, all_relpaths)
        if renamed:
            e["status"] = "RENAMED"
            e["candidates"] = renamed
        elif similar:
            e["status"] = "SIMILAR"
            e["candidates"] = [r for r, _ in similar]
            e["ratios"] = {r: ratio for r, ratio in similar}
        else:
            e["status"] = "MISSING"
            e["candidates"] = []
    return entries


def print_and_log_report(txt_path, entries, log_lines):
    header = f"\n=== {txt_path} ==="
    print(header)
    log_lines.append(header)

    counts = {"OK": 0, "RENAMED": 0, "SIMILAR": 0, "MISSING": 0}
    for e in entries:
        if e["type"] != "entry":
            continue
        status = e["status"]
        counts[status] += 1
        if status == "OK":
            continue  # don't clutter report with fine entries

        line = f"[{status}] {e['src']}"
        print(line)
        log_lines.append(line)
        if status in ("RENAMED", "SIMILAR"):
            for c in e["candidates"]:
                extra = ""
                if status == "SIMILAR":
                    extra = f"  (similarity {e['ratios'][c]:.2f})"
                cand_line = f"    -> candidate: {c}{extra}"
                print(cand_line)
                log_lines.append(cand_line)
        elif status == "MISSING":
            note = "    -> no similar file found anywhere in dump; suggest removing this line"
            print(note)
            log_lines.append(note)

    summary = (f"Summary: {counts['OK']} OK, {counts['RENAMED']} renamed, "
               f"{counts['SIMILAR']} similar, {counts['MISSING']} missing")
    print(summary)
    log_lines.append(summary)
    return counts


def prompt_choice(prompt, valid):
    """Loop until the user enters one of the valid single-char choices (case-insensitive)."""
    valid_lower = {v.lower() for v in valid}
    while True:
        ans = input(prompt).strip().lower()
        if ans in valid_lower:
            return ans
        print(f"  Please enter one of: {', '.join(valid)}")


def review_entry_interactively(e):
    """
    Show one actionable entry and ask what to do with it.
    Returns a dict describing the action to apply, "QUIT" to stop review,
    or None if skipped.
    """
    status = e["status"]
    print(f"\n[{status}] {e['src']}")

    if status in ("RENAMED", "SIMILAR"):
        for i, c in enumerate(e["candidates"], start=1):
            extra = ""
            if status == "SIMILAR":
                extra = f"  (similarity {e['ratios'][c]:.2f})"
            print(f"  {i}) {c}{extra}")
        print("  y) use candidate 1   c) choose a different number   "
              "e) enter a custom path   x) comment out this line   "
              "n) skip   q) quit review")

        choice = prompt_choice("  Choice: ", ["y", "c", "e", "x", "n", "q"])
        if choice == "q":
            return "QUIT"
        if choice == "n":
            return None
        if choice == "y":
            return {"action": "rename", "new_src": e["candidates"][0]}
        if choice == "c":
            while True:
                num = input(f"  Enter candidate number (1-{len(e['candidates'])}): ").strip()
                if num.isdigit() and 1 <= int(num) <= len(e["candidates"]):
                    return {"action": "rename", "new_src": e["candidates"][int(num) - 1]}
                print("  Invalid number.")
        if choice == "e":
            custom = input("  Enter custom source path (relative to dump dir): ").strip()
            return {"action": "rename", "new_src": custom}
        if choice == "x":
            return {"action": "remove"}

    elif status == "MISSING":
        print("  No similar file found anywhere in the dump.")
        print("  y) comment out this line   n) skip (leave as-is)   q) quit review")
        choice = prompt_choice("  Choice: ", ["y", "n", "q"])
        if choice == "q":
            return "QUIT"
        if choice == "y":
            return {"action": "remove"}
        return None

    return None


def interactive_review(txt_path, raw_lines, entries):
    """
    Walk through every actionable entry in this file one at a time, asking
    what to do. Writes the file (with .bak backup) only if at least one
    change was accepted. Returns (changed_count, quit_early).
    """
    actionable = [e for e in entries if e["type"] == "entry" and e.get("status") != "OK"]
    if not actionable:
        return 0, False

    new_lines = list(raw_lines)
    changed = 0
    quit_early = False

    for e in actionable:
        result = review_entry_interactively(e)
        if result == "QUIT":
            quit_early = True
            break
        if result is None:
            continue

        idx = e["line_idx"]
        if result["action"] == "rename":
            dst = e["dst"] if e["dst"] else e["src"]
            flags_part = f";{e['flags']}" if e["flags"] else ""
            new_lines[idx] = f"{result['new_src']}:{dst}{flags_part}\n"
            changed += 1
        elif result["action"] == "remove":
            if e["status"] == "MISSING":
                reason = "source not present in dump, no candidate found"
            else:
                reason = "commented out by user despite candidate match(es) found"
            new_lines[idx] = f"# REMOVED ({reason}): {e['clean_line']}\n"
            changed += 1

    if changed:
        backup_path = txt_path + ".bak"
        shutil.copy2(txt_path, backup_path)
        with open(txt_path, "w") as f:
            f.writelines(new_lines)
        print(f"\n{txt_path}: {changed} line(s) updated. Backup saved as {backup_path}")
    else:
        print(f"\n{txt_path}: no changes applied.")

    return changed, quit_early


def main():
    if len(sys.argv) < 3:
        print(f"Usage: {sys.argv[0]} <dump_dir> <proprietary_file.txt> [more_files.txt ...]")
        sys.exit(1)

    dump_dir = sys.argv[1]
    txt_paths = sys.argv[2:]

    if not os.path.isdir(dump_dir):
        print(f"Error: dump dir not found: {dump_dir}")
        sys.exit(1)

    for t in txt_paths:
        if not os.path.isfile(t):
            print(f"Error: file not found: {t}")
            sys.exit(1)

    print(f"Indexing dump dir: {dump_dir} ...")
    basename_index, all_relpaths = build_dump_index(dump_dir)
    print(f"Indexed {len(all_relpaths)} files.\n")

    all_results = {}
    log_lines = []
    log_lines.append(f"Proprietary file check - {datetime.datetime.now().isoformat()}")
    log_lines.append(f"Dump dir: {dump_dir}")

    for txt_path in txt_paths:
        raw_lines, entries = check_file(dump_dir, txt_path)
        entries = evaluate_entries(dump_dir, entries, basename_index, all_relpaths)
        counts = print_and_log_report(txt_path, entries, log_lines)
        all_results[txt_path] = (raw_lines, entries, counts)

    log_name = f"proprietary_check_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    with open(log_name, "w") as f:
        f.write("\n".join(log_lines))
    print(f"\nFull report saved to {log_name}")

    any_actionable = any(
        counts["RENAMED"] + counts["SIMILAR"] + counts["MISSING"] > 0
        for _, _, counts in all_results.values()
    )
    if not any_actionable:
        print("\nNothing to change - all entries matched exactly.")
        return

    print("\nEntering interactive review. For each entry you'll choose what to do;")
    print("nothing is written to a file until you accept at least one change for it,")
    print("and a .bak backup is made the first time any file is modified.")

    answer = input("\nStart interactive review? [y/N]: ").strip().lower()
    if answer != "y":
        print("No changes made.")
        return

    for txt_path, (raw_lines, entries, _counts) in all_results.items():
        print(f"\n--- Reviewing {txt_path} ---")
        changed, quit_early = interactive_review(txt_path, raw_lines, entries)
        if quit_early:
            print("Review stopped early; remaining files were left untouched.")
            break


if __name__ == "__main__":
    main()
