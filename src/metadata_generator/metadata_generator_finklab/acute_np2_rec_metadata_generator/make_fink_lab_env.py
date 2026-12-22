"""Make the .env of one recorded session from the lab notes. The notes and the run are only read.

python make_fink_lab_env.py RUN_g0 --docs /path/to/docs --output session.env \
    [--people "AB=Full Name,CD=Full Name"] [--set ODOR_A_DILUTION=2 ...]

Anything not in the notes stays blank. Where the notes disagree the value also stays blank, with a
"CHECK" comment. --set is for values you have confirmed. An existing file is kept unless --force.
"""

import argparse
import re
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path
from xml.etree import ElementTree

from fink_lab_recording import FinkLabRecording, write_env

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
KINDS = {"hp attachment": "headframe", "thermistor implant": "thermistor"}


def read_form(path: Path) -> dict[str, str]:
    """Surgery form (.xlsx): label in column D, value in column E. Repeated labels are joined."""
    with zipfile.ZipFile(path) as z:
        shared = [
            "".join(t.text or "" for t in s.iter(NS + "t"))
            for s in ElementTree.fromstring(z.read("xl/sharedStrings.xml"))
        ]
        sheet = ElementTree.fromstring(z.read("xl/worksheets/sheet1.xml"))
    cells = {}
    for c in sheet.iter(NS + "c"):
        v = c.find(NS + "v")
        if v is not None and v.text:
            cells[c.get("r")] = shared[int(v.text)] if c.get("t") == "s" else v.text
    form = {}
    for ref, label in cells.items():
        if ref[0] == "D" and (value := cells.get("E" + ref[1:])):
            form[label] = f"{form[label]}; {value}" if label in form else value
    return form


def excel_day(value: str) -> date:
    return date(1899, 12, 30) + timedelta(days=int(float(value)))


def find(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text, re.MULTILINE)
    return m[1].strip() if m else None


