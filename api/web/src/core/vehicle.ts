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

import { GrpcWebTransport } from './transport';
import { subscribe, Unsubscribe } from './streaming';
import { Empty } from '../deprecated/v1/incubating/google/protobuf/empty';
import {
  DeepPartial,
  GetVehiclePropertyRequest,
  VehicleEvent,
  VehiclePropertyAddress,
  VehiclePropValue,
  VehiclePropValue_Status,
  VehicleService,
  VehicleServiceClientImpl,
} from '../deprecated/v1/incubating/vehicle_service';

export {
  GetVehiclePropertyRequest,
  VehicleEvent,
  VehiclePropertyAddress,
  VehiclePropValue,
  VehiclePropValue_Status,
};

/**
 * Headless API client for VehicleService (Android Automotive Vehicle HAL
 * property queries, updates, and change events).
 *
 * Methods named in `PascalCase` correspond to the RPCs of `VehicleService`.
 * `camelCase` methods are conveniences this package adds and have no RPC of
 * their own.
 */
export class VehicleClient {
  private readonly rpc: VehicleService;

  constructor(transport: GrpcWebTransport) {
    this.rpc = new VehicleServiceClientImpl(transport);
  }

  /** Reads a single Vehicle HAL property identified by `propId` and `areaId`. */
  public GetVehicleProperty(
    request: DeepPartial<GetVehiclePropertyRequest>,
    signal?: AbortSignal
  ): Promise<VehiclePropValue> {
    return this.rpc.getVehicleProperty(GetVehiclePropertyRequest.fromPartial(request), signal);
  }

  /** Writes a Vehicle HAL property value (`prop`, `areaId`, and typed values). */
  public SetVehicleProperty(
    request: DeepPartial<VehiclePropValue>,
    signal?: AbortSignal
  ): Promise<Empty> {
    return this.rpc.setVehicleProperty(VehiclePropValue.fromPartial(request), signal);
  }

  /** Streams Vehicle HAL property change events until `signal` is aborted. */
  public StreamVehicleEvents(
    request: DeepPartial<Empty> = {},
    signal?: AbortSignal
  ): AsyncIterable<VehicleEvent> {
    return this.rpc.streamVehicleEvents(Empty.fromPartial(request), signal);
  }

  /** Callback form of {@link VehicleClient.StreamVehicleEvents}. */
  public subscribeVehicleEvents(
    onEvent: (event: VehicleEvent) => void,
    onError?: (err: unknown) => void,
    request: DeepPartial<Empty> = {}
  ): Unsubscribe {
    return subscribe((signal) => this.StreamVehicleEvents(request, signal), onEvent, onError);
  }
}
