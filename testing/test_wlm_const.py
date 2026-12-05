"""Tests for the constants, the exceptions and the event data classes of the wavemeter library."""

from __future__ import annotations

import inspect
import re
from decimal import Decimal

import pytest

from wmControl import wlmConst
from wmControl.data_factory import DataTypeFactory, data_factory
from wmControl.wlmConst import DataPackage, MeasureMode

PRODUCT_ID = 4711
INT_VAL = 123
DOUBLE_VAL = 1.5
RESULT = 9

# All event classes, that can be created from a callback of the library
EVENT_CLASSES = sorted(
    (
        cls
        for cls in vars(wlmConst).values()
        if inspect.isclass(cls) and issubclass(cls, DataPackage) and hasattr(cls, "mode")
    ),
    key=lambda cls: cls.__name__,
)
REGISTERED_CLASSES: dict[MeasureMode, type[DataPackage]] = data_factory._DataTypeFactory__registered_data_types


def create(cls: type[DataPackage]) -> DataPackage:
    """Create an event the same way the callback does."""
    return cls(PRODUCT_ID, INT_VAL, DOUBLE_VAL, RESULT)


def by_prefix(*prefixes: str) -> list[type[DataPackage]]:
    """All numbered event classes like Wavelength1 or Min23."""
    pattern = re.compile(rf"^(?:{'|'.join(prefixes)})\d+$")
    classes = [cls for cls in EVENT_CLASSES if pattern.match(cls.__name__)]
    assert classes
    return classes


def test_event_class_inventory():
    names = {cls.__name__ for cls in EVENT_CLASSES}

    assert len(EVENT_CLASSES) == 126
    assert {f"Wavelength{channel}" for channel in range(1, 9)} <= names
    assert {f"Power{channel}" for channel in range(1, 9)} <= names
    for prefix in ("Min", "Max", "Avg"):
        # One legacy class for each CCD and one class for each of the 9 channels of the two CCDs
        assert len(by_prefix(prefix)) == 2 + 2 * 9
    assert len(by_prefix("Exposure")) == 2 + 2 * 8


@pytest.mark.parametrize("cls", EVENT_CLASSES, ids=lambda cls: cls.__name__)
def test_event_has_product_id_and_mode(cls: type[DataPackage]):
    event = create(cls)

    assert isinstance(event, DataPackage)
    assert event.product_id == PRODUCT_ID
    assert isinstance(cls.mode, MeasureMode)
    # The mode of the event is named after the event
    assert cls.mode.name.startswith("cmi")
    # Extra arguments passed by future versions of the callback are ignored
    assert vars(cls(PRODUCT_ID, INT_VAL, DOUBLE_VAL, RESULT, "extra", extra="keyword")) == vars(event)


@pytest.mark.parametrize("cls", by_prefix("Wavelength"), ids=lambda cls: cls.__name__)
def test_wavelength_events(cls: type[DataPackage]):
    channel = int(cls.__name__.removeprefix("Wavelength"))
    event = create(cls)

    assert cls.mode is MeasureMode[f"cmiWavelength{channel}"]
    assert isinstance(event, wlmConst.Wavelength)
    assert (event.timestamp, event.value, event.channel) == (INT_VAL, Decimal("1.5"), channel - 1)
    assert str(event) == (
        f"Wavelength measurement: 1.50000000 nm | timestamp 123 | channel {channel - 1} | wavemeter 4711."
    )


@pytest.mark.parametrize(
    "cls, mode, value, text",
    [
        (wlmConst.Temperature, "cmiTemperature", "1.5", "Temperature measurement: 1.5000 °C"),
        # The pressure is reported in mbar and converted to Pa
        (wlmConst.Pressure, "cmiPressure", "150", "Pressure measurement: 150 Pa"),
        (wlmConst.TimeTick, "cmiNowTick_d", "1.5", "Time Tick: 1.5000 "),
        (wlmConst.Distance, "cmiDistance", "1.5", "Distance measurement: 1.5 Arb.U."),
        (wlmConst.Linewidth, "cmiLinewidth", "1.5", "Linewidth measurement: 1.5 nm"),
        (wlmConst.AnalogIn, "cmiAnalogIn", "1.5", "Analog input measurement: 1.5 V"),
        (wlmConst.AnalogOut, "cmiAnalogOut", "1.5", "Analog output measurement: 1.5 V"),
        (wlmConst.ExternalInput, "cmiExternalInput", "1.5", "External input measurement: 1.5 Arb.U."),
        (
            wlmConst.DeviationSensitivityFactor,
            "cmiDeviationSensitivityFactor",
            "1.5",
            "Deviation sensitivity factor measurement: 1.5 Arb.U.",
        ),
    ],
    ids=lambda value: value.__name__ if inspect.isclass(value) else None,
)
def test_timestamped_measurement_events(cls: type[DataPackage], mode: str, value: str, text: str):
    event = create(cls)

    assert cls.mode is MeasureMode[mode]
    assert (event.timestamp, event.value) == (INT_VAL, Decimal(value))
    assert isinstance(event.value, Decimal)
    assert str(event) == f"{text} | timestamp 123 | wavemeter 4711."