def session_env(run: Path, docs: Path, people: dict[str, str]):
    rec = FinkLabRecording(run, {})
    mouse, day, checks = rec.subject_id, rec.start.date(), []
    notes = sorted((docs / "Recording note").glob(f"*/Acute_recording_note_animal{mouse}_date{day}.txt"))
    if len(notes) != 1:
        raise FileNotFoundError(f"expected one recording note for mouse {mouse} on {day}, found {len(notes)}")
    note = notes[0].read_text(encoding="utf-8-sig")
    free = "\n".join(p.read_text(encoding="utf-8-sig") for p in notes[0].parent.glob("Acute recording*.txt"))

    def full(name):
        return people.get(name.strip(), name.strip())

    # who and what
    crew = [full(x) for x in [find(r"operator initials: (\w+)", note), *rec.experimenters] if x]
    born = find(r"Animal DOB: (\S+)", note)

    # probe: planned shank 1 position plus the adjustment, which must agree in both notes
    depth = find(r"final depth: *([\d.]+)", free + "\n" + note)
    planned = re.search(r"PROBE TARGET.*?Shank1: (\d+) µm L, (\d+) µm PRCS", note, re.DOTALL)
    shift = -float(find(r"probe adjustment: *([\d.]+) medial", free) or 0)
    relative = float(find(r"RELATIVE TO CAPILLARY.*\n\s*Shank1: \((-?[\d.]+) um L", note) or 0)
    lateral = f"{float(planned[1]) + shift:g}" if planned and shift == relative else None
    lateral_note = ""
    if planned and lateral is None:
        lateral_note = (f"CHECK: planned {planned[1]}, adjustment {shift:g} in the short note "
                        f"but {relative:g} in the protocol note")
        checks.append("PROBE_SHANK1_LATERAL_UM: " + lateral_note[7:])

    # odors: O1..O6 of the note are letters A..F of the trial table
    odors, odor_note = {}, ""
    listed = {
        "ABCDEFGH"[int(n) - 1]: (name.strip(), pct)
        for n, pct, name in re.findall(r"- O(\d) +(\d+%|--) +(.+?)\s*\[olf", note)
    }
    air = [x for x in rec.slots if listed.get(x, ("AIR",))[0].upper() == "AIR"]
    if air:
        odor_note = f"CHECK: the note lists air for {', '.join(air)}, but the trial table used it"
        checks.append("ODORS: " + odor_note[7:])
    for x in rec.slots:
        name, pct = ("", "") if air else listed[x]
        odors[f"ODOR_{x}_NAME"], odors[f"ODOR_{x}_DILUTION"] = name, pct.rstrip("%")

    # surgeries: one form per folder, then the craniotomy from the recording note
    surgeries = []
    folders = sorted((docs / "Surgery Record").glob(f"animal{mouse}date*"))
    for folder in folders:
        for path in sorted(folder.glob(f"{mouse}.xlsx")):
            f = read_form(path)
            kind = KINDS.get(f.get("Procedure", "").strip().lower())
            if f.get("Animal ID") != mouse or not kind:
                checks.append(f"{path.name} in {folder.name}: skipped (mouse or procedure not recognized)")
                continue
            if born and str(excel_day(f["Animal birthdate"])) != born:
                checks.append(f"MOUSE_DATE_OF_BIRTH: {excel_day(f['Animal birthdate'])} in {folder.name}")
            s = {"TYPE": kind, "DATE": excel_day(f["Date of surgery"]), "SURGEON": full(f["Surgeon"]),
                 "ROOM": f.get("Procedure location"), "WEIGHT_G": f.get("Animal weight (g)"),
                 "ANAESTHESIA": f.get("Anesthesia"), "ANAESTHESIA_MINUTES": ""}
            if kind == "headframe":
                s["HEADFRAME_TYPE"] = ""
            # Drugs only: the form's impressions and free notes are for the lab, not for sharing.
            s["NOTES"] = ". ".join(f[k].strip(" .") for k in ("Analgesia", "Local analgesic") if f.get(k))
            surgeries.append((s, f.get("Protocol #")))
    ethics = {p for _, p in surgeries if p}
    surgeries = [s for s, _ in surgeries]

    # The craniotomy is always done the day before the recording; the photos must agree.
    photos = {f"20{n[:2]}-{n[2:4]}-{n[4:6]}" for d in folders for p in d.glob("img*.tif")
              if (n := p.stem[3:9]).isdigit()}
    when, when_note = str(day - timedelta(days=1)), "the day before the recording"
    if photos and when not in photos:
        when_note = f"CHECK: expected {when} (day before), but the photos are from {', '.join(sorted(photos))}"
        when = ""
        checks.append("craniotomy date: " + when_note[7:])
    size = re.search(r"planned on ([\d,]+) µm wide in ML; ([\d,]+) µm wide in AP", note)
    real = re.search(r"actual: (\d+) µm ML and (\d+) µm AP", note)
    text = (f"Measured {real[1]} x {real[2]} um (ML x AP)" if real else
            f"Planned {size[1].replace(',', '')} x {size[2]} um (ML x AP), actual size not recorded" if size else "")
    surgeries.append({
        "TYPE": "craniotomy", "DATE": (when, when_note), "SURGEON": "", "ANAESTHESIA": "isoflurane",
        "ANAESTHESIA_MINUTES": "",
        "CRANIOTOMY_TYPE": ("Other" if size else "", "rectangular; the schema has no rectangle"),
        "DURA_REMOVED": "", "NOTES": text})

    sections = [
        ("Session", {
            "SUBJECT_ID": mouse, "EXPERIMENTERS": ", ".join(dict.fromkeys(crew)),
            "ACQUISITION_TYPE": "Acute Neuropixels recording with odor delivery", "PROTOCOL_ID": "",
            "ETHICS_REVIEW_ID": (", ".join(sorted(ethics)), "Protocol # on the surgery forms"),
            "MOUSE_WEIGHT_G": ("", "on the recording day"), "NOTES": ""}),
        ("Rig", {
            "INSTRUMENT_ID": ("", "REQUIRED name of the rig"), "EXPERIMENT_ROOM": "", "COMPUTER_ID": "",
            "MANIPULATOR_NAME": ("", "REQUIRED"), "MANIPULATOR_MODEL": "",
            "MOUSE_PLATFORM": ("", "REQUIRED what the mouse stands on"), "TIMEZONE": rec.timezone}),
        ("Mouse", {
            "MOUSE_SEX": ("", "REQUIRED Male or Female"), "MOUSE_DATE_OF_BIRTH": born,
            "MOUSE_STRAIN": ("", "REQUIRED C57BL/6J, BALB/c or Unknown"),
            "MOUSE_GENOTYPE": ("", "REQUIRED for example wt/wt"), "MOUSE_SOURCE": ("", "REQUIRED JAX, Other, ...")}),
        ("Probe", {
            "PROBE_TARGET": ("PIR", "piriform area; the notes say anterior piriform (APC)"), "PROBE_DEPTH_UM": depth,
            "PROBE_HEMISPHERE": ("", "left or right"), "PROBE_SHANK1_PRCS_UM": planned[2] if planned else "",
            "PROBE_SHANK1_LATERAL_UM": (lateral, lateral_note), "PROBE_NOTES": "Target: anterior piriform cortex"}),
        ("Odors", {"ODOR_DILUTION_UNIT": ("% v/v", odor_note), **odors}),
    ]
    for i, s in enumerate(surgeries, 1):
        sections.append((f"Surgery {i}", {f"SURGERY_{i}_{k}": v for k, v in s.items()}))
    return sections, checks


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("run_folder", type=Path)
    p.add_argument("--docs", type=Path, required=True, help='folder with "Recording note" and "Surgery Record"')
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--people", default="", help='full names, "AB=Full Name,CD=Full Name"')
    p.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a value you have confirmed")
    p.add_argument("--force", action="store_true", help="replace an existing file")
    a = p.parse_args()
    if a.output.exists() and not a.force:
        p.error(f"{a.output} exists; edit it, or use --force to start again")
    for source in (a.run_folder, a.docs):
        if source.resolve() in a.output.resolve().parents:
            p.error(f"--output must not be inside {source}")
    people = dict(x.split("=", 1) for x in a.people.split(",") if "=" in x)
    sections, checks = session_env(a.run_folder, a.docs, people)
    for item in a.set:
        name, value = item.split("=", 1)
        home = [v for _, v in sections if name in v]
        if not home:
            p.error(f"--set {name}: no such name in this file")
        home[0][name] = (value, "confirmed by hand")
    a.output.parent.mkdir(parents=True, exist_ok=True)
    write_env(a.output, sections)
    print(a.output)
    for c in checks:
        print("  CHECK", c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
