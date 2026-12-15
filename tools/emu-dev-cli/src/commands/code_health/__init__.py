# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Code coverage CLI and go/aemu-code-health dashboard publisher."""

from .handlers import (
    run_coverage_cmd,
    run_excluded_tests_cmd,
    run_uncovered_cmd,
)
from .publish_handlers import run_history_cmd, run_publish_cmd
from .parser import (
    CodeHealthCommand,
    CodeHealthCoverageCommand,
    CodeHealthExcludedTestsCommand,
    CodeHealthHistoryCommand,
    CodeHealthPublishCommand,
    CodeHealthUncoveredCommand,
    register_parser,
)

__all__ = [
    "CodeHealthCommand",
    "CodeHealthCoverageCommand",
    "CodeHealthExcludedTestsCommand",
    "CodeHealthHistoryCommand",
    "CodeHealthPublishCommand",
    "CodeHealthUncoveredCommand",
    "register_parser",
    "run_coverage_cmd",
    "run_excluded_tests_cmd",
    "run_history_cmd",
    "run_publish_cmd",
    "run_uncovered_cmd",
]