@pytest.mark.parametrize("parameter", ["P", "I", "D", "T", "dt"])
def test_pid_events(parameter: str):
    cls = getattr(wlmConst, f"PID_{parameter}")
    event = create(cls)

    assert cls.mode is MeasureMode[f"cmiPID_{parameter}"]
    assert isinstance(event, wlmConst.PID)
    assert (event.timestamp, event.value, event.parameter) == (INT_VAL, Decimal("1.5"), parameter)
    assert str(event) == f"PID measurement: 1.5 Arb.U. | timestamp 123 | parameter {parameter} | wavemeter 4711."


@pytest.mark.parametrize(
    "cls, mode, text_on, text_off",
    [
        (wlmConst.FastMode, "cmiFastMode", "Fast mode active: True", "Fast mode active: False"),
        (wlmConst.WideMode, "cmiWideMode", "Wide mode: mode 1", "Wide mode: mode 0"),
        (wlmConst.ResultMode, "cmiResultMode", "Result mode: unit 1", "Result mode: unit 0"),
        (
            wlmConst.ExposureMode,
            "cmiExposureMode",
            "Automatic exposure control active: True",
            "Automatic exposure control active: False",
        ),
        (wlmConst.PulseMode, "cmiPulseMode", "Pulse mode: mode 1", "Pulse mode: mode 0"),
        (wlmConst.DisplayMode, "cmiDisplayMode", "Display mode: mode 1", "Display mode: mode 0"),
        (
            wlmConst.AnalysisMode,
            "cmiAnalysisMode",
            "Analysis mode state: state True",
            "Analysis mode state: state False",
        ),
        (
            wlmConst.SwitcherMode,
            "cmiSwitcherMode",
            "Switcher mode state: state True",
            "Switcher mode state: state False",
        ),
        (wlmConst.Reduced, "cmiReduced", "Reduction state: state True", "Reduction state: state False"),
        (wlmConst.Range, "cmiRange", "Wavemeter range: range 1", "Wavemeter range: range 0"),
        (wlmConst.Link, "cmiLink", "Link state: connected to COM port True", "Link state: connected to COM port False"),
        (wlmConst.Operation, "cmiOperation", "Operation state: state 1", "Operation state: state 0"),
        (wlmConst.PIDCourse, "cmiPIDCourse", "PID course state: 1", "PID course state: 0"),
        (
            wlmConst.DeviationSensitivityDim,
            "cmiDeviationSensitivityDim",
            "Deviation sensitivity: dimension 1",
            "Deviation sensitivity: dimension 0",
        ),
    ],
    ids=lambda value: value.__name__ if inspect.isclass(value) else None,
)
def test_state_events(cls: type[DataPackage], mode: str, text_on: str, text_off: str):
    assert cls.mode is MeasureMode[mode]
    for int_val, text in ((1, text_on), (0, text_off)):
        # The state is passed as the integer value. The double value must be ignored.
        event = cls(PRODUCT_ID, int_val, 99.0, RESULT)
        assert event.value == int_val
        assert str(event) == f"{text} | wavemeter 4711."


def test_switcher_channel_event_is_zero_based():
    """The library counts the channels starting at 1, the events use a zero-based index."""
    event = wlmConst.SwitcherChannel(PRODUCT_ID, 3, 0.0, RESULT)

    assert wlmConst.SwitcherChannel.mode is MeasureMode.cmiSwitcherChannel
    assert event.value == 2
    assert str(event) == "Active switcher channel: channel 2 | wavemeter 4711."


