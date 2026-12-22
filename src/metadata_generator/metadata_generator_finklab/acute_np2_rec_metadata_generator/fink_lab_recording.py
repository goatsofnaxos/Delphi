"""AIND metadata for Fink lab recordings: SpikeGLX Neuropixels + three Harp olfactometers.

Separate from the Delphi / Pirouette pipeline (nothing here is imported by it).
Hardware facts and times are read from the recording itself; facts that are not in the data
(mouse, surgery, probe target, odors) come from one ``.env`` file per session and are never guessed.
That file is read here only: it is not loaded into the environment, so Delphi's ``.env`` is unaffected.
"""

from __future__ import annotations

import csv
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from aind_data_schema.components.configs import (
    EphysAssemblyConfig,
    ManipulatorConfig,
    OlfactometerChannelInfo,
    OlfactometerConfig,
    ProbeConfig,
)
from aind_data_schema.components.connections import Connection
from aind_data_schema.components.coordinates import (
    Axis,
    AxisName,
    CoordinateSystem,
    CoordinateSystemLibrary,
    Direction,
    Translation,
)
from aind_data_schema.components.devices import (
    Computer,
    DAQChannel,
    DAQDevice,
    Device,
    EphysAssembly,
    EphysProbe,
    HarpDevice,
    Manipulator,
    NeuropixelsBasestation,
    Olfactometer,
    OlfactometerChannel,
    ProbePort,
)
from aind_data_schema.components.identifiers import Code, Software
from aind_data_schema.components.subject_procedures import Surgery
from aind_data_schema.components.subjects import MouseSubject
from aind_data_schema.components.surgery_procedures import (
    Anaesthetic,
    Craniotomy,
    GenericSurgeryProcedure,
    Headframe,
)
from aind_data_schema.core.acquisition import (
    Acquisition,
    AcquisitionSubjectDetails,
    DataStream,
    PerformanceMetrics,
    StimulusEpoch,
)
from aind_data_schema.core.instrument import Instrument
from aind_data_schema.core.procedures import Procedures
from aind_data_schema.core.subject import Subject
from aind_data_schema_models.brain_atlas import CCFv3
from aind_data_schema_models.harp_types import HarpDeviceType
from aind_data_schema_models.modalities import Modality
from aind_data_schema_models.mouse_anatomy import MouseAnatomy
from aind_data_schema_models.organizations import Organization
from aind_data_schema_models.species import Species, Strain
from aind_data_schema_models.stimulus_modality import StimulusModality
from aind_data_schema_models.units import SizeUnit
from dotenv import dotenv_values

FILES = ("subject", "procedures", "instrument", "acquisition")
PROBE_MODELS = {  # SpikeGLX part number -> AIND probe model
    "NP1000": "Neuropixels 1.0",
    "NP2000": "Neuropixels 2.0 (Single Shank)",
    "NP2003": "Neuropixels 2.0 (Single Shank)",
    "NP2010": "Neuropixels 2.0 (Multi Shank)",
    "NP2013": "Neuropixels 2.0 (Multi Shank)",
}
VALVES_PER_DEVICE = 4  # slots 1-4 = device1 channels 0-3, 5-8 = device2, 9-12 = device3
CARRIER_CHANNEL = 4
ASSEMBLY, NIDAQ, BASESTATION = "Ephys_assembly", "NI-DAQ", "Neuropixels basestation"
WHITE_RABBIT = "Harp White Rabbit"
# The only experiment-YAML keys ever read: that file can also hold private webhook URLs.
PROTOCOL_KEYS = ("ChargeSeconds", "DeliverySeconds", "IsiMinimumSeconds", "IsiMaximumSeconds")

