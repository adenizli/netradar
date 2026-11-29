"""The decoder's validated-frame sink: CRC-accepted frames before type-code dispatch."""
from dataclasses import replace
import unittest

from netradar.contracts import ModeSFrame, ValidatedFrame
from netradar.decoder.decode import ADSBDecoder, crc24
from tools.verify_fixtures import crc24 as reference_crc24

CLEAN = "8D40621D58C382D690C8AC2863A7"  # published DF17 TC11 example


def with_parity(data_hex: str) -> str:
    """Append independently computed parity to 11 data bytes."""
    data = bytes.fromhex(data_hex)
    return (data + reference_crc24(data).to_bytes(3, "big")).hex().upper()


def flip(hex_: str, bit: int) -> str:
    return f"{int(hex_, 16) ^ (1 << (111 - bit)):028X}"


# CRC-valid DF17 frames whose type codes the decoder does not yet decode.
UNSUPPORTED_TC = {
    28: with_parity("8D4840D6E1020000000000"),
    29: with_parity("8D4840D6EA000000000000"),
    31: with_parity("8D4840D6F8230002004AB8"),
}


class ValidatedFrameSinkTests(unittest.TestCase):
    def decode_all(self, frames, **kwargs):
        seen = []
        decoder = ADSBDecoder(capture_id="cap-1", validated_sink=seen.append, **kwargs)
        events = [event for frame in frames for event in decoder.decode(frame)]
        return seen, events

    def test_clean_frame_is_validated_with_reception_provenance(self):
        frame = ModeSFrame(hex=CLEAN, sample_index=1234, source="replay")
        seen, events = self.decode_all([frame])
        self.assertEqual(len(events), 1)
        self.assertEqual(len(seen), 1)
        validated = seen[0]
        self.assertIs(validated.frame, frame)
        self.assertEqual(validated.received_hex, CLEAN)
        self.assertEqual((validated.df, validated.icao, validated.type_code), (17, "40621D", 11))
        self.assertEqual(validated.validation, "crc24_clean")
        self.assertIsNone(validated.corrected_bit)
        self.assertEqual(validated.address_source, "aa_field")
        self.assertEqual((validated.capture_id, validated.sample_rate_hz), ("cap-1", 2_000_000))

    def test_valid_unsupported_type_codes_reach_the_sink_without_events(self):
        for type_code, hex_ in UNSUPPORTED_TC.items():
            with self.subTest(type_code=type_code):
                self.assertEqual(crc24(bytes.fromhex(hex_)), 0)
                seen, events = self.decode_all([ModeSFrame(hex=hex_, sample_index=0, source="synthetic")])
                self.assertEqual(events, [])
                self.assertEqual([item.type_code for item in seen], [type_code])
                self.assertEqual(seen[0].validation, "crc24_clean")

    def test_crc_invalid_noise_and_other_formats_never_reach_the_sink(self):
        noise = flip(flip(CLEAN, 40), 77)  # two bit errors: never repaired
        df11 = "5D40621D000000000000000000000"[:28]
        frames = [ModeSFrame(hex=noise, sample_index=0), ModeSFrame(hex=df11, sample_index=10)]
        seen, events = self.decode_all(frames)
        self.assertEqual((seen, events), ([], []))

    def test_unknown_aircraft_single_bit_error_is_not_validated(self):
        seen, _ = self.decode_all([ModeSFrame(hex=flip(CLEAN, 60), sample_index=0)])
        self.assertEqual(seen, [])

    def test_corrected_frame_keeps_received_and_validated_bytes_apart(self):
        received = flip(CLEAN, 60)
        frames = [ModeSFrame(hex=CLEAN, sample_index=0), ModeSFrame(hex=received, sample_index=500)]
        seen, events = self.decode_all(frames)
        self.assertEqual(len(seen), 2)
        corrected = seen[1]
        self.assertEqual(corrected.validation, "crc24_single_bit_corrected")
        self.assertEqual(corrected.corrected_bit, 60)
        self.assertEqual(corrected.received_hex, received)
        self.assertEqual(corrected.frame.hex, CLEAN)
        self.assertEqual(corrected.frame.sample_index, 500)
        # The event layer still describes the same correction.
        self.assertEqual(events[1].metadata["received_frame"], received)

    def test_sink_is_optional_and_events_are_unchanged(self):
        frames = [ModeSFrame(hex=CLEAN, sample_index=0), ModeSFrame(hex=flip(CLEAN, 60), sample_index=9)]
        with_sink = self.decode_all(frames)[1]
        plain = ADSBDecoder(capture_id="cap-1")
        without = [event for frame in frames for event in plain.decode(frame)]
        self.assertEqual(len(with_sink), 2)
        self.assertEqual([e.to_dict() for e in with_sink], [e.to_dict() for e in without])

    def test_sink_must_be_callable(self):
        with self.assertRaises(ValueError):
            ADSBDecoder(validated_sink="journal")


class ValidatedFrameContractTests(unittest.TestCase):
    def valid(self, **changes):
        base = dict(
            frame=ModeSFrame(hex=CLEAN, sample_index=0), received_hex=CLEAN, df=17, icao="40621D",
            address_source="aa_field", type_code=11, validation="crc24_clean", corrected_bit=None,
            capture_id="c", sample_rate_hz=2_000_000,
        )
        base.update(changes)
        return ValidatedFrame(**base)

    def test_corrected_frames_cannot_pose_as_clean(self):
        self.valid()
        received = flip(CLEAN, 3)
        with self.assertRaises(ValueError):
            self.valid(received_hex=received)  # differing bytes labeled clean
        with self.assertRaises(ValueError):
            self.valid(validation="crc24_single_bit_corrected", corrected_bit=3)  # identical bytes
        with self.assertRaises(ValueError):
            self.valid(validation="crc24_single_bit_corrected", received_hex=received)  # no bit
        self.valid(validation="crc24_single_bit_corrected", received_hex=received, corrected_bit=3)

    def test_rejects_invented_or_malformed_fields(self):
        for changes in (
            {"icao": "40621d"}, {"df": 32}, {"address_source": "parity_overlay"},
            {"validation": "trusted"}, {"capture_id": ""}, {"sample_rate_hz": 0},
            {"received_hex": CLEAN.lower()}, {"frame": replace(ModeSFrame(hex=CLEAN, sample_index=0)).hex},
        ):
            with self.subTest(changes=changes), self.assertRaises((ValueError, TypeError, AttributeError)):
                self.valid(**changes)


if __name__ == "__main__":
    unittest.main()
