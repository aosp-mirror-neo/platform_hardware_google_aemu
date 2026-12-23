# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""End-to-end gRPC integration tests for v1 EmulatorController, SnapshotService, and ScreenRecording."""

import tempfile
import unittest
from pathlib import Path

import clownfish  # noqa: F401 - extends google namespace path
import grpc
import location_service_pb2 as loc_pb
import location_service_pb2_grpc as loc_grpc
from aemu.proto import emulator_controller_pb2 as ec_pb
from aemu.proto import emulator_controller_pb2_grpc as ec_grpc
from aemu.proto import screen_recording_service_pb2 as rec_pb
from aemu.proto import screen_recording_service_pb2_grpc as rec_grpc
from aemu.proto import snapshot_service_pb2 as snap_pb
from aemu.proto import snapshot_service_pb2_grpc as snap_grpc
from clownfish.server import ClownfishServer
from google.protobuf import empty_pb2


class V1ServicesIntegrationTest(unittest.TestCase):
    """Tests v1 EmulatorController, SnapshotService, and ScreenRecording over live gRPC."""

    def setUp(self) -> None:
        self.server = ClownfishServer(preset="foldable", port=0, fps=30.0).start()
        self.channel = grpc.insecure_channel(self.server.address)
        self.ec = ec_grpc.EmulatorControllerStub(self.channel)
        self.snap = snap_grpc.SnapshotServiceStub(self.channel)
        self.rec = rec_grpc.ScreenRecordingStub(self.channel)

    def tearDown(self) -> None:
        self.channel.close()
        self.server.stop()

    def test_status_battery_gps_clipboard_and_posture(self) -> None:
        status = self.ec.getStatus(empty_pb2.Empty())
        self.assertTrue(status.booted)
        hw_map = {e.key: e.value for e in status.hardwareConfig.entry}
        self.assertEqual(hw_map["hw.sensor.hinge"], "yes")

        # Battery round-trip
        self.ec.setBattery(
            ec_pb.BatteryState(
                hasBattery=True,
                isPresent=True,
                charger=ec_pb.BatteryState.USB,
                chargeLevel=33,
            )
        )
        bat = self.ec.getBattery(empty_pb2.Empty())
        self.assertEqual(bat.chargeLevel, 33)
        self.assertEqual(bat.charger, ec_pb.BatteryState.USB)

        # GPS round-trip
        initial_gps = self.ec.getGps(empty_pb2.Empty())
        self.assertTrue(initial_gps.HasField("signal_enabled"))
        self.assertTrue(initial_gps.signal_enabled)

        # Updating coordinates without signal_enabled preserves the on state.
        self.ec.setGps(
            ec_pb.GpsState(latitude=48.8565, longitude=2.3521, altitude=35.0)
        )
        gps = self.ec.getGps(empty_pb2.Empty())
        self.assertTrue(gps.HasField("signal_enabled"))
        self.assertTrue(gps.signal_enabled)

        self.ec.setGps(
            ec_pb.GpsState(
                latitude=48.8566,
                longitude=2.3522,
                altitude=35.0,
                signal_enabled=False,
            )
        )
        gps = self.ec.getGps(empty_pb2.Empty())
        self.assertAlmostEqual(gps.latitude, 48.8566, places=4)
        self.assertAlmostEqual(gps.longitude, 2.3522, places=4)
        self.assertTrue(gps.HasField("signal_enabled"))
        self.assertFalse(gps.signal_enabled)

        # Updating coordinates without signal_enabled preserves the off state.
        self.ec.setGps(
            ec_pb.GpsState(latitude=48.8567, longitude=2.3523, altitude=35.0)
        )
        gps = self.ec.getGps(empty_pb2.Empty())
        self.assertFalse(gps.signal_enabled)

        # Re-enabling signal_enabled and sending a coordinate-only update keeps it on.
        self.ec.setGps(
            ec_pb.GpsState(
                latitude=48.8567,
                longitude=2.3523,
                altitude=35.0,
                signal_enabled=True,
            )
        )
        self.ec.setGps(
            ec_pb.GpsState(latitude=48.8568, longitude=2.3524, altitude=35.0)
        )
        gps = self.ec.getGps(empty_pb2.Empty())
        self.assertTrue(gps.HasField("signal_enabled"))
        self.assertTrue(gps.signal_enabled)

        # Clipboard round-trip
        self.ec.setClipboard(ec_pb.ClipData(text="hello-clownfish-v1"))
        clip = self.ec.getClipboard(empty_pb2.Empty())
        self.assertEqual(clip.text, "hello-clownfish-v1")

        # Posture & folded screenshot dimensions
        self.ec.setPosture(ec_pb.Posture(value=ec_pb.Posture.POSTURE_CLOSED))
        img = self.ec.getScreenshot(
            ec_pb.ImageFormat(format=ec_pb.ImageFormat.PNG, width=200, height=200)
        )
        self.assertTrue(img.image.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(img.format.foldedDisplay.width, 0)

    def test_gps_speed_is_knots_on_v1_and_meters_per_second_on_v2(self) -> None:
        loc_v2 = loc_grpc.LocationServiceStub(self.channel)
        mps_per_knot = 1852.0 / 3600.0

        # v1 GpsState.speed is in knots; shared state and v2 stay in m/s.
        self.ec.setGps(ec_pb.GpsState(latitude=52.3676, longitude=4.9041, speed=10.0))
        self.assertAlmostEqual(
            self.server.state.gps_speed_mps, 10.0 * mps_per_knot, places=9
        )
        self.assertAlmostEqual(self.ec.getGps(empty_pb2.Empty()).speed, 10.0, places=9)
        v2_state = loc_v2.GetLocationState(loc_pb.GetLocationStateRequest())
        self.assertAlmostEqual(
            v2_state.speed_meters_per_second, 10.0 * mps_per_knot, places=4
        )

        # A v2 update in m/s reads back in knots on v1.
        loc_v2.UpdateLocationState(
            loc_pb.UpdateLocationStateRequest(speed_meters_per_second=25.0)
        )
        self.assertAlmostEqual(
            self.ec.getGps(empty_pb2.Empty()).speed, 25.0 / mps_per_knot, places=4
        )

    def test_gps_metadata_validation_and_stream(self) -> None:
        loc_v2 = loc_grpc.LocationServiceStub(self.channel)
        stream = self.ec.streamGps(empty_pb2.Empty())
        try:
            initial = next(stream)
            self.assertAlmostEqual(
                initial.latitude, self.server.state.gps_latitude, places=4
            )
            self.assertTrue(initial.HasField("signal_enabled"))
            self.assertTrue(initial.signal_enabled)
            self.assertFalse(initial.HasField("vertical_accuracy_meters"))
            self.assertFalse(initial.HasField("speed_accuracy_mps"))
            self.assertFalse(initial.HasField("bearing_accuracy_degrees"))
            self.assertFalse(initial.HasField("timestamp_ms"))

            # Set GPS with speed in knots, signal toggle, and full optional metadata.
            fix1 = ec_pb.GpsState(
                latitude=52.3676,
                longitude=4.9041,
                altitude=12.5,
                speed=10.0,
                bearing=90.0,
                satellites=9,
                signal_enabled=False,
                accuracy_meters=4.5,
                vertical_accuracy_meters=6.0,
                speed_accuracy_mps=0.5,
                bearing_accuracy_degrees=2.5,
                timestamp_ms=1700000000123,
            )
            self.ec.setGps(fix1)
            # Internal state stays in m/s while v1 reports knots.
            self.assertAlmostEqual(
                self.server.state.gps_speed_mps, 10.0 * (1852.0 / 3600.0), places=5
            )
            update = next(stream)
            self.assertAlmostEqual(update.latitude, 52.3676, places=4)
            self.assertAlmostEqual(update.speed, 10.0, places=4)
            self.assertFalse(update.signal_enabled)
            self.assertAlmostEqual(update.accuracy_meters, 4.5, places=4)
            self.assertAlmostEqual(update.vertical_accuracy_meters, 6.0, places=4)
            self.assertAlmostEqual(update.speed_accuracy_mps, 0.5, places=4)
            self.assertAlmostEqual(update.bearing_accuracy_degrees, 2.5, places=4)
            self.assertEqual(update.timestamp_ms, 1700000000123)

            # Identical setGps must be deduplicated on streamGps; the next
            # streamed item must be the subsequent changed fix.
            self.ec.setGps(fix1)
            self.ec.setGps(
                ec_pb.GpsState(
                    latitude=52.3680,
                    longitude=4.9045,
                    altitude=12.5,
                    speed=10.0,
                    bearing=90.0,
                    satellites=9,
                )
            )
            update2 = next(stream)
            self.assertAlmostEqual(update2.latitude, 52.3680, places=4)
            # Omitting signal_enabled & optional accuracies preserves them;
            # omitting timestamp_ms clears it.
            self.assertFalse(update2.signal_enabled)
            self.assertAlmostEqual(update2.accuracy_meters, 4.5, places=4)
            self.assertAlmostEqual(update2.vertical_accuracy_meters, 6.0, places=4)
            self.assertAlmostEqual(update2.speed_accuracy_mps, 0.5, places=4)
            self.assertAlmostEqual(update2.bearing_accuracy_degrees, 2.5, places=4)
            self.assertFalse(update2.HasField("timestamp_ms"))

            # Zero values for all optional metadata fields are accepted & preserved.
            self.ec.setGps(
                ec_pb.GpsState(
                    latitude=52.3690,
                    longitude=4.9050,
                    satellites=7,
                    signal_enabled=True,
                    accuracy_meters=0.0,
                    vertical_accuracy_meters=0.0,
                    speed_accuracy_mps=0.0,
                    bearing_accuracy_degrees=0.0,
                    timestamp_ms=0,
                )
            )
            update3 = next(stream)
            self.assertTrue(update3.signal_enabled)
            self.assertTrue(update3.HasField("accuracy_meters"))
            self.assertEqual(update3.accuracy_meters, 0.0)
            self.assertTrue(update3.HasField("vertical_accuracy_meters"))
            self.assertEqual(update3.vertical_accuracy_meters, 0.0)
            self.assertTrue(update3.HasField("speed_accuracy_mps"))
            self.assertEqual(update3.speed_accuracy_mps, 0.0)
            self.assertTrue(update3.HasField("bearing_accuracy_degrees"))
            self.assertEqual(update3.bearing_accuracy_degrees, 0.0)
            self.assertTrue(update3.HasField("timestamp_ms"))
            self.assertEqual(update3.timestamp_ms, 0)

            # A v2 UpdateLocationState clears any stale v1 timestamp_ms.
            loc_v2.UpdateLocationState(
                loc_pb.UpdateLocationStateRequest(latitude=37.42, longitude=-122.08)
            )
            update4 = next(stream)
            self.assertAlmostEqual(update4.latitude, 37.42, places=4)
            self.assertFalse(update4.HasField("timestamp_ms"))
        finally:
            stream.cancel()

        # Negative / non-finite accuracy or negative timestamp is rejected.
        for bad_req in (
            ec_pb.GpsState(accuracy_meters=-1.0),
            ec_pb.GpsState(vertical_accuracy_meters=-0.1),
            ec_pb.GpsState(speed_accuracy_mps=float("nan")),
            ec_pb.GpsState(bearing_accuracy_degrees=float("inf")),
            ec_pb.GpsState(timestamp_ms=-1),
        ):
            with self.assertRaises(grpc.RpcError) as ctx:
                self.ec.setGps(bad_req)
            self.assertEqual(ctx.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_screenshot_file_mmap_and_streaming_animation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            mmap_file = Path(tmpdir) / "v1_frame.bin"
            w, h = 120, 100
            stride = (w * 4 + 3) & ~3
            mmap_file.write_bytes(b"\x00" * (h * stride))

            img = self.ec.getScreenshot(
                ec_pb.ImageFormat(
                    format=ec_pb.ImageFormat.RGBA8888,
                    width=w,
                    height=h,
                    transport=ec_pb.ImageTransport(
                        channel=ec_pb.ImageTransport.MMAP,
                        handle=mmap_file.as_uri(),
                    ),
                )
            )
            self.assertEqual(img.image, b"")
            self.assertEqual(img.format.transport.channel, ec_pb.ImageTransport.MMAP)
            raw_data = mmap_file.read_bytes()[: img.width * img.height * 4]
            self.assertTrue(any(b != 0 for b in raw_data))

        # Stream 2 consecutive animated frames and verify sequence progression
        stream = self.ec.streamScreenshot(
            ec_pb.ImageFormat(format=ec_pb.ImageFormat.RGB888, width=80, height=80)
        )
        first = next(stream)
        self.server.state.advance_frame(delta_deg=30.0)
        second = next(stream)
        stream.cancel()
        self.assertGreater(second.seq, first.seq)
        self.assertNotEqual(first.image, second.image)

        # Verify 0, 90, 180, 270 degree rotations via PhysicalModelValue.ROTATION
        for roll_deg, expected_skin in (
            (0.0, ec_pb.Rotation.PORTRAIT),
            (90.0, ec_pb.Rotation.LANDSCAPE),
            (180.0, ec_pb.Rotation.REVERSE_PORTRAIT),
            (-90.0, ec_pb.Rotation.REVERSE_LANDSCAPE),
        ):
            self.ec.setPhysicalModel(
                ec_pb.PhysicalModelValue(
                    target=ec_pb.PhysicalModelValue.ROTATION,
                    value=ec_pb.ParameterValue(data=[0.0, 0.0, roll_deg]),
                )
            )
            rot_img = self.ec.getScreenshot(
                ec_pb.ImageFormat(format=ec_pb.ImageFormat.RGB888, width=110, height=92)
            )
            self.assertEqual(rot_img.format.rotation.rotation, expected_skin)
            self.assertEqual(rot_img.image[0:3], bytes((0, 255, 0)))
            if expected_skin in (
                ec_pb.Rotation.LANDSCAPE,
                ec_pb.Rotation.REVERSE_LANDSCAPE,
            ):
                self.assertLess(rot_img.width, rot_img.height)
            else:
                self.assertGreater(rot_img.width, rot_img.height)

    def test_snapshot_service_lifecycle(self) -> None:
        self.ec.setBattery(ec_pb.BatteryState(chargeLevel=21))
        save_res = self.snap.SaveSnapshot(
            snap_pb.SnapshotPackage(snapshot_id="v1_snap")
        )
        self.assertTrue(save_res.success)

        snap_list = self.snap.ListSnapshots(snap_pb.SnapshotFilter())
        ids = [s.snapshot_id for s in snap_list.snapshots]
        self.assertIn("v1_snap", ids)

        shot = self.snap.GetScreenshot(snap_pb.SnapshotId(snapshot_id="v1_snap"))
        self.assertTrue(shot.data.startswith(b"\x89PNG\r\n\x1a\n"))

        # Mutate battery then restore snapshot
        self.ec.setBattery(ec_pb.BatteryState(chargeLevel=95))
        load_res = self.snap.LoadSnapshot(
            snap_pb.SnapshotPackage(snapshot_id="v1_snap")
        )
        self.assertTrue(load_res.success)
        self.assertEqual(self.ec.getBattery(empty_pb2.Empty()).chargeLevel, 21)

        # PullSnapshot / PushSnapshot reject paths outside allowed temporary directory
        bad_pull = list(
            self.snap.PullSnapshot(
                snap_pb.SnapshotPackage(
                    snapshot_id="v1_snap", path="/etc/disallowed_snap.tar"
                )
            )
        )
        self.assertFalse(bad_pull[0].success)
        bad_push = self.snap.PushSnapshot(
            iter(
                [
                    snap_pb.SnapshotPackage(
                        snapshot_id="bad_snap", path="/etc/passwd"
                    )
                ]
            )
        )
        self.assertFalse(bad_push.success)

        # setDisplayConfigurations rejects unbounded dimensions
        with self.assertRaises(grpc.RpcError) as disp_ctx:
            self.ec.setDisplayConfigurations(
                ec_pb.DisplayConfigurations(
                    displays=[
                        ec_pb.DisplayConfiguration(
                            display=1, width=100000, height=100000, dpi=320
                        )
                    ]
                )
            )
        self.assertEqual(disp_ctx.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_screen_recording_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            webm_path = str(Path(tmpdir) / "capture.webm")
            started = self.rec.StartRecording(
                rec_pb.RecordingInfo(file_name=webm_path, fps=24)
            )
            self.assertEqual(
                started.state, rec_pb.RecordingInfo.RECORDER_STATE_RECORDING
            )
            self.assertTrue(Path(webm_path).exists())

            stopped = self.rec.StopRecording(rec_pb.RecordingInfo(file_name=webm_path))
            self.assertEqual(stopped.state, rec_pb.RecordingInfo.RECORDER_STATE_STOPPED)

            listing = self.rec.ListRecordings(rec_pb.RecordingInfo())
            self.assertEqual(len(listing.recordings), 1)

        with self.assertRaises(grpc.RpcError) as rec_ctx:
            self.rec.StartRecording(
                rec_pb.RecordingInfo(file_name="/etc/disallowed.webm", fps=24)
            )
        self.assertEqual(rec_ctx.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_stream_audio_defaults_to_48khz(self) -> None:
        stream = self.ec.streamAudio(ec_pb.AudioFormat())
        pkt = next(stream)
        stream.cancel()
        self.assertEqual(pkt.format.samplingRate, 48000)

    def test_fault_injection_interceptor(self) -> None:
        self.server.inject_error(
            "getBattery", grpc.StatusCode.UNAVAILABLE, "Simulated outage"
        )
        with self.assertRaises(grpc.RpcError) as ctx:
            self.ec.getBattery(empty_pb2.Empty())
        self.assertEqual(ctx.exception.code(), grpc.StatusCode.UNAVAILABLE)

        self.server.clear_errors()
        bat = self.ec.getBattery(empty_pb2.Empty())
        self.assertGreaterEqual(bat.chargeLevel, 0)


if __name__ == "__main__":
    unittest.main()
