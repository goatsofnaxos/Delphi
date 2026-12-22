import json
from pathlib import Path

import pytest
from dotenv import dotenv_values
from fink_lab_recording import FILES, FinkLabRecording, write_env

TEMPLATE = Path(__file__).parent / "session_template.env"
AP = """fileCreateTime=2026-01-02T10:00:00
fileTimeSecs=100.5
appVersion=20251201
imDatPrb_pn=NP2010
imDatPrb_sn=111
imDatPrb_port=4
imDatPrb_slot=3
imDatHs_pn=NPM_HS_30
imDatHs_sn=222
imDatBsc_sn=333
imDatBsc_fw=4.0
imDatBs_fw=3.0
~snsGeomMap=(x)
"""
SECRET = "https://example.invalid/hook?sig=SECRET"


@pytest.fixture
def run(tmp_path):
    r = tmp_path / "m1_rec_g0"
    (r / "m1_rec_g0_imec0").mkdir(parents=True)
    (r / "trials").mkdir()
    (r / "m1_rec_g0_imec0" / "m1_rec_g0_t0.imec0.ap.meta").write_text(AP)
    (r / "m1_rec_g0_t0.nidq.meta").write_text("niSampRate=9999.9\nniDev1ProductName=PXIe-6341\n")
    (r / "trials" / "t.csv").write_text(
        'trial,A,B,F,payload\n1,1,0,1,"1,0,7,399"\n2,0,1,0,"0,2,0,399"\n3,0,0,0,"0,0,0,399"\n')
    (r / "experiment-1.yaml").write_text(
        f"Metadata: {{SubjectId: '2026010101', Operator: XY}}\n"
        f"Protocol: {{ChargeSeconds: 2, Webhook: '{SECRET}'}}\nNotify: {{Url: '{SECRET}'}}\n")
    (tmp_path / "trials.csv").write_text("t_stim_on_imec,t_stim_off_imec\n10,14\n60,64\n")
    return r


def filled():
    env = dict(dotenv_values(TEMPLATE, encoding="utf-8", interpolate=False))
    env.update(
        INSTRUMENT_ID="rig", MOUSE_PLATFORM="tube", MANIPULATOR_NAME="M", ETHICS_REVIEW_ID="P1",
        MOUSE_SEX="Male", MOUSE_DATE_OF_BIRTH="2025-10-01", MOUSE_STRAIN="C57BL/6J", MOUSE_GENOTYPE="wt/wt",
        MOUSE_SOURCE="JAX", PROBE_DEPTH_UM="3593", PROBE_HEMISPHERE="left", PROBE_SHANK1_PRCS_UM="1150",
        PROBE_SHANK1_LATERAL_UM="1325", SURGERY_1_DATE="2025-12-01", SURGERY_1_HEADFRAME_TYPE="bar",
        SURGERY_1_ANAESTHESIA="isoflurane", SURGERY_2_DATE="2026-01-01", SURGERY_2_CRANIOTOMY_TYPE="Circle",
        SURGERY_2_SIZE_MM="1.0", SURGERY_2_PRCS_UM="1150", SURGERY_2_LATERAL_UM="1575",
        SURGERY_3_TYPE="thermistor", SURGERY_3_DATE="2025-12-10",
    )
    env.update({f"ODOR_{x}_{k}": v for x in "ABF" for k, v in (("NAME", "α-Pinene"), ("DILUTION", "2"))})
    return env


