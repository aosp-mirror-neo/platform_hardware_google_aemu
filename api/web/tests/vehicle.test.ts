// Copyright (C) 2026 The Android Open Source Project
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { describe, it, expect, beforeEach, vi } from 'vitest';
import {
  GetVehiclePropertyRequest,
  VehicleClient,
  VehicleEvent,
  VehiclePropValue,
  VehiclePropValue_Status,
} from '../src/core/vehicle';
import { FakeTransport } from './fake_transport';

const SERVICE = 'android.emulation.control.incubating.VehicleService';
const PERF_VEHICLE_SPEED = 0x11600207;
const GEAR_SELECTION = 0x11400400;

describe('VehicleClient', () => {
  let transport: FakeTransport;
  let client: VehicleClient;

  beforeEach(() => {
    transport = new FakeTransport();
    client = new VehicleClient(transport.asTransport());
  });

  it('encodes GetVehicleProperty requests and decodes VehiclePropValue replies', async () => {
    transport.respondWith(
      VehiclePropValue.encode(
        VehiclePropValue.fromPartial({
          prop: PERF_VEHICLE_SPEED,
          areaId: 0,
          status: VehiclePropValue_Status.AVAILABLE,
          floatValues: [24.5],
        })
      ).finish()
    );

    const prop = await client.GetVehicleProperty({
      address: { propId: PERF_VEHICLE_SPEED, areaId: 0 },
    });

    expect(transport.calls).toHaveLength(1);
    expect(transport.lastCall.service).toBe(SERVICE);
    expect(transport.lastCall.method).toBe('getVehicleProperty');
    expect(GetVehiclePropertyRequest.decode(transport.lastCall.data)).toEqual({
      address: { propId: PERF_VEHICLE_SPEED, areaId: 0 },
    });
    expect(prop.prop).toBe(PERF_VEHICLE_SPEED);
    expect(prop.areaId).toBe(0);
    expect(prop.status).toBe(VehiclePropValue_Status.AVAILABLE);
    expect(prop.floatValues[0]).toBeCloseTo(24.5, 4);
  });

  it('encodes SetVehicleProperty requests with typed VHAL values', async () => {
    transport.respondWith(new Uint8Array(0));

    await client.SetVehicleProperty({
      prop: GEAR_SELECTION,
      areaId: 0,
      status: VehiclePropValue_Status.AVAILABLE,
      int32Values: [8],
    });

    expect(transport.calls).toHaveLength(1);
    expect(transport.lastCall.service).toBe(SERVICE);
    expect(transport.lastCall.method).toBe('setVehicleProperty');
    expect(VehiclePropValue.decode(transport.lastCall.data)).toEqual({
      timestamp: 0,
      areaId: 0,
      prop: GEAR_SELECTION,
      status: VehiclePropValue_Status.AVAILABLE,
      int32Values: [8],
      floatValues: [],
      int64Values: [],
      byteValues: new Uint8Array(0),
      stringValue: '',
    });
  });

  it('streams decoded VehicleEvent messages and stops when aborted', async () => {
    const controller = new AbortController();
    const stream = transport.stream(0);
    stream.push(
      VehicleEvent.encode(
        VehicleEvent.fromPartial({
          propertyChangeEvent: {
            prop: GEAR_SELECTION,
            areaId: 0,
            int32Values: [4],
          },
        })
      ).finish()
    );

    const events: VehicleEvent[] = [];
    for await (const event of client.StreamVehicleEvents({}, controller.signal)) {
      events.push(event);
      controller.abort();
    }

    expect(transport.streamCalls).toHaveLength(1);
    expect(transport.streamCalls[0].service).toBe(SERVICE);
    expect(transport.streamCalls[0].method).toBe('streamVehicleEvents');
    expect(events).toHaveLength(1);
    expect(events[0].propertyChangeEvent?.prop).toBe(GEAR_SELECTION);
    expect(events[0].propertyChangeEvent?.int32Values).toEqual([4]);
  });

  it('delivers callback updates via subscribeVehicleEvents and suppresses errors after unsubscribe', async () => {
    const onEvent = vi.fn();
    const onError = vi.fn();
    const stream = transport.stream(0);

    const unsubscribe = client.subscribeVehicleEvents(onEvent, onError);

    stream.push(
      VehicleEvent.encode(
        VehicleEvent.fromPartial({
          propertyChangeEvent: {
            prop: PERF_VEHICLE_SPEED,
            floatValues: [12.0],
          },
        })
      ).finish()
    );
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(onEvent).toHaveBeenCalledTimes(1);
    expect(onEvent.mock.calls[0][0].propertyChangeEvent?.prop).toBe(PERF_VEHICLE_SPEED);

    unsubscribe();
    stream.fail(new Error('stream closed after unsubscribe'));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(onError).not.toHaveBeenCalled();
  });
});
