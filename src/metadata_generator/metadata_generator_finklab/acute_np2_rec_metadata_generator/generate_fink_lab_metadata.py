"""Write subject, procedures, instrument and acquisition JSON for one Fink lab recording.

python generate_fink_lab_metadata.py RUN_g0 --output SESSION_FOLDER [--env session.env] \
    [--trials SESSION_FOLDER/ecephys/ecephys_sync/trials.csv] [--preview]
"""

import argparse
import sys
from pathlib import Path

from fink_lab_recording import FinkLabRecording


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_folder", type=Path, help="SpikeGLX run folder (only read)")
    p.add_argument("--env", type=Path, help="session .env; default: the one *.env in the run folder")
    p.add_argument("--output", type=Path, required=True, help="where the JSON files go (next to ecephys/)")
    p.add_argument("--trials", type=Path, help="ecephys_sync/trials.csv, for exact odor epoch times")
    p.add_argument("--preview", action="store_true", help="write DRAFT_*.json with placeholders instead")
    a = p.parse_args()
    if a.output.resolve() == a.run_folder.resolve() or a.run_folder.resolve() in a.output.resolve().parents:
        p.error("--output must not be inside the raw run folder")
    rec = FinkLabRecording.from_env(a.run_folder, a.env, a.trials)
    gaps = rec.write_preview(a.output) if a.preview else rec.write(a.output)
    print(f"{rec.aind_name}: {rec.start} to {rec.end}, probe {rec.probe_name}, odor slots {rec.slots}")
    if not a.trials:
        print("note: no --trials, so the odor epoch spans the whole recording")
    for name in ("subject", "procedures", "instrument", "acquisition"):
        fields = gaps.get(name)
        print(f"  {name + '.json':<18}" + (f"NEEDS {', '.join(fields)}" if fields else "complete"))
    return 1 if any(gaps.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