def test_complete_session_writes_four_valid_files(run, tmp_path):
    rec = FinkLabRecording(run, filled(), tmp_path / "trials.csv")
    assert rec.write(tmp_path / "out") == {}
    d = {n: json.loads((tmp_path / "out" / f"{n}.json").read_text(encoding="utf-8")) for n in FILES}
    assert len(list((tmp_path / "out").iterdir())) == 4
    assert {x["subject_id"] for n, x in d.items() if n != "instrument"} == {"2026010101"}
    assert d["acquisition"]["instrument_id"] == d["instrument"]["instrument_id"]
    # every device the acquisition names exists in the instrument
    names = {c["name"] for c in d["instrument"]["components"]}
    assert set(d["acquisition"]["data_streams"][0]["active_devices"]) <= names
    assert rec.aind_name == "2026010101_2026-01-02_10-00-00"
    assert (rec.end - rec.start).total_seconds() == 100.5
    epoch = rec.acquisition().stimulus_epochs[0]
    assert (epoch.stimulus_start_time - rec.start).total_seconds() == 10
    assert (epoch.stimulus_end_time - rec.start).total_seconds() == 64
    # posterior of RCS and left of the midline are negative, depth is positive, in millimeters
    probe = d["acquisition"]["data_streams"][0]["configurations"][0]["probes"][0]
    assert probe["transform"][0]["translation"] == [-1.15, -1.325, 3.593]
    assert len(d["procedures"]["subject_procedures"]) == 3
    # slots 1, 2 -> olfactometer 1 channels 0, 1; slot 7 -> olfactometer 2 channel 2
    assert [(c.device_name, [k.channel_index for k in c.channel_configs]) for c in epoch.configurations] == [
        ("Olfactometer 1", [0, 1]), ("Olfactometer 2", [2])]


def test_unfilled_templates_write_nothing_and_say_why(run, tmp_path):
    rec = FinkLabRecording.from_env(run, TEMPLATE)
    gaps = rec.write(tmp_path / "out")
    assert set(gaps) == set(FILES) and not (tmp_path / "out").exists()
    assert "MOUSE_DATE_OF_BIRTH" in gaps["subject"] and "ODOR_F_DILUTION" in gaps["acquisition"]
    assert "ODOR_C_NAME" not in gaps["acquisition"]  # not used in this session


def test_preview_is_marked_and_no_private_url_leaks(run, tmp_path):
    rec = FinkLabRecording.from_env(run, TEMPLATE)
    rec.write_preview(tmp_path / "p")
    files = sorted(p.name for p in (tmp_path / "p").iterdir())
    assert files == ["DRAFT_acquisition.json", "DRAFT_instrument.json", "DRAFT_subject.json"]
    for p in (tmp_path / "p").iterdir():
        text = p.read_text(encoding="utf-8")
        assert "DO NOT UPLOAD" in text and "sig=" not in text


def test_circle_craniotomy_without_position_is_reported(run):
    env = filled() | {"SURGERY_2_PRCS_UM": ""}
    assert FinkLabRecording(run, env).missing("procedures") == ["SURGERY_2_PRCS_UM"]


def test_unknown_hemisphere_gives_text_not_coordinates(run):
    probe = FinkLabRecording(run, filled() | {"PROBE_HEMISPHERE": ""}).acquisition()
    probe = probe.data_streams[0].configurations[0].probes[0]
    assert probe.transform == [] and "1325 um lateral" in probe.notes and "hemisphere" in probe.notes


@pytest.mark.parametrize(
    "change", [{"SUBJECT_ID": "other"}, {"SURGERY_2_DATE": "2026-12-24"}, {"SURGERY_1_DATE": "2024-01-01"}]
)
def test_wrong_subject_or_impossible_date_is_refused(run, change):
    with pytest.raises(ValueError, match=next(iter(change))):
        FinkLabRecording(run, filled() | change)


def test_env_file_round_trip_and_auto_discovery(run):
    values = {"MOUSE_SEX": ("Male", "a comment"), "NOTES": 'say "hi" # 5% $HOME C:\\x α', "ODOR_A_DILUTION": 2}
    write_env(run / "experiment-1.env", [("Test", values)])
    (run / ".env").write_text("SUBJECT_ID=delphi\n")  # Delphi's own file is ignored
    env = FinkLabRecording.from_env(run).env
    assert env == {"MOUSE_SEX": "Male", "NOTES": values["NOTES"][0:], "ODOR_A_DILUTION": "2"}


@pytest.mark.parametrize("name, maker", [("Scientifica Micromanipulator", "Scientifica"), ("Homemade arm", "Other")])
def test_manipulator_maker(run, name, maker):
    parts = FinkLabRecording(run, filled() | {"MANIPULATOR_NAME": name}).instrument().components
    assert next(c for c in parts if c.name == "Ephys_assembly").manipulator.manufacturer.name == maker
