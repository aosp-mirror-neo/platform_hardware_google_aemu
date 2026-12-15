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

/**
 * @android/web
 * Modern React component library and TypeScript SDK for Android Devices and Emulators.
 */

export const ANDROID_WEB_VERSION = '0.1.0';

// Core SDK & Transport
export * from './core/auth';
export * from './core/transport';
export * from './core/streaming';
export * from './core/input_channel';
export * from './core/sensors_channel';
export * from './core/rtc_controller';
export * from './core/sensors';
export * from './core/capabilities';
export * from './core/location';
export * from './core/vm';
export * from './core/battery';
export * from './core/posture';
export * from './core/clipboard';
export * from './core/snapshot';
export * from './core/display';
export * from './core/audio';
export * from './core/biometrics';
export * from './core/telephony';
export * from './core/screen_capture';
export * from './core/camera';
export * from './core/system';
export * from './core/vehicle';
export * from './core/client';

// React Components & Hooks
export * from './react/context';
export * from './react/hooks';
export * from './react/DeviceView';