# Rig connections: which cable goes where. Update these if a cable is moved.
NIDQ_CHANNELS = (  # (name, type, port)
    ("XA0 sniff", "Analog Input", 0),
    ("XA1 PID", "Analog Input", 1),
    ("XD0.0 PPS", "Digital Input", 0),
    ("XD0.1 odor charge", "Digital Input", 1),
    ("XD0.2 odor stimulus", "Digital Input", 2),
)
N_OLFACTOMETERS = 3
WIRES = (  # besides USB to the computer and the Harp clock
    (WHITE_RABBIT, "AuxPort (PPS)", NIDAQ, "XD0.0"),
    (WHITE_RABBIT, "AuxPort (PPS)", BASESTATION, "SYNC"),
    (WHITE_RABBIT, "AuxPort (PPS)", "Olfactometer 1", "DI0"),
    ("Olfactometer 1", "DO0", NIDAQ, "XD0.2"),
    ("Olfactometer 1", "DO1", NIDAQ, "XD0.1"),
)
BONSAI_URL, BONSAI_VERSION = "https://github.com/PMC6274/odor_pipeline_bonsai", "2.9.0"

# Fink lab positions are measured from the rostral confluence of the sinuses (RCS), not bregma. The
# schema has no RCS origin, so the sagittal sinus is the origin and the name says which point of it.
RCS_ARI = CoordinateSystem(
    name="RCS_ARI",
    origin=MouseAnatomy.SUPERIOR_SAGITTAL_SINUS,
    axis_unit=SizeUnit.MM,
    axes=[
        Axis(name=AxisName.AP, direction=Direction.PA),
        Axis(name=AxisName.ML, direction=Direction.LR),
        Axis(name=AxisName.SI, direction=Direction.SI),
    ],
)
SURGERY_TYPES = ("headframe", "thermistor", "craniotomy")


class MissingMetadata(ValueError):
    """Required facts that are neither in the recording nor filled in the .env file."""

    def __init__(self, fields: list[str]):
        self.fields = fields
        super().__init__("missing: " + ", ".join(fields))


def read_spikeglx_meta(path: Path) -> dict[str, str]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("~"))


def write_env(path: Path, sections: list[tuple[str, dict]]) -> None:
    """Write ``[(section title, {NAME: value or (value, comment)})]`` as a ``.env`` file."""
    lines = []
    for title, values in sections:
        lines += [f"# --- {title} ---"]
        for name, value in values.items():
            value, comment = value if isinstance(value, tuple) else (value, "")
            text = " ".join(str("" if value is None else value).split())
            if re.search(r"[^\w.,:/+-]", text):
                text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
            lines += ([f"# {comment}"] if comment else []) + [f"{name}={text}"]
        lines.append("")
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def _by_name(models, name: str, what: str):
    """Find a schema constant by its ``name``, ``abbreviation`` or ``acronym``."""
    for attr in dir(models):
        m = getattr(models, attr)
        m = m() if isinstance(m, type) and hasattr(m, "model_fields") else m
        keys = {str(getattr(m, k, None)).lower() for k in ("name", "abbreviation", "acronym")}
        if not attr.startswith("_") and str(name).lower() in keys - {"none"}:
            return m
    raise ValueError(f"{what} '{name}' is not in aind-data-schema-models")


