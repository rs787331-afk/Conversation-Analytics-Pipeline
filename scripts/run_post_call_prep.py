"""Run post_call_file_prep on the three files and write the Post Call Analysis file (file 4).

Executed by the Call Analysis Module with post_call_file_prep's own Python environment.
Mirrors the /api/process flow in post_call_file_prep/main.py, using its functions unchanged.

Protocol on stdout (one per line), everything else is passed through as log text:
    @@STAGE <percent> <label>
    @@RESULT <json>
"""
import argparse
import json
import os
import sys
import traceback
from datetime import datetime


def stage(pct: int, label: str) -> None:
    print(f"@@STAGE {pct} {label}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prep-dir", required=True)
    ap.add_argument("--call-logs", required=True)
    ap.add_argument("--diarized", required=True)
    ap.add_argument("--analysis", required=True)
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args()

    try:
        sys.path.insert(0, os.path.abspath(a.prep_dir))
        import config as cfg  # post_call_file_prep/config.py (loads its own .env)
        from post_call_automation import (
            load_call_logs, load_call_analysis, load_diarized_logs, load_lookup_from_db,
            merge_data, select_and_order_columns, cleanup_values,
            identify_rows_needing_contact_id, lookup_contact_ids,
            generate_new_contact_ids, apply_new_contact_ids,
            identify_orange_rows, identify_red_rows, write_formatted_output,
        )

        output_name = cfg.OUTPUT_FILENAME_PATTERN.format(date=datetime.now().strftime(cfg.OUTPUT_DATE_FORMAT))
        output_path = os.path.join(os.path.abspath(a.output_dir), output_name)

        stage(5, "Loading call logs (file 1)...")
        df_logs = load_call_logs(a.call_logs)
        stage(15, "Loading call analysis (file 3)...")
        df_analysis = load_call_analysis(a.analysis)
        stage(25, "Loading diarized call logs (file 2)...")
        df_diarized = load_diarized_logs(a.diarized)
        stage(35, "Loading Contact ID lookup from database...")
        df_lookup = load_lookup_from_db()

        df_logs_original = df_logs[[cfg.JOIN_KEY, cfg.CONTACT_ID_COLUMN]].copy()

        stage(50, "Merging call logs, analysis and diarization...")
        df_final = merge_data(df_logs, df_analysis, df_diarized)
        df_final = select_and_order_columns(df_final)
        df_final = cleanup_values(df_final)

        stage(65, "Matching Contact IDs...")
        mask = identify_rows_needing_contact_id(df_final, df_logs_original)
        df_final, unmapped = lookup_contact_ids(df_final, mask, df_lookup)
        new_ids = 0
        if unmapped:
            mappings = generate_new_contact_ids(unmapped, df_lookup)
            df_final = apply_new_contact_ids(df_final, mask, mappings)
            new_ids = len(mappings)

        stage(80, "Flagging orange / red rows...")
        orange = identify_orange_rows(df_final, df_logs_original)
        red = identify_red_rows(df_final)

        stage(90, "Writing formatted Post Call Analysis file...")
        write_formatted_output(df_final, output_path, orange, red)

        stage(100, "Done")
        print("@@RESULT " + json.dumps({
            "ok": True, "output": output_path, "rows": int(len(df_final)),
            "orange_rows": len(orange), "red_rows": len(red), "new_contact_ids": new_ids,
        }), flush=True)
        return 0
    except Exception as e:
        traceback.print_exc()
        print("@@RESULT " + json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}), flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
