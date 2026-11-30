"""Qualification of native poll frames with an attached Actual table."""

import pytest

from protocol import ver_profile
from tests.v2.test_wire_profile_qualification import BOX_A, BOX_B, crc, native


MODEL = (39, 0xBB59)
PROFILE = ver_profile.VerProfile(*MODEL)
POLL_METADATA = {
    "IsNewSet": "<Lat>47</Lat>",
    "IsNewFW": "<Fw>v.4.15.26.0518</Fw><Up>0</Up>",
    "IsNewWeather": "<Geobaseid>15</Geobaseid><LoadedOn>2026-03-18 10:07:08</LoadedOn>",
}
ACTUAL_HEADER = (
    "<TblName>tbl_actual</TblName><ID_Set>865000001</ID_Set><DT>2026-11-30 20:12:34</DT>"
    "<Reason>Table</Reason>"
)
IDENTITY = f"<ID_Device>{BOX_A}</ID_Device>"
MEASUREMENTS = "<Temp>12</Temp><BAT_C>78</BAT_C>"


def _combined(result: str) -> str:
    return (
        f"<Result>{result}</Result>{IDENTITY}{POLL_METADATA[result]}"
        f"{ACTUAL_HEADER}{IDENTITY}{MEASUREMENTS}"
    )


@pytest.mark.parametrize("result", tuple(POLL_METADATA))
def test_native_combined_poll_qualifies_without_relaxing_strict_parser(result):
    """Both native sections are preserved and the original frame qualifies."""
    raw = native(_combined(result), MODEL)
    fields = ver_profile.native_combined_setting_poll(raw)

    assert fields is not None
    assert (fields["Result"], fields["ID_Device"], fields["TblName"]) == (result, BOX_A, "tbl_actual")
    assert (fields["Reason"], fields["ID_Set"], fields["DT"], fields["BAT_C"]) == (
        "Table", "865000001", "2026-11-30 20:12:34", "78",
    )
    assert fields["ver"].isdecimal()
    assert ver_profile.matches_setting_poll(raw, BOX_A, PROFILE)
    assert ver_profile.native_frame_fields(raw, allow_repeated_identity=False) is None


@pytest.mark.parametrize(("old", "new"), [
    (f"{ACTUAL_HEADER}{IDENTITY}", f"{ACTUAL_HEADER}<ID_Device>{BOX_B}</ID_Device>"),
    (f"{ACTUAL_HEADER}{IDENTITY}", f"{ACTUAL_HEADER}{IDENTITY}{IDENTITY}"),
    (f"{ACTUAL_HEADER}{IDENTITY}", f"{IDENTITY}{ACTUAL_HEADER}"),
    (ACTUAL_HEADER, ACTUAL_HEADER.replace("tbl_actual", "tbl_batt")),
    (ACTUAL_HEADER, ACTUAL_HEADER.replace("<Reason>Table</Reason>", "<Reason>Setting</Reason>")),
    ("<Lat>47</Lat>", "<Up>47</Up>"),
    ("<Lat>47</Lat>", "<Lat>47</Lat><Lat>48</Lat>"),
    (MEASUREMENTS, f"{MEASUREMENTS}<Temp>13</Temp>"),
    ("<Result>IsNewSet</Result>", "<Result>IsNewOther</Result>"),
])
def test_shape_changes_with_valid_crcs_do_not_qualify(old, new):
    """Fresh checksums cannot make an ambiguous two-section poll a write slot."""
    raw = native(_combined("IsNewSet").replace(old, new), MODEL)
    assert ver_profile.native_combined_setting_poll(raw) is None
    assert not ver_profile.matches_setting_poll(raw, BOX_A, PROFILE)


def test_crc_identity_and_profile_are_checked_independently():
    """Require both native integrity and the previously qualified Box profile."""
    body = _combined("IsNewSet")
    raw = native(body, MODEL)
    broken_crc = raw.replace(b"<Temp>12</Temp>", b"<Temp>13</Temp>")
    erased_ver = body.encode()
    no_ver = b"<Frame>" + erased_ver + f"<CRC>{crc(erased_ver):05d}</CRC></Frame>\r\n".encode()

    assert ver_profile.native_combined_setting_poll(broken_crc) is None
    assert ver_profile.native_combined_setting_poll(no_ver) is None
    assert not ver_profile.matches_setting_poll(raw, BOX_B, PROFILE)
    assert not ver_profile.matches_setting_poll(raw, BOX_A, ver_profile.VerProfile(39, 0xBB58))


def test_existing_single_identity_poll_is_still_supported():
    """Preserve existing unambiguous single-section poll matching."""
    raw = native(f"<Result>IsNewSet</Result>{IDENTITY}<TblName>tbl_actual</TblName>", MODEL)
    assert ver_profile.native_combined_setting_poll(raw) is None
    assert ver_profile.matches_setting_poll(raw, BOX_A, PROFILE)