def expected_ccd_and_channel(cls: type[DataPackage], prefix: str) -> tuple[int, int]:
    """
    The classes are named <prefix><ccd>[<channel>] with the CCD and channel numbers starting at 1. The legacy classes
    without a channel number are used for channel 1.
    """
    digits = cls.__name__.removeprefix(prefix)
    return int(digits[0]) - 1, (int(digits[1]) - 1 if len(digits) > 1 else 0)


@pytest.mark.parametrize(
    "prefix, base, text",
    [
        ("Min", wlmConst.Min, "Minimum measurement: 123 Arb.U."),
        ("Max", wlmConst.Max, "Maximum measurement: 123 Arb.U."),
        ("Avg", wlmConst.Avg, "Average measurement: 123 Arb.U."),
        ("Exposure", wlmConst.Exposure, "Exposure measurement: exposure 123 Arb.U."),
    ],
)
def test_ccd_events(prefix: str, base: type[DataPackage], text: str):
    for cls in by_prefix(prefix):
        ccd_array, channel = expected_ccd_and_channel(cls, prefix)
        event = create(cls)

        assert isinstance(event, base), cls
        assert (event.value, event.channel, event.ccd_array) == (Decimal(INT_VAL), channel, ccd_array), cls
        assert str(event) == f"{text} | channel {channel} | ccd {ccd_array} | wavemeter 4711.", cls
        # The mode is named like the class, e.g. Min23 -> cmiMin23 and Exposure23 -> cmiExposureValue23
        digits = cls.__name__.removeprefix(prefix)
        mode_prefix = {"Exposure": "cmiExposureValue", "Avg": "cmiAvg" if len(digits) > 1 else "cmiPatternAvg"}
        assert cls.mode is MeasureMode[mode_prefix.get(prefix, f"cmi{prefix}") + digits], cls


@pytest.mark.parametrize("cls", by_prefix("Power"), ids=lambda cls: cls.__name__)
def test_power_events(cls: type[DataPackage]):
    channel = int(cls.__name__.removeprefix("Power"))
    event = create(cls)

    assert cls.mode is MeasureMode[f"cmiPower{channel}"]
    assert isinstance(event, wlmConst.Power)
    assert (event.value, event.channel) == (Decimal(INT_VAL), channel - 1)
    assert str(event) == f"Power measurement: power 123 µW | channel {channel - 1} | wavemeter 4711."


@pytest.mark.parametrize(
    "cls, mode",
    [
        (wlmConst.WavemeterServerShutdown, MeasureMode.cmiDLLDetach),
        (wlmConst.WavemeterServerStart, MeasureMode.cmiDLLAttach),
        (wlmConst.WavemeterServerInitialized, MeasureMode.cmiServerInitialized),
    ],
)
def test_server_status_events(cls: type[DataPackage], mode: MeasureMode):
    event = create(cls)

    assert cls.mode is mode
    assert isinstance(event, wlmConst.WavemeterServerStatus)
    assert (event.product_id, event.value) == (PRODUCT_ID, INT_VAL)


def test_events_compare_by_value():
    assert create(wlmConst.Wavelength1) == create(wlmConst.Wavelength1)
    assert create(wlmConst.Wavelength1) != wlmConst.Wavelength1(PRODUCT_ID, INT_VAL + 1, DOUBLE_VAL)
    assert create(wlmConst.Temperature) != wlmConst.Temperature(PRODUCT_ID + 1, INT_VAL, DOUBLE_VAL)


def test_measure_mode_aliases():
    """The numbered modes of the first CCD/channel are aliases of the legacy modes."""
    assert MeasureMode.cmiMin11 is MeasureMode.cmiMin1
    assert MeasureMode.cmiMax21 is MeasureMode.cmiMax2
    assert MeasureMode.cmiAvg11 is MeasureMode.cmiPatternAvg1
    assert MeasureMode.cmiExposureValue11 is MeasureMode.cmiExposureValue1
    assert MeasureMode.cmiFastMode is MeasureMode.cmiFast
    assert MeasureMode(1) is MeasureMode.cmiResultMode


def test_wavemeter_types():
    assert [(member.name, member.value) for member in wlmConst.WavemeterType] == [
        ("lsa", 5),
        ("ws6", 6),
        ("ws7", 7),
        ("ws8", 8),
    ]
    with pytest.raises(ValueError):
        wlmConst.WavemeterType(0)


def test_control_flags_can_be_combined():
    flags = wlmConst.ControlFlags(0x00000001 | 0x00000400)

    assert wlmConst.ControlFlags.flServerStarted in flags
    assert wlmConst.ControlFlags.flErrWLMBusy in flags
    assert wlmConst.ControlFlags.flErrDeviceNotFound not in flags
    assert wlmConst.ControlFlags.flServerStarted not in wlmConst.ControlFlags(0)


