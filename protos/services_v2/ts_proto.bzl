# Copyright (C) 2026 The Android Open Source Project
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

"""Starlark rules for compiling Protocol Buffers to TypeScript for gRPC-Web."""

load("@rules_proto//proto:defs.bzl", "ProtoInfo")

def _ts_proto_library_impl(ctx):
    proto_info = ctx.attr.proto[ProtoInfo] if ctx.attr.proto else None
    if not proto_info:
        for dep in ctx.attr.deps:
            if ProtoInfo in dep:
                proto_info = dep[ProtoInfo]
                break

    if not proto_info:
        fail("ts_proto_library %s requires a proto_library target via 'proto' or 'deps'" % ctx.label)

    all_proto_paths = proto_info.transitive_proto_path.to_list()
    out_files = []
    first_rel_ts = None
    for src in proto_info.direct_sources:
        if not src.basename.endswith(".proto"):
            continue
        rel_proto = None
        for p in all_proto_paths:
            if src.path.startswith(p + "/"):
                rel_proto = src.path[len(p) + 1:]
                break
        if not rel_proto and "_virtual_imports/" in src.path:
            rel_proto = src.path.split("_virtual_imports/")[1].split("/", 1)[1]
        if not rel_proto:
            rel_proto = src.basename

        rel_ts = rel_proto[:-len(".proto")] + ".ts"
        if first_rel_ts == None:
            first_rel_ts = rel_ts

        pkg_prefix = ctx.label.package + "/"
        if rel_ts.startswith(pkg_prefix):
            decl_path = rel_ts[len(pkg_prefix):]
        else:
            decl_path = rel_ts

        out = ctx.actions.declare_file(decl_path)
        out_files.append(out)

    if not out_files:
        return [DefaultInfo(files = depset())]

    all_inputs = proto_info.transitive_sources

    # Resolve node from hermetic toolchain
    node_toolchain = ctx.toolchains["@rules_nodejs//nodejs:toolchain_type"]
    node_tool_path = node_toolchain.nodeinfo.target_tool_path
    node_files = node_toolchain.nodeinfo.tool_files

    tools_list = [ctx.executable.protoc, ctx.executable._ts_proto_plugin]
    if hasattr(node_files, "to_list"):
        tools_list.extend(node_files.to_list())
    elif type(node_files) == "list":
        tools_list.extend(node_files)
    all_tools = depset(tools_list)

    if out_files[0].path.endswith(first_rel_ts):
        out_dir = out_files[0].path[:-len(first_rel_ts) - 1]
    else:
        out_dir = out_files[0].dirname

    ts_proto_opt = [
        "outputServices=generic-definitions",
        "outputServices=default",
        "returnObservable=false",
        "useAsyncIterable=true",
        "useAbortSignal=true",
        "env=browser",
        "esModuleInterop=true",
        "useOptionals=messages",
        "exportCommonAnnotations=true",
    ] + list(ctx.attr.ts_proto_opts)

    # Build protoc arguments
    args = ctx.actions.args()
    args.add("--plugin=protoc-gen-ts_proto=" + ctx.executable._ts_proto_plugin.path)
    args.add("--ts_proto_out=" + out_dir)
    args.add("--ts_proto_opt=" + ",".join(ts_proto_opt))

    # Transitive include paths from ProtoInfo
    for p in proto_info.transitive_proto_path.to_list():
        args.add("-I" + p)
    args.add("-I.")

    # Direct source proto files
    for src in proto_info.direct_sources:
        args.add(src.path)

    ctx.actions.run(
        inputs = all_inputs,
        tools = all_tools,
        outputs = out_files,
        mnemonic = "TsProtoGen",
        executable = ctx.executable.protoc,
        arguments = [args],
        env = {
            "NODE_BINARY": node_tool_path,
        },
        progress_message = "Generating TypeScript proto %s" % ctx.label,
    )

    return [
        DefaultInfo(files = depset(out_files)),
    ]

ts_proto_library = rule(
    implementation = _ts_proto_library_impl,
    attrs = {
        "proto": attr.label(
            providers = [ProtoInfo],
            doc = "The proto_library target to compile.",
        ),
        "deps": attr.label_list(
            doc = "Dependencies on other proto libraries.",
        ),
        "has_grpc": attr.bool(
            default = True,
            doc = "Whether to generate gRPC-Web service definitions.",
        ),
        "ts_proto_opts": attr.string_list(
            default = [],
            doc = "Additional protoc-gen-ts_proto options (e.g., noDefaultsForOptionals=true, forceLong=bigint).",
        ),
        "protoc": attr.label(
            default = "@protobuf//:protoc",
            executable = True,
            cfg = "exec",
            doc = "The protoc compiler binary.",
        ),
        "_ts_proto_plugin": attr.label(
            default = "//protos/services_v2/tools:protoc_gen_ts_proto",
            executable = True,
            cfg = "exec",
        ),
    },
    toolchains = ["@rules_nodejs//nodejs:toolchain_type"],
)

def _ts_proto_group_impl(ctx):
    transitive = []
    for dep in ctx.attr.deps:
        transitive.append(dep[DefaultInfo].files)
    return [
        DefaultInfo(files = depset(transitive = transitive)),
    ]

ts_proto_group = rule(
    implementation = _ts_proto_group_impl,
    attrs = {
        "deps": attr.label_list(
            doc = "List of ts_proto_library or ts_proto_group targets.",
        ),
    },
)

def _proto_sources_impl(ctx):
    srcs = [
        f
        for f in ctx.attr.proto[ProtoInfo].transitive_sources.to_list()
        if "protos/services_v2/" in f.path and "/google/" not in f.path
    ]
    return [DefaultInfo(files = depset(srcs))]

proto_sources = rule(
    implementation = _proto_sources_impl,
    attrs = {
        "proto": attr.label(
            providers = [ProtoInfo],
            mandatory = True,
            doc = "The proto_library target whose transitive .proto sources should be exposed.",
        ),
    },
)

def _grpc_java_stub_impl(rctx):
    rctx.file("BUILD.bazel", 'exports_files(["java_grpc_library.bzl"])\n')
    rctx.file(
        "java_grpc_library.bzl",
        """load("@rules_java//java:defs.bzl", "java_library")

def java_grpc_library(name, srcs = [], deps = [], visibility = None, **kwargs):
    java_library(
        name = name,
        exports = deps,
        visibility = visibility,
    )
""",
    )

grpc_java_stub = repository_rule(
    implementation = _grpc_java_stub_impl,
)
