#!/bin/sh
# Make the Python env in .venv and build the gRPC stubs into gen/ from proto/shardc.proto. Run from this folder.
set -e
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --disable-pip-version-check grpcio protobuf grpcio-tools
mkdir -p gen && .venv/bin/python -m grpc_tools.protoc -Iproto --python_out=gen --grpc_python_out=gen proto/shardc.proto
