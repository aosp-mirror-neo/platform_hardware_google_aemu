#  Copyright (C) 2020 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import pytest


def test_can_import_proto():
    # Make sure the py2/py3 import patch works
    import aemu.proto.emulator_controller_pb2_grpc
    from aemu.proto.emulator_controller_pb2 import MouseEvent
    from aemu.proto.sensor_session_pb2 import SensorSession
    from aemu.proto.VehicleHalProto_pb2 import EmulatorMessage, MsgType

    m = MouseEvent(x=10, y=10)
    session = SensorSession()
    msg = EmulatorMessage(msg_type=MsgType.GET_CONFIG_ALL_CMD)
    assert m.x == 10
    assert session.session_metadata.unix_timestamp_ms == 0
    assert msg.msg_type == MsgType.GET_CONFIG_ALL_CMD