def test_exception_hierarchy():
    for exception in (
        wlmConst.ResourceNotAvailable,
        wlmConst.NoWavemeterAvailable,
        wlmConst.SignalError,
        wlmConst.NoValueError,
    ):
        assert issubclass(exception, wlmConst.WavemeterException)
    assert issubclass(wlmConst.LowSignalError, wlmConst.SignalError)
    assert issubclass(wlmConst.HighSignalError, wlmConst.SignalError)
    assert not issubclass(wlmConst.NoValueError, wlmConst.SignalError)


def test_error_codes_are_mapped_to_exceptions():
    assert wlmConst.wavemeter_exceptions == {
        0: wlmConst.NoValueError,
        -3: wlmConst.LowSignalError,
        -4: wlmConst.HighSignalError,
        -5: wlmConst.NoWavemeterAvailable,
        -6: wlmConst.ResourceNotAvailable,
    }
    assert (wlmConst.ErrNoValue, wlmConst.ErrLowSignal, wlmConst.ErrBigSignal) == (0, -3, -4)
    assert (wlmConst.ErrWlmMissing, wlmConst.ErrNotAvailable) == (-5, -6)
    # Constants used by the bindings to talk to the library
    assert (wlmConst.cInstNotification, wlmConst.cNotifyInstallCallbackEx, wlmConst.cNotifyRemoveCallback) == (1, 4, 1)
    assert (wlmConst.ResERR_NoErr, wlmConst.ResERR_WlmMissing, wlmConst.ResERR_NotAvailable) == (0, -1, -6)
    assert wlmConst.cCtrlWLMShow | wlmConst.cCtrlWLMWait == 0x11


# The data factory


def test_factory_registers_every_mode_once():
    # The legacy classes (e.g. Min1) share their mode with the numbered class of the first channel (e.g. Min11), which
    # replaces them in the factory.
    shadowed = {cls for cls in EVENT_CLASSES if REGISTERED_CLASSES[cls.mode] is not cls}

    assert len(REGISTERED_CLASSES) == 118
    assert all(mode is cls.mode for mode, cls in REGISTERED_CLASSES.items())
    assert {cls.__name__ for cls in shadowed} == {
        f"{prefix}{ccd}" for prefix in ("Min", "Max", "Avg", "Exposure") for ccd in (1, 2)
    }
    for cls in shadowed:
        # Both classes create the same event
        assert vars(create(cls)) == vars(create(REGISTERED_CLASSES[cls.mode]))


@pytest.mark.parametrize("mode, cls", REGISTERED_CLASSES.items(), ids=lambda value: getattr(value, "__name__", None))
def test_factory_creates_events_from_callback_arguments(mode: MeasureMode, cls: type[DataPackage]):
    # The library passes the mode as a plain integer
    event = data_factory.get(int(mode), PRODUCT_ID, INT_VAL, DOUBLE_VAL, RESULT)

    assert type(event) is cls
    assert vars(event) == vars(create(cls))
    assert vars(data_factory.get(mode, PRODUCT_ID, INT_VAL, DOUBLE_VAL, RESULT)) == vars(event)


@pytest.mark.parametrize("mode", [0, -1, 99999, MeasureMode.cmiPatternAnalysisWritten])
def test_factory_rejects_unknown_modes(mode: int):
    assert mode not in REGISTERED_CLASSES
    with pytest.raises(ValueError, match=f"Unknown data package received: {int(mode)}"):
        data_factory.get(mode, PRODUCT_ID, INT_VAL, DOUBLE_VAL, RESULT)


def test_factory_register():
    factory = DataTypeFactory()
    with pytest.raises(ValueError):
        factory.get(MeasureMode.cmiTemperature, PRODUCT_ID, INT_VAL, DOUBLE_VAL, RESULT)

    factory.register(wlmConst.Temperature)

    event = factory.get(MeasureMode.cmiTemperature, PRODUCT_ID, INT_VAL, DOUBLE_VAL, RESULT)
    assert isinstance(event, wlmConst.Temperature)
    assert event.value == Decimal("1.5")
    # Errors raised by the event class itself are not reported as unknown events
    with pytest.raises(TypeError):
        factory.get(MeasureMode.cmiTemperature)