class FinkLabRecording:
    """One SpikeGLX run folder (``*_g0``) described as the four AIND metadata files.

    Parameters
    ----------
    run_folder : folder with the SpikeGLX ``.meta`` files, ``trials/*.csv`` and the experiment YAML
    env : dict of the session's ``.env`` values, see ``fink_lab/session_template.env``
    trials_csv : optional ``ecephys_sync/trials.csv`` with ``t_stim_on_imec`` / ``t_stim_off_imec``
        (seconds from the first probe sample). Without it the odor epoch spans the recording.
    """

    def __init__(self, run_folder, env: dict, trials_csv=None):
        self.run = Path(run_folder)
        self.env = {k: (v or "").strip() for k, v in env.items()}
        self.ap = read_spikeglx_meta(self._one("*_imec*/*.ap.meta"))
        self.ni = read_spikeglx_meta(self._one("*.nidq.meta"))
        exp = self._experiment_yaml()
        self.subject_id = self._get("SUBJECT_ID") or exp["subject_id"]
        if exp["subject_id"] and self.subject_id != exp["subject_id"]:
            raise ValueError(f"SUBJECT_ID {self.subject_id} != {exp['subject_id']} in the experiment YAML")
        self.experimenters = self._list("EXPERIMENTERS") or ([exp["operator"]] if exp["operator"] else [])
        self.protocol = exp["protocol"]
        self.timezone = self._get("TIMEZONE") or "America/Chicago"
        self.start = datetime.fromisoformat(self.ap["fileCreateTime"]).replace(
            tzinfo=ZoneInfo(self.timezone)
        )
        self.end = self.start + timedelta(seconds=float(self.ap["fileTimeSecs"]))
        self.slots, self.letter_counts = self._odor_slots(self._one("trials/*.csv"))
        self.trials = self._read_trials(trials_csv) if trials_csv else None
        self._check_dates()

    @classmethod
    def from_env(cls, run_folder, env_file=None, trials_csv=None) -> FinkLabRecording:
        """Read ``env_file``, or the single ``*.env`` in the run folder when it is not given."""
        if env_file is None:
            found = sorted(p for p in Path(run_folder).glob("*.env") if p.name != ".env")
            if len(found) != 1:
                raise FileNotFoundError(f"expected one *.env in {run_folder}, found {len(found)}")
            env_file = found[0]
        if not Path(env_file).is_file():
            raise FileNotFoundError(env_file)
        return cls(run_folder, dotenv_values(env_file, encoding="utf-8", interpolate=False), trials_csv)

    # ---------------------------------------------------------------- reading the recording
    def _one(self, pattern: str) -> Path:
        found = sorted(self.run.glob(pattern))
        if len(found) != 1:
            raise FileNotFoundError(f"expected one {pattern} in {self.run}, found {len(found)}")
        return found[0]

    def _experiment_yaml(self) -> dict:
        found = sorted(self.run.glob("experiment*.yaml"))
        doc = yaml.safe_load(found[0].read_text(encoding="utf-8")) if len(found) == 1 else {}
        meta, protocol = doc.get("Metadata") or {}, doc.get("Protocol") or {}
        return {
            "subject_id": str(meta.get("SubjectId") or ""),
            "operator": meta.get("Operator"),
            "protocol": {k: protocol[k] for k in PROTOCOL_KEYS if k in protocol},
        }

    @staticmethod
    def _odor_slots(trial_table: Path) -> tuple[dict[str, int], dict[str, int]]:
        """Valve slot of every odor letter used, from the trial table's payload column."""
        with open(trial_table, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        letters = [c for c in rows[0] if re.fullmatch("[A-I]", c)]
        slots, counts = {}, {}
        for i, letter in enumerate(letters):
            on = [r for r in rows if int(r[letter])]
            used = {int(r["payload"].split(",")[i]) for r in on}
            if len(used) > 1:
                raise ValueError(f"odor {letter} uses more than one valve slot: {sorted(used)}")
            if used:
                slots[letter], counts[letter] = used.pop(), len(on)
        return slots, counts

    @staticmethod
    def _read_trials(path) -> list[tuple[float, float]]:
        with open(path, encoding="utf-8-sig", newline="") as f:
            return [(float(r["t_stim_on_imec"]), float(r["t_stim_off_imec"])) for r in csv.DictReader(f)]

    # ---------------------------------------------------------------- user-supplied values
    def _get(self, name: str) -> str | None:
        return self.env.get(name) or None

    def _need(self, name: str) -> str:
        if not self._get(name):
            raise MissingMetadata([name])
        return self.env[name]

    def _number(self, name: str) -> float | None:
        value = self._get(name)
        try:
            return float(value) if value else None
        except ValueError:
            raise ValueError(f"{name}={value} is not a number") from None

    def _list(self, name: str) -> list[str]:
        return [x.strip() for x in (self._get(name) or "").split(",") if x.strip()]

    @property
    def surgeries(self) -> list[str]:
        """Prefixes ``SURGERY_1_``, ``SURGERY_2_`` ... that have at least one value."""
        found = {int(m[1]) for k, v in self.env.items() if v and (m := re.match(r"SURGERY_(\d+)_", k))}
        return [f"SURGERY_{i}_" for i in sorted(found)]

    def _check_dates(self) -> None:
        """Birth, surgeries and recording must be in that order (catches typing mistakes)."""
        born = self._get("MOUSE_DATE_OF_BIRTH")
        born = date.fromisoformat(born) if born else None
        for name in [s + "DATE" for s in self.surgeries if self._get(s + "DATE")]:
            day = date.fromisoformat(self.env[name])
            if day > self.start.date() or (born and day < born):
                raise ValueError(f"{name}={day} is not between birth ({born}) and recording ({self.start.date()})")

    def missing(self, file: str) -> list[str]:
        """``.env`` names that must be filled before ``file`` can be written."""
        need = {
            "subject": ["MOUSE_SEX", "MOUSE_DATE_OF_BIRTH", "MOUSE_STRAIN", "MOUSE_GENOTYPE", "MOUSE_SOURCE"],
            "procedures": [] if self.surgeries else ["SURGERY_1_TYPE"],
            "instrument": ["INSTRUMENT_ID", "MANIPULATOR_NAME"],
            "acquisition": ["INSTRUMENT_ID", "ACQUISITION_TYPE", "MOUSE_PLATFORM", "MANIPULATOR_NAME",
                            "PROBE_TARGET", "PROBE_DEPTH_UM"],
        }[file]
        if file == "acquisition":
            need += [f"ODOR_{x}_{k}" for x in self.slots for k in ("NAME", "DILUTION")]
        if file == "procedures":
            for s in self.surgeries:
                need += [s + "TYPE", s + "DATE"]
                if self._get(s + "TYPE") == "headframe":
                    need.append(s + "HEADFRAME_TYPE")
                if self._get(s + "TYPE") == "craniotomy":
                    need.append(s + "CRANIOTOMY_TYPE")
                    kind = self._get(s + "CRANIOTOMY_TYPE")
                    if kind in ("Circle", "Square"):  # the schema requires these
                        need.append(s + "SIZE_MM")
                    if kind in ("Circle", "Square", "Whole hemisphere craniotomy"):
                        need += [s + "PRCS_UM", s + "LATERAL_UM", "PROBE_HEMISPHERE"]
        return [k for k in dict.fromkeys(need) if not self._get(k)]

    def _position(self, prefix: str, depth_um: float = 0.0) -> Translation | None:
        """``*_PRCS_UM`` (posterior of RCS) and ``*_LATERAL_UM`` as RCS_ARI millimeters."""
        posterior, lateral = self._number(prefix + "PRCS_UM"), self._number(prefix + "LATERAL_UM")
        side = (self._get("PROBE_HEMISPHERE") or "").lower()
        if side not in ("", "left", "right"):
            raise ValueError(f"PROBE_HEMISPHERE={side}: use left or right")
        if posterior is None or lateral is None or not side:
            return None
        ml = lateral if side == "right" else -lateral
        return Translation(translation=[-posterior / 1000, ml / 1000, depth_um / 1000])

    # ---------------------------------------------------------------- the four files
    def subject(self) -> Subject:
        return Subject(
            subject_id=self.subject_id,
            subject_details=MouseSubject(
                sex=self._need("MOUSE_SEX"),
                date_of_birth=self._need("MOUSE_DATE_OF_BIRTH"),
                species=Species.HOUSE_MOUSE,
                strain=_by_name(Strain, self._need("MOUSE_STRAIN"), "strain"),
                genotype=self._need("MOUSE_GENOTYPE"),
                source=_by_name(Organization, self._need("MOUSE_SOURCE"), "source"),
            ),
        )

    def procedures(self) -> Procedures:
        surgeries = []
        for s in self.surgeries:
            kind, notes = self._need(s + "TYPE"), [self._get(s + "NOTES")]
            if kind == "craniotomy":
                position, size = self._position(s), self._number(s + "SIZE_MM")
                removed = (self._get(s + "DURA_REMOVED") or "").lower()
                step = Craniotomy(
                    craniotomy_type=self._need(s + "CRANIOTOMY_TYPE"), position=position,
                    coordinate_system_name=RCS_ARI.name if position else None,
                    size=size, size_unit="millimeter" if size else None,
                    dura_removed=removed in ("true", "yes", "1", "y") if removed else None,
                )
            elif kind == "headframe":
                step = Headframe(headframe_type=self._need(s + "HEADFRAME_TYPE"),
                                 headframe_material=self._get(s + "HEADFRAME_MATERIAL"))
            elif kind == "thermistor":
                step = GenericSurgeryProcedure(description="Thermistor implant (sniff recording)")
            else:
                raise ValueError(f"{s}TYPE={kind}: use one of {', '.join(SURGERY_TYPES)}")
            drug, minutes = self._get(s + "ANAESTHESIA"), self._number(s + "ANAESTHESIA_MINUTES")
            if drug and not minutes:  # the schema wants a duration; keep the drug as text without one
                notes.append(f"Anaesthesia: {drug} (duration not recorded)")
            ethics = self._get("ETHICS_REVIEW_ID")
            surgeries.append(Surgery(
                start_date=self._need(s + "DATE"), experimenters=self._list(s + "SURGEON") or None,
                ethics_review_id=ethics, workstation_id=self._get(s + "ROOM"),
                animal_weight_prior=self._number(s + "WEIGHT_G"),
                anaesthesia=Anaesthetic(anaesthetic_type=drug, duration=minutes) if drug and minutes else None,
                procedures=[step], notes=". ".join(n.rstrip(". ") for n in notes if n) or None,
            ))
        return Procedures(subject_id=self.subject_id, subject_procedures=surgeries,
                          global_coordinate_system=RCS_ARI)

    @property
    def probe_name(self) -> str:
        return self.ap["imDatPrb_sn"]

    @property
    def olfactometers(self) -> list[str]:
        return [f"Olfactometer {i}" for i in range(1, N_OLFACTOMETERS + 1)]

    def _nidq_channels(self) -> list[DAQChannel]:
        rate = str(round(float(self.ni["niSampRate"]), 4))
        return [DAQChannel(channel_name=name, channel_type=kind, port=port, sample_rate=rate, sample_rate_unit="hertz")
                for name, kind, port in NIDQ_CHANNELS]

    def _manipulator(self) -> Manipulator:
        """The maker is the first word of MANIPULATOR_NAME when AIND knows it, else "Other"."""
        name = self._need("MANIPULATOR_NAME")
        try:
            maker, notes = _by_name(Organization, name.split()[0], "maker"), None
        except ValueError:
            maker, notes = Organization.OTHER, "Manufacturer not in the AIND list; see name and model"
        return Manipulator(name=name, manufacturer=maker, model=self._get("MANIPULATOR_MODEL"), notes=notes)

    def instrument(self) -> Instrument:
        ap, computer = self.ap, self._get("COMPUTER_ID") or "Acquisition computer"
        part = ap["imDatPrb_pn"]
        probe = EphysProbe(
            name=self.probe_name, serial_number=ap["imDatPrb_sn"], manufacturer=Organization.IMEC, model=part,
            probe_model=PROBE_MODELS.get(part, "Custom"),
            headstage=Device(name="Neuropixels headstage", model=ap["imDatHs_pn"], serial_number=ap["imDatHs_sn"],
                             manufacturer=Organization.IMEC),
        )
        channels = [OlfactometerChannel(channel_index=i, channel_type="Odor", flow_capacity=100)
                    for i in range(VALVES_PER_DEVICE)]
        channels.append(OlfactometerChannel(channel_index=CARRIER_CHANNEL, channel_type="Carrier", flow_capacity=1000))
        olf = [Olfactometer(name=n, manufacturer=Organization.AIND, harp_device_type=HarpDeviceType.OLFACTOMETER,
                            is_clock_generator=False, channels=channels) for n in self.olfactometers]
        nidaq = DAQDevice(name=NIDAQ, manufacturer=Organization.NATIONAL_INSTRUMENTS, model=self.ni["niDev1ProductName"],
                          data_interface="PXI", channels=self._nidq_channels())
        basestation = NeuropixelsBasestation(
            name=BASESTATION, serial_number=ap["imDatBsc_sn"], slot=int(ap["imDatPrb_slot"]),
            basestation_firmware_version=ap["imDatBs_fw"], bsc_firmware_version=ap["imDatBsc_fw"],
            ports=[ProbePort(index=int(ap["imDatPrb_port"]), probes=[self.probe_name])],
        )
        white_rabbit = HarpDevice(name=WHITE_RABBIT, harp_device_type=HarpDeviceType.WHITERABBIT, is_clock_generator=True)
        links = [Connection(source_device=d, target_device=computer) for d in (BASESTATION, NIDAQ, *self.olfactometers)]
        links += [Connection(source_device=WHITE_RABBIT, target_device=d, target_port="CLK_IN") for d in self.olfactometers]
        links += [Connection(source_device=a, source_port=b, target_device=c, target_port=d) for a, b, c, d in WIRES]
        return Instrument(
            instrument_id=self._need("INSTRUMENT_ID"), location=self._get("EXPERIMENT_ROOM"),
            modification_date=self._get("INSTRUMENT_MODIFIED") or self.start.date(),
            modalities=[Modality.ECEPHYS, Modality.BEHAVIOR],
            global_coordinate_system=CoordinateSystemLibrary.ARENA_RBT,
            components=[Computer(name=computer), basestation, nidaq, white_rabbit, *olf,
                        EphysAssembly(name=ASSEMBLY, probes=[probe],
                                      manipulator=self._manipulator())],
            connections=links,
        )

    def _olfactometer_configs(self) -> list[OlfactometerConfig]:
        by_device: dict[int, list] = {}
        for letter, slot in sorted(self.slots.items(), key=lambda x: x[1]):
            device, channel = divmod(slot - 1, VALVES_PER_DEVICE)
            by_device.setdefault(device, []).append(OlfactometerChannelInfo(
                channel_index=channel, odorant=self._need(f"ODOR_{letter}_NAME"),
                dilution=self._need(f"ODOR_{letter}_DILUTION"),
                dilution_unit=self._get("ODOR_DILUTION_UNIT") or "% v/v"))
        return [OlfactometerConfig(device_name=self.olfactometers[d], channel_configs=c) for d, c in by_device.items()]

    def acquisition(self) -> Acquisition:
        depth = float(self._need("PROBE_DEPTH_UM"))
        entry = self._position("PROBE_SHANK1_", depth)
        facts = [("PROBE_SHANK1_PRCS_UM", "um posterior of RCS"), ("PROBE_SHANK1_LATERAL_UM", "um lateral of midline")]
        notes = [f"Shank 1 {self._get(k)} {what}" for k, what in facts if self._get(k)]
        notes += [f"depth {depth:g} um"] + ([] if entry else ["hemisphere or entry point not recorded"])
        notes += [self._get("PROBE_NOTES")] if self._get("PROBE_NOTES") else []
        ephys = EphysAssemblyConfig(
            device_name=ASSEMBLY,
            manipulator=ManipulatorConfig(device_name=self._need("MANIPULATOR_NAME"), local_coordinate_system=RCS_ARI,
                                          local_axis_positions=entry
                                          or Translation(translation=[0.0, 0.0, depth / 1000])),
            probes=[ProbeConfig(
                device_name=self.probe_name,
                primary_targeted_structure=_by_name(CCFv3, self._need("PROBE_TARGET"), "brain structure"),
                local_coordinate_system=RCS_ARI, transform=[entry] if entry else [], notes="; ".join(notes))],
        )
        bonsai = Code(name="Fink lab odor delivery (Bonsai)", url=BONSAI_URL,
                      core_dependency=Software(name="Bonsai", version=BONSAI_VERSION))
        spikeglx = Code(name="SpikeGLX", url="https://github.com/billkarsh/SpikeGLX", version=self.ap["appVersion"])
        t_on = self.start + timedelta(seconds=self.trials[0][0]) if self.trials else self.start
        t_off = self.start + timedelta(seconds=self.trials[-1][1]) if self.trials else self.end
        used = ", ".join(f"{k}={self._get(f'ODOR_{k}_NAME')}" for k in self.slots)
        epoch = StimulusEpoch(
            stimulus_name="Odor Delivery", stimulus_modalities=[StimulusModality.OLFACTORY],
            stimulus_start_time=t_on, stimulus_end_time=t_off, code=bonsai,
            active_devices=self.olfactometers, configurations=self._olfactometer_configs(),
            performance_metrics=PerformanceMetrics(trials_total=len(self.trials)) if self.trials else None,
            notes=f"Odor mixtures of {used}. " + ", ".join(f"{k}: {v}" for k, v in self.protocol.items()),
        )
        devices = [ASSEMBLY, BASESTATION, NIDAQ, WHITE_RABBIT, *self.olfactometers]
        return Acquisition(
            subject_id=self.subject_id, instrument_id=self._need("INSTRUMENT_ID"),
            experimenters=self.experimenters, protocol_id=self._list("PROTOCOL_ID") or None,
            ethics_review_id=self._list("ETHICS_REVIEW_ID") or None,
            acquisition_type=self._need("ACQUISITION_TYPE"), acquisition_start_time=self.start,
            acquisition_start_tz=self.timezone, acquisition_end_time=self.end,
            global_coordinate_system=RCS_ARI,
            data_streams=[DataStream(stream_start_time=self.start, stream_end_time=self.end,
                                     modalities=[Modality.ECEPHYS, Modality.BEHAVIOR], code=[spikeglx, bonsai],
                                     active_devices=devices, configurations=[ephys],
                                     notes="NI-DAQ and Harp signals are recorded as the BEHAVIOR modality.")],
            stimulus_epochs=[epoch],
            subject_details=AcquisitionSubjectDetails(
                mouse_platform_name=self._need("MOUSE_PLATFORM"), animal_weight_prior=self._number("MOUSE_WEIGHT_G")),
            notes=self._get("NOTES"),
        )

    # ---------------------------------------------------------------- writing
    @property
    def aind_name(self) -> str:
        """Session folder name in AIND style: <subject>_<YYYY-MM-DD_HH-MM-SS>."""
        return f"{self.subject_id}_{self.start:%Y-%m-%d_%H-%M-%S}"

    def write(self, output_folder, files=FILES) -> dict[str, list[str]]:
        """Write every complete file; return {file: missing fields} for the ones not written."""
        out, skipped = Path(output_folder), {}
        for name in files:
            if gaps := self.missing(name):
                skipped[name] = gaps
                continue
            model = getattr(self, name)()
            text = model.model_dump_json(indent=3)
            type(model).model_validate_json(text)  # what the reader will do
            out.mkdir(parents=True, exist_ok=True)
            (out / f"{name}.json").write_text(text, encoding="utf-8")
        return skipped

    def write_preview(self, output_folder) -> dict[str, list[str]]:
        """Write DRAFT_*.json with obvious placeholders for missing facts. Never upload these."""
        gaps = {name: self.missing(name) for name in FILES}
        fill = {"MOUSE_SEX": "Male", "MOUSE_DATE_OF_BIRTH": "1900-01-01", "MOUSE_STRAIN": "Unknown",
                "MOUSE_SOURCE": "Other", "PROBE_TARGET": "root", "PROBE_DEPTH_UM": "0"}
        env = dict(self.env)
        for name in {n for g in gaps.values() for n in g if not n.startswith("SURGERY_")}:
            env[name] = "0" if name.endswith("_DILUTION") else fill.get(name, f"TODO {name}")
        draft = object.__new__(type(self))
        draft.__dict__.update(self.__dict__, env=env)
        out = Path(output_folder)
        out.mkdir(parents=True, exist_ok=True)
        for name in FILES:
            if name == "procedures" and gaps[name]:
                continue  # an invented surgery is worse than no preview
            model = getattr(draft, name)()
            model.notes = f"DRAFT, DO NOT UPLOAD. Placeholders: {', '.join(gaps[name]) or 'none'}"
            (out / f"DRAFT_{name}.json").write_text(model.model_dump_json(indent=3), encoding="utf-8")
        return gaps
